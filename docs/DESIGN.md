# Dibs: design

This document explains how Dibs is built and why. Its sections follow the project report's required
headings, so they can be used as source material for it.

## 1. Overview

Dibs assigns one exact, numbered spot to every car entering a gated garage, holds it until the car leaves,
and takes the parking fee. Its clients are programs:

| Client | Credential | Uses |
|---|---|---|
| Entry kiosk | kiosk token (`assignments:create`) | create an assignment, print the ticket |
| Driver's phone | the ticket (a JWT minted by Dibs) | view, check in, report the spot taken, pay |
| Exit kiosk | kiosk token (`assignments:exit`) + the scanned ticket | open the gate |
| Operator dashboard | operator token | availability, unpaid tickets, attendant release, restore spots |
| Stripe | webhook signature | payment confirmations |

Resources: **garage**, **spot**, **assignment** (one car holding one spot; the ticket is its credential), and
**payment** (one per ticket).

## 2. Architecture

```
  kiosks, phones, dashboards              Stripe (webhooks)
            |  HTTPS + Bearer JWT                |  Stripe-Signature
            v                                    v
  +-------------------------------------------------------------+
  | interface/   Flask routes: authenticate, check scope,        |
  |              validate against the OpenAPI document,          |
  |              rate limit, Outcome -> HTTP status              |
  +-------------------------------------------------------------+
            | plain values + Caller                  ^ Outcome (no HTTP)
            v                                        |
  +-------------------------------------------------------------+
  | service/     AssignmentService, PaymentService, GarageService|
  |              idempotency, unit of work (one transaction per  |
  |              use case), ownership checks, DTOs               |
  +-------------------------------------------------------------+
            | calls rules on                          | repository interfaces (ports.py)
            v                                         v
  +-------------------------+      +-------------------------------------------+
  | domain/  Spot, Assign-  |      | data/  SqlUnitOfWork + Data Mappers,      |
  | ment, Payment, Tariff.  |<-----| FOR UPDATE, version checks, ON CONFLICT,  |
  | Imports nothing.        |builds| migrations; memory.py = the test double   |
  +-------------------------+      +-------------------------------------------+
                                                      |
                                                 PostgreSQL 16
                                                      ^
  +-------------------------------------------------------------+
  | worker.py   reads the outbox, calls Stripe through           |
  |             integration/stripe.py, records the result,       |  ---->  Stripe Checkout
  |             reconciles lost confirmations, purges old keys   |         (or mockstripe/)
  +-------------------------------------------------------------+
```

Dependencies point inward: the interface knows the service, the service knows the domain and the port
interfaces, the data layer knows the domain (to build its objects). The domain imports only the standard
library, which a unit test checks mechanically (`test_domain_imports_only_the_standard_library`).

Swapping the interface style would replace `interface/` only. Swapping PostgreSQL for the in-memory store is a
one-line change in `wiring.py`; the service-layer tests already run that way.

The foreign integration sits outside the request path: only the worker calls Stripe.

## 3. Contract and interface

The contract was written first: [openapi/dibs-openapi.yaml](../openapi/dibs-openapi.yaml), OpenAPI 3.1 with
JSON Schema 2020-12. The interface layer validates every request body and path id against the document's own
schemas, so the strictness the contract promises is exactly the strictness enforced.

| Operation | Caller | Safe / idempotent |
|---|---|---|
| `GET /v1/garages/{id}` | any of that garage | safe |
| `GET /v1/garages/{id}/availability` | any of that garage | safe |
| `POST /v1/garages/{id}/assignments` | entry kiosk | `Idempotency-Key` required |
| `GET /v1/assignments/{id}` | ticket holder, kiosk/operator of the garage | safe |
| `POST /v1/assignments/{id}/reassign` | ticket holder | `Idempotency-Key` required |
| `POST /v1/assignments/{id}/check-in` (v1.1) | ticket holder | idempotent by meaning |
| `POST /v1/assignments/{id}/payment` (v1.1) | ticket holder | idempotent by meaning (one payment per ticket) |
| `GET /v1/assignments/{id}/payment` (v1.1) | ticket holder, kiosk/operator | safe |
| `POST /v1/assignments/{id}/exit` (v1.1) | exit kiosk + scanned ticket | idempotent for 60 s (kiosk retries) |
| `POST /v1/assignments/{id}/attendant-release` (v1.1) | operator | idempotent by meaning |
| `GET /v1/garages/{id}/assignments` (v1.1) | operator | safe |
| `GET /v1/garages/{id}/spots`, `POST .../spots/{id}/restore` (v1.1) | operator | safe / idempotent |
| `POST /v1/webhooks/stripe` (v1.1) | Stripe | idempotent by meaning |

