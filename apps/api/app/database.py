import os
from collections.abc import Generator
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import URL, create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.competition_coordination import enroll_session

_REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
load_dotenv(_REPOSITORY_ROOT / ".env", override=False)


def get_database_url() -> URL:
    configured_url = os.getenv("DATABASE_URL")
    if configured_url:
        url = make_url(configured_url)
        if url.drivername in {"postgres", "postgresql"}:
            url = url.set(drivername="postgresql+psycopg")
        return url

    return URL.create(
        drivername="postgresql+psycopg",
        username=os.getenv("POSTGRES_USER", "fynd"),
        password=os.getenv("POSTGRES_PASSWORD", "fynd_local_dev_password"),
        host=os.getenv("POSTGRES_HOST", "127.0.0.1"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        database=os.getenv("POSTGRES_DB", "fynd"),
    )


DATABASE_URL = get_database_url()
# State the SQLAlchemy QueuePool checkout bound explicitly (its current default).
engine: Engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_timeout=30)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    with SessionLocal() as session:
        yield session


def get_duplicate_review_db() -> Generator[Session, None, None]:
    """Shared by duplicate GET authentication and handler; never a writer Session."""
    from app.duplicate_detection.read_session import duplicate_read_session

    with duplicate_read_session(engine) as session:
        yield session


def get_coordinated_db() -> Generator[Session, None, None]:
    """Opt-in mutation dependency; endpoint owns commit, scope exit closes leftovers.

    Authentication and the endpoint must BOTH depend on this function so FastAPI
    shares its cached Session. Ordinary get_db/read-only requests remain ungated.
    """
    with SessionLocal() as session:
        enroll_session(session)
        yield session


def check_database_connectivity() -> None:
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
