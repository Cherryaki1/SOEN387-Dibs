"""Domain tests: plain objects, in memory, no server, no database."""

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dibs.domain import errors
from dibs.domain.model import (
    ASSIGNED, EXITED, PAID, PAYING, REASSIGNED, RELEASED_UNPAID,
    Assignment, Needs, Spot, Tariff, candidates_for, count_availability, no_spot_error,
)

T0 = datetime(2026, 10, 14, 11, 5, tzinfo=timezone.utc)
REGULAR, EV, ACCESSIBLE = Needs(), Needs(ev_charger=True), Needs(accessible=True)
TARIFF = Tariff(rate_per_15min_cents=100, daily_max_cents=2500)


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


def test_reassign_is_refused_after_paying():
    a = new_assignment()
    a.start_payment("pay_000001", TARIFF, "cad", T0 + timedelta(hours=1))
    with pytest.raises(errors.InvalidState):
        a.ensure_can_reassign()


@pytest.mark.parametrize("minutes,credit,expected", [
    (1, 0, 100),         # every started quarter-hour counts; at least one
    (135, 0, 900),       # 2h15 = 9 quarters
    (136, 0, 1000),      # 2h16 starts a 10th
    (24 * 60, 0, 2500),  # capped per day
    (24 * 60 + 1, 0, 2600),
    (135, 200, 700),     # reassignment credit is deducted
    (10, 500, 0),        # but never below zero
])
def test_tariff(minutes, credit, expected):
    assert TARIFF.fee_cents(T0, T0 + timedelta(minutes=minutes), credit) == expected


def test_payment_freezes_the_fee_and_there_is_only_one():
    a = new_assignment()
    p = a.start_payment("pay_000001", TARIFF, "cad", T0 + timedelta(minutes=135))
    assert (a.status, a.payment_id, p.amount_cents, p.status) == (PAYING, p.id, 900, "PENDING")
    with pytest.raises(errors.InvalidState):
        a.start_payment("pay_000002", TARIFF, "cad", T0 + timedelta(minutes=140))


def test_a_fee_covered_by_credit_is_paid_at_once():
    a = new_assignment()
    a.credit_cents = 10_000
    p = a.start_payment("pay_000001", TARIFF, "cad", T0 + timedelta(minutes=30))
    assert p.status == "SUCCEEDED" and a.status == PAID


def test_exit_needs_payment_then_opens_once():
    s = spot()
    a = new_assignment(s)
    with pytest.raises(errors.NotPaid):
        a.exit(s, T0)
    a.start_payment("pay_000001", TARIFF, "cad", T0 + timedelta(hours=1))
    with pytest.raises(errors.NotPaid):
        a.exit(s, T0)
    a.payment_succeeded(T0 + timedelta(hours=1))
    assert a.exit_by == T0 + timedelta(hours=1, minutes=15)
    assert a.exit(s, T0 + timedelta(hours=1, minutes=2)) is True
    assert a.status == EXITED and s.is_free and not a.holds_spot


def test_exit_retry_gets_the_same_answer_but_an_old_ticket_is_refused():
    s = spot()
    a = new_assignment(s)
    a.start_payment("pay_000001", TARIFF, "cad", T0)
    a.payment_succeeded(T0)
    a.exit(s, T0)
    assert a.exit(s, T0 + timedelta(seconds=30)) is False  # the kiosk's retry
    with pytest.raises(errors.TicketAlreadyUsed):
        a.exit(s, T0 + timedelta(minutes=5))  # someone else, later, with the same ticket


def test_attendant_release_then_pay_later():
    s = spot()
    a = new_assignment(s)
    a.start_payment("pay_000001", TARIFF, "cad", T0)
    assert a.release_by_attendant(s, T0) is True
    assert a.status == RELEASED_UNPAID and s.is_free
    assert a.release_by_attendant(s, T0) is False
    assert a.payment_succeeded(T0 + timedelta(days=1)) is True
    assert a.status == EXITED


def test_released_unpaid_ticket_can_still_start_paying():
    s = spot()
    a = new_assignment(s)
    a.release_by_attendant(s, T0)
    p = a.start_payment("pay_000001", TARIFF, "cad", T0 + timedelta(hours=2))
    assert a.status == RELEASED_UNPAID and p.status == "PENDING"


def test_payment_retry_after_giving_up_uses_a_new_provider_key():
    a = new_assignment()
    p = a.start_payment("pay_000001", TARIFF, "cad", T0)
    first_key = p.provider_idempotency_key
    assert p.provider_unavailable(T0) and p.next_action == "SEE_ATTENDANT"
    assert p.retry(T0) and p.status == "PENDING" and p.provider_idempotency_key != first_key
    assert p.succeed(T0) and not p.succeed(T0)


def test_restore_puts_a_spot_back_in_service():
    s = spot()
    s.take_out_of_service(None)
    assert not s.is_free
    s.restore()
    s.restore()  # idempotent
    assert s.is_free


def test_check_in_is_idempotent_and_ends_reassignment():
    a = new_assignment()
    assert a.check_in(T0) is True
    assert a.check_in(T0 + timedelta(minutes=5)) is False
    assert a.checked_in_at == T0
    with pytest.raises(errors.InvalidState):
        a.ensure_can_reassign()  # the driver confirmed parking there


def test_only_an_assigned_ticket_can_check_in():
    a = new_assignment()
    a.start_payment("pay_000001", TARIFF, "cad", T0)
    with pytest.raises(errors.InvalidState):
        a.check_in(T0)


def test_availability_counts():
    spots = [spot("A-01", ev=True), spot("B-01", rank=2), spot("C-01", rank=3, in_service=False),
             spot("D-01", rank=4, accessible=True)]
    spots[1].hold("asg_held01")
    t = count_availability(spots).totals
    assert (t.free, t.held, t.out_of_service, t.total, t.free_ev_charger, t.free_accessible) == \
        (2, 1, 1, 4, 1, 1)


def test_availability_counts_parked_cars():
    spots = [spot("A-01"), spot("B-01", rank=2), spot("C-01", rank=3)]
    spots[0].hold("asg_parked")
    spots[1].hold("asg_onitsway")
    t = count_availability(spots, checked_in_assignment_ids={"asg_parked"}).totals
    assert (t.free, t.held, t.parked) == (1, 2, 1)
