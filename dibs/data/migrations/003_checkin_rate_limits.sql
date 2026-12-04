-- 003: check-in (the v1.1 contract change) and rate-limit windows.
-- Expand-safe: one nullable column and one new table.

ALTER TABLE assignments ADD COLUMN checked_in_at TIMESTAMPTZ;

-- Fixed one-minute windows, one row per caller per window: the rate limiter
-- (added with the stability measure) counts hits with single atomic statements.
CREATE TABLE rate_limit_windows (
    bucket        TEXT NOT NULL,
    window_start  TIMESTAMPTZ NOT NULL,
    hits          INTEGER NOT NULL,
    PRIMARY KEY (bucket, window_start)
);
