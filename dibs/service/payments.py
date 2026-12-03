"""Payment use cases, and the work the background worker does (Chapter 9).

Off the critical path: when the driver taps "Pay", startPayment saves the
payment AND a "create checkout" outbox task in one transaction and answers at
once. It never calls the provider. The worker later picks the task up, calls the
provider outside any transaction (a slow provider can never hold a lock), and
records the result in a second, short transaction.

Safe to retry: the worker sends "{payment id}-{attempt}" as the provider's
Idempotency-Key, so a repeated call after a lost reply returns the same
checkout instead of creating a second one. Only a fresh attempt (after the
checkout expired or we gave up) gets a new key.

When it ultimately fails: after ~60 s of retries with jittered exponential
backoff, the payment becomes PROVIDER_UNAVAILABLE and the driver's page says
"Please see the attendant" - the human step (attendantRelease). The ticket stays
payable later: tapping Pay again starts a fresh checkout.

Concurrency: starting a payment is optimistic (Chapter 7). Ten taps at once all
read the assignment at version v; the first UPDATE ... WHERE version = v wins,
the others update 0 rows, retry, reload, and find the payment the winner made.
payments.assignment_id UNIQUE is the database's safety net behind it.
"""

import logging
import random
from datetime import timedelta

from .. import logs
from ..domain.errors import DomainError
from .dto import payment_dto
from .outcome import NOT_FOUND, Outcome
from .ports import GatewayError
from .support import can_see_assignment, new_id, owns_assignment, utc_now, with_retries

log = logging.getLogger("dibs.service.payments")

CREATE_CHECKOUT = "create_checkout"


def retry_delay_seconds(attempts, base=1.0, cap=15.0):
    """Exponential backoff with full jitter (Chapter 3, Exercise 9): wait a random
    time up to base * 2^attempts, so retries from many tasks do not stampede."""
    return random.uniform(0.5, min(cap, base * (2 ** attempts)))


