"""Frontline intake agent tables

Revision ID: 0001_intake_agent
Revises:
Create Date: 2026-11-04
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.config import settings

revision = "0001_intake_agent"
down_revision = None
branch_labels = None
depends_on = None

JSON_T = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _schema():
    return settings.AGENT_DB_SCHEMA if op.get_bind().dialect.name == "postgresql" else None


def _fk(schema, table):
    return f"{schema}.{table}.id" if schema else f"{table}.id"


def _ts(name, **kw):
    return sa.Column(name, sa.DateTime(timezone=True), **kw)


def upgrade() -> None:
    s = _schema()

    op.create_table(
        "intake_cases",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("case_ref", sa.String(20), unique=True),
        sa.Column("portal_case_id", sa.String(100)),
        sa.Column("channel", sa.String(20), nullable=False),
        sa.Column("status", sa.String(40), nullable=False),
        sa.Column("broker_email", sa.String(255)),
        sa.Column("broker_name", sa.String(255)),
        sa.Column("broker_id", sa.String(100)),
        sa.Column("client_name", sa.String(255)),
        sa.Column("client_email", sa.String(255)),
        sa.Column("plan_requested", sa.Text),
        sa.Column("emirate", sa.String(50)),
        sa.Column("source_conversation_id", sa.String(255)),
        sa.Column("details", JSON_T),
        _ts("created_at", server_default=sa.func.now()),
        _ts("updated_at", server_default=sa.func.now()),
        _ts("last_activity_at", server_default=sa.func.now()),
        schema=s,
    )
    for col in ("case_ref", "portal_case_id", "status", "broker_email", "source_conversation_id"):
        op.create_index(f"ix_intake_cases_{col}", "intake_cases", [col], schema=s)

    op.create_table(
        "intake_members",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("case_id", sa.Integer, sa.ForeignKey(_fk(s, "intake_cases"), ondelete="CASCADE"), nullable=False),
        sa.Column("full_name", sa.String(255)),
        sa.Column("dob", sa.Date),
        sa.Column("gender", sa.String(20)),
        sa.Column("relation", sa.String(50)),
        sa.Column("nationality", sa.String(100)),
        sa.Column("emirate", sa.String(50)),
        sa.Column("category", sa.String(50)),
        sa.Column("extra", JSON_T),
        sa.Column("source", sa.String(30)),
        sa.Column("confidence", sa.Float),
        schema=s,
    )
    op.create_index("ix_intake_members_case_id", "intake_members", ["case_id"], schema=s)

    op.create_table(
        "inbound_messages",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("channel", sa.String(20), nullable=False),
        sa.Column("internet_message_id", sa.String(500), nullable=False, unique=True),
        sa.Column("graph_message_id", sa.String(500)),
        sa.Column("conversation_id", sa.String(500)),
        sa.Column("in_reply_to", sa.String(500)),
        sa.Column("references_header", sa.Text),
        sa.Column("sender_email", sa.String(255)),
        sa.Column("sender_name", sa.String(255)),
        sa.Column("subject", sa.Text),
        sa.Column("normalized_subject", sa.String(500)),
        sa.Column("body_text", sa.Text),
        _ts("received_at"),
        sa.Column("classification", sa.String(30)),
        sa.Column("classification_confidence", sa.Float),
        sa.Column("classification_reason", sa.Text),
        sa.Column("match_method", sa.String(40)),
        sa.Column("case_id", sa.Integer, sa.ForeignKey(_fk(s, "intake_cases"))),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("error", sa.Text),
        _ts("created_at", server_default=sa.func.now()),
        schema=s,
    )
    for col in ("conversation_id", "sender_email", "normalized_subject", "case_id"):
        op.create_index(f"ix_inbound_messages_{col}", "inbound_messages", [col], schema=s)

    op.create_table(
        "intake_attachments",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("case_id", sa.Integer, sa.ForeignKey(_fk(s, "intake_cases"))),
        sa.Column("message_id", sa.Integer, sa.ForeignKey(_fk(s, "inbound_messages"))),
        sa.Column("filename", sa.String(500)),
        sa.Column("content_type", sa.String(200)),
        sa.Column("size_bytes", sa.Integer),
        sa.Column("sha256", sa.String(64)),
        sa.Column("storage_path", sa.Text),
        sa.Column("doc_type", sa.String(30)),
        sa.Column("doc_type_confidence", sa.Float),
        sa.Column("extraction_status", sa.String(30)),
        _ts("created_at", server_default=sa.func.now()),
        schema=s,
    )
    for col in ("case_id", "message_id", "sha256"):
        op.create_index(f"ix_intake_attachments_{col}", "intake_attachments", [col], schema=s)

    op.create_table(
        "census_fingerprints",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("case_id", sa.Integer, sa.ForeignKey(_fk(s, "intake_cases"), ondelete="CASCADE"), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("member_keys", JSON_T),
        sa.Column("member_count", sa.Integer),
        sa.Column("sender_email", sa.String(255)),
        _ts("created_at", server_default=sa.func.now()),
        schema=s,
    )
    op.create_index("ix_census_fingerprints_case_id", "census_fingerprints", ["case_id"], schema=s)
    op.create_index("ix_census_fingerprints_fingerprint", "census_fingerprints", ["fingerprint"], schema=s)

    op.create_table(
        "extraction_results",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("case_id", sa.Integer, sa.ForeignKey(_fk(s, "intake_cases"), ondelete="CASCADE")),
        sa.Column("attachment_id", sa.Integer, sa.ForeignKey(_fk(s, "intake_attachments"))),
        sa.Column("doc_type", sa.String(30)),
        sa.Column("field_path", sa.String(255), nullable=False),
        sa.Column("value", JSON_T),
        sa.Column("confidence", sa.Float),
        sa.Column("needs_review", sa.Boolean),
        sa.Column("corrected_value", JSON_T),
        sa.Column("corrected_by", sa.String(255)),
        _ts("corrected_at"),
        _ts("created_at", server_default=sa.func.now()),
        schema=s,
    )
    op.create_index("ix_extraction_results_case_id", "extraction_results", ["case_id"], schema=s)
    op.create_index("ix_extraction_results_attachment_id", "extraction_results", ["attachment_id"], schema=s)

    op.create_table(
        "outbound_requests",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("case_id", sa.Integer, sa.ForeignKey(_fk(s, "intake_cases"), ondelete="CASCADE")),
        sa.Column("channel", sa.String(20), nullable=False),
        sa.Column("request_type", sa.String(30), nullable=False),
        sa.Column("items", JSON_T),
        sa.Column("to_email", sa.String(255)),
        sa.Column("subject", sa.Text),
        sa.Column("body", sa.Text),
        sa.Column("reply_to_graph_message_id", sa.String(500)),
        sa.Column("status", sa.String(20), nullable=False),
        _ts("sent_at"),
        sa.Column("reminder_count", sa.Integer),
        _ts("next_reminder_at"),
        sa.Column("error", sa.Text),
        _ts("created_at", server_default=sa.func.now()),
        schema=s,
    )
    op.create_index("ix_outbound_requests_case_id", "outbound_requests", ["case_id"], schema=s)
    op.create_index("ix_outbound_requests_next_reminder_at", "outbound_requests", ["next_reminder_at"], schema=s)

    op.create_table(
        "review_items",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("case_id", sa.Integer, sa.ForeignKey(_fk(s, "intake_cases"))),
        sa.Column("message_id", sa.Integer, sa.ForeignKey(_fk(s, "inbound_messages"))),
        sa.Column("reason", sa.String(50), nullable=False),
        sa.Column("summary", sa.Text),
        sa.Column("payload", JSON_T),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("resolution", JSON_T),
        sa.Column("resolved_by", sa.String(255)),
        _ts("resolved_at"),
        _ts("created_at", server_default=sa.func.now()),
        schema=s,
    )
    for col in ("case_id", "message_id", "reason", "status"):
        op.create_index(f"ix_review_items_{col}", "review_items", [col], schema=s)

    op.create_table(
        "agent_settings",
        sa.Column("key", sa.String(100), primary_key=True),
        sa.Column("value", JSON_T),
        sa.Column("updated_by", sa.String(255)),
        _ts("updated_at", server_default=sa.func.now()),
        schema=s,
    )

    op.create_table(
        "audit_log",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("case_id", sa.Integer),
        sa.Column("entity_type", sa.String(50), nullable=False),
        sa.Column("entity_id", sa.String(100)),
        sa.Column("action", sa.String(100), nullable=False),
        sa.Column("actor", sa.String(255), nullable=False),
        sa.Column("details", JSON_T),
        _ts("created_at", server_default=sa.func.now()),
        schema=s,
    )
    op.create_index("ix_audit_log_case_id", "audit_log", ["case_id"], schema=s)
    op.create_index("ix_audit_log_created_at", "audit_log", ["created_at"], schema=s)

    op.create_table(
        "jobs",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("job_type", sa.String(50), nullable=False),
        sa.Column("payload", JSON_T),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer, nullable=False, server_default="5"),
        _ts("run_after", server_default=sa.func.now()),
        _ts("locked_at"),
        sa.Column("locked_by", sa.String(100)),
        sa.Column("last_error", sa.Text),
        sa.Column("dedupe_key", sa.String(500)),
        _ts("created_at", server_default=sa.func.now()),
        _ts("finished_at"),
        sa.UniqueConstraint("dedupe_key", name="uq_jobs_dedupe_key"),
        schema=s,
    )
    for col in ("job_type", "status", "run_after"):
        op.create_index(f"ix_jobs_{col}", "jobs", [col], schema=s)


def downgrade() -> None:
    s = _schema()
    for table in (
        "jobs",
        "audit_log",
        "agent_settings",
        "review_items",
        "outbound_requests",
        "extraction_results",
        "census_fingerprints",
        "intake_attachments",
        "inbound_messages",
        "intake_members",
        "intake_cases",
    ):
        op.drop_table(table, schema=s)
