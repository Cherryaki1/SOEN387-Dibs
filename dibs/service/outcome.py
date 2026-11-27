"""Protocol-free results of a use case.

An Outcome is success-with-a-value or failure-with-a-code, plus `replayed`.
It deliberately carries no HTTP status: translating GARAGE_FULL into 409 is the
interface layer's one job.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Caller:
    """Who is calling, as established by the interface layer from a verified token.

    The service layer uses it for per-user authorization: which garage, which
    assignment. It never sees the token itself.
    """

    kind: str  # "kiosk" | "operator" | "ticket"
    subject: str  # e.g. "kiosk:entry-1", "operator:alice", "assignment:asg_8Hq2Zt"
    garage_id: str
    scopes: frozenset = field(default_factory=frozenset)
    assignment_id: str = None  # tickets only
    visit_id: str = None  # tickets only


@dataclass(frozen=True)
class IdempotentRequest:
    key: str
    fingerprint: str  # who + which operation + which resource + which body


@dataclass(frozen=True)
class Outcome:
    ok: bool
    value: dict = None
    code: str = None
    message: str = None
    replayed: bool = False

    @classmethod
    def success(cls, value):
        return cls(True, value)

    @classmethod
    def failure(cls, code, message=None):
        return cls(False, None, code, message)

    def to_record(self):
        """What the idempotency store keeps: the outcome itself, failures included."""
        return {"ok": self.ok, "value": self.value, "code": self.code, "message": self.message}

    @classmethod
    def replay_of(cls, record):
        return cls(record["ok"], record["value"], record["code"], record["message"], replayed=True)


# Failure codes the service layer itself produces (the domain's codes come from
# dibs.domain.errors).
NOT_FOUND = "NOT_FOUND"
FORBIDDEN = "FORBIDDEN"
IDEMPOTENCY_KEY_REUSE = "IDEMPOTENCY_KEY_REUSE"
CONCURRENCY_CONFLICT = "CONCURRENCY_CONFLICT"
