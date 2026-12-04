"""In-memory implementations of the ports: the test double.

They match the CONTRACT of the SQL versions, not just their method names: 
reads return copies, so an unsaved change is lost
exactly as it would be with a database; a unit of work commits all or nothing;
version checks and the uniqueness safety nets raise ConcurrencyConflict.
Transactions are serialized by one lock. A simple, honest stand-in for
PostgreSQL's isolation that service-layer tests can rely on.
"""

import copy
import itertools
import threading
from dataclasses import dataclass, field
from datetime import timedelta

from ..domain.model import HOLDING_STATUSES
from ..service.ports import ConcurrencyConflict, OutboxTask, StoredAttempt, UnitOfWork


@dataclass
class MemoryState:
    garages: dict = field(default_factory=dict)
    spots: dict = field(default_factory=dict)
    assignments: dict = field(default_factory=dict)
    payments: dict = field(default_factory=dict)
    outbox: dict = field(default_factory=dict)  # task id -> dict, like an outbox_tasks row
    idempotency: dict = field(default_factory=dict)  # key -> {"fingerprint", "outcome", "created_at"}


class MemoryDatabase:
    def __init__(self, clock=None):
        self.state = MemoryState()
        self.lock = threading.RLock()
        self.task_ids = itertools.count(1)  # stands in for BIGSERIAL
        self.clock = clock  # stands in for DEFAULT now()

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
        self.payments = _Payments(self.work)
        self.outbox = _Outbox(self.work, self.db)
        self.idempotency = _Idempotency(self.work, self.db)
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

    def list_for_garage(self, garage_id, status=None, limit=50):
        found = [a for a in self.s.assignments.values()
                 if a.garage_id == garage_id and (status is None or a.status == status)]
        return copy.deepcopy(list(reversed(found))[:limit])  # newest first, like ORDER BY created_at DESC

    def holding_for_garage(self, garage_id):
        return [copy.deepcopy(a) for a in self.s.assignments.values()
                if a.garage_id == garage_id and a.holds_spot]


class _Payments:
    def __init__(self, s):
        self.s = s

    def get(self, payment_id):
        return copy.deepcopy(self.s.payments.get(payment_id))

    def add(self, p):
        # The stand-in for payments.assignment_id UNIQUE: one payment per ticket.
        if any(o.assignment_id == p.assignment_id for o in self.s.payments.values()):
            raise ConcurrencyConflict("payments.assignment_id must be unique")
        self.s.payments[p.id] = copy.deepcopy(p)

    def save(self, p):
        stored = self.s.payments.get(p.id)
        if stored is None or stored.version != p.version:
            raise ConcurrencyConflict(f"payment {p.id} changed since it was read")
        p.version += 1
        self.s.payments[p.id] = copy.deepcopy(p)

    def needing_reconcile(self, opened_before, checked_before, limit):
        found = [p for p in self.s.payments.values()
                 if p.status == "OPEN" and p.updated_at < opened_before
                 and (p.last_checked_at is None or p.last_checked_at < checked_before)]
        return copy.deepcopy(sorted(found, key=lambda p: p.updated_at)[:limit])


class _Outbox:
    def __init__(self, s, db):
        self.s, self.db = s, db

    def add(self, kind, payment_id, correlation_id):
        task_id = next(self.db.task_ids)
        now = self.db.clock() if self.db.clock else None
        self.s.outbox[task_id] = {
            "id": task_id, "kind": kind, "payment_id": payment_id, "status": "PENDING",
            "attempts": 0, "next_attempt_at": now, "locked_until": None, "last_error": None,
            "correlation_id": correlation_id, "created_at": now,
        }

    def _task(self, t):
        return OutboxTask(t["id"], t["kind"], t["payment_id"], t["attempts"], t["created_at"], t["correlation_id"])

    def due(self, now, limit):
        due = [t for t in self.s.outbox.values()
               if t["status"] == "PENDING" and (t["next_attempt_at"] is None or t["next_attempt_at"] <= now)
               and (t["locked_until"] is None or t["locked_until"] < now)]
        return [self._task(t) for t in sorted(due, key=lambda t: t["id"])[:limit]]

    def claim(self, task_id, now, lease_seconds):
        t = self.s.outbox[task_id]
        if t["status"] != "PENDING" or (t["locked_until"] is not None and t["locked_until"] >= now):
            return False
        t["locked_until"] = now + timedelta(seconds=lease_seconds)
        t["attempts"] += 1
        return True

    def complete(self, task_id, now):
        self.s.outbox[task_id].update(status="DONE", locked_until=None)

    def reschedule(self, task_id, next_attempt_at, error, now):
        self.s.outbox[task_id].update(next_attempt_at=next_attempt_at, last_error=error, locked_until=None)

    def fail(self, task_id, error, now):
        self.s.outbox[task_id].update(status="FAILED", last_error=error, locked_until=None)

    def all(self):
        """Test helper: every task, as stored."""
        return list(self.s.outbox.values())


class _Idempotency:
    def __init__(self, s, db):
        self.s, self.db = s, db

    def claim(self, key, fingerprint):
        record = self.s.idempotency.get(key)
        if record is None:
            now = self.db.clock() if self.db.clock else None
            self.s.idempotency[key] = {"fingerprint": fingerprint, "outcome": None, "created_at": now}
            return None
        return StoredAttempt(record["fingerprint"], copy.deepcopy(record["outcome"]))

    def record(self, key, outcome_record):
        self.s.idempotency[key]["outcome"] = copy.deepcopy(outcome_record)

    def purge_older_than(self, cutoff):
        old = [k for k, r in self.s.idempotency.items() if r["created_at"] and r["created_at"] < cutoff]
        for k in old:
            del self.s.idempotency[k]
        return len(old)
