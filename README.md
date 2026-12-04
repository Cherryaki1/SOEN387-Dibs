# Dibs

**Company:** Dibs · **Founders:** Botao Yang, Gregory Noire · SOEN 387, Section F, Fall 2026

Dibs is a back-end service called by a gated garage's entry and exit kiosks, by drivers' phones and by operator
dashboards. It assigns and reserves one exact, numbered parking spot for every arriving car ("Your spot: B-17,
Level 2"), so nobody circles for a spot and two drivers are never sent to the same one.

## Stack

Python 3.12 · Flask · PostgreSQL 16 · SQLAlchemy Core (`text()`, `engine.begin()`) with psycopg 3 ·
PyJWT (RS256) · jsonschema + PyYAML · pytest · Docker Compose · Stripe Checkout (test mode) or a
Stripe-compatible mock.

Every tool is one the course notes use (see [docs/DESIGN.md](docs/DESIGN.md#course-material-used)).

## Features

- **Published contract**: OpenAPI 3.1 in [openapi/dibs-openapi.yaml](openapi/dibs-openapi.yaml) (v1.1), with the
  frozen v1.0 contract beside it. Request bodies are validated against the contract itself.
- **Spot assignment**: the best-ranked free spot that matches the driver's needs (EV charger, accessible).
  Chargers and accessible spots are reserved for the drivers who need them.
- **No double assignment under concurrency**: pessimistic row locks (`SELECT ... FOR UPDATE`) on the spot, with
  a UNIQUE constraint as the database's safety net. Proven by a 200-car race.
- **Idempotent entry and reassignment**: `Idempotency-Key` with stored outcomes, safe across retries, restarts
  and concurrent double clicks.
- **"My spot is taken"**: the spot is taken out of service, a new spot and ticket are issued, and the visit
  earns a credit.
- **Tickets as credentials**: no driver account; the printed ticket is a signed JWT valid for one visit.
- **Payments off the critical path**: an outbox table and a background worker call Stripe; retries are
  idempotent; when Stripe is down the driver is sent to the attendant, who can release the car unpaid.
- **Exit gate**: opens only when paid; a spent ticket cannot open it again.
- **Operations**: health checks, JSON logs with a correlation id, per-kiosk and per-visit rate limits.
- **Test front end**: entry kiosk, driver phone, exit kiosk and operator dashboard pages.

## Run it

Requirements: Docker Desktop (or Docker Engine with Compose v2).

```bash
docker compose up --build
```

On first start this generates every key and password into Docker volumes, applies the database migrations,
and seeds a demo garage. Then open:

| URL | What |
|---|---|
| http://localhost:8080 | Test front end: entry kiosk, driver phone, exit kiosk, operator |
| http://localhost:8000/health/ready | The Dibs API (readiness) |
| http://localhost:8090/_admin | The mock payment provider's failure switches |

Stop with `docker compose down`. Add `-v` to also delete the database and the generated keys.

To watch only the API's logs, start with `docker compose up --build --attach api`. To reset the demo data
(free every spot, forget every assignment, payment and stored Idempotency-Key) while the stack runs:

```bash
docker compose --profile tools build                          # once: the tools image
docker compose run --rm tools python -m dibs.data.seed reset   # or: ... seed reset grg_12  (one garage)
```

> **Windows:** run Compose from PowerShell, cmd, or the VS Code terminal. In Git Bash the working directory is
> reported as `/c/...`, and Compose's builder then refuses the Dockerfile path ("additional privileges
> requested"). This is a path-case quirk of the shell, not of the project.

To use **real Stripe in test mode** instead of the mock, copy `.env.example` to `.env` and fill in the three
`STRIPE_*` values (instructions are in the file).

## Demo walkthrough

1. **Happy path.** Entry kiosk → *Press for a spot* → *Open this ticket on my phone* → *Pay* → *Open the
   payment page* → pay with test card 4242 → back on the phone, status PAID → Exit kiosk → *Scan at the exit*:
   Gate OPEN, and the spot is free again.
2. **Idempotency.** On the entry kiosk, press *Kiosk timed out: retry with the same key*: the same ticket
   comes back (`Idempotency-Replayed: true`) and no second spot is taken.
3. **Failure handled.** In the provider's control panel choose **down**, then tap *Pay*: the answer is still
   immediate (202). After about 60 s the phone says *Please see the attendant*. On the Operator page,
   *Let the car out (attendant)*: the ticket is listed as `RELEASED_UNPAID`. Switch the provider back to
   **normal**; the driver can still pay with the same ticket. Also try **drop webhooks**: the payment is still
   confirmed, because the worker asks the provider directly.
4. **Security.** On the exit kiosk, change one character of the ticket before scanning: 401. Scan a ticket
   twice, a few minutes apart: `TICKET_ALREADY_USED`.
5. **Concurrency.** Run the race scripts below, with the lock on and then off.

## Tests

Unit tests (domain, service layer on the in-memory double, HTTP boundary and the Chapter 8 attacks). No
database needed:

```bash
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt   # Windows: .venv\Scripts\pip
.venv/bin/python -m pytest
```

Everything below runs in the `tools` container against the running stack (start it first with
`docker compose up -d`):

```bash
# Conformance: the frozen v1.0 suite, then the v1.1 suite, against the same server
docker compose run --rm tools sh -c "python -m dibs.data.seed reset grg_conf && python conformance/suite_v1_0.py && python -m dibs.data.seed reset grg_conf && python conformance/suite_v1_1.py"

# Concurrency proofs (proposal, Section 5)
docker compose run --rm tools python tests/concurrency/race.py spots         # 200 cars, 50 spots
docker compose run --rm tools python tests/concurrency/race.py chargers      # 20 EVs, 3 chargers
docker compose run --rm tools python tests/concurrency/race.py payments      # 10 "Pay" taps, 1 payment
docker compose run --rm tools python tests/concurrency/race.py double-click  # 8 clicks, 1 assignment

# Failure paths, live: provider down, lost webhook, declined card, rate limit
docker compose run --rm tools python tests/smoke/failures.py
```

**Reproducing the race** that the lock prevents:

```bash
SPOT_LOCKING=none DEMO_RACE_DELAY_MS=50 docker compose up -d --wait api
docker compose run --rm tools python tests/concurrency/race.py spots   # collisions, stopped only by the UNIQUE safety net
docker compose up -d --wait api                                         # lock back on
```

The same in PowerShell:

```powershell
$env:SPOT_LOCKING="none"; $env:DEMO_RACE_DELAY_MS="50"
docker compose up -d --wait api
docker compose run --rm tools python tests/concurrency/race.py spots
Remove-Item Env:SPOT_LOCKING, Env:DEMO_RACE_DELAY_MS
docker compose up -d --wait api                                         # lock back on
```

Results recorded on 2026-12-03 (Docker Desktop, macOS):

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

## Project layout

```
openapi/              the contract: dibs-openapi.yaml (v1.1) and dibs-openapi-v1.0.yaml (frozen)
dibs/
  domain/             business rules only; imports nothing but the standard library
  service/            one method per use case; idempotency, transactions, authorization by ownership
  data/               PostgreSQL behind repository interfaces; migrations/, in-memory test double
  interface/          Flask: authentication, contract validation, rate limiting, error translation
  integration/        the Stripe client and webhook signature check
  worker.py           the outbox worker (the only caller of Stripe)
  wiring.py           connects the layers
mockstripe/           a Stripe-compatible mock provider, run as its own service
demo/                 the test front end and the stand-in identity provider (development only)
conformance/          contract-driven suites that never import the service's code
tests/                unit/, concurrency/race.py, smoke/failures.py
docs/DESIGN.md        architecture, data model, concurrency, integration, security
```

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