**Error model.** Every error is `{"error": CODE, "message": ..., "requestId": ...}`. The status routes coarsely
(4xx: fix the request; 5xx: retry with the same key); the code routes finely. The catalog, with retryability,
is in the contract's description. Clients must treat unknown codes as non-retryable, so the catalog can grow.
One table in `interface/errors.py` maps codes to statuses; no other layer knows a status number.

**Idempotency.** A key names one attempt. "The same attempt" is the same key, caller, operation, resource and
body (a SHA-256 fingerprint). A repeat replays the stored outcome, including stored 409s; a mismatch is 422
`IDEMPOTENCY_KEY_REUSE`. Keys are kept 48 h (24 h promised). Binding the key to the caller means one kiosk
cannot replay another kiosk's response (and receive its ticket) by reusing a key.

**Backward-compatible change.** v1.0 ([dibs-openapi-v1.0.yaml](../openapi/dibs-openapi-v1.0.yaml)) was the
milestone: garages, availability, create, view, reassign. v1.1 added payments, the webhook, exit, check-in and
operator operations, the optional fields `checkedInAt`, `paidAt`, `exitBy`, `exitedAt` and `parked`, one
status (`RELEASED_UNPAID`) and new error codes. All of it is additive. v1.0 already told clients to ignore
unknown fields and tolerate unknown statuses, which is what makes the new status compatible. The proof is a
test result: the frozen `conformance/suite_v1_0.py` passes against the v1.1 server.

## 4. Domain model

`dibs/domain/model.py` holds two aggregates, each guarding its own invariant at the only door through which it
could be broken.

**Spot** (the contended resource). Invariant: at most one assignment holds a spot. `Spot.hold()` is the only
way to take one, and it refuses if the spot is held or out of service. `serves(needs)` states the matching
rule once: features must equal needs, so chargers go only to EVs and accessible spots only to permit holders.

**Assignment** (a state machine):

```
ASSIGNED --start_payment--> PAYING --payment_succeeded--> PAID --exit--> EXITED
   |                          |
   |--reassign--> REASSIGNED  '--release_by_attendant--> RELEASED_UNPAID --payment_succeeded--> EXITED
   '--release_by_attendant--> RELEASED_UNPAID
```

Rules on Assignment: reassign only while ASSIGNED and not checked in, at most 3 times per visit, keeping the
original `enteredAt` and adding a credit; one payment per ticket; exit only when PAID; a repeated exit within
60 s gets the same answer, after that `TICKET_ALREADY_USED`.

**Tariff** is a value object holding the one pricing rule: each started 15 minutes costs the rate, capped
daily, minus credit. **Availability** (free / held / parked / out of service) is computed by one domain
function from the spots, never stored.

## 5. Data model and migrations

| Table | Purpose and key constraints |
|---|---|
| `garages` | tariff and credit |
| `spots` | `held_by` UNIQUE (one assignment holds at most one spot), FK to assignments |
| `assignments` | `active_spot_id` UNIQUE, CHECK it equals `spot_id` and is set exactly while status is ASSIGNED/PAYING/PAID; `version` for optimistic checks |
| `idempotency_keys` | `key` PRIMARY KEY, fingerprint, stored outcome |
| `payments` | `assignment_id` UNIQUE (one payment per ticket); `version` |
| `outbox_tasks` | tasks for the worker: attempts, `next_attempt_at`, `locked_until`, correlation id |
| `rate_limit_windows` | `(bucket, window_start)` PRIMARY KEY, hit count |
| `schema_version` | applied migrations |

Migrations are numbered SQL files applied in order, each in one transaction, by `dibs/data/migrate.py`:

1. `001_garages_spots_assignments.sql`: garages, spots, assignments, idempotency
2. `002_payments_outbox.sql`: payments, outbox, `RELEASED_UNPAID` (a CHECK that only loosens)
3. `003_checkin_rate_limits.sql`: `checked_in_at`, rate-limit windows

002 and 003 are expand-safe (new tables, nullable columns, a looser CHECK), so code from the previous
migration keeps running while they are applied.

The Data Mapper keeps tables and domain objects apart: `active_spot_id` exists only in the database, derived by
the mapper from the domain's `holds_spot`.

## 6. Concurrency

**The contended resource is the spot.** Taking one is read-decide-write: read which spots are free, decide which
is best, write the hold. Unprotected, two kiosks read B-17 as free at the same instant and both send a car
there. The proposal's races and how each is closed:

