"""Request-owned coherent review reads, independent of the writer gate."""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session


@contextmanager
def duplicate_read_session(engine: Engine) -> Iterator[Session]:
    """Set PostgreSQL transaction characteristics before auth or domain statements.

    This owns only its newly checked-out connection. SQLAlchemy resets isolation
    and PostgreSQL read-only characteristics on pool return. Nothing is committed.
    """
    if engine.dialect.name != "postgresql":
        raise RuntimeError("duplicate_review_requires_postgresql")
    with engine.connect() as connection:
        connection = connection.execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        )
        transaction = connection.begin()
        try:
            with Session(bind=connection, autoflush=False) as session:
                yield session
        finally:
            # Session closes first; the owner then ends its physical snapshot.
            if transaction.is_active:
                transaction.rollback()
