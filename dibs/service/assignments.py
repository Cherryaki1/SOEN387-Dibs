"""Assignment use cases: one method per thing a client can do.

Each method orchestrates: it opens one unit of work, loads
domain objects through repositories, asks the domain to decide, saves, and
returns a protocol-free Outcome. The rules themselves live in dibs.domain.

Concurrency
-----------
The contended resource is the spot. Taking one is a read-decide-write:
read which spots are free, decide which is best, write the hold. Two kiosks
doing that at the same instant would both read B-17 as free and both send a car
there. We protect it pessimistically, because during a rush many requests
compete for the same few best-ranked rows:

    1. read the garage's spots and rank the free ones that match;
    2. lock the best candidate's row:  SELECT ... FROM spots WHERE id = :id FOR UPDATE;
    3. re-check the LOCKED row with the domain's Spot.hold: if a rival took it
       while we waited, move on to the next candidate;
    4. insert the assignment and save the spot; COMMIT releases the lock.

The database is the safety net behind the lock: assignments.active_spot_id is
UNIQUE, so even buggy code could never commit two active assignments on one spot.
"""

import logging
import time

from ..domain.errors import DomainError
from ..domain.model import Assignment, Needs, candidates_for, count_availability, no_spot_error
from .dto import assignment_dto
from .outcome import FORBIDDEN, NOT_FOUND, Outcome
from .support import (
    NO_LOCK,
    can_see_assignment,
    new_id,
    owns_assignment,
    run_idempotent,
    utc_now,
    with_retries,
)

log = logging.getLogger("dibs.service.assignments")