| Race | Prevention |
|---|---|
| Last spot, last charger, top-ranked spot | **Pessimistic lock** on the spot row: `SELECT ... FOR UPDATE`, then the domain re-checks the locked row. A loser waits for the winner's commit, sees the spot held, and moves to the next-best spot. |
| Double payment (two taps, two phones) | **Optimistic**: `UPDATE assignments ... WHERE id = :id AND version = :v`. The first tap wins; the others update 0 rows, retry, reload, and return the same payment. |
| Reassign after paying | Same version check: payment and reassignment cannot both win. |
| Kiosk retry, double click | **Idempotency key claimed in the same transaction**: `INSERT INTO idempotency_keys ... ON CONFLICT (key) DO NOTHING`. A twin's insert waits for the first transaction and then replays its outcome. |
| Two workers, one outbox task | **Conditional UPDATE**: `UPDATE outbox_tasks SET locked_until = ... WHERE id = :id AND (locked_until IS NULL OR locked_until < now)`. |
| Any bug in the above | **Safety nets**: `assignments.active_spot_id UNIQUE`, `spots.held_by UNIQUE`, `payments.assignment_id UNIQUE`. |

**Why pessimistic for spots.** Conflicts on spots are the normal case during a rush, not the exception: every
request starts with the same best-ranked free spots. Optimistic locking would make most requests do their work,
fail the version check, and redo it, repeatedly. Ch. 7, Table 7.3 prescribes pessimistic locking for "many
users competing for the same row". The lock is held only for a few milliseconds (no network call inside the
transaction), so the queue drains quickly: 200 simultaneous requests finish in about 3 s.

**Why optimistic for payment and reassignment.** Collisions there are rare (one driver, one ticket), and
nothing should wait: a version check costs nothing until a conflict happens.

**Why not lock the whole garage.** It would also be correct (one queue per garage), but it serializes requests
that want different spots. The spot is the aggregate whose invariant is at stake, so the lock belongs on it.

**Deadlocks.** Every use case takes its locks in the same order: idempotency key, then spot rows, then the
assignment row. Free candidates are always locked in rank order, and a spot a request already holds (the old
spot of a reassignment, the spot of an exiting car) is never a free candidate for anyone else, so no cycle can
form. If PostgreSQL still reports a deadlock or a unique violation, the data layer translates it into
`ConcurrencyConflict` and the service retries the whole use case (up to 5 times, with jitter), or answers 503
`CONCURRENCY_CONFLICT`.

**Evidence** (`tests/concurrency/race.py`; full numbers under Test results below):

- 200 cars, 50 spots: exactly 50 × 201 with 50 distinct spots, 150 × 409 `GARAGE_FULL`.
- With the lock off (`SPOT_LOCKING=none`, 50 ms window): 191 collisions, each refused only by the UNIQUE safety
  net. The race is real; the lock is what makes the outcome correct.
- 20 EVs, 3 chargers: 3 chargers assigned, 17 × `NO_MATCHING_SPOT`.
- 10 simultaneous "Pay" taps: one payment.
- 8 simultaneous identical requests: one assignment, 7 replays.

## 7. Foreign integration and failure handling

**Service:** Stripe Checkout (test mode), through its REST API with `urllib` (`dibs/integration/stripe.py`).
The default deployment uses `mockstripe/`, a separately run, Stripe-compatible mock whose control panel can
take the provider down, slow it, or drop webhooks.

**Off the critical path.** `POST .../payment` saves the payment and an outbox task in one transaction and
answers 202 at once. The worker claims the task, reads the payment in a short transaction, calls Stripe with
no transaction open, and records the checkout URL in a second short transaction. The phone polls
`GET .../payment` until `nextAction` is `OPEN_CHECKOUT`.

**Safe to retry.** The worker sends `{payment id}-{attempt}` as Stripe's `Idempotency-Key`, so a repeated call
after a lost reply returns the same checkout session. Stripe's webhooks may repeat; confirming a payment is
idempotent.

**When it fails:**

| Failure | What Dibs does |
|---|---|
| Card declined | Stripe asks for another card; nothing changes in Dibs. |
| Provider down or slow (5 s timeout) | The worker retries with exponential backoff and full jitter. After `PAYMENT_GIVE_UP_SECONDS` (60) the payment becomes `PROVIDER_UNAVAILABLE` and the phone shows "Please see the attendant". |
| The human step | The attendant calls `attendant-release`: the gate opens, the spot is freed, and the ticket becomes `RELEASED_UNPAID` in the operator's unpaid list. |
| Compensation | The ticket stays payable: tapping Pay again starts a fresh checkout for the same payment, and success moves the assignment to `EXITED`. |
| Confirmation lost | Every 10 s the worker asks Stripe about checkouts opened more than `RECONCILE_AFTER_SECONDS` ago with no webhook, and confirms them. |
| Late confirmation after giving up | Still accepted: money was taken, so it must count. |

