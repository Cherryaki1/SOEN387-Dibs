"""The migration runner: versioned, ordered, recorded.

A schema_version table remembers what has been applied; each numbered .sql file
in migrations/ is applied once, inside one transaction, so a migration lands
completely or not at all. Every environment reaches the same schema by the same
path, no hand-run ALTERs.

Run:  python -m dibs.data.migrate
"""

import logging
import re
from pathlib import Path

from sqlalchemy import text

log = logging.getLogger("dibs.migrate")

MIGRATIONS = Path(__file__).with_name("migrations")


def statements(sql):
    """Split a migration file into statements. Comments are removed first; our
    migrations never put ';' or '--' inside a string literal."""
    body = re.sub(r"--[^\n]*", "", sql)
    return [s.strip() for s in body.split(";") if s.strip()]


def pending(applied):
    files = []
    for path in sorted(MIGRATIONS.glob("*.sql")):
        match = re.match(r"^(\d+)_", path.name)
        if match and int(match.group(1)) not in applied:
            files.append((int(match.group(1)), path))
    return files


def migrate(engine):
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_version ("
            " version INTEGER PRIMARY KEY,"
            " name TEXT NOT NULL,"
            " applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
        applied = {row[0] for row in conn.execute(text("SELECT version FROM schema_version"))}

    for version, path in pending(applied):
        with engine.begin() as conn:  # one migration, one transaction
            for statement in statements(path.read_text(encoding="utf-8")):
                conn.exec_driver_sql(statement)
            conn.execute(text("INSERT INTO schema_version (version, name) VALUES (:v, :n)"),
                         {"v": version, "n": path.name})
        log.info("migration applied", extra={"version": version, "file": path.name})
    return current_version(engine)


def current_version(engine):
    with engine.connect() as conn:
        return conn.execute(text("SELECT coalesce(max(version), 0) FROM schema_version")).scalar_one()


def latest_available():
    return max(int(re.match(r"^(\d+)_", p.name).group(1)) for p in MIGRATIONS.glob("*.sql"))


if __name__ == "__main__":
    from .. import logs
    from ..config import Settings
    from .db import engine_for

    settings = Settings.from_env()
    logs.configure("migrate", settings.log_level)
    version = migrate(engine_for(settings, pool_size=1))
    log.info("schema is up to date", extra={"version": version})
