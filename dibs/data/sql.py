"""PostgreSQL implementations of the service layer's ports.

Data Mapper: each repository translates between rows and pure domain objects,
so the domain never learns SQL exists. Unit of Work: one transaction per use
case, opened with engine.begin() - it commits when the block exits normally
and rolls back if an exception escapes.

Every concurrency tool that Dibs uses appears here, and only here:
  * pessimistic lock    SpotRepository.get(lock=True)  -> SELECT ... FOR UPDATE
  * optimistic version  AssignmentRepository.save / PaymentRepository.save
                        -> UPDATE ... WHERE id = :id AND version = :v (0 rows = stale)
  * conditional UPDATE  Outbox.claim -> only one worker wins a task
  * ON CONFLICT         IdempotencyStore.claim -> exactly one twin owns a key
"""

import json

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError

from ..domain.model import HOLDING_STATUSES, Assignment, Garage, Needs, Payment, Spot, Tariff
from ..service.ports import (
    ConcurrencyConflict,
    OutboxTask,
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
        self.payments = SqlPaymentRepository(conn)
        self.outbox = SqlOutbox(conn)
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
    "credit_cents, reassign_count, replaces, replaced_by, payment_id, checked_in_at, paid_at, "
    "exited_at, ended_at, version")


def _assignment(row):
    return Assignment(
        id=row["id"], garage_id=row["garage_id"], spot_id=row["spot_id"], visit_id=row["visit_id"],
        needs=Needs(row["needs_accessible"], row["needs_ev_charger"]), status=row["status"],
        entered_at=row["entered_at"], credit_cents=row["credit_cents"],
        reassign_count=row["reassign_count"], replaces=row["replaces"],
        replaced_by=row["replaced_by"], payment_id=row["payment_id"],
        checked_in_at=row["checked_in_at"], paid_at=row["paid_at"],
        exited_at=row["exited_at"], ended_at=row["ended_at"], version=row["version"])


def _assignment_params(a):
    return {
        "id": a.id, "garage_id": a.garage_id, "spot_id": a.spot_id, "visit_id": a.visit_id,
        "status": a.status, "needs_accessible": a.needs.accessible,
        "needs_ev_charger": a.needs.ev_charger, "entered_at": a.entered_at,
        "credit_cents": a.credit_cents, "reassign_count": a.reassign_count,
        "replaces": a.replaces, "replaced_by": a.replaced_by, "payment_id": a.payment_id,
        "checked_in_at": a.checked_in_at, "paid_at": a.paid_at, "exited_at": a.exited_at, "ended_at": a.ended_at,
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
            "payment_id, checked_in_at, paid_at, exited_at, ended_at, active_spot_id, version) "
            "VALUES (:id, :garage_id, :spot_id, :visit_id, :status, :needs_accessible, "
            ":needs_ev_charger, :entered_at, :credit_cents, :reassign_count, :replaces, :replaced_by, "
            ":payment_id, :checked_in_at, :paid_at, :exited_at, :ended_at, :active_spot_id, :version)"),
            _assignment_params(a))

    def save(self, a):
        """Optimistic: write only if nobody changed the row since we read it."""
        result = self.conn.execute(text(
            "UPDATE assignments SET status = :status, replaced_by = :replaced_by, "
            "payment_id = :payment_id, checked_in_at = :checked_in_at, paid_at = :paid_at, "
            "exited_at = :exited_at, "
            "ended_at = :ended_at, active_spot_id = :active_spot_id, version = version + 1 "
            "WHERE id = :id AND version = :version"), _assignment_params(a))
        if result.rowcount != 1:
            raise ConcurrencyConflict(f"assignment {a.id} changed since it was read")
        a.version += 1

    def list_for_garage(self, garage_id, status=None, limit=50):
        sql = f"SELECT {ASSIGNMENT_COLUMNS} FROM assignments WHERE garage_id = :g"
        params = {"g": garage_id, "limit": limit}
        if status:
            sql += " AND status = :status"
            params["status"] = status
        sql += " ORDER BY created_at DESC, id LIMIT :limit"
        return [_assignment(r) for r in self.conn.execute(text(sql), params).mappings()]

    def holding_for_garage(self, garage_id):
        rows = self.conn.execute(text(
            f"SELECT {ASSIGNMENT_COLUMNS} FROM assignments "
            "WHERE garage_id = :g AND status = ANY(:statuses)"),
            {"g": garage_id, "statuses": sorted(HOLDING_STATUSES)}).mappings()
        return [_assignment(r) for r in rows]


PAYMENT_COLUMNS = (
    "id, assignment_id, amount_cents, currency, duration_minutes, status, created_at, updated_at, "
    "checkout_attempt, checkout_session_id, checkout_url, paid_at, last_checked_at, version")


