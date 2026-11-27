"""PostgreSQL implementations of the service layer's ports.

Data Mapper: each repository translates between rows and pure domain objects,
so the domain never learns SQL exists. Unit of Work: one transaction per use
case, opened with engine.begin() - it commits when the block exits normally
and rolls back if an exception escapes.

Every concurrency tool that Dibs uses appears here, and only here:
  * pessimistic lock    SpotRepository.get(lock=True)  -> SELECT ... FOR UPDATE
  * optimistic version  AssignmentRepository.save
                        -> UPDATE ... WHERE id = :id AND version = :v
  * ON CONFLICT         IdempotencyStore.claim -> exactly one twin owns a key
"""

import json

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError

from ..domain.model import Assignment, Garage, Needs, Spot, Tariff
from ..service.ports import (
    ConcurrencyConflict,
    StorageUnavailable,
    StoredAttempt,
    UnitOfWork,
)

UNIQUE_VIOLATION = "23505"
SERIALIZATION_FAILURE = "40001"
DEADLOCK_DETECTED = "40P01"
RETRYABLE_STATES = {UNIQUE_VIOLATION, SERIALIZATION_FAILURE, DEADLOCK_DETECTED}


def _sqlstate(error):
    return getattr(getattr(error, "orig", None), "sqlstate", None)


class SqlUnitOfWork(UnitOfWork):
    def __init__(self, engine):
        self._engine = engine

    def __enter__(self):
        try:
            self._transaction = self._engine.begin()  # BEGIN
            conn = self._transaction.__enter__()
        except DBAPIError as err:
            raise StorageUnavailable(str(err.orig)) from err
        self.garages = SqlGarageRepository(conn)
        self.spots = SqlSpotRepository(conn)
        self.assignments = SqlAssignmentRepository(conn)
        self.idempotency = SqlIdempotencyStore(conn)
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self._transaction.__exit__(exc_type, exc, tb)  # COMMIT, or ROLLBACK if exc
        except DBAPIError as err:  # the COMMIT itself failed
            _translate(err)
            raise
        if isinstance(exc, DBAPIError):
            _translate(exc)
        return False  # any other exception propagates unchanged


def _translate(err):
    """Re-raise a database error in the service layer's vocabulary, if it has a word for it."""
    state = _sqlstate(err)
    if state in RETRYABLE_STATES:
        # A unique-constraint safety net fired, or PostgreSQL broke a deadlock or a
        # serialization conflict: the use case lost a race and may start over.
        raise ConcurrencyConflict(f"sqlstate {state}: {err.orig}") from err
    if isinstance(err, OperationalError) and (state is None or state[:2] in ("08", "57")):
        raise StorageUnavailable(str(err.orig)) from err  # connection lost / server shutting down


class SqlGarageRepository:
    def __init__(self, conn):
        self.conn = conn

    def get(self, garage_id):
        row = self.conn.execute(text(
            "SELECT id, name, currency, rate_per_15min_cents, daily_max_cents, reassign_credit_cents "
            "FROM garages WHERE id = :id"), {"id": garage_id}).mappings().first()
        if row is None:
            return None
        return Garage(row["id"], row["name"], row["currency"],
                      Tariff(row["rate_per_15min_cents"], row["daily_max_cents"]),
                      row["reassign_credit_cents"])


SPOT_COLUMNS = "id, garage_id, label, level, zone, rank, accessible, ev_charger, in_service, held_by"


def _spot(row):
    return Spot(row["id"], row["garage_id"], row["label"], row["level"], row["zone"], row["rank"],
                row["accessible"], row["ev_charger"], row["in_service"], row["held_by"])


class SqlSpotRepository:
    """One aggregate, one repository: the hold lives on the spot row, so the
    spot row's lock protects it."""

    def __init__(self, conn):
        self.conn = conn

    def get(self, spot_id, lock=False):
        sql = f"SELECT {SPOT_COLUMNS} FROM spots WHERE id = :id"
        if lock:
            # Read and lock in one step, held until COMMIT/ROLLBACK. A rival that
            # wants this row waits here, then reads the row as the winner left it.
            sql += " FOR UPDATE"
        row = self.conn.execute(text(sql), {"id": spot_id}).mappings().first()
        return _spot(row) if row else None

    def list_for_garage(self, garage_id):
        rows = self.conn.execute(text(
            f"SELECT {SPOT_COLUMNS} FROM spots WHERE garage_id = :g ORDER BY rank, id"),
            {"g": garage_id}).mappings()
        return [_spot(r) for r in rows]

    def save(self, spot):
        self.conn.execute(text(
            "UPDATE spots SET in_service = :in_service, held_by = :held_by WHERE id = :id"),
            {"id": spot.id, "in_service": spot.in_service, "held_by": spot.held_by})


