"""Machinery shared by the use cases: retries, idempotency, ids, authorization."""

import hashlib
import logging
import random
import secrets
import string
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from .outcome import (
    CONCURRENCY_CONFLICT,
    IDEMPOTENCY_KEY_REUSE,
    IdempotentRequest,
    Outcome,
)
from .ports import ConcurrencyConflict

log = logging.getLogger("dibs.service")

PESSIMISTIC = "pessimistic"
NO_LOCK = "none"  # demonstration only: reproduces the race the lock prevents


@dataclass(frozen=True)
class ServiceSettings:
    spot_locking: str = PESSIMISTIC
    max_attempts: int = 5  # retries of a whole use case after a ConcurrencyConflict
    race_delay_seconds: float = 0.0  # demo: widen the read-decide-write window
    payment_give_up_seconds: int = 60  # then the driver is sent to the attendant
    reconcile_after_seconds: int = 120  # ask the provider if no webhook came by then
    success_url: str = "http://localhost:8080/driver.html?paid=1"
    cancel_url: str = "http://localhost:8080/driver.html"


def utc_now():
    return datetime.now(timezone.utc)


_ALPHABET = string.ascii_letters + string.digits


def new_id(prefix, length=10):
    """A random, opaque id, e.g. asg_8Hq2ZtK1pQ."""
    return prefix + "_" + "".join(secrets.choice(_ALPHABET) for _ in range(length))


def fingerprint(caller, operation, resource, canonical_body):
    """"The same attempt" = same caller + same operation + same resource + same body.
    A key reused by another caller or on another operation is a different request."""
    raw = "\n".join([caller.subject, operation, resource, canonical_body])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def idempotent_request(caller, key, operation, resource, canonical_body):
    return IdempotentRequest(key, fingerprint(caller, operation, resource, canonical_body))


def backoff_sleep(attempt):
    """Jittered exponential backoff between retries of a lost race."""
    time.sleep(random.uniform(0, 0.005 * (2 ** attempt)))


def with_retries(max_attempts, work):
    """Run `work()`, retrying it from scratch when its premise went stale."""
    for attempt in range(1, max_attempts + 1):
        try:
            return work()
        except ConcurrencyConflict as err:
            if attempt == max_attempts:
                log.info("concurrency conflict, giving up", extra={"attempt": attempt, "reason": str(err)})
                return Outcome.failure(CONCURRENCY_CONFLICT, "The request lost a race; retry with the same key.")
            log.info("concurrency conflict, retrying", extra={"attempt": attempt, "reason": str(err)})
            backoff_sleep(attempt)


def run_idempotent(uow_factory, request, work, max_attempts):
    def attempt():
        with uow_factory() as uow:
            existing = uow.idempotency.claim(request.key, request.fingerprint)
            if existing is not None:
                if existing.fingerprint != request.fingerprint:
                    return Outcome.failure(IDEMPOTENCY_KEY_REUSE,
                                           "This Idempotency-Key was already used for a different request.")
                return Outcome.replay_of(existing.outcome)
            outcome = work(uow)
            uow.idempotency.record(request.key, outcome.to_record())
            return outcome

    return with_retries(max_attempts, attempt)


# --- Per-user authorization: ownership, checked here,     ---
# --- where the resource is loaded - not only at the door. ---


def can_see_assignment(caller, assignment):
    """A ticket sees only its own assignment; kiosks and operators only their garage's."""
    if caller.kind == "ticket":
        return caller.assignment_id == assignment.id
    return caller.garage_id == assignment.garage_id


def owns_assignment(caller, assignment):
    """Only the ticket holder may act on an assignment."""
    return caller.kind == "ticket" and caller.assignment_id == assignment.id