A payment problem never blocks a spot: no lock is ever held while Stripe is called.

## 8. Security self-review

**Where untrusted input enters:** every HTTP request (headers, path, query, body), the ticket scanned at the
exit (a credential inside a body), and Stripe webhooks.

**Authentication.** Every `/v1` request except the webhook needs an RS256 JWT. `TokenVerifier` pins the
algorithm (`algorithms=["RS256"]`) and checks the signature, `iss`, `aud` and `exp` on every request. Two
issuers are trusted, each with its own public key:

- the garage operator's identity provider, for kiosk and operator tokens. Dibs holds only its public key, so
  even a compromised Dibs cannot mint kiosk tokens;
- Dibs's own ticket issuer, for drivers' tickets.

**Authorization.** Scopes are checked at the door (least privilege: an exit kiosk cannot create assignments, a
ticket cannot list spots). Ownership is checked in the service layer where the resource is loaded: a ticket
acts only on its own assignment, and a kiosk or operator only within its own garage. A ticket that does not
match the assignment gets 404, so it cannot probe for other drivers' assignments; a kiosk or operator token
used on another garage's path gets 403.

**Input validation.** Request bodies are validated against the contract's JSON Schemas (strict:
`additionalProperties: false`). Malformed JSON gets 400, schema violations 422, bodies over 16 KiB 413, and
malformed ids 404. Unexpected errors are logged with their stack trace and the request id; the caller only
sees `INTERNAL_ERROR`. SQL is always parameterized (`text()` with bound parameters).

**Attacks defended (each covered by a test in `tests/unit/test_http.py`):**

| Attack | Defense |
|---|---|
| Tampered token (self-granted scopes) | signature check |
| `alg: none`, or HS256 signed with the public key | algorithm pinned to RS256 |
| Token minted for another service (confused deputy) | audience check |
| Expired token | expiry check |
| Attacker signs with their own key | only the trusted issuers' public keys are accepted |
| A ticket used on someone else's visit | ownership check in the service layer (404) |
| Old ticket reused to open the gate for another car | `TICKET_ALREADY_USED` after the 60 s retry window |
| Forged or replayed Stripe webhook | HMAC-SHA256 signature over `timestamp.body`, 5-minute tolerance, constant-time compare |
| Spamming reassign to grab spots | 3 reassignments per visit (domain rule) and a per-visit rate limit shared by all its tickets |
| Replaying another kiosk's idempotency key | the fingerprint includes the caller |

**Secrets.** None are in the repository. On first start the `keys` container generates the key pairs, the mock
API key, the webhook secret and the database password into Docker volumes. Services read them through
`*_FILE` environment variables. The identity provider's private key lives in its own volume, mounted only into
the demo identity provider.

## 9. Deployment, observability, stability

- **One command:** `docker compose up --build` starts keys, db, migrate, api, worker, mockstripe and demo.
  Init containers run in order through `depends_on` conditions.
- **Configuration from the environment** (`dibs/config.py`); debug mode is never on.
- **Health:** `/health/live` (the process answers) and `/health/ready` (database reachable and schema at the
  latest migration). Both are used by Compose healthchecks. The worker touches a heartbeat file on every loop.
- **Logs:** one JSON object per line. Every line carries `requestId`, taken from `X-Request-Id` or generated,
  returned in the response, stored with the outbox task, restored by the worker, and sent to the provider. One
  id therefore traces a payment from the phone through the worker to the provider.
- **Stability:** fixed-window rate limits in PostgreSQL, shared by all instances: per kiosk (120/min), per
  visit (60/min), per operator (300/min). Over the limit gets 429 with `Retry-After` and `X-RateLimit-*`. The
  provider call has a 5 s timeout with retry and backoff.

## 10. Testing

| Kind | Where | Pins |
|---|---|---|
| Domain | `tests/unit/test_domain.py` | invariants and state transitions, as plain objects |
| Service | `tests/unit/test_services.py` | use cases on the in-memory double, including thread races |
| HTTP boundary | `tests/unit/test_http.py` | statuses, error model, the attacks above |
| Webhook signature | `tests/unit/test_stripe.py` | the signature scheme |
| Contract | `conformance/suite_v1_0.py`, `suite_v1_1.py` | the live service against the contract, without importing it |
| Concurrency | `tests/concurrency/race.py` | no oversell, under real PostgreSQL locks |
| Failure paths | `tests/smoke/failures.py` | provider down, lost webhook, declined card, rate limit |

