"""Fire simultaneous requests at the contended resource and prove it is not oversold.

The spot proofs promised in the proposal, plus the double click:

    python tests/concurrency/race.py spots         200 cars, 50 free spots
    python tests/concurrency/race.py chargers      20 EVs, 3 free chargers
    python tests/concurrency/race.py payments      10 "Pay" taps on one ticket
    python tests/concurrency/race.py double-click  8 identical requests, one Idempotency-Key

Run inside the stack:  docker compose run --rm tools python tests/concurrency/race.py spots

All requests go through the public HTTP API, started together by a
threading.Barrier. The database is used only to reset the test garage before
the run and to double-check the result after it.

To SEE the race the lock prevents, restart the API with the lock off and run
`spots` again:

    SPOT_LOCKING=none DEMO_RACE_DELAY_MS=50 docker compose up -d api

Requests that read the same free spot now collide, and only the database's
UNIQUE safety net stops two cars being sent to one spot.
"""

import collections
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sqlalchemy import text  # noqa: E402

from dibs.config import Settings  # noqa: E402
from dibs.data.db import engine_for  # noqa: E402
from dibs.data.seed import reset_garage  # noqa: E402

API = os.environ.get("DIBS_API", "http://localhost:8000").rstrip("/")
IDP = os.environ.get("DIBS_IDP", "http://localhost:8080").rstrip("/")
LANES = 10  # entry lanes: the requests are spread over 10 kiosks, as at a real gate


def token(role, garage, client):
    query = urllib.parse.urlencode({"role": role, "garage": garage, "client": client})
    with urllib.request.urlopen(f"{IDP}/token?{query}", timeout=10) as res:
        return json.load(res)["token"]


