"""The engine: a connection factory that knows where the database is"""

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url


def make_engine(database_url, password=None, pool_size=20):
    url = make_url(database_url)
    if password:
        url = url.set(password=password)
    return create_engine(
        url,
        pool_size=pool_size,
        max_overflow=10,
        pool_pre_ping=True,  # a connection dropped by a database restart is replaced, not reused
        connect_args={"options": "-c timezone=UTC"},
    )


def engine_for(settings, pool_size=20):
    return make_engine(settings.database_url, settings.database_password, pool_size)
