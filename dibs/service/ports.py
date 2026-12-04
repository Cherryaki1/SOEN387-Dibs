"""The seams the service layer depends on.

Each interface speaks the vocabulary of the layer above it - domain objects,
outcomes, ids - and not one word of SQL or HTTP. The data layer implements
them for PostgreSQL and in memory.
"""

from dataclasses import dataclass
from datetime import datetime


class ConcurrencyConflict(Exception):
    """The premise this use case read is no longer true: a version check failed,
    a uniqueness safety net fired, or the database broke a deadlock. The whole
    use case may be retried from the start."""


class StorageUnavailable(Exception):
    """The database cannot be reached. Retryable by the caller later."""


class UnitOfWork:
    """One use case, one unit of work, one transaction.

    Used as a context manager: everything done through its repositories commits
    together when the block exits normally, and rolls back if an exception escapes.
    """

    garages: "GarageRepository"
    spots: "SpotRepository"
    assignments: "AssignmentRepository"
    payments: "PaymentRepository"
    outbox: "Outbox"
    idempotency: "IdempotencyStore"

    def __enter__(self): ...

    def __exit__(self, exc_type, exc, tb): ...


class GarageRepository:
    def get(self, garage_id): ...  # -> Garage or None


class SpotRepository:
    def get(self, spot_id, lock=False): ...  # -> Spot or None; lock=True: SELECT ... FOR UPDATE
    def list_for_garage(self, garage_id): ...  # -> [Spot], best-ranked first
    def save(self, spot): ...


class AssignmentRepository:
    def get(self, assignment_id): ...  # -> Assignment or None
    def add(self, assignment): ...
    def save(self, assignment): ...  # version-checked; raises ConcurrencyConflict if stale
    def list_for_garage(self, garage_id, status=None, limit=50): ...  # newest first
    def holding_for_garage(self, garage_id): ...  # assignments that hold a spot now


class PaymentRepository:
    def get(self, payment_id): ...
    def add(self, payment): ...  # raises ConcurrencyConflict if the ticket already has one
    def save(self, payment): ...  # version-checked; raises ConcurrencyConflict if stale
    def needing_reconcile(self, opened_before, checked_before, limit): ...


@dataclass(frozen=True)
class OutboxTask:
    id: int
    kind: str
    payment_id: str
    attempts: int
    created_at: datetime
    correlation_id: str = None


class Outbox:
    """Tasks for the background worker, written in the same transaction as the
    state change that needs them (the transactional outbox)."""

    def add(self, kind, payment_id, correlation_id): ...
    def due(self, now, limit): ...  # -> [OutboxTask]
    def claim(self, task_id, now, lease_seconds): ...  # -> bool (conditional UPDATE)
    def complete(self, task_id, now): ...
    def reschedule(self, task_id, next_attempt_at, error, now): ...
    def fail(self, task_id, error, now): ...


@dataclass(frozen=True)
class StoredAttempt:
    fingerprint: str
    outcome: dict  # Outcome.to_record()


class IdempotencyStore:
    def claim(self, key, fingerprint):
        """Claim `key` for this attempt. Returns None if we now own it, or the
        StoredAttempt a twin already committed. A twin that is still in flight is
        waited for, so the answer is never "in progress"."""

    def record(self, key, outcome_record): ...
    def purge_older_than(self, cutoff): ...  # -> number of records removed (retention)


@dataclass(frozen=True)
class CheckoutSession:
    id: str
    url: str


@dataclass(frozen=True)
class CheckoutStatus:
    id: str
    paid: bool
    expired: bool


class GatewayError(Exception):
    def __init__(self, message, retryable):
        super().__init__(message)
        self.retryable = retryable


class PaymentGateway:
    """The foreign payment provider. Called only by the background worker,
    never while a driver waits."""

    def create_checkout(self, *, idempotency_key, payment_id, amount_cents, currency,
                        description, success_url, cancel_url, correlation_id): ...  # -> CheckoutSession
    def get_checkout(self, session_id, correlation_id=None): ...  # -> CheckoutStatus


class TicketIssuer:
    def issue(self, assignment): ...  # -> the signed ticket
