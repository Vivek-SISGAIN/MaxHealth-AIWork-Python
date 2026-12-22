from logging.config import fileConfig

from alembic import context
from sqlalchemy import text

from app.agents import models  # noqa: F401  (registers tables on AgentBase.metadata)
from app.agents.db import AgentBase, build_engine
from app.config import settings

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = AgentBase.metadata
SCHEMA = settings.AGENT_DB_SCHEMA


def _url() -> str:
    url = settings.agent_db_url
    if not url:
        raise RuntimeError("Set AGENT_DB_URL (or PG_*) before running agent migrations.")
    return url


def run_migrations_offline() -> None:
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        include_schemas=True,
        version_table="agent_alembic_version",
        version_table_schema=SCHEMA,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = build_engine(_url())
    with engine.connect() as connection:
        if connection.dialect.name == "postgresql":
            connection.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{SCHEMA}"'))
            connection.commit()
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_schemas=True,
            version_table="agent_alembic_version",
            version_table_schema=SCHEMA if connection.dialect.name == "postgresql" else None,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
