"""
Postgres connection for agent-owned tables.

Agent tables live in their own schema (settings.AGENT_DB_SCHEMA, default "ai_agent") so they
can sit inside the unified MaxHealth Postgres without clashing with CRM / Broker Portal tables.
Tables are created by Alembic (app/agents/migrations), never by create_all at app start.
"""
from contextlib import contextmanager
from typing import Iterator, Optional

from sqlalchemy import MetaData, create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from app.config import settings

# Models are declared against this logical schema name; the engine maps it to the real schema
# (or to no schema for SQLite in tests) through schema_translate_map.
LOGICAL_SCHEMA = "ai_agent"

AgentBase = declarative_base(metadata=MetaData(schema=LOGICAL_SCHEMA))

_engine: Optional[Engine] = None
_SessionLocal: Optional[sessionmaker] = None


class AgentDatabaseNotConfigured(RuntimeError):
    pass


def _schema_translate_map(url: str) -> dict:
    if url.startswith("sqlite"):
        return {LOGICAL_SCHEMA: None}
    return {LOGICAL_SCHEMA: settings.AGENT_DB_SCHEMA}


def build_engine(url: str) -> Engine:
    if not url.startswith("sqlite"):
        engine = create_engine(url, pool_pre_ping=True)
        return engine.execution_options(schema_translate_map=_schema_translate_map(url))

    engine = create_engine(url, connect_args={"check_same_thread": False})

    # pysqlite needs explicit BEGIN for SAVEPOINT (used by queue.enqueue) to behave like Postgres.
    @event.listens_for(engine, "connect")
    def _sqlite_connect(dbapi_connection, _record):
        dbapi_connection.isolation_level = None

    @event.listens_for(engine, "begin")
    def _sqlite_begin(conn):
        conn.exec_driver_sql("BEGIN")

    return engine.execution_options(schema_translate_map=_schema_translate_map(url))


def configure(url: Optional[str] = None) -> Engine:
    """Create (or replace) the agent engine. Tests call this with a SQLite URL."""
    global _engine, _SessionLocal
    url = url or settings.agent_db_url
    if not url:
        raise AgentDatabaseNotConfigured(
            "Agent database is not configured. Set AGENT_DB_URL (or PG_HOST/PG_NAME/PG_USER/PG_PASSWORD)."
        )
    if url.startswith("sqlite:///"):
        import os

        folder = os.path.dirname(url[len("sqlite:///"):])
        if folder:
            os.makedirs(folder, exist_ok=True)
    _engine = build_engine(url)
    if url.startswith("sqlite"):
        # Local development database: there is no Alembic run for SQLite, so create the tables here.
        import app.agents.models  # noqa: F401

        AgentBase.metadata.create_all(_engine)
    _SessionLocal = sessionmaker(bind=_engine, autocommit=False, autoflush=True, expire_on_commit=False)
    return _engine


def get_engine() -> Engine:
    if _engine is None:
        configure()
    return _engine


def _session_factory() -> sessionmaker:
    if _SessionLocal is None:
        configure()
    return _SessionLocal


@contextmanager
def agent_session() -> Iterator[Session]:
    """Transactional session for workers and services: commits on success, rolls back on error."""
    session = _session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_agent_db() -> Iterator[Session]:
    """FastAPI dependency."""
    session = _session_factory()()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
