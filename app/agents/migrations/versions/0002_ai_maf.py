"""Add ai_maf table for client Medical Application Form payloads."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.config import settings

revision = "0002_ai_maf"
down_revision = "0001_intake_agent"
branch_labels = None
depends_on = None


def _schema():
    return settings.AGENT_DB_SCHEMA if op.get_bind().dialect.name == "postgresql" else None


def upgrade() -> None:
    schema = _schema()
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    op.create_table(
        "ai_maf",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("case_id", sa.Integer(), sa.ForeignKey(f"{schema + '.' if schema else ''}intake_cases.id", ondelete="CASCADE"), nullable=False),
        sa.Column("case_ref", sa.String(20)),
        sa.Column("message_id", sa.Integer(), sa.ForeignKey(f"{schema + '.' if schema else ''}inbound_messages.id")),
        sa.Column("attachment_id", sa.Integer(), sa.ForeignKey(f"{schema + '.' if schema else ''}intake_attachments.id")),
        sa.Column("source", sa.String(30), nullable=False, server_default="attachment"),
        sa.Column("status", sa.String(30), nullable=False, server_default="received"),
        sa.Column("overall_confidence", sa.Float()),
        sa.Column("data", json_type),
        sa.Column("raw_text", sa.Text()),
        sa.Column("context", json_type),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        schema=schema,
    )
    op.create_index("ix_ai_maf_case_id", "ai_maf", ["case_id"], schema=schema)
    op.create_index("ix_ai_maf_case_ref", "ai_maf", ["case_ref"], schema=schema)
    op.create_index("ix_ai_maf_message_id", "ai_maf", ["message_id"], schema=schema)


def downgrade() -> None:
    schema = _schema()
    op.drop_index("ix_ai_maf_message_id", table_name="ai_maf", schema=schema)
    op.drop_index("ix_ai_maf_case_ref", table_name="ai_maf", schema=schema)
    op.drop_index("ix_ai_maf_case_id", table_name="ai_maf", schema=schema)
    op.drop_table("ai_maf", schema=schema)
