"""Garage-level use cases: describe and availability."""

from ..domain.model import count_availability
from .dto import availability_dto, garage_dto
from .outcome import FORBIDDEN, NOT_FOUND, Outcome
from .support import utc_now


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
        return Outcome.success(availability_dto(garage_id, count_availability(spots), self.clock()))
