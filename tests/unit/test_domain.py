"""Domain tests: plain objects, in memory, no server, no database."""

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dibs.domain import errors
from dibs.domain.model import (
    ASSIGNED, REASSIGNED,
    Assignment, Needs, Spot, candidates_for, count_availability, no_spot_error,
)

T0 = datetime(2026, 10, 14, 11, 5, tzinfo=timezone.utc)
REGULAR, EV, ACCESSIBLE = Needs(), Needs(ev_charger=True), Needs(accessible=True)


def spot(label="B-17", rank=1, ev=False, accessible=False, **kw):
    return Spot(f"spt_{label.replace('-', '')}", "grg_12", label, 2, label[0], rank, accessible, ev, **kw)


def new_assignment(s=None, needs=REGULAR, now=T0):
    return Assignment.start("asg_000001", "grg_12", s or spot(), needs, now)


# --- the domain module imports nothing but the standard library ---

def test_domain_imports_only_the_standard_library():
    forbidden = {"flask", "sqlalchemy", "psycopg", "jwt", "json", "yaml", "urllib", "http", "requests"}
    for path in Path("dibs/domain").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] if isinstance(node, ast.ImportFrom) and node.level == 0 else []
            for name in names:
                assert name.split(".")[0] not in forbidden, f"{path} imports {name}"


# --- Spot: the contended resource ---------------------------------------------------------

def test_a_spot_is_held_by_at_most_one_assignment():
    s = spot()
    s.hold("asg_aaaaaa")
    with pytest.raises(errors.SpotUnavailable):
        s.hold("asg_bbbbbb")
    assert s.held_by == "asg_aaaaaa"


def test_out_of_service_spot_cannot_be_held():
    s = spot(in_service=False)
    with pytest.raises(errors.SpotUnavailable):
        s.hold("asg_aaaaaa")


def test_release_is_idempotent_and_only_by_the_holder():
    s = spot()
    s.hold("asg_aaaaaa")
    s.release("asg_other1")
    assert s.held_by == "asg_aaaaaa"
    s.release("asg_aaaaaa")
    s.release("asg_aaaaaa")
    assert s.is_free


@pytest.mark.parametrize("needs,ev,accessible,serves", [
    (REGULAR, False, False, True),
    (REGULAR, True, False, False),  # chargers are for EVs only
    (REGULAR, False, True, False),  # accessible spots are for permit holders only
    (EV, True, False, True),
    (EV, False, False, False),
    (ACCESSIBLE, False, True, True),
])
def test_special_spots_are_reserved_for_drivers_who_need_them(needs, ev, accessible, serves):
    assert spot(ev=ev, accessible=accessible).serves(needs) is serves


def test_candidates_are_free_matching_spots_best_rank_first():
    spots = [spot("C-01", rank=3), spot("A-01", rank=1, ev=True), spot("B-01", rank=2), spot("D-01", rank=0)]
    spots[3].hold("asg_taken1")
    assert [s.label for s in candidates_for(spots, REGULAR)] == ["B-01", "C-01"]
    assert [s.label for s in candidates_for(spots, EV)] == ["A-01"]


def test_full_garage_versus_no_matching_spot():
    only_ev_free = [spot("A-01", ev=True), spot("B-01", rank=2)]
    only_ev_free[1].hold("asg_taken1")
    assert isinstance(no_spot_error(only_ev_free), errors.NoMatchingSpot)
    only_ev_free[0].hold("asg_taken2")
    assert isinstance(no_spot_error(only_ev_free), errors.GarageFull)


# --- Assignment lifecycle -------------------------------------------------------------------

def test_starting_an_assignment_holds_the_spot():
    s = spot()
    a = new_assignment(s)
    assert a.status == ASSIGNED and s.held_by == a.id and a.visit_id == a.id and a.holds_spot


def test_a_spot_that_does_not_serve_the_needs_cannot_be_assigned():
    with pytest.raises(errors.NoMatchingSpot):
        new_assignment(spot(), needs=EV)


def test_reassign_moves_the_visit_to_a_new_spot_and_flags_the_old_one():
    old_spot, new_spot = spot("B-17"), spot("B-18", rank=2)
    a = new_assignment(old_spot)
    b = a.reassign("asg_000002", old_spot, new_spot, credit_cents=200, now=T0 + timedelta(minutes=3))
    assert a.status == REASSIGNED and a.replaced_by == b.id and not a.holds_spot
    assert not old_spot.in_service and old_spot.held_by is None
    assert new_spot.held_by == b.id
    assert b.entered_at == a.entered_at, "the visit's clock does not restart"
    assert (b.visit_id, b.credit_cents, b.reassign_count, b.replaces) == (a.id, 200, 1, a.id)


def test_reassign_to_a_taken_spot_changes_nothing():
    old_spot, taken = spot("B-17"), spot("B-18", rank=2)
    taken.hold("asg_someone")
    a = new_assignment(old_spot)
    with pytest.raises(errors.SpotUnavailable):
        a.reassign("asg_000002", old_spot, taken, 200, T0)
    assert a.status == ASSIGNED and old_spot.in_service and old_spot.held_by == a.id


def test_reassign_is_refused_once_replaced_and_past_the_limit():
    old_spot, new_spot = spot("B-17"), spot("B-18", rank=2)
    a = new_assignment(old_spot)
    a.reassign("asg_000002", old_spot, new_spot, 200, T0)
    with pytest.raises(errors.InvalidState):
        a.ensure_can_reassign()  # already REASSIGNED
    c = new_assignment()
    c.reassign_count = 3
    with pytest.raises(errors.ReassignLimitReached):
        c.ensure_can_reassign()


def test_availability_counts():
    spots = [spot("A-01", ev=True), spot("B-01", rank=2), spot("C-01", rank=3, in_service=False),
             spot("D-01", rank=4, accessible=True)]
    spots[1].hold("asg_held01")
    t = count_availability(spots).totals
    assert (t.free, t.held, t.out_of_service, t.total, t.free_ev_charger, t.free_accessible) == \
        (2, 1, 1, 4, 1, 1)
