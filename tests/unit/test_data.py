"""The in-memory payments and outbox: the contract the SQL versions also keep.

Service tests rely on the double behaving like PostgreSQL, so its promises are
pinned here: one payment per ticket, stale saves conflict, a task is claimed by
one worker only, and nothing survives a rolled-back unit of work.
"""

from datetime import datetime, timedelta, timezone

import pytest

from dibs.data.memory import MemoryDatabase
from dibs.domain.model import Payment
from dibs.service.ports import ConcurrencyConflict

T0 = datetime(2026, 10, 14, 11, 5, tzinfo=timezone.utc)


def payment(pid="pay_000001", assignment_id="asg_000001"):
    return Payment(id=pid, assignment_id=assignment_id, amount_cents=900, currency="cad",
                   duration_minutes=135, status="PENDING", created_at=T0, updated_at=T0)


@pytest.fixture
def db():
    return MemoryDatabase(clock=lambda: T0)


def test_one_payment_per_ticket(db):
    with db.unit_of_work() as uow:
        uow.payments.add(payment())
    with pytest.raises(ConcurrencyConflict):
        with db.unit_of_work() as uow:
            uow.payments.add(payment("pay_000002"))


def test_a_stale_payment_save_conflicts(db):
    with db.unit_of_work() as uow:
        uow.payments.add(payment())
    with db.unit_of_work() as uow:
        first = uow.payments.get("pay_000001")
    with db.unit_of_work() as uow:
        second = uow.payments.get("pay_000001")
        second.succeed(T0)
        uow.payments.save(second)
    with pytest.raises(ConcurrencyConflict):
        with db.unit_of_work() as uow:
            first.provider_unavailable(T0)
            uow.payments.save(first)  # read before the other save: stale
    with db.unit_of_work() as uow:
        assert uow.payments.get("pay_000001").status == "SUCCEEDED"


def test_an_outbox_task_is_claimed_once_until_its_lease_ends(db):
    with db.unit_of_work() as uow:
        uow.payments.add(payment())
        uow.outbox.add("create_checkout", "pay_000001", "req-1")
    with db.unit_of_work() as uow:
        (task,) = uow.outbox.due(T0, 10)
        assert (task.kind, task.payment_id, task.correlation_id) == ("create_checkout", "pay_000001", "req-1")
        assert uow.outbox.claim(task.id, T0, 30) is True
        assert uow.outbox.claim(task.id, T0, 30) is False  # a second worker loses
        assert uow.outbox.due(T0, 10) == []
    with db.unit_of_work() as uow:
        assert uow.outbox.claim(task.id, T0 + timedelta(seconds=31), 30) is True  # lease expired


def test_rescheduled_and_finished_tasks(db):
    with db.unit_of_work() as uow:
        uow.outbox.add("create_checkout", "pay_000001", None)
        (task,) = uow.outbox.due(T0, 10)
        uow.outbox.claim(task.id, T0, 30)
        uow.outbox.reschedule(task.id, T0 + timedelta(seconds=5), "timeout", T0)
        assert uow.outbox.due(T0 + timedelta(seconds=4), 10) == []
        assert len(uow.outbox.due(T0 + timedelta(seconds=5), 10)) == 1
        uow.outbox.complete(task.id, T0)
        assert uow.outbox.due(T0 + timedelta(hours=1), 10) == []


def test_a_rolled_back_unit_of_work_leaves_no_payment_and_no_task(db):
    with pytest.raises(RuntimeError):
        with db.unit_of_work() as uow:
            uow.payments.add(payment())
            uow.outbox.add("create_checkout", "pay_000001", None)
            raise RuntimeError("the use case failed after writing")
    with db.unit_of_work() as uow:
        assert uow.payments.get("pay_000001") is None
        assert uow.outbox.due(T0, 10) == []


def test_reconcile_finds_only_old_open_checkouts(db):
    with db.unit_of_work() as uow:
        old, new, pending = payment("pay_old", "asg_1"), payment("pay_new", "asg_2"), payment("pay_pen", "asg_3")
        old.checkout_opened("cs_1", "https://pay/1", T0)
        new.checkout_opened("cs_2", "https://pay/2", T0 + timedelta(minutes=5))
        for p in (old, new, pending):
            uow.payments.add(p)
    with db.unit_of_work() as uow:
        found = uow.payments.needing_reconcile(T0 + timedelta(minutes=2), T0 + timedelta(minutes=2), 10)
        assert [p.id for p in found] == ["pay_old"]


# --- retention: what the worker's sweep removes -------------------------------------------------------

def test_idempotency_records_are_purged_after_their_retention(db):
    with db.unit_of_work() as uow:
        assert uow.idempotency.claim("key-old-0001", "f") is None
    with db.unit_of_work() as uow:
        assert uow.idempotency.purge_older_than(T0) == 0  # created exactly at T0: kept
        assert uow.idempotency.purge_older_than(T0 + timedelta(hours=49)) == 1
    with db.unit_of_work() as uow:
        assert uow.idempotency.claim("key-old-0001", "g") is None, "the key is free again"


def test_the_worker_sweep_purges_keys_and_old_rate_windows(db):
    from dibs.data.rate_limits import MemoryRateLimiter
    from dibs.worker import sweep

    limiter = MemoryRateLimiter()
    limiter.hit("visit:asg_1", 10, T0)
    with db.unit_of_work() as uow:
        uow.idempotency.claim("key-old-0002", "f")
    sweep(db.unit_of_work, limiter, T0 + timedelta(hours=49))
    assert limiter.hits == {}
    with db.unit_of_work() as uow:
        assert uow.idempotency.claim("key-old-0002", "x") is None
