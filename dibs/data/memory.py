"""In-memory implementations of the ports: the test double.

They match the CONTRACT of the SQL versions, not just their method names: 
reads return copies, so an unsaved change is lost
exactly as it would be with a database; a unit of work commits all or nothing;
version checks and the uniqueness safety nets raise ConcurrencyConflict.
Transactions are serialized by one lock. A simple, honest stand-in for
PostgreSQL's isolation that service-layer tests can rely on.
"""

import copy
import threading
from dataclasses import dataclass, field

from ..domain.model import HOLDING_STATUSES
from ..service.ports import ConcurrencyConflict, StoredAttempt, UnitOfWork


@dataclass
class MemoryState:
    garages: dict = field(default_factory=dict)
    spots: dict = field(default_factory=dict)
    assignments: dict = field(default_factory=dict)
    idempotency: dict = field(default_factory=dict)  # key -> {"fingerprint", "outcome"}


class MemoryDatabase:
    def __init__(self):
        self.state = MemoryState()
        self.lock = threading.RLock()

    def unit_of_work(self):
        return MemoryUnitOfWork(self)


class MemoryUnitOfWork(UnitOfWork):
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.lock.acquire()
        self.work = copy.deepcopy(self.db.state)  # this transaction's private view
        self.garages = _Garages(self.work)
        self.spots = _Spots(self.work)
        self.assignments = _Assignments(self.work)
        self.idempotency = _Idempotency(self.work)
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.db.state = self.work  # COMMIT
        finally:
            self.db.lock.release()
        return False


class _Garages:
    def __init__(self, s):
        self.s = s

    def get(self, garage_id):
        return copy.deepcopy(self.s.garages.get(garage_id))


class _Spots:
    def __init__(self, s):
        self.s = s

    def get(self, spot_id, lock=False):
        return copy.deepcopy(self.s.spots.get(spot_id))

    def list_for_garage(self, garage_id):
        found = [copy.deepcopy(sp) for sp in self.s.spots.values() if sp.garage_id == garage_id]
        return sorted(found, key=lambda sp: (sp.rank, sp.id))

    def save(self, spot):
        if spot.held_by and any(o.held_by == spot.held_by and o.id != spot.id for o in self.s.spots.values()):
            raise ConcurrencyConflict("spots.held_by must be unique")
        self.s.spots[spot.id] = copy.deepcopy(spot)


class _Assignments:
    def __init__(self, s):
        self.s = s

    def _check_active_spot(self, a):
        """The safety net of migration 001: one active assignment per spot."""
        if a.status in HOLDING_STATUSES and any(
                o.id != a.id and o.status in HOLDING_STATUSES and o.spot_id == a.spot_id
                for o in self.s.assignments.values()):
            raise ConcurrencyConflict("assignments.active_spot_id must be unique")

    def get(self, assignment_id):
        return copy.deepcopy(self.s.assignments.get(assignment_id))

    def add(self, a):
        if a.id in self.s.assignments:
            raise ConcurrencyConflict("duplicate assignment id")
        self._check_active_spot(a)
        self.s.assignments[a.id] = copy.deepcopy(a)

    def save(self, a):
        stored = self.s.assignments.get(a.id)
        if stored is None or stored.version != a.version:
            raise ConcurrencyConflict(f"assignment {a.id} changed since it was read")
        self._check_active_spot(a)
        a.version += 1
        self.s.assignments[a.id] = copy.deepcopy(a)


class _Idempotency:
    def __init__(self, s):
        self.s = s

    def claim(self, key, fingerprint):
        record = self.s.idempotency.get(key)
        if record is None:
            self.s.idempotency[key] = {"fingerprint": fingerprint, "outcome": None}
            return None
        return StoredAttempt(record["fingerprint"], copy.deepcopy(record["outcome"]))

    def record(self, key, outcome_record):
        self.s.idempotency[key]["outcome"] = copy.deepcopy(outcome_record)
