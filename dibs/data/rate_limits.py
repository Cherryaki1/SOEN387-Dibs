"""Fixed-window rate limiting, stored in PostgreSQL so every API instance shares
the count (a dict in one process would not).

Built only from atomic single statements, so concurrent requests cannot overshoot:
  1. UPDATE ... SET hits = hits + 1 WHERE ... AND hits < :limit   (conditional UPDATE)
     1 row: allowed. 0 rows: either the window row does not exist yet, or the limit is reached.
  2. INSERT ... ON CONFLICT DO NOTHING   (first hit of the window)
     1 row: allowed. 0 rows: the row exists, so step 1 failed because of the limit.
"""

import threading
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from ..service.ports import StorageUnavailable


@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int


class SqlRateLimiter:
    def __init__(self, engine, window_seconds=60):
        self.engine = engine
        self.window = timedelta(seconds=window_seconds)

    def _window_start(self, now):
        seconds = int(self.window.total_seconds())
        return now - timedelta(seconds=int(now.timestamp()) % seconds, microseconds=now.microsecond)

    def hit(self, bucket, limit, now):
        start = self._window_start(now)
        retry_after = max(1, int((start + self.window - now).total_seconds()) + 1)
        params = {"b": bucket, "w": start, "limit": limit}
        try:
            with self.engine.begin() as conn:
                for _ in range(2):  # at most one race with a concurrent first hit
                    updated = conn.execute(text(
                        "UPDATE rate_limit_windows SET hits = hits + 1 "
                        "WHERE bucket = :b AND window_start = :w AND hits < :limit"), params).rowcount
                    if updated == 1:
                        hits = conn.execute(text(
                            "SELECT hits FROM rate_limit_windows WHERE bucket = :b AND window_start = :w"),
                            params).scalar_one()
                        return RateDecision(True, limit, max(0, limit - hits), retry_after)
                    inserted = conn.execute(text(
                        "INSERT INTO rate_limit_windows (bucket, window_start, hits) VALUES (:b, :w, 1) "
                        "ON CONFLICT (bucket, window_start) DO NOTHING"), params).rowcount
                    if inserted == 1:
                        return RateDecision(True, limit, limit - 1, retry_after)
                    full = conn.execute(text(
                        "SELECT hits >= :limit FROM rate_limit_windows WHERE bucket = :b AND window_start = :w"),
                        params).scalar()
                    if full:
                        return RateDecision(False, limit, 0, retry_after)
                return RateDecision(False, limit, 0, retry_after)
        except DBAPIError as err:
            raise StorageUnavailable(str(err.orig)) from err

    def purge_older_than(self, cutoff):
        with self.engine.begin() as conn:
            return conn.execute(text("DELETE FROM rate_limit_windows WHERE window_start < :c"),
                                {"c": cutoff}).rowcount


class NoRateLimiter:
    """For tests and for callers that are not rate limited."""

    def hit(self, bucket, limit, now):
        return RateDecision(True, limit, limit, 0)


class MemoryRateLimiter(SqlRateLimiter):
    """The test double: the same fixed windows and decisions, counted in a dict."""

    def __init__(self, window_seconds=60):
        self.window = timedelta(seconds=window_seconds)
        self.hits = {}
        self.lock = threading.Lock()

    def hit(self, bucket, limit, now):
        start = self._window_start(now)
        retry_after = max(1, int((start + self.window - now).total_seconds()) + 1)
        with self.lock:
            hits = self.hits.get((bucket, start), 0)
            if hits >= limit:
                return RateDecision(False, limit, 0, retry_after)
            self.hits[(bucket, start)] = hits + 1
            return RateDecision(True, limit, limit - hits - 1, retry_after)

    def purge_older_than(self, cutoff):
        with self.lock:
            old = [k for k in self.hits if k[1] < cutoff]
            for k in old:
                del self.hits[k]
            return len(old)
