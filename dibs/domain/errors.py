"""Rule violations. Each carries a stable, machine-readable code.

The domain names what went wrong in its own words; the interface layer alone
decides what each code means in HTTP.
"""


class DomainError(Exception):
    """Base for rule violations."""

    code = "DOMAIN_ERROR"

    def __init__(self, message=None):
        super().__init__(message or self.__doc__)


class GarageFull(DomainError):
    """No free spot is available."""

    code = "GARAGE_FULL"


class NoMatchingSpot(DomainError):
    """Spots are free, but none match the driver's needs."""

    code = "NO_MATCHING_SPOT"


class SpotUnavailable(DomainError):
    """The spot is held by another assignment or out of service."""

    code = "SPOT_UNAVAILABLE"


class InvalidState(DomainError):
    """The action does not fit the assignment's current state."""

    code = "INVALID_STATE"


class ReassignLimitReached(DomainError):
    """This visit has already been reassigned the maximum number of times."""

    code = "REASSIGN_LIMIT_REACHED"


class NotPaid(DomainError):
    """The ticket was scanned at the exit before payment."""

    code = "NOT_PAID"


class TicketAlreadyUsed(DomainError):
    """This ticket already opened the exit gate."""

    code = "TICKET_ALREADY_USED"
