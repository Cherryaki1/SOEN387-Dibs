# Dibs

**Company:** Dibs · **Founders:** Botao Yang, Gregory Lajoie · SOEN 387, Section F, Fall 2026

Dibs reserves one exact, numbered parking spot for every car entering a gated garage ("Your spot: B-17,
Level 2"), so nobody circles for a spot and two drivers are never sent to the same one. It is a back-end
service called by the garage's entry and exit kiosks, by drivers' phones and by the operator's app.

**Live demo:** http://178.128.70.21:8080 (Dibs Control and the devices) · API docs: http://178.128.70.21:8081 (Swagger, v1.1 and v1.0)

**Stack:** Python 3.12 · Flask · PostgreSQL 16 · SQLAlchemy Core + psycopg 3 · PyJWT (RS256) · jsonschema ·
pytest · Docker Compose · Stripe Checkout (a Stripe-compatible mock by default).

## Features

- **Published contract:** OpenAPI 3.1 in [openapi/dibs-openapi.yaml](openapi/dibs-openapi.yaml) (v1.1), with the
  frozen v1.0 beside it; requests are validated against it.
- **No double booking:** each spot row is locked (`SELECT ... FOR UPDATE`), with a UNIQUE constraint as a safety
  net. Proven by a 200-car race.
- **Safe retries:** `Idempotency-Key` on entry and reassignment.
- **Tickets as credentials:** no driver account; the printed ticket is a signed JWT valid for one visit.
- **Payments off the critical path:** an outbox and a background worker call Stripe; if it is down, the
  attendant lets the car out and the driver can pay later.
- **Operations:** health checks, JSON logs with a correlation id, rate limits.
- **Front end:** *Dibs Control* (the operator's app), the entry kiosk, the driver app and the exit gate.

## Run it

Requires Docker Desktop.

```bash
docker compose up --build
```

Open **http://localhost:8080** (Dibs Control, with links to every device). The first start generates all keys,
migrates the database and seeds a demo garage, `grg_12`.

| | |
|---|---|
| Pay | test card `4242 4242 4242 4242` (declined: `4000 0000 0000 0002`) |
| API docs (Swagger, v1.0 and v1.1) | http://localhost:8081 |
| Break the payment provider | http://localhost:8090/_admin |
| Reset the data | `docker compose run --rm tools python -m dibs.data.seed reset` |
| Stop | `docker compose down` (add `-v` to delete the database and keys) |
| Real Stripe test mode | copy `.env.example` to `.env` and fill in the `STRIPE_*` values |
| Run it on a server | `PUBLIC_HOST=<server IP> docker compose up -d --build`, then open `http://<server IP>:8080` (ports 8000, 8080, 8081, 8090) |

## Test it

```bash
# Unit tests (no database needed; runs in the tools container, so any host Python works)
docker compose run --rm tools pytest

# Against the running stack
docker compose run --rm tools python tests/concurrency/race.py spots   # 200 cars, 50 spots: never oversold
docker compose run --rm tools python tests/smoke/failures.py           # provider down, lost webhook, ...
docker compose run --rm tools sh -c "python -m dibs.data.seed reset grg_conf && python conformance/suite_v1_0.py && python -m dibs.data.seed reset grg_conf && python conformance/suite_v1_1.py"
```

Other races: `chargers`, `payments`, `double-click`. To see the race the lock prevents, start the API with
`SPOT_LOCKING=none DEMO_RACE_DELAY_MS=50 docker compose up -d --wait api`, run `race.py spots`, then
`docker compose up -d --wait api` to turn the lock back on.

## Layout

```
openapi/       the contract (v1.1, and v1.0 frozen)
dibs/          domain/ · service/ · data/ (PostgreSQL, migrations) · interface/ (Flask) · integration/ (Stripe) · worker.py
mockstripe/    the mock payment provider
demo/          Dibs Control and the device front ends (development only)
conformance/   contract tests that call the running service
tests/         unit/ · concurrency/ · smoke/
docs/          DESIGN.md: architecture, concurrency, security, test results, limitations
```
