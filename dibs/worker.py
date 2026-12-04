"""The background worker:  python -m dibs.worker

It owns every call to the payment provider, so no driver ever waits on Stripe:
  * every second: process due outbox tasks (create checkout pages);
  * every 10 seconds: ask the provider about checkouts whose webhook never came;
  * every 10 minutes: purge idempotency records past their retention (24 h are
    promised; we keep 48 h) and rate-limit windows older than an hour.

Its liveness is a heartbeat file touched on every loop (see docker-compose.yml).
"""

import logging
import signal
import threading
import time
from datetime import timedelta
from pathlib import Path

from . import logs
from .config import Settings
from .data.db import engine_for
from .data.rate_limits import SqlRateLimiter
from .data.sql import SqlUnitOfWork
from .service.payments import PaymentService
from .service.ports import StorageUnavailable
from .service.support import utc_now
from .wiring import gateway_for, service_settings

log = logging.getLogger("dibs.worker")

IDEMPOTENCY_RETENTION = timedelta(hours=48)
RECONCILE_EVERY_SECONDS = 10
SWEEP_EVERY_SECONDS = 600


def heartbeat(path):
    try:
        Path(path).touch()
    except OSError:
        pass


def sweep(uow_factory, rate_limiter, now):
    with uow_factory() as uow:
        keys = uow.idempotency.purge_older_than(now - IDEMPOTENCY_RETENTION)
    windows = rate_limiter.purge_older_than(now - timedelta(hours=1))
    log.info("sweep done", extra={"idempotency_keys_removed": keys, "rate_windows_removed": windows})


def main():
    settings = Settings.from_env().require("stripe_secret_key")
    logs.configure("worker", settings.log_level)
    engine = engine_for(settings, pool_size=2)

    def uow_factory():
        return SqlUnitOfWork(engine)

    payments = PaymentService(uow_factory, gateway_for(settings), service_settings(settings))
    rate_limiter = SqlRateLimiter(engine)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    log.info("worker started", extra={"provider": settings.stripe_api_base})

    next_reconcile = next_sweep = 0.0
    while not stop.is_set():
        heartbeat(settings.worker_heartbeat_file)
        processed = 0
        try:
            processed = payments.run_due_tasks()
            if time.monotonic() >= next_reconcile:
                payments.reconcile()
                next_reconcile = time.monotonic() + RECONCILE_EVERY_SECONDS
            if time.monotonic() >= next_sweep:
                sweep(uow_factory, rate_limiter, utc_now())
                next_sweep = time.monotonic() + SWEEP_EVERY_SECONDS
        except StorageUnavailable as err:
            log.error("database unavailable; worker waiting", extra={"error": str(err)})
            stop.wait(5)
        except Exception:
            log.exception("worker loop failed; continuing")
            stop.wait(2)
        if processed == 0:
            stop.wait(settings.worker_poll_seconds)
    log.info("worker stopped")


if __name__ == "__main__":
    main()
