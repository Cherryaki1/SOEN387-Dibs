"""The background worker:  python -m dibs.worker

It owns every call to the payment provider, so no driver ever waits on Stripe:
  * every second: process due outbox tasks (create checkout pages);
  * every 10 seconds: ask the provider about checkouts whose webhook never came.

Its liveness is a heartbeat file touched on every loop (see docker-compose.yml).
"""

import logging
import signal
import threading
import time
from pathlib import Path

from . import logs
from .config import Settings
from .data.db import engine_for
from .data.sql import SqlUnitOfWork
from .service.payments import PaymentService
from .service.ports import StorageUnavailable
from .wiring import gateway_for, service_settings

log = logging.getLogger("dibs.worker")

RECONCILE_EVERY_SECONDS = 10


def heartbeat(path):
    try:
        Path(path).touch()
    except OSError:
        pass


def main():
    settings = Settings.from_env().require("stripe_secret_key")
    logs.configure("worker", settings.log_level)
    engine = engine_for(settings, pool_size=2)

    def uow_factory():
        return SqlUnitOfWork(engine)

    payments = PaymentService(uow_factory, gateway_for(settings), service_settings(settings))

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    log.info("worker started", extra={"provider": settings.stripe_api_base})

    next_reconcile = 0.0
    while not stop.is_set():
        heartbeat(settings.worker_heartbeat_file)
        processed = 0
        try:
            processed = payments.run_due_tasks()
            if time.monotonic() >= next_reconcile:
                payments.reconcile()
                next_reconcile = time.monotonic() + RECONCILE_EVERY_SECONDS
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
