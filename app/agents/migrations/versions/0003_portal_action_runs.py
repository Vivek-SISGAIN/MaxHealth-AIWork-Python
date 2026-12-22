"""Ledger of Broker Portal writes (before/after snapshots, verification, undo) and stale-case watch."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.config import settings

revision = "0003_portal_action_runs"
down_revision = "0002_ai_maf"
branch_labels = None
depends_on = None


def _schema():
    return settings.AGENT_DB_SCHEMA if op.get_bind().dialect.name == "postgresql" else None


def upgrade() -> None:
    schema = _schema()
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    fk_case = f"{schema + '.' if schema else ''}intake_cases.id"
    op.create_table(
        "portal_action_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("case_id", sa.Integer(), sa.ForeignKey(fk_case), nullable=True),
        sa.Column("action_id", sa.String(100), nullable=False),
        sa.Column("channel", sa.String(20), nullable=False, server_default="ask_max"),
        sa.Column("actor", sa.String(255), nullable=False, server_default="agent"),
        sa.Column("portal_numeric_id", sa.String(40)),
        sa.Column("portal_display_id", sa.String(100)),
        sa.Column("slots", json_type),
        sa.Column("status", sa.String(20), nullable=False, server_default="executed"),
        sa.Column("error", sa.Text()),
        sa.Column("summary", sa.Text()),
        sa.Column("before", json_type),
        sa.Column("after", json_type),
        sa.Column("verification", json_type),
        sa.Column("new_version", json_type),
        sa.Column("undo", json_type),
        sa.Column("undo_of_run_id", sa.Integer()),
        sa.Column("undone_at", sa.DateTime(timezone=True)),
        sa.Column("undone_by", sa.String(255)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        schema=schema,
    )
    for col in ("case_id", "action_id", "portal_numeric_id", "status", "undo_of_run_id", "created_at"):
        op.create_index(f"ix_portal_action_runs_{col}", "portal_action_runs", [col], schema=schema)


def downgrade() -> None:
    schema = _schema()
    for col in ("created_at", "undo_of_run_id", "status", "portal_numeric_id", "action_id", "case_id"):
        op.drop_index(f"ix_portal_action_runs_{col}", table_name="portal_action_runs", schema=schema)
    op.drop_table("portal_action_runs", schema=schema)