ASSIGNMENT_COLUMNS = (
    "id, garage_id, spot_id, visit_id, status, needs_accessible, needs_ev_charger, entered_at, "
    "credit_cents, reassign_count, replaces, replaced_by, ended_at, version")


def _assignment(row):
    return Assignment(
        id=row["id"], garage_id=row["garage_id"], spot_id=row["spot_id"], visit_id=row["visit_id"],
        needs=Needs(row["needs_accessible"], row["needs_ev_charger"]), status=row["status"],
        entered_at=row["entered_at"], credit_cents=row["credit_cents"],
        reassign_count=row["reassign_count"], replaces=row["replaces"],
        replaced_by=row["replaced_by"], ended_at=row["ended_at"], version=row["version"])


def _assignment_params(a):
    return {
        "id": a.id, "garage_id": a.garage_id, "spot_id": a.spot_id, "visit_id": a.visit_id,
        "status": a.status, "needs_accessible": a.needs.accessible,
        "needs_ev_charger": a.needs.ev_charger, "entered_at": a.entered_at,
        "credit_cents": a.credit_cents, "reassign_count": a.reassign_count,
        "replaces": a.replaces, "replaced_by": a.replaced_by, "ended_at": a.ended_at,
        # The safety-net column mirrors the domain's rule for "holds its spot".
        "active_spot_id": a.spot_id if a.holds_spot else None,
        "version": a.version,
    }


class SqlAssignmentRepository:
    def __init__(self, conn):
        self.conn = conn

    def get(self, assignment_id):
        row = self.conn.execute(text(f"SELECT {ASSIGNMENT_COLUMNS} FROM assignments WHERE id = :id"),
                                {"id": assignment_id}).mappings().first()
        return _assignment(row) if row else None

    def add(self, a):
        self.conn.execute(text(
            "INSERT INTO assignments (id, garage_id, spot_id, visit_id, status, needs_accessible, "
            "needs_ev_charger, entered_at, credit_cents, reassign_count, replaces, replaced_by, "
            "ended_at, active_spot_id, version) "
            "VALUES (:id, :garage_id, :spot_id, :visit_id, :status, :needs_accessible, "
            ":needs_ev_charger, :entered_at, :credit_cents, :reassign_count, :replaces, :replaced_by, "
            ":ended_at, :active_spot_id, :version)"),
            _assignment_params(a))

    def save(self, a):
        """Optimistic: write only if nobody changed the row since we read it."""
        result = self.conn.execute(text(
            "UPDATE assignments SET status = :status, replaced_by = :replaced_by, "
            "ended_at = :ended_at, active_spot_id = :active_spot_id, version = version + 1 "
            "WHERE id = :id AND version = :version"), _assignment_params(a))
        if result.rowcount != 1:
            raise ConcurrencyConflict(f"assignment {a.id} changed since it was read")
        a.version += 1


class SqlIdempotencyStore:
    def __init__(self, conn):
        self.conn = conn

    def claim(self, key, fingerprint):
        # 1 row inserted: we own the key. 0 rows: a twin got there first; if the
        # twin is still in flight, PostgreSQL makes this INSERT wait until the twin
        # commits, giving a conflict, or rolls back, letting us insert.
        inserted = self.conn.execute(text(
            "INSERT INTO idempotency_keys (key, fingerprint) VALUES (:k, :f) "
            "ON CONFLICT (key) DO NOTHING"), {"k": key, "f": fingerprint}).rowcount
        if inserted == 1:
            return None
        row = self.conn.execute(text(
            "SELECT fingerprint, outcome FROM idempotency_keys WHERE key = :k"), {"k": key}).first()
        return StoredAttempt(row.fingerprint, json.loads(row.outcome))

    def record(self, key, outcome_record):
        self.conn.execute(text("UPDATE idempotency_keys SET outcome = :o WHERE key = :k"),
                          {"k": key, "o": json.dumps(outcome_record)})