class PaymentService:
    def __init__(self, uow_factory, gateway, settings, clock=utc_now):
        self.uow_factory = uow_factory
        self.gateway = gateway
        self.settings = settings
        self.clock = clock

    # -- startPayment ----------------------------------------------------------------

    def start(self, caller, assignment_id, correlation_id=None):
        def work():
            with self.uow_factory() as uow:
                assignment = uow.assignments.get(assignment_id)
                if assignment is None or not owns_assignment(caller, assignment):
                    return Outcome.failure(NOT_FOUND, "No such assignment, or the ticket does not match it.")
                now = self.clock()

                if assignment.payment_id is not None:  # "Pay" tapped again: the same payment
                    payment = uow.payments.get(assignment.payment_id)
                    if payment.retry(now):  # it had failed or expired: a fresh checkout
                        uow.payments.save(payment)
                        uow.outbox.add(CREATE_CHECKOUT, payment.id, correlation_id)
                    return Outcome.success(payment_dto(payment))

                garage = uow.garages.get(assignment.garage_id)
                try:
                    payment = assignment.start_payment(new_id("pay"), garage.tariff, garage.currency, now)
                except DomainError as err:
                    return Outcome.failure(err.code, str(err))
                uow.assignments.save(assignment)  # optimistic: 0 rows if a twin won -> retry
                uow.payments.add(payment)  # UNIQUE(assignment_id): the safety net
                if payment.status == "PENDING":
                    uow.outbox.add(CREATE_CHECKOUT, payment.id, correlation_id)  # same transaction
                log.info("payment started", extra={"assignment": assignment.id, "payment": payment.id,
                                                   "amount_cents": payment.amount_cents})
                return Outcome.success(payment_dto(payment))

        return with_retries(self.settings.max_attempts, work)

    # -- getPayment ----------------------------------------------------------------------

    def get(self, caller, assignment_id):
        with self.uow_factory() as uow:
            assignment = uow.assignments.get(assignment_id)
            if assignment is None or not can_see_assignment(caller, assignment):
                return Outcome.failure(NOT_FOUND, "No such assignment, or the ticket does not match it.")
            if assignment.payment_id is None:
                return Outcome.failure(NOT_FOUND, "This ticket has not started paying.")
            return Outcome.success(payment_dto(uow.payments.get(assignment.payment_id)))

    # -- confirmations (webhook, or the worker asking the provider) -------------------------

    def confirm(self, payment_id):
        """The provider says the payment succeeded. Idempotent: a repeated or late
        confirmation changes nothing more."""

        def work():
            with self.uow_factory() as uow:
                payment = uow.payments.get(payment_id)
                if payment is None:
                    return Outcome.failure(NOT_FOUND, "No such payment.")
                now = self.clock()
                if payment.succeed(now):
                    assignment = uow.assignments.get(payment.assignment_id)
                    assignment.payment_succeeded(now)
                    uow.payments.save(payment)
                    uow.assignments.save(assignment)
                    log.info("payment succeeded", extra={"payment": payment.id,
                                                         "assignment": assignment.id,
                                                         "status": assignment.status})
                return Outcome.success(payment_dto(payment))

        return with_retries(self.settings.max_attempts, work)

    # -- the worker: outbox tasks ------------------------------------------------------------

    def run_due_tasks(self, limit=10, lease_seconds=30):
        """Process the outbox tasks that are due. Returns how many were processed."""
        now = self.clock()
        with self.uow_factory() as uow:
            due = uow.outbox.due(now, limit)
        processed = 0
        for task in due:
            with self.uow_factory() as uow:
                # Conditional UPDATE (Chapter 7, approach 3): only one worker wins a task.
                if not uow.outbox.claim(task.id, self.clock(), lease_seconds):
                    continue
            with logs.correlation(task.correlation_id):
                try:
                    self._create_checkout(task)
                except Exception:  # one bad task must not stop the worker
                    log.exception("outbox task crashed", extra={"task": task.id})
                    with self.uow_factory() as uow:
                        uow.outbox.reschedule(task.id, self.clock() + timedelta(seconds=10),
                                              "worker crashed", self.clock())
            processed += 1
        return processed

    def _create_checkout(self, task):
        # 1. read what we need, in a short transaction
        with self.uow_factory() as uow:
            payment = uow.payments.get(task.payment_id)
            if payment is None or payment.status != "PENDING":
                uow.outbox.complete(task.id, self.clock())  # nothing left to do
                return
            assignment = uow.assignments.get(payment.assignment_id)
            garage = uow.garages.get(assignment.garage_id)

        # 2. call the foreign service with NO transaction open
        try:
            session = self.gateway.create_checkout(
                idempotency_key=payment.provider_idempotency_key,
                payment_id=payment.id,
                amount_cents=payment.amount_cents,
                currency=payment.currency,
                description=f"Parking at {garage.name} ({payment.duration_minutes} min)",
                success_url=self.settings.success_url,
                cancel_url=self.settings.cancel_url,
                correlation_id=task.correlation_id,
            )
        except GatewayError as err:
            self._checkout_failed(task, payment.id, err)
            return

        # 3. record the result, in a second short transaction
        def record():
            with self.uow_factory() as uow:
                fresh = uow.payments.get(payment.id)
                if fresh.checkout_opened(session.id, session.url, self.clock()):
                    uow.payments.save(fresh)
                uow.outbox.complete(task.id, self.clock())
                log.info("checkout opened", extra={"payment": payment.id, "session": session.id})

        with_retries(self.settings.max_attempts, record)

    def _checkout_failed(self, task, payment_id, err):
        now = self.clock()
        waited = (now - task.created_at).total_seconds()
        give_up = (not err.retryable) or waited >= self.settings.payment_give_up_seconds

        def record():
            with self.uow_factory() as uow:
                if give_up:
                    uow.outbox.fail(task.id, str(err), now)
                    payment = uow.payments.get(payment_id)
                    if payment.provider_unavailable(now):
                        uow.payments.save(payment)
                else:
                    delay = retry_delay_seconds(task.attempts)
                    uow.outbox.reschedule(task.id, now + timedelta(seconds=delay), str(err), now)

        with_retries(self.settings.max_attempts, record)
        if give_up:
            log.error("payment provider unreachable: driver sent to the attendant",
                      extra={"payment": payment_id, "error": str(err), "waited_s": round(waited)})
        else:
            log.warning("payment provider call failed, will retry",
                        extra={"payment": payment_id, "error": str(err), "attempt": task.attempts})

    # -- the worker: lost confirmations -------------------------------------------------------

    def reconcile(self, limit=20):
        """If a checkout opened a while ago and no webhook arrived, ask the provider
        directly whether the driver paid ("confirmation lost")."""
        now = self.clock()
        cutoff = now - timedelta(seconds=self.settings.reconcile_after_seconds)
        with self.uow_factory() as uow:
            stale = uow.payments.needing_reconcile(opened_before=cutoff, checked_before=cutoff, limit=limit)
        for payment in stale:
            try:
                status = self.gateway.get_checkout(payment.checkout_session_id)
            except GatewayError as err:
                log.warning("could not ask the provider about a payment",
                            extra={"payment": payment.id, "error": str(err)})
                continue
            if status.paid:
                log.warning("webhook never came; provider says paid", extra={"payment": payment.id})
                self.confirm(payment.id)
            else:
                self._mark_checked(payment.id, expired=status.expired)

    def _mark_checked(self, payment_id, expired):
        def work():
            with self.uow_factory() as uow:
                payment = uow.payments.get(payment_id)
                now = self.clock()
                if expired:
                    payment.checkout_expired(now)
                payment.last_checked_at = now
                uow.payments.save(payment)

        with_retries(self.settings.max_attempts, work)
