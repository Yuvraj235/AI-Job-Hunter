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
            # Commits are durable before they return, including across power loss. The email
            # hand-off record is committed before Gmail is called and must survive a crash.
            cursor.execute("PRAGMA synchronous=FULL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.close()

    return engine


engine = build_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


#: The Alembic revision this code needs (tests assert it equals the migrations' head).
SCHEMA_HEAD = "20261214_08"


class SchemaMismatch(RuntimeError):
    """The database is managed by Alembic but not at the revision this code needs."""


def schema_revision(bind: Engine | None = None) -> tuple[bool, str | None, bool]:
    """``(managed, current_revision, empty)`` for the database."""
    from sqlalchemy import inspect, text

    bind = bind or engine
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())
    if "alembic_version" not in tables:
        return False, None, not tables
    with bind.connect() as connection:
        rows = [row[0] for row in connection.execute(text("SELECT version_num FROM alembic_version"))]
    return True, (rows[0] if len(rows) == 1 else ",".join(rows) or None), False


def require_current_schema(bind: Engine | None = None) -> None:
    """Refuse to run against an Alembic-managed database at another revision.

    The API no longer migrates or creates tables behind Alembic's back: deploying new code on
    an old schema stops with this message instead of half-working (see docs/DEPLOYMENT.md).
    """
    managed, current, _empty = schema_revision(bind)
    if managed and current != SCHEMA_HEAD:
        raise SchemaMismatch(
            f"The database schema is at revision {current or 'none'} but this code needs {SCHEMA_HEAD}. "
            "Back up the database, then run `alembic upgrade head` (docs/DEPLOYMENT.md). Nothing was changed."
        )


def init_db() -> None:
    """Prepare the database without ever migrating it implicitly.

    * Alembic-managed database: must already be at :data:`SCHEMA_HEAD`, else
      :class:`SchemaMismatch` (fail closed; nothing is created or altered).
    * Empty database (first run): the current schema is created and stamped at the head.
    * Legacy unmanaged database (created before migrations existed): missing tables are created
      as before; run ``alembic stamp`` once it is backed up (docs/DEPLOYMENT.md).
    """
    from sqlalchemy import text

    from job_hunter import models  # noqa: F401

    settings = get_settings()
    if engine.url.database and engine.url.database != ":memory:":
        Path(engine.url.database).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    managed, _current, empty = schema_revision()
    if managed:
        require_current_schema()
    else:
        Base.metadata.create_all(bind=engine)
        if empty:
            with engine.begin() as connection:
                connection.execute(text("CREATE TABLE IF NOT EXISTS alembic_version "
                                        "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"))
                connection.execute(text("INSERT INTO alembic_version (version_num) VALUES (:head)"),
                                   {"head": SCHEMA_HEAD})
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