class AssignmentService:
    def __init__(self, uow_factory, tickets, settings, clock=utc_now):
        self.uow_factory = uow_factory
        self.tickets = tickets
        self.settings = settings
        self.clock = clock

    # -- helpers ---------------------------------------------------------------

    @property
    def _locking(self):
        return self.settings.spot_locking != NO_LOCK

    @property
    def _assign_attempts(self):
        # only for demo
        return self.settings.max_attempts if self._locking else 1

    def _race_window(self):
        if self.settings.race_delay_seconds > 0:
            time.sleep(self.settings.race_delay_seconds)

    def _with_ticket(self, assignment, spot):
        dto = assignment_dto(assignment, spot)
        dto["ticket"] = self.tickets.issue(assignment)
        return dto

    def _spots_left(self, uow, garage_id):
        """Free spots in the garage, read after this transaction's own writes."""
        return count_availability(uow.spots.list_for_garage(garage_id)).totals.free

    def _lock_best_spot(self, uow, garage_id, needs, exclude=()):
        """Steps 1-3 above. Returns a LOCKED, free spot that serves `needs`, or
        raises GarageFull / NoMatchingSpot."""
        tried = set(exclude)
        while True:
            spots = uow.spots.list_for_garage(garage_id)
            candidates = candidates_for(spots, needs, exclude=tried)
            if not candidates:
                raise no_spot_error(spots, exclude=tried)
            best = candidates[0]
            tried.add(best.id)
            spot = uow.spots.get(best.id, lock=self._locking)  # SELECT ... FOR UPDATE
            self._race_window()
            if spot.is_free and spot.serves(needs):
                return spot
            log.info("lost the race for a spot, trying the next one", extra={"spot": spot.label})

    # -- createAssignment ----------------------------------------------------------

    def create(self, caller, garage_id, accessible, ev_charger, request):
        if caller.garage_id != garage_id:
            return Outcome.failure(FORBIDDEN, "This kiosk is not allowed in this garage.")
        needs = Needs(accessible=accessible, ev_charger=ev_charger)

        def work(uow):
            garage = uow.garages.get(garage_id)
            if garage is None:
                return Outcome.failure(NOT_FOUND, "No such garage.")
            try:
                spot = self._lock_best_spot(uow, garage.id, needs)
                assignment = Assignment.start(new_id("asg"), garage.id, spot, needs, self.clock())
            except DomainError as err:
                return Outcome.failure(err.code, str(err))
            uow.assignments.add(assignment)
            uow.spots.save(spot)
            log.info("spot assigned", extra={"assignment": assignment.id, "spot": spot.label,
                                             "spots_left": self._spots_left(uow, garage.id)})
            return Outcome.success(self._with_ticket(assignment, spot))

        return run_idempotent(self.uow_factory, request, work, self._assign_attempts)

    # -- getAssignment -----------------------------------------------------------------

    def get(self, caller, assignment_id):
        with self.uow_factory() as uow:
            assignment = uow.assignments.get(assignment_id)
            if assignment is None or not can_see_assignment(caller, assignment):
                return Outcome.failure(NOT_FOUND, "No such assignment, or the ticket does not match it.")
            spot = uow.spots.get(assignment.spot_id)
            return Outcome.success(assignment_dto(assignment, spot))

    # -- reassignAssignment -------------------------------------------------------------

    def reassign(self, caller, assignment_id, request):
        def work(uow):
            old = uow.assignments.get(assignment_id)
            if old is None or not owns_assignment(caller, old):
                return Outcome.failure(NOT_FOUND, "No such assignment, or the ticket does not match it.")
            garage = uow.garages.get(old.garage_id)
            try:
                old.ensure_can_reassign()  # fail fast, before taking any lock
                old_spot = uow.spots.get(old.spot_id, lock=self._locking)
                new_spot = self._lock_best_spot(uow, garage.id, old.needs, exclude={old_spot.id})
                new = old.reassign(new_id("asg"), old_spot, new_spot, garage.reassign_credit_cents, self.clock())
            except DomainError as err:
                return Outcome.failure(err.code, str(err))
            uow.assignments.add(new)
            uow.assignments.save(old)  # version check: a concurrent change to `old` makes this conflict
            uow.spots.save(old_spot)
            uow.spots.save(new_spot)
            log.info("reassigned", extra={"assignment": old.id, "new_assignment": new.id,
                                          "flagged_spot": old_spot.label, "spot": new_spot.label,
                                          "spots_left": self._spots_left(uow, garage.id)})
            return Outcome.success(self._with_ticket(new, new_spot))

        return run_idempotent(self.uow_factory, request, work, self.settings.max_attempts)

    # -- checkIn ---------------------------------------------------------------------------

    def check_in(self, caller, assignment_id):
        def work():
            with self.uow_factory() as uow:
                assignment = uow.assignments.get(assignment_id)
                if assignment is None or not owns_assignment(caller, assignment):
                    return Outcome.failure(NOT_FOUND, "No such assignment, or the ticket does not match it.")
                try:
                    changed = assignment.check_in(self.clock())
                except DomainError as err:
                    return Outcome.failure(err.code, str(err))
                if changed:
                    uow.assignments.save(assignment)
                return Outcome.success(assignment_dto(assignment, uow.spots.get(assignment.spot_id)))

        return with_retries(self.settings.max_attempts, work)

    # -- exitGarage ------------------------------------------------------------------------

    def exit(self, caller, assignment_id, ticket_assignment_id):
        """`caller` is the exit kiosk; `ticket_assignment_id` comes from the ticket it
        scanned (already verified by the interface layer)."""
        if ticket_assignment_id != assignment_id:
            return Outcome.failure(NOT_FOUND, "The ticket does not match this assignment.")

        def work():
            with self.uow_factory() as uow:
                assignment = uow.assignments.get(assignment_id)
                if assignment is None:
                    return Outcome.failure(NOT_FOUND, "No such assignment.")
                if assignment.garage_id != caller.garage_id:
                    return Outcome.failure(FORBIDDEN, "This kiosk is not allowed in this garage.")
                spot = uow.spots.get(assignment.spot_id, lock=True)  # lock order: spot, then assignment
                try:
                    left_now = assignment.exit(spot, self.clock())
                except DomainError as err:
                    return Outcome.failure(err.code, str(err))
                if left_now:
                    uow.assignments.save(assignment)
                    uow.spots.save(spot)
                    log.info("car exited", extra={"assignment": assignment.id, "spot": spot.label})
                return Outcome.success({**assignment_dto(assignment, spot), "gate": "OPEN"})

        return with_retries(self.settings.max_attempts, work)

    # -- attendantRelease: the human step when payment is impossible ---------------------------

    def release_by_attendant(self, caller, assignment_id):
        def work():
            with self.uow_factory() as uow:
                assignment = uow.assignments.get(assignment_id)
                if assignment is None or assignment.garage_id != caller.garage_id:
                    return Outcome.failure(NOT_FOUND, "No such assignment in this garage.")
                spot = uow.spots.get(assignment.spot_id, lock=True)
                try:
                    changed = assignment.release_by_attendant(spot, self.clock())
                except DomainError as err:
                    return Outcome.failure(err.code, str(err))
                if changed:
                    uow.assignments.save(assignment)
                    uow.spots.save(spot)
                    log.warning("attendant released car", extra={"assignment": assignment.id,
                                                                 "status": assignment.status})
                return Outcome.success({**assignment_dto(assignment, spot), "gate": "OPEN"})

        return with_retries(self.settings.max_attempts, work)
