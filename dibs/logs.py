"""One JSON object per line, each carrying the correlation id.

The id arrives as the request's X-Request-Id or is generated, goes back to the
caller in the response, and is on every log line the request writes - so one
grep finds everything a request did. It is also stored with every outbox task
and restored by the worker, so one grep follows a payment from the driver's tap,
through the worker, to the provider and back.
"""

import contextlib
import contextvars
import json
import logging
import sys
from datetime import datetime, timezone

_correlation_id = contextvars.ContextVar("correlation_id", default=None)

# Attributes every LogRecord has, anything else was passed with extra={...}.
_STANDARD = set(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime", "taskName"}


def current_correlation_id():
    return _correlation_id.get()


def set_correlation_id(value):
    return _correlation_id.set(value)


def reset_correlation_id(token):
    _correlation_id.reset(token)


@contextlib.contextmanager
def correlation(value):
    """Run a block under `value` as the correlation id (the worker, per task)."""
    token = _correlation_id.set(value)
    try:
        yield
    finally:
        _correlation_id.reset(token)


class JsonFormatter(logging.Formatter):
    def __init__(self, service):
        super().__init__()
        self.service = service

    def format(self, record):
        entry = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "service": self.service,
            "logger": record.name,
            "msg": record.getMessage(),
            "requestId": _correlation_id.get(),
        }
        for key, value in vars(record).items():
            if key not in _STANDARD and not key.startswith("_"):
                entry[key] = value
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure(service, level="INFO"):
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
