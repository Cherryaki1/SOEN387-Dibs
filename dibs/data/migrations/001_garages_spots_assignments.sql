-- 001: garages, spots, assignments, and idempotency records.
-- Applied once, in one transaction, by dibs/data/migrate.py.

CREATE TABLE garages (
    id                     TEXT PRIMARY KEY,
    name                   TEXT NOT NULL,
    currency               TEXT NOT NULL DEFAULT 'cad',
    rate_per_15min_cents   INTEGER NOT NULL CONSTRAINT garages_rate_check CHECK (rate_per_15min_cents >= 0),
    daily_max_cents        INTEGER NOT NULL CONSTRAINT garages_daily_max_check CHECK (daily_max_cents >= 0),
    reassign_credit_cents  INTEGER NOT NULL DEFAULT 0 CONSTRAINT garages_credit_check CHECK (reassign_credit_cents >= 0),
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE spots (
    id          TEXT PRIMARY KEY,                -- opaque and permanent
    garage_id   TEXT NOT NULL REFERENCES garages(id),
    label       TEXT NOT NULL,                   -- what drivers see; may change
    level       INTEGER NOT NULL,
    zone        TEXT NOT NULL,
    rank        INTEGER NOT NULL,                -- lower is better
    accessible  BOOLEAN NOT NULL DEFAULT false,
    ev_charger  BOOLEAN NOT NULL DEFAULT false,
    in_service  BOOLEAN NOT NULL DEFAULT true,
    held_by     TEXT CONSTRAINT spots_held_by_unique UNIQUE,  -- one assignment holds at most one spot
    CONSTRAINT spots_label_unique UNIQUE (garage_id, label)
);

CREATE INDEX spots_garage_rank ON spots (garage_id, rank);

CREATE TABLE assignments (
    id                TEXT PRIMARY KEY,
    garage_id         TEXT NOT NULL REFERENCES garages(id),
    spot_id           TEXT NOT NULL REFERENCES spots(id),
    visit_id          TEXT NOT NULL,
    status            TEXT NOT NULL CONSTRAINT assignments_status_check
                      CHECK (status IN ('ASSIGNED', 'PAYING', 'PAID', 'EXITED', 'REASSIGNED')),
    needs_accessible  BOOLEAN NOT NULL,
    needs_ev_charger  BOOLEAN NOT NULL,
    entered_at        TIMESTAMPTZ NOT NULL,
    credit_cents      INTEGER NOT NULL DEFAULT 0 CONSTRAINT assignments_credit_check CHECK (credit_cents >= 0),
    reassign_count    INTEGER NOT NULL DEFAULT 0 CONSTRAINT assignments_reassign_check CHECK (reassign_count >= 0),
    replaces          TEXT REFERENCES assignments(id),
    replaced_by       TEXT REFERENCES assignments(id),
    ended_at          TIMESTAMPTZ,
    -- The safety net behind the lock: while an assignment holds its
    -- spot, active_spot_id = spot_id, and UNIQUE means the database itself
    -- refuses two active assignments on the same spot, even if the code has a bug.
    active_spot_id    TEXT CONSTRAINT assignments_active_spot_unique UNIQUE,
    version           INTEGER NOT NULL DEFAULT 0,   -- optimistic concurrency
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT assignments_active_spot_matches CHECK (active_spot_id IS NULL OR active_spot_id = spot_id),
    CONSTRAINT assignments_active_iff_holding CHECK (
        (status IN ('ASSIGNED', 'PAYING', 'PAID')) = (active_spot_id IS NOT NULL))
);

CREATE INDEX assignments_garage_status ON assignments (garage_id, status);
CREATE INDEX assignments_visit ON assignments (visit_id);

ALTER TABLE spots ADD CONSTRAINT spots_held_by_fk FOREIGN KEY (held_by) REFERENCES assignments(id);

-- The idempotency record, made durable, shared and race-safe.
CREATE TABLE idempotency_keys (
    key          TEXT PRIMARY KEY,
    fingerprint  TEXT NOT NULL,
    outcome      TEXT,            -- the stored Outcome; set before the claiming transaction commits
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idempotency_keys_created ON idempotency_keys (created_at);
