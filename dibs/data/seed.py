"""Demo and test data.

    python -m dibs.data.seed                 # create the demo garage and the race garages
    python -m dibs.data.seed reset grg_race  # free every spot of a garage
    python -m dibs.data.seed reset           # every garage, and forget every stored Idempotency-Key

Garages:
  grg_12      the demo garage
  grg_race    50 regular spots: "200 cars, 50 spots"
  grg_ev      3 EV-charger spots + 10 regular: "20 EVs, 3 chargers"
  grg_conf    used by the conformance suites
"""

import hashlib
import sys

from sqlalchemy import text

# (level, zone, count, accessible spot numbers, EV spot numbers)
DEMO_LAYOUT = [
    (1, "A", 12, {1, 2}, {3, 4}),
    (2, "B", 20, {1}, {16, 17, 18}),
    (2, "C", 10, set(), set()),
    (3, "D", 10, set(), {1, 2}),
]

GARAGES = {
    "grg_12": ("Downtown Medical Centre - Visitor Garage", DEMO_LAYOUT),
    "grg_race": ("Race test: 50 regular spots", [(1, "R", 50, set(), set())]),
    "grg_ev": ("Race test: 3 chargers", [(1, "E", 3, set(), {1, 2, 3}), (1, "F", 10, set(), set())]),
    "grg_conf": ("Conformance suites", [(1, "K", 23, {1}, {2, 3})]),
}


def opaque_spot_id(garage_id, label):
    """Stable across re-seeding, but meaningless: the id must survive the garage
    being repainted, so it may not encode the label, level or zone."""
    return "spt_" + hashlib.sha256(f"{garage_id}/{label}".encode()).hexdigest()[:8]


def spot_rows(garage_id, layout):
    rows, rank = [], 0
    for level, zone, count, accessible, ev in layout:
        for n in range(1, count + 1):
            rank += 1
            rows.append({
                "id": opaque_spot_id(garage_id, f"{zone}-{n:02d}"),
                "garage_id": garage_id,
                "label": f"{zone}-{n:02d}",
                "level": level,
                "zone": zone,
                "rank": rank,
                "accessible": n in accessible,
                "ev_charger": n in ev,
            })
    return rows


def seed(engine):
    with engine.begin() as conn:
        for garage_id, (name, layout) in GARAGES.items():
            conn.execute(text(
                "INSERT INTO garages (id, name, currency, rate_per_15min_cents, daily_max_cents, "
                "reassign_credit_cents) VALUES (:id, :name, 'cad', 100, 2500, 200) "
                "ON CONFLICT (id) DO NOTHING"), {"id": garage_id, "name": name})
            for row in spot_rows(garage_id, layout):
                conn.execute(text(
                    "INSERT INTO spots (id, garage_id, label, level, zone, rank, accessible, ev_charger) "
                    "VALUES (:id, :garage_id, :label, :level, :zone, :rank, :accessible, :ev_charger) "
                    "ON CONFLICT (id) DO NOTHING"), row)


def reset_garage(engine, garage_id):
    """Forget every assignment of one garage and free all its spots."""
    with engine.begin() as conn:
        params = {"g": garage_id}
        conn.execute(text("UPDATE spots SET held_by = NULL, in_service = true WHERE garage_id = :g"), params)
        conn.execute(text(
            "DELETE FROM outbox_tasks WHERE payment_id IN (SELECT p.id FROM payments p "
            "JOIN assignments a ON a.id = p.assignment_id WHERE a.garage_id = :g)"), params)
        conn.execute(text(
            "DELETE FROM payments WHERE assignment_id IN (SELECT id FROM assignments WHERE garage_id = :g)"),
            params)
        conn.execute(text("UPDATE assignments SET replaces = NULL, replaced_by = NULL WHERE garage_id = :g"),
                     params)
        conn.execute(text("DELETE FROM assignments WHERE garage_id = :g"), params)


def reset_all(engine):
    """A clean slate: every spot free and in service, no assignments or payments, and
    no stored Idempotency-Key outcomes."""
    with engine.begin() as conn:
        conn.execute(text("UPDATE spots SET held_by = NULL, in_service = true"))
        conn.execute(text("DELETE FROM outbox_tasks"))  # they point at payments,
        conn.execute(text("DELETE FROM payments"))  # which point at assignments
        conn.execute(text("UPDATE assignments SET replaces = NULL, replaced_by = NULL"))
        conn.execute(text("DELETE FROM assignments"))
        conn.execute(text("DELETE FROM idempotency_keys"))


if __name__ == "__main__":
    from .. import logs
    from ..config import Settings
    from .db import engine_for

    settings = Settings.from_env()
    logs.configure("seed", settings.log_level)
    engine = engine_for(settings, pool_size=1)
    if len(sys.argv) == 3 and sys.argv[1] == "reset":
        reset_garage(engine, sys.argv[2])
        print(f"reset {sys.argv[2]}")
    elif len(sys.argv) == 2 and sys.argv[1] == "reset":
        reset_all(engine)
        print("reset every garage and forgot every stored Idempotency-Key")
    else:
        seed(engine)
        print("seeded: " + ", ".join(GARAGES))
