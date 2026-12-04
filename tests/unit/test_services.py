"""Use-case tests: the service layer against the in-memory double - no HTTP, no
database. They pin behaviour at the use-case grain."""

import threading

from dibs.service.outcome import Caller
from dibs.service.support import idempotent_request

from conftest import GARAGE, OTHER_GARAGE

ENTRY = Caller("kiosk", "kiosk:lane-1", GARAGE, frozenset({"assignments:create"}))
EXIT = Caller("kiosk", "kiosk:exit-1", GARAGE, frozenset({"assignments:exit"}))
OPERATOR = Caller("operator", "operator:alice", GARAGE,
                  frozenset({"assignments:read", "assignments:release", "spots:manage"}))
OTHER_OPERATOR = Caller("operator", "operator:bob", OTHER_GARAGE,
                        frozenset({"assignments:read", "assignments:release", "spots:manage"}))


def ticket_caller(assignment):
    return Caller("ticket", f"assignment:{assignment['id']}", GARAGE, frozenset({"ticket"}),
                  assignment_id=assignment["id"], visit_id=assignment["visitId"])


def create(services, key="key-0001", ev=False, accessible=False, caller=ENTRY, garage=GARAGE):
    body = '{"needs":{"evCharger":%s}}' % ("true" if ev else "false")
    request = idempotent_request(caller, key, "createAssignment", garage, body)
    return services.assignments.create(caller, garage, accessible, ev, request)


def paid(services, assignment):
    me = ticket_caller(assignment)
    payment = services.payments.start(me, assignment["id"]).value
    services.payments.run_due_tasks()
    services.payments.confirm(payment["id"])
    return me


# --- createAssignment ---------------------------------------------------------------------

def test_assigns_the_best_ranked_matching_spot(services):
    first = create(services, "key-0001")
    second = create(services, "key-0002")
    assert first.ok and first.value["spot"]["label"] == "R-01" and first.value["ticket"].startswith("eyJ")
    assert second.value["spot"]["label"] == "R-02"


def test_ev_driver_gets_the_charger_then_no_matching_spot(services):
    assert create(services, "key-ev01", ev=True).value["spot"]["label"] == "E-01"
    outcome = create(services, "key-ev02", ev=True)
    assert (outcome.ok, outcome.code) == (False, "NO_MATCHING_SPOT")


def test_garage_full(services):
    for i in range(3):
        assert create(services, f"key-full{i}").ok
    outcome = create(services, "key-full9")
    assert outcome.code == "NO_MATCHING_SPOT"  # the EV and accessible spots are still free
    create(services, "key-fullev", ev=True)
    create(services, "key-fullac", accessible=True)
    assert create(services, "key-full10").code == "GARAGE_FULL"


def test_the_log_counts_the_spots_left_after_each_assignment(services, caplog):
    caplog.set_level("INFO", logger="dibs.service.assignments")
    create(services, "key-left1")
    create(services, "key-left2")
    create(services, "key-left2")  # a replay assigns nothing, so it logs nothing
    lines = [r for r in caplog.records if r.getMessage() == "spot assigned"]
    assert [r.spots_left for r in lines] == [4, 3]  # the test garage has 5 spots


def test_same_key_replays_the_same_ticket_and_takes_one_spot(services, db):
    first = create(services, "key-retry1")
    again = create(services, "key-retry1")
    assert again.replayed and again.value == first.value
    held = [s for s in db.state.spots.values() if s.held_by]
    assert len(held) == 1


def test_a_stored_failure_is_replayed_too(services):
    for i in range(3):
        create(services, f"key-fill{i}")
    first = create(services, "key-late1")
    again = create(services, "key-late1")
    assert (first.code, again.code, again.replayed) == ("NO_MATCHING_SPOT", "NO_MATCHING_SPOT", True)


def test_same_key_different_body_is_a_client_bug(services):
    create(services, "key-reuse1", ev=False)
    outcome = create(services, "key-reuse1", ev=True)
    assert outcome.code == "IDEMPOTENCY_KEY_REUSE"


def test_same_key_from_another_kiosk_is_not_a_replay(services):
    create(services, "key-shared1")
    other = Caller("kiosk", "kiosk:lane-2", GARAGE, frozenset({"assignments:create"}))
    assert create(services, "key-shared1", caller=other).code == "IDEMPOTENCY_KEY_REUSE"


def test_kiosk_cannot_assign_in_another_garage(services):
    outcome = create(services, "key-other1", garage=OTHER_GARAGE)
    assert outcome.code == "FORBIDDEN"