def _payment(row):
    return Payment(**{k: row[k] for k in PAYMENT_COLUMNS.replace(" ", "").split(",")})


class SqlPaymentRepository:
    def __init__(self, conn):
        self.conn = conn

    def get(self, payment_id):
        row = self.conn.execute(text(f"SELECT {PAYMENT_COLUMNS} FROM payments WHERE id = :id"),
                                {"id": payment_id}).mappings().first()
        return _payment(row) if row else None

    def add(self, p):
        # payments.assignment_id is UNIQUE: a second payment for one ticket is a
        # unique violation, which the unit of work turns into ConcurrencyConflict.
        self.conn.execute(text(
            f"INSERT INTO payments ({PAYMENT_COLUMNS}) VALUES (:id, :assignment_id, :amount_cents, "
            ":currency, :duration_minutes, :status, :created_at, :updated_at, :checkout_attempt, "
            ":checkout_session_id, :checkout_url, :paid_at, :last_checked_at, :version)"), vars(p))

    def save(self, p):
        """Optimistic, like assignments: write only if nobody changed the row since we read it."""
        result = self.conn.execute(text(
            "UPDATE payments SET status = :status, updated_at = :updated_at, "
            "checkout_attempt = :checkout_attempt, checkout_session_id = :checkout_session_id, "
            "checkout_url = :checkout_url, paid_at = :paid_at, last_checked_at = :last_checked_at, "
            "version = version + 1 WHERE id = :id AND version = :version"), vars(p))
        if result.rowcount != 1:
            raise ConcurrencyConflict(f"payment {p.id} changed since it was read")
        p.version += 1

    def needing_reconcile(self, opened_before, checked_before, limit):
        """Checkouts opened a while ago with no confirmation yet: ask the provider."""
        rows = self.conn.execute(text(
            f"SELECT {PAYMENT_COLUMNS} FROM payments WHERE status = 'OPEN' AND updated_at < :opened "
            "AND (last_checked_at IS NULL OR last_checked_at < :checked) ORDER BY updated_at LIMIT :limit"),
            {"opened": opened_before, "checked": checked_before, "limit": limit}).mappings()
        return [_payment(r) for r in rows]


class SqlOutbox:
    def __init__(self, conn):
        self.conn = conn

    def add(self, kind, payment_id, correlation_id):
        self.conn.execute(text(
            "INSERT INTO outbox_tasks (kind, payment_id, correlation_id) VALUES (:k, :p, :c)"),
            {"k": kind, "p": payment_id, "c": correlation_id})

    def due(self, now, limit):
        rows = self.conn.execute(text(
            "SELECT id, kind, payment_id, attempts, created_at, correlation_id FROM outbox_tasks "
            "WHERE status = 'PENDING' AND next_attempt_at <= :now "
            "AND (locked_until IS NULL OR locked_until < :now) ORDER BY id LIMIT :limit"),
            {"now": now, "limit": limit}).mappings()
        return [OutboxTask(**r) for r in rows]

    def claim(self, task_id, now, lease_seconds):
        """Conditional UPDATE: the check (is it still unclaimed?) and the write are one
        atomic statement, so two workers can never both win the same task."""
        result = self.conn.execute(text(
            "UPDATE outbox_tasks SET locked_until = :now + make_interval(secs => :lease), "
            "attempts = attempts + 1, updated_at = :now "
            "WHERE id = :id AND status = 'PENDING' AND (locked_until IS NULL OR locked_until < :now)"),
            {"id": task_id, "now": now, "lease": lease_seconds})
        return result.rowcount == 1

    def complete(self, task_id, now):
        self.conn.execute(text(
            "UPDATE outbox_tasks SET status = 'DONE', locked_until = NULL, updated_at = :now "
            "WHERE id = :id"), {"id": task_id, "now": now})

    def reschedule(self, task_id, next_attempt_at, error, now):
        self.conn.execute(text(
            "UPDATE outbox_tasks SET next_attempt_at = :next, last_error = :err, locked_until = NULL, "
            "updated_at = :now WHERE id = :id"),
            {"id": task_id, "next": next_attempt_at, "err": error[:500], "now": now})

    def fail(self, task_id, error, now):
        self.conn.execute(text(
            "UPDATE outbox_tasks SET status = 'FAILED', last_error = :err, locked_until = NULL, "
            "updated_at = :now WHERE id = :id"), {"id": task_id, "err": error[:500], "now": now})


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

    def purge_older_than(self, cutoff):
        return self.conn.execute(text("DELETE FROM idempotency_keys WHERE created_at < :c"),
                                 {"c": cutoff}).rowcount