def post(path, bearer, body=None, key=None):
    request = urllib.request.Request(API + path, data=json.dumps(body or {}).encode(), method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Authorization", f"Bearer {bearer}")
    if key:
        request.add_header("Idempotency-Key", key)
    try:
        with urllib.request.urlopen(request, timeout=60) as res:
            return res.status, json.load(res), res.headers.get("Idempotency-Replayed") == "true"
    except urllib.error.HTTPError as err:
        return err.code, json.load(err), err.headers.get("Idempotency-Replayed") == "true"


def all_at_once(jobs):
    """Run every job in its own thread; a barrier releases them at the same instant."""
    results = [None] * len(jobs)
    start = threading.Barrier(len(jobs))

    def run(i, job):
        start.wait()
        results[i] = job()

    threads = [threading.Thread(target=run, args=(i, job)) for i, job in enumerate(jobs)]
    began = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results, time.monotonic() - began


def outcome_name(status, body):
    return str(status) if status < 400 else f"{status} {body.get('error')}"


def summarize(results):
    counts = collections.Counter(outcome_name(s, b) for s, b, _ in results)
    for name, count in sorted(counts.items()):
        print(f"    {count:4d} x {name}")
    return counts


def database():
    return engine_for(Settings.from_env(), pool_size=1)


def active_per_spot(engine, garage):
    with engine.connect() as conn:
        return conn.execute(text(
            "SELECT spot_id, count(*) FROM assignments WHERE garage_id = :g "
            "AND status IN ('ASSIGNED', 'PAYING', 'PAID') GROUP BY spot_id"), {"g": garage}).all()


def verdict(checks):
    ok = all(passed for passed, _ in checks)
    for passed, description in checks:
        print(f"  {'PASS' if passed else 'FAIL'} {description}")
    print("\nRESULT:", "correct - not oversold" if ok else "WRONG")
    return 0 if ok else 1


def race_for_spots(garage, cars, needs, expect_won, expect_lost_code):
    engine = database()
    reset_garage(engine, garage)
    tokens = [token("entry-kiosk", garage, f"lane-{i}") for i in range(LANES)]
    jobs = [lambda i=i: post(f"/v1/garages/{garage}/assignments", tokens[i % LANES],
                             {"needs": needs}, "race-" + uuid.uuid4().hex) for i in range(cars)]
    print(f"{cars} cars press the entry button at the same instant ({garage}, needs={needs})")
    results, seconds = all_at_once(jobs)
    counts = summarize(results)
    won = [b for s, b, _ in results if s == 201]
    spots = [b["spot"]["id"] for b in won]
    per_spot = active_per_spot(engine, garage)
    print(f"  ({seconds:.2f} s)")
    collided = counts.get("503 CONCURRENCY_CONFLICT", 0)
    if collided:
        print(f"  {collided} requests read a spot as free that another car took before they saved: each one\n"
              f"  would have sent two cars to the same spot. The lock is OFF; only the database's UNIQUE\n"
              f"  safety net (assignments.active_spot_id) refused them.")
    return verdict([
        (len(won) == expect_won, f"exactly {expect_won} got a spot (201): {len(won)}"),
        (counts.get(f"409 {expect_lost_code}", 0) == cars - expect_won,
         f"the other {cars - expect_won} got 409 {expect_lost_code}"),
        (len(set(spots)) == len(spots), "no spot was given to two cars (distinct spots in the 201s)"),
        (all(n == 1 for _, n in per_spot) and len(per_spot) == len(won),
         "the database holds exactly one active assignment per held spot"),
    ] + ([(all("ev_charger" in b["spot"]["features"] for b in won), "every winner got a charger")]
         if needs.get("evCharger") else []))


def race_payments():
    engine = database()
    garage = "grg_race"
    reset_garage(engine, garage)
    status, ticket, _ = post(f"/v1/garages/{garage}/assignments", token("entry-kiosk", garage, "lane-0"),
                             {}, "race-" + uuid.uuid4().hex)
    assert status == 201, ticket
    print(f"10 taps on 'Pay' at the same instant for ticket {ticket['id']}")
    jobs = [lambda: post(f"/v1/assignments/{ticket['id']}/payment", ticket["ticket"]) for _ in range(10)]
    results, seconds = all_at_once(jobs)
    summarize(results)
    ids = {b["id"] for s, b, _ in results if s in (200, 202)}
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT count(*) FROM payments WHERE assignment_id = :a"),
                            {"a": ticket["id"]}).scalar_one()
    print(f"  ({seconds:.2f} s)")
    return verdict([
        (all(s in (200, 202) for s, _, _ in results), "every tap was answered with the payment"),
        (len(ids) == 1, f"all 10 answers name the same payment: {sorted(ids)}"),
        (rows == 1, f"exactly one payment row exists in the database: {rows}"),
    ])


def race_double_click():
    engine = database()
    garage = "grg_race"
    reset_garage(engine, garage)
    kiosk, key = token("entry-kiosk", garage, "lane-0"), "click-" + uuid.uuid4().hex
    print(f"8 identical requests at once, all with Idempotency-Key {key}")
    results, seconds = all_at_once([lambda: post(f"/v1/garages/{garage}/assignments", kiosk, {}, key)
                                    for _ in range(8)])
    summarize(results)
    ids = {b["id"] for s, b, _ in results if s == 201}
    replayed = sum(r for _, _, r in results)
    held = len(active_per_spot(engine, garage))
    print(f"  ({seconds:.2f} s)")
    return verdict([
        (len(ids) == 1, f"one assignment, the same in all 8 answers: {sorted(ids)}"),
        (replayed == 7, f"7 answers were replays (Idempotency-Replayed: true): {replayed}"),
        (held == 1, f"exactly one spot is held: {held}"),
    ])


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "spots"
    if which == "spots":
        sys.exit(race_for_spots("grg_race", 200, {}, 50, "GARAGE_FULL"))
    if which == "chargers":
        sys.exit(race_for_spots("grg_ev", 20, {"evCharger": True}, 3, "NO_MATCHING_SPOT"))
    if which == "payments":
        sys.exit(race_payments())
    if which == "double-click":
        sys.exit(race_double_click())
    sys.exit(__doc__)
