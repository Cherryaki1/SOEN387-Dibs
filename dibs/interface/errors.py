"""The error model at the HTTP boundary.

Status codes route coarsely; stable codes route finely. This table is the ONE
place a code becomes a status - the service and domain layers never know what
409 means.
"""

STATUS_BY_CODE = {
    "MALFORMED_REQUEST": 400,
    "SIGNATURE_INVALID": 400,
    "UNAUTHENTICATED": 401,
    "FORBIDDEN": 403,
    "NOT_FOUND": 404,
    "METHOD_NOT_ALLOWED": 405,
    "GARAGE_FULL": 409,
    "NO_MATCHING_SPOT": 409,
    "INVALID_STATE": 409,
    "REASSIGN_LIMIT_REACHED": 409,
    "NOT_PAID": 409,
    "TICKET_ALREADY_USED": 409,
    "PAYLOAD_TOO_LARGE": 413,
    "VALIDATION_FAILED": 422,
    "IDEMPOTENCY_KEY_REQUIRED": 422,
    "IDEMPOTENCY_KEY_REUSE": 422,
    "RATE_LIMITED": 429,
    "INTERNAL_ERROR": 500,
    "CONCURRENCY_CONFLICT": 503,
    "SERVICE_UNAVAILABLE": 503,
}


class ApiError(Exception):
    """An error decided at the boundary."""

    def __init__(self, code, message=None, headers=None):
        super().__init__(message or code)
        self.code = code
        self.message = message
        self.headers = headers or {}

    @property
    def status(self):
        return STATUS_BY_CODE.get(self.code, 500)


def status_for(code):
    # A code the table does not know is a server bug, never a client's fault.
    return STATUS_BY_CODE.get(code, 500)