def test_eight_simultaneous_clicks_make_one_assignment(services, db):
    results, barrier = [], threading.Barrier(8)

    def click():
        barrier.wait()
        results.append(create(services, "key-double"))

    threads = [threading.Thread(target=click) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({r.value["id"] for r in results}) == 1
    assert sum(r.replayed for r in results) == 7
    assert len(db.state.assignments) == 1


# --- per-user authorization: a ticket acts only on its own visit ---------------------------------

def test_a_ticket_sees_only_its_own_assignment(services):
    mine, theirs = create(services, "key-mine01").value, create(services, "key-their1").value
    me = ticket_caller(mine)
    assert services.assignments.get(me, mine["id"]).ok
    assert services.assignments.get(me, theirs["id"]).code == "NOT_FOUND"
    request = idempotent_request(me, "key-steal1", "reassignAssignment", theirs["id"], "{}")
    assert services.assignments.reassign(me, theirs["id"], request).code == "NOT_FOUND"
    assert services.payments.start(me, theirs["id"]).code == "NOT_FOUND"
    assert services.payments.get(me, theirs["id"]).code == "NOT_FOUND"


def test_kiosk_of_another_garage_cannot_see_an_assignment(services):
    mine = create(services, "key-mine02").value
    stranger = Caller("kiosk", "kiosk:x", OTHER_GARAGE, frozenset({"assignments:create"}))
    assert services.assignments.get(stranger, mine["id"]).code == "NOT_FOUND"


# --- reassign ------------------------------------------------------------------------------------

def test_reassign_gives_a_new_spot_new_ticket_and_credit(services, db):
    first = create(services, "key-rea001").value
    me = ticket_caller(first)
    request = idempotent_request(me, "key-rea002", "reassignAssignment", first["id"], "{}")
    outcome = services.assignments.reassign(me, first["id"], request)
    new = outcome.value
    assert outcome.ok and new["spot"]["label"] == "R-02" and new["creditCents"] == 200
    assert new["ticket"] != first["ticket"] and new["visitId"] == first["id"]
    assert services.assignments.get(me, first["id"]).value["status"] == "REASSIGNED"
    flagged = next(s for s in db.state.spots.values() if s.label == "R-01" and s.garage_id == GARAGE)
    assert not flagged.in_service
    assert services.assignments.reassign(me, first["id"], request).replayed


def test_reassign_with_nowhere_to_go_keeps_the_original(services, db):
    first = create(services, "key-only01").value
    create(services, "key-only02")
    create(services, "key-only03")
    me = ticket_caller(first)
    request = idempotent_request(me, "key-only04", "reassignAssignment", first["id"], "{}")
    outcome = services.assignments.reassign(me, first["id"], request)
    assert outcome.code == "NO_MATCHING_SPOT"
    assert services.assignments.get(me, first["id"]).value["status"] == "ASSIGNED"


# --- paying (off the critical path) -----------------------------------------------------------------

def test_pay_saves_payment_and_outbox_task_without_calling_the_provider(services, db, gateway, clock):
    assignment = create(services, "key-pay001").value
    clock.advance(minutes=135)
    payment = services.payments.start(ticket_caller(assignment), assignment["id"]).value
    assert payment["status"] == "PENDING" and payment["amountCents"] == 900 and payment["nextAction"] == "WAIT"
    assert gateway.calls == [], "the driver never waits on the provider"
    assert [t["status"] for t in db.state.outbox.values()] == ["PENDING"]


def test_worker_opens_checkout_then_webhook_marks_paid(services, gateway):
    assignment = create(services, "key-pay002").value
    me = ticket_caller(assignment)
    payment = services.payments.start(me, assignment["id"]).value
    assert services.payments.run_due_tasks() == 1
    opened = services.payments.get(me, assignment["id"]).value
    assert opened["nextAction"] == "OPEN_CHECKOUT" and opened["checkoutUrl"].startswith("https://")
    services.payments.confirm(payment["id"])
    services.payments.confirm(payment["id"])  # a duplicate webhook changes nothing
    view = services.assignments.get(me, assignment["id"]).value
    assert view["status"] == "PAID" and "exitBy" in view and "paidAt" in view


def test_ten_simultaneous_pays_make_one_payment(services, db):
    assignment = create(services, "key-pay003").value
    me = ticket_caller(assignment)
    results, barrier = [], threading.Barrier(10)

    def tap():
        barrier.wait()
        results.append(services.payments.start(me, assignment["id"]))

    threads = [threading.Thread(target=tap) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(r.ok for r in results)
    assert len({r.value["id"] for r in results}) == 1
    assert len(db.state.payments) == 1 and len(db.state.outbox) == 1


def test_provider_retries_reuse_the_same_idempotency_key(services, gateway, clock):
    assignment = create(services, "key-same01").value
    services.payments.start(ticket_caller(assignment), assignment["id"])
    gateway.mode = "down"
    services.payments.run_due_tasks()
    clock.advance(seconds=20)
    services.payments.run_due_tasks()
    assert len(gateway.calls) == 2 and len(set(gateway.calls)) == 1


def test_provider_down_gives_up_then_the_same_ticket_pays_later(services, gateway, clock):
    assignment = create(services, "key-down01").value
    me = ticket_caller(assignment)
    services.payments.start(me, assignment["id"])
    gateway.mode = "down"
    services.payments.run_due_tasks()
    assert services.payments.get(me, assignment["id"]).value["status"] == "PENDING"  # will retry
    clock.advance(seconds=61)
    services.payments.run_due_tasks()
    view = services.payments.get(me, assignment["id"]).value
    assert (view["status"], view["nextAction"]) == ("PROVIDER_UNAVAILABLE", "SEE_ATTENDANT")

    # compensation: the provider is back; tapping Pay again starts a fresh checkout attempt
    gateway.mode = "ok"
    again = services.payments.start(me, assignment["id"]).value
    assert again["id"] == view["id"] and again["status"] == "PENDING"
    services.payments.run_due_tasks()
    assert len(set(gateway.calls)) == 2, "a new attempt gets a new provider key"
    services.payments.confirm(again["id"])
    assert services.assignments.get(me, assignment["id"]).value["status"] == "PAID"


def test_a_rejected_request_is_not_retried(services, gateway):
    assignment = create(services, "key-rej001").value
    me = ticket_caller(assignment)
    services.payments.start(me, assignment["id"])
    gateway.mode = "reject"  # a 4xx: our request is wrong, retrying cannot help
    services.payments.run_due_tasks()
    assert services.payments.get(me, assignment["id"]).value["status"] == "PROVIDER_UNAVAILABLE"
    assert services.payments.run_due_tasks() == 0 and len(gateway.calls) == 1


def test_lost_webhook_is_recovered_by_asking_the_provider(services, gateway, clock):
    assignment = create(services, "key-lost01").value
    me = ticket_caller(assignment)
    services.payments.start(me, assignment["id"])
    services.payments.run_due_tasks()
    gateway.paid.update(s.id for s in gateway.sessions.values())  # paid, but no webhook arrives
    clock.advance(seconds=121)
    services.payments.reconcile()
    assert services.assignments.get(me, assignment["id"]).value["status"] == "PAID"


def test_a_paying_ticket_can_no_longer_be_reassigned(services):
    assignment = create(services, "key-payre1").value
    me = ticket_caller(assignment)
    services.payments.start(me, assignment["id"])
    request = idempotent_request(me, "key-payre2", "reassignAssignment", assignment["id"], "{}")
    assert services.assignments.reassign(me, assignment["id"], request).code == "INVALID_STATE"


# --- availability ---------------------------------------------------------------------------------

def test_availability_reports_held_and_free(services):
    create(services, "key-avail1")
    totals = services.garages.availability(ENTRY, GARAGE).value["totals"]
    assert (totals["held"], totals["free"], totals["total"]) == (1, 4, 5)


def test_availability_counts_a_checked_in_car_as_parked(services):
    assignment = create(services, "key-avail2").value
    services.assignments.check_in(ticket_caller(assignment), assignment["id"])
    totals = services.garages.availability(ENTRY, GARAGE).value["totals"]
    assert (totals["held"], totals["parked"], totals["free"]) == (1, 1, 4)


# --- check-in -------------------------------------------------------------------------------------

def test_check_in_is_idempotent_and_only_for_the_ticket_holder(services):
    mine, theirs = create(services, "key-chk001").value, create(services, "key-chk002").value
    me = ticket_caller(mine)
    first = services.assignments.check_in(me, mine["id"]).value
    again = services.assignments.check_in(me, mine["id"]).value
    assert first["checkedInAt"] == again["checkedInAt"]
    assert services.assignments.check_in(me, theirs["id"]).code == "NOT_FOUND"
    request = idempotent_request(me, "key-chk003", "reassignAssignment", mine["id"], "{}")
    assert services.assignments.reassign(me, mine["id"], request).code == "INVALID_STATE"


# --- leaving ---------------------------------------------------------------------------------------

def test_exit_before_paying_then_after(services):
    assignment = create(services, "key-exit01").value
    assert services.assignments.exit(EXIT, assignment["id"], assignment["id"]).code == "NOT_PAID"
    paid(services, assignment)
    done = services.assignments.exit(EXIT, assignment["id"], assignment["id"])
    assert done.ok and done.value["status"] == "EXITED" and done.value["gate"] == "OPEN"
    assert services.garages.availability(EXIT, GARAGE).value["totals"]["held"] == 0, "the spot is free again"


def test_exit_with_another_cars_ticket_is_refused(services):
    mine, other = create(services, "key-exit02").value, create(services, "key-exit03").value
    paid(services, mine)
    assert services.assignments.exit(EXIT, mine["id"], other["id"]).code == "NOT_FOUND"


def test_exit_kiosk_of_another_garage_is_refused(services):
    assignment = create(services, "key-exit05").value
    paid(services, assignment)
    elsewhere = Caller("kiosk", "kiosk:exit-9", OTHER_GARAGE, frozenset({"assignments:exit"}))
    assert services.assignments.exit(elsewhere, assignment["id"], assignment["id"]).code == "FORBIDDEN"


def test_exit_retry_window_then_ticket_spent(services, clock):
    assignment = create(services, "key-exit04").value
    paid(services, assignment)
    first = services.assignments.exit(EXIT, assignment["id"], assignment["id"])
    retry = services.assignments.exit(EXIT, assignment["id"], assignment["id"])
    assert retry.value == first.value, "the kiosk's own retry gets the same answer"
    clock.advance(minutes=5)
    assert services.assignments.exit(EXIT, assignment["id"], assignment["id"]).code == "TICKET_ALREADY_USED"


# --- the human step: attendant release, then pay later --------------------------------------------

def test_provider_down_attendant_releases_and_the_driver_pays_later(services, gateway, clock):
    assignment = create(services, "key-att001").value
    me = ticket_caller(assignment)
    services.payments.start(me, assignment["id"])
    gateway.mode = "down"
    services.payments.run_due_tasks()
    clock.advance(seconds=61)
    services.payments.run_due_tasks()
    assert services.payments.get(me, assignment["id"]).value["nextAction"] == "SEE_ATTENDANT"

    released = services.assignments.release_by_attendant(OPERATOR, assignment["id"]).value
    assert released["status"] == "RELEASED_UNPAID" and released["gate"] == "OPEN"
    assert services.assignments.release_by_attendant(OPERATOR, assignment["id"]).ok  # idempotent
    unpaid = services.garages.list_assignments(OPERATOR, GARAGE, status="RELEASED_UNPAID").value
    assert [a["id"] for a in unpaid["assignments"]] == [assignment["id"]]
    assert services.garages.availability(OPERATOR, GARAGE).value["totals"]["held"] == 0

    gateway.mode = "ok"
    again = services.payments.start(me, assignment["id"]).value
    assert again["status"] == "PENDING"
    services.payments.run_due_tasks()
    services.payments.confirm(again["id"])
    assert services.assignments.get(me, assignment["id"]).value["status"] == "EXITED"


def test_an_operator_cannot_release_another_garages_car(services):
    assignment = create(services, "key-att002").value
    assert services.assignments.release_by_attendant(OTHER_OPERATOR, assignment["id"]).code == "NOT_FOUND"


# --- the operator dashboard --------------------------------------------------------------------------

def test_a_spot_reported_taken_can_be_restored_by_the_operator(services):
    first = create(services, "key-rst001").value
    me = ticket_caller(first)
    request = idempotent_request(me, "key-rst002", "reassignAssignment", first["id"], "{}")
    services.assignments.reassign(me, first["id"], request)
    spots = {s["id"]: s for s in services.garages.list_spots(OPERATOR, GARAGE).value["spots"]}
    flagged = spots[first["spot"]["id"]]
    assert flagged["inService"] is False
    restored = services.garages.restore_spot(OPERATOR, GARAGE, flagged["id"]).value
    assert restored["inService"] is True
    assert services.garages.restore_spot(OPERATOR, GARAGE, flagged["id"]).ok  # idempotent


def test_operator_views_are_limited_to_their_garage(services):
    assert services.garages.list_spots(OTHER_OPERATOR, GARAGE).code == "FORBIDDEN"
    assert services.garages.list_assignments(OTHER_OPERATOR, GARAGE).code == "FORBIDDEN"
    spot_of_garage = services.garages.list_spots(OPERATOR, GARAGE).value["spots"][0]["id"]
    assert services.garages.restore_spot(OTHER_OPERATOR, OTHER_GARAGE, spot_of_garage).code == "NOT_FOUND"
