from collections.abc import Generator
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from job_hunter.config import get_settings


class Base(DeclarativeBase):
    pass


def build_engine(url: str | None = None) -> Engine:
    resolved_url = url or get_settings().database_url
    connect_args = (
        {"check_same_thread": False, "timeout": 30} if resolved_url.startswith("sqlite") else {}
    )
    engine = create_engine(resolved_url, connect_args=connect_args, pool_pre_ping=True)
    if resolved_url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _enable_sqlite_safety(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.close()

    return engine


engine = build_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


def init_db() -> None:
    from job_hunter import models  # noqa: F401

    settings = get_settings()
    if engine.url.database and engine.url.database != ":memory:":
        Path(engine.url.database).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    Base.metadata.create_all(bind=engine)
    if engine.url.database and engine.url.database != ":memory:":
        try:
            Path(engine.url.database).chmod(0o600)
        except OSError:
            pass
    settings.private_data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)


def get_session() -> Generator[Session, None, None]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
