"""The seams the service layer depends on.

Each interface speaks the vocabulary of the layer above it - domain objects,
outcomes, ids - and not one word of SQL or HTTP. The data layer implements
them for PostgreSQL and in memory.
"""

from dataclasses import dataclass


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


class TicketIssuer:
    def issue(self, assignment): ...  # -> the signed ticket
