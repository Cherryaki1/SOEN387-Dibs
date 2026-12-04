"""Garage-level use cases: describe, availability, and the operator dashboard."""

import logging

from ..domain.model import count_availability
from .dto import assignment_dto, availability_dto, garage_dto, spot_dto
from .outcome import FORBIDDEN, NOT_FOUND, Outcome
from .support import utc_now, with_retries

log = logging.getLogger("dibs.service.garages")


class GarageService:
    def __init__(self, uow_factory, settings, clock=utc_now):
        self.uow_factory = uow_factory
        self.settings = settings
        self.clock = clock

    @staticmethod
    def _same_garage(caller, garage_id):
        return caller.garage_id == garage_id

    def describe(self, caller, garage_id):
        if not self._same_garage(caller, garage_id):
            return Outcome.failure(FORBIDDEN, "This token is not allowed in this garage.")
        with self.uow_factory() as uow:
            garage = uow.garages.get(garage_id)
            if garage is None:
                return Outcome.failure(NOT_FOUND, "No such garage.")
            return Outcome.success(garage_dto(garage, uow.spots.list_for_garage(garage_id)))

    def availability(self, caller, garage_id):
        """A point-in-time observation, computed by the domain's one rule for "free"."""
        if not self._same_garage(caller, garage_id):
            return Outcome.failure(FORBIDDEN, "This token is not allowed in this garage.")
        with self.uow_factory() as uow:
            if uow.garages.get(garage_id) is None:
                return Outcome.failure(NOT_FOUND, "No such garage.")
            spots = uow.spots.list_for_garage(garage_id)
            checked_in = {a.id for a in uow.assignments.holding_for_garage(garage_id) if a.checked_in_at}
        return Outcome.success(availability_dto(garage_id, count_availability(spots, checked_in), self.clock()))

    # -- the operator dashboard -------------------------------------------------------------

    def list_assignments(self, caller, garage_id, status=None, limit=50):
        if not self._same_garage(caller, garage_id):
            return Outcome.failure(FORBIDDEN, "This operator is not allowed in this garage.")
        with self.uow_factory() as uow:
            if uow.garages.get(garage_id) is None:
                return Outcome.failure(NOT_FOUND, "No such garage.")
            # One query for the spots, not one per assignment (no N+1).
            spots = {s.id: s for s in uow.spots.list_for_garage(garage_id)}
            assignments = uow.assignments.list_for_garage(garage_id, status=status, limit=limit)
            return Outcome.success({"assignments": [assignment_dto(a, spots[a.spot_id]) for a in assignments]})

    def list_spots(self, caller, garage_id):
        if not self._same_garage(caller, garage_id):
            return Outcome.failure(FORBIDDEN, "This operator is not allowed in this garage.")
        with self.uow_factory() as uow:
            if uow.garages.get(garage_id) is None:
                return Outcome.failure(NOT_FOUND, "No such garage.")
            return Outcome.success({"spots": [spot_dto(s) for s in uow.spots.list_for_garage(garage_id)]})

    def restore_spot(self, caller, garage_id, spot_id):
        """An operator checked a spot reported taken: assign it again. Idempotent."""
        if not self._same_garage(caller, garage_id):
            return Outcome.failure(FORBIDDEN, "This operator is not allowed in this garage.")

        def work():
            with self.uow_factory() as uow:
                spot = uow.spots.get(spot_id, lock=True)
                if spot is None or spot.garage_id != garage_id:
                    return Outcome.failure(NOT_FOUND, "No such spot in this garage.")
                if not spot.in_service:
                    spot.restore()
                    uow.spots.save(spot)
                    log.info("spot restored", extra={"spot": spot.label})
                return Outcome.success(spot_dto(spot))

        return with_retries(self.settings.max_attempts, work)