## Course material used

Each mechanism comes from the course notes in the project folder:

| Mechanism | Source |
|---|---|
| Flask handlers, OpenAPI 3.1 + JSON Schema, contract-first, conformance suite with PyYAML + jsonschema | Ch. 2 (Listings 2.10, 2.13, 2.14) |
| Idempotency keys (recognition, replay of stored outcomes, scope, retention), error catalog, backward compatibility via the old suite, URI versioning | Ch. 3 (Listings 3.1, 3.2; Section 3.7) |
| Exponential backoff with jitter | Ch. 3, Exercise 9; Ch. 7 slides (optimistic retries) |
| Domain model, aggregates, rich vs anemic, Service Layer with protocol-free Outcomes and DTOs | Ch. 5 (Listings 5.3, 5.5, 5.6) |
| Repository interfaces, Data Mapper, Unit of Work owned by the service layer, in-memory test double, migrations with `schema_version`, expand-contract | Ch. 6 (Listings 6.1, 6.5, 6.6, 6.7; Section 6.8) |
| Transactions with `engine.begin()` and `text()`, `SELECT ... FOR UPDATE`, version-column optimistic locking, conditional UPDATE, CHECK/UNIQUE/FK constraints, `ON CONFLICT (key) DO NOTHING`, threading.Barrier race test | Ch. 7 (Listings 7.1-7.3; slides 19-25) |
| RS256 JWTs with PyJWT, pinned algorithm, iss/aud/exp checks, scopes, 401 vs 403, ownership in the service layer; HMAC as the shared-secret contrast | Ch. 8 |
| Outbox, retry, compensation, rate-limit headers (`Retry-After`, `X-RateLimit-*`) | named in Ch. 2 (Section 2.3.5) and Ch. 3 (Section 3.5); built here only from the tools above |

## Test results

Recorded on 2026-12-03 (Docker Desktop, macOS):

| Run | Result |
|---|---|
| Unit tests | 123 passed |
| Conformance v1.0 (frozen) against the v1.1 server | 12/12 passed |
| Conformance v1.1 | 14/14 passed |
| `race.py spots`, lock on | 50 × 201, 150 × 409 GARAGE_FULL, 50 distinct spots (2.75 s) |
| `race.py spots`, lock off, 50 ms window | 9 × 201, 191 × 503 CONCURRENCY_CONFLICT (each a collision the safety net refused) |
| `race.py chargers` | 3 × 201 (all chargers), 17 × 409 NO_MATCHING_SPOT |
| `race.py payments` | 10 × 202, one payment id, one payment row |
| `race.py double-click` | 1 assignment, 7 replays |
| `failures.py` | provider down, lost webhook, declined card, rate limit (60 answered, 70 × 429): all pass |

## Differences from the proposal

| Proposal | Built | Why |
|---|---|---|
| FastAPI | Flask | The course notes build Encore in Flask, and warn that FastAPI's generated OpenAPI has no authority in contract-first work (Ch. 2, Section 2.8). |
| Lock the best spot and *skip* a locked one | Lock the best spot; a request that loses waits a few ms for the winner's commit, re-checks, and moves to the next spot | Skipping locked rows (`SKIP LOCKED`) is not in the course material; the taught `SELECT ... FOR UPDATE` with a re-check gives the same correctness. |
| "Database refuses two active tickets on one spot" | `assignments.active_spot_id UNIQUE`, set only while the assignment holds its spot | Same guarantee using only UNIQUE and CHECK constraints (Ch. 7, Table 7.1). |
| Stripe Checkout | Stripe Checkout's REST API through a mock by default, real Stripe test mode via `.env` | The mock lets the demo take the provider down or lose webhooks on demand. |
| Planned compatible change: driver accounts | v1.1 adds payments, exit, check-in (held vs parked counts) and operator operations | All additive; proven by the frozen v1.0 suite passing against v1.1. Driver accounts remain future work. |
| Kiosk tap-to-pay terminal | Not built | No hardware in scope. |

## Limitations and future work

- The API runs on Flask's built-in threaded server with debug off. A production deployment would put it
  behind a WSGI server (for example gunicorn) and a TLS-terminating proxy.
- `demo/` hands kiosk and operator tokens to anyone. It stands in for the operator's identity provider and
  must never be deployed.
- Under a rush, requests queue briefly on the best-ranked free spot (about 14 ms each in the 200-car race).
  `SKIP LOCKED` would let them spread across spots.
- One worker process is assumed for simplicity, although task claiming is already safe for several.
- Driver accounts with saved cards, refunds, and overstay charges are not implemented.
