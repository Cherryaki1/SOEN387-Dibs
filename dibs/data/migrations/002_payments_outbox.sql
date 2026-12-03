-- 002: payments, the transactional outbox, and the attendant's RELEASED_UNPAID state.
-- Every change here is expand-safe: new tables, new
-- nullable columns, and a CHECK that only gets looser. Code from migration 001
-- keeps running while this one is applied.

ALTER TABLE assignments DROP CONSTRAINT assignments_status_check;
ALTER TABLE assignments ADD CONSTRAINT assignments_status_check
    CHECK (status IN ('ASSIGNED', 'PAYING', 'PAID', 'EXITED', 'REASSIGNED', 'RELEASED_UNPAID'));

ALTER TABLE assignments ADD COLUMN payment_id TEXT;
ALTER TABLE assignments ADD COLUMN paid_at TIMESTAMPTZ;
ALTER TABLE assignments ADD COLUMN exited_at TIMESTAMPTZ;

CREATE TABLE payments (
    id                   TEXT PRIMARY KEY,
    -- UNIQUE: the database refuses two payments for the same ticket.
    assignment_id        TEXT NOT NULL CONSTRAINT payments_assignment_unique UNIQUE REFERENCES assignments(id),
    amount_cents         INTEGER NOT NULL CONSTRAINT payments_amount_check CHECK (amount_cents >= 0),
    currency             TEXT NOT NULL,
    duration_minutes     INTEGER NOT NULL CONSTRAINT payments_duration_check CHECK (duration_minutes >= 0),
    status               TEXT NOT NULL CONSTRAINT payments_status_check
                         CHECK (status IN ('PENDING', 'OPEN', 'SUCCEEDED', 'PROVIDER_UNAVAILABLE', 'EXPIRED')),
    checkout_attempt     INTEGER NOT NULL DEFAULT 1,
    checkout_session_id  TEXT,
    checkout_url         TEXT,
    paid_at              TIMESTAMPTZ,
    last_checked_at      TIMESTAMPTZ,
    created_at           TIMESTAMPTZ NOT NULL,
    updated_at           TIMESTAMPTZ NOT NULL,
    version              INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX payments_status_updated ON payments (status, updated_at);

-- The outbox: written in the same transaction as the payment, read by the worker.
CREATE TABLE outbox_tasks (
    id               BIGSERIAL PRIMARY KEY,
    kind             TEXT NOT NULL,
    payment_id       TEXT NOT NULL REFERENCES payments(id),
    status           TEXT NOT NULL DEFAULT 'PENDING' CONSTRAINT outbox_status_check
                     CHECK (status IN ('PENDING', 'DONE', 'FAILED')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    locked_until     TIMESTAMPTZ,
    last_error       TEXT,
    correlation_id   TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX outbox_due ON outbox_tasks (status, next_attempt_at);
