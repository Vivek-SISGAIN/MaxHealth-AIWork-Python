"""
Agent-owned tables for the Frontline Intake Agent.

Status and type columns are plain strings (see the *Status classes) rather than DB enums, so new
states can be added without a migration while the business rules are still settling.
"""
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.agents.db import AgentBase

JsonType = JSON().with_variant(JSONB(), "postgresql")


class CaseStatus:
    ENQUIRY = "enquiry"  # conversation started, not enough details for a quotation yet
    RECEIVED = "received"
    AWAITING_INFO = "awaiting_info"
    READY_FOR_MAF = "ready_for_maf"
    MAF_SENT = "maf_sent"
    MAF_RECEIVED = "maf_received"
    READY_FOR_UNDERWRITING = "ready_for_underwriting"
    ON_HOLD = "on_hold"  # duplicate / human review pending
    CLOSED = "closed"
    CONFIRMED = "confirmed"  # the client accepted and the case was confirmed on the Broker Portal

    OPEN = (ENQUIRY, RECEIVED, AWAITING_INFO, READY_FOR_MAF, MAF_SENT, MAF_RECEIVED, READY_FOR_UNDERWRITING, ON_HOLD)


class Channel:
    EMAIL = "email"
    PORTAL = "portal"


class MessageStatus:
    RECEIVED = "received"
    PROCESSED = "processed"
    IGNORED = "ignored"
    IN_REVIEW = "in_review"
    FAILED = "failed"


class EmailClassification:
    NEW_CASE = "new_case"
    FOLLOW_UP = "follow_up"
    QUERY = "query"
    ENQUIRY = "enquiry"  # greeting, vague message or interest without details: answered conversationally
    UNRELATED = "unrelated"

    ALL = (NEW_CASE, FOLLOW_UP, QUERY, ENQUIRY, UNRELATED)


class DocType:
    COVER_SHEET = "cover_sheet"  # broker cover sheet / client coverage details (members + policy start date)
    CENSUS = "census"
    MAF = "maf"
    TOB = "tob"
    MEDICAL_REPORT = "medical_report"
    ID_DOCUMENT = "id_document"  # passport / Emirates ID / residence visa
    KYC = "kyc"  # Know Your Customer form (individual / company)
    OFFER_LETTER = "offer_letter"  # quotation offer letter PDF generated on the Broker Portal
    # Documents the Broker Portal's Confirm form asks for (see app/agents/intake/confirmation.py).
    SIGNED_QUOTE = "signed_quote"  # our offer letter, signed / stamped by the client
    SIGNED_TOB = "signed_tob"  # Table of Benefits signed / stamped by the client
    TRADE_LICENSE = "trade_license"
    ESTABLISHMENT_CARD = "establishment_card"
    VAT_CERTIFICATE = "vat_certificate"
    CONFIRMATION_TYPES = (SIGNED_QUOTE, SIGNED_TOB, TRADE_LICENSE, ESTABLISHMENT_CARD, VAT_CERTIFICATE)
    OTHER = "other"


class RequestType:
    MISSING_INFO = "missing_info"
    MAF_LINK = "maf_link"
    CONVERSATION = "conversation"  # free reply written by the assistant; no reminders
    MANUAL_INTERVENTION = "manual_intervention"  # critical case handed to a broker / underwriter; no reminders
    OFFER_LETTER = "offer_letter"  # quotation offer PDF emailed to the client; no reminders
    MAF_RECEIVED_ACK = "maf_received_ack"  # confirm we saved an attached/filled MAF; no reminders

    CONFIRMATION_DOCS = "confirmation_docs"  # documents needed to confirm an Emailed case; reminders until complete
    CASE_CONFIRMED = "case_confirmed"  # the case was confirmed on the portal; no reminders

    TRACKED = (MISSING_INFO, MAF_LINK, CONFIRMATION_DOCS)


class RequestStatus:
    PENDING_REVIEW = "pending_review"  # shadow mode: drafted, waiting for a human to approve
    QUEUED = "queued"
    SENT = "sent"
    FAILED = "failed"
    FULFILLED = "fulfilled"
    CANCELLED = "cancelled"


class ReviewReason:
    LOW_CONFIDENCE_CLASSIFICATION = "low_confidence_classification"
    LOW_CONFIDENCE_EXTRACTION = "low_confidence_extraction"
    DUPLICATE_CENSUS = "duplicate_census"
    DRAFT_MESSAGE = "draft_message"
    CASE_CREATION = "case_creation"
    QUERY_EMAIL = "query_email"
    NO_RESPONSE = "no_response"
    PROCESSING_ERROR = "processing_error"
    HUMAN_HANDOFF = "human_handoff"  # the assistant sent a holding reply; a colleague must answer
    CRITICAL_CASE = "critical_case"  # triage rules matched; a person decides whether the case proceeds
    PORTAL_ACTION = "portal_action"  # Broker Portal write (assign variation, clone, …) awaiting approval
    UNKNOWN_SENDER = "unknown_sender"  # new email from someone who is not a broker we know (e.g. a client writing directly)


class ReviewStatus:
    OPEN = "open"
    APPROVED = "approved"
    REJECTED = "rejected"


class JobStatus:
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class IntakeCase(AgentBase):
    __tablename__ = "intake_cases"

    id = Column(Integer, primary_key=True)
    case_ref = Column(String(64), unique=True, index=True)
    portal_case_id = Column(String(100), index=True)
    channel = Column(String(20), nullable=False)
    status = Column(String(40), nullable=False, default=CaseStatus.RECEIVED, index=True)

    broker_email = Column(String(255), index=True)
    broker_name = Column(String(255))
    broker_id = Column(String(100))
    client_name = Column(String(255))
    client_email = Column(String(255))
    plan_requested = Column(Text)
    emirate = Column(String(50))
    source_conversation_id = Column(String(255), index=True)
    details = Column(JsonType, default=dict)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    last_activity_at = Column(DateTime(timezone=True), server_default=func.now())

    members = relationship("IntakeMember", back_populates="case", cascade="all, delete-orphan")
    attachments = relationship("IntakeAttachment", back_populates="case")
    messages = relationship("InboundMessage", back_populates="case")


class IntakeMember(AgentBase):
    __tablename__ = "intake_members"

    id = Column(Integer, primary_key=True)
    case_id = Column(Integer, ForeignKey("ai_agent.intake_cases.id", ondelete="CASCADE"), index=True, nullable=False)
    full_name = Column(String(255))
    dob = Column(Date)
    gender = Column(String(20))
    relation = Column(String(50))
    nationality = Column(String(100))
    emirate = Column(String(50))
    category = Column(String(50))
    extra = Column(JsonType, default=dict)
    source = Column(String(30))  # census / portal / email_body
    confidence = Column(Float)

    case = relationship("IntakeCase", back_populates="members")


class InboundMessage(AgentBase):
    __tablename__ = "inbound_messages"

    id = Column(Integer, primary_key=True)
    channel = Column(String(20), nullable=False, default=Channel.EMAIL)
    internet_message_id = Column(String(500), unique=True, nullable=False)
    graph_message_id = Column(String(500))
    conversation_id = Column(String(500), index=True)
    in_reply_to = Column(String(500))
    references_header = Column(Text)
    sender_email = Column(String(255), index=True)
    sender_name = Column(String(255))
    subject = Column(Text)
    normalized_subject = Column(String(500), index=True)
    body_text = Column(Text)
    received_at = Column(DateTime(timezone=True))

    classification = Column(String(30))
    classification_confidence = Column(Float)
    classification_reason = Column(Text)
    match_method = Column(String(40))

    case_id = Column(Integer, ForeignKey("ai_agent.intake_cases.id"), index=True)
    status = Column(String(20), nullable=False, default=MessageStatus.RECEIVED)
    error = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    case = relationship("IntakeCase", back_populates="messages")


class IntakeAttachment(AgentBase):
    __tablename__ = "intake_attachments"

    id = Column(Integer, primary_key=True)
    case_id = Column(Integer, ForeignKey("ai_agent.intake_cases.id"), index=True)
    message_id = Column(Integer, ForeignKey("ai_agent.inbound_messages.id"), index=True)
    filename = Column(String(500))
    content_type = Column(String(200))
    size_bytes = Column(Integer)
    sha256 = Column(String(64), index=True)
    storage_path = Column(Text)
    doc_type = Column(String(30))
    doc_type_confidence = Column(Float)
    extraction_status = Column(String(30))
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    case = relationship("IntakeCase", back_populates="attachments")


class CensusFingerprint(AgentBase):
    __tablename__ = "census_fingerprints"

    id = Column(Integer, primary_key=True)
    case_id = Column(Integer, ForeignKey("ai_agent.intake_cases.id", ondelete="CASCADE"), index=True, nullable=False)
    fingerprint = Column(String(64), index=True, nullable=False)
    member_keys = Column(JsonType, default=list)
    member_count = Column(Integer)
    sender_email = Column(String(255))
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class ExtractionResult(AgentBase):
    __tablename__ = "extraction_results"

    id = Column(Integer, primary_key=True)
    case_id = Column(Integer, ForeignKey("ai_agent.intake_cases.id", ondelete="CASCADE"), index=True)
    attachment_id = Column(Integer, ForeignKey("ai_agent.intake_attachments.id"), index=True)
    doc_type = Column(String(30))
    field_path = Column(String(255), nullable=False)
    value = Column(JsonType)
    confidence = Column(Float)
    needs_review = Column(Boolean, default=False)
    corrected_value = Column(JsonType)
    corrected_by = Column(String(255))
    corrected_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class OutboundRequest(AgentBase):
    __tablename__ = "outbound_requests"

    id = Column(Integer, primary_key=True)
    case_id = Column(Integer, ForeignKey("ai_agent.intake_cases.id", ondelete="CASCADE"), index=True)
    channel = Column(String(20), nullable=False)
    request_type = Column(String(30), nullable=False)  # missing_info / maf_link
    items = Column(JsonType, default=list)
    to_email = Column(String(255))
    subject = Column(Text)
    body = Column(Text)
    reply_to_graph_message_id = Column(String(500))
    status = Column(String(20), nullable=False, default=RequestStatus.PENDING_REVIEW)
    sent_at = Column(DateTime(timezone=True))
    reminder_count = Column(Integer, default=0)
    next_reminder_at = Column(DateTime(timezone=True), index=True)
    error = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class ReviewItem(AgentBase):
    __tablename__ = "review_items"

    id = Column(Integer, primary_key=True)
    case_id = Column(Integer, ForeignKey("ai_agent.intake_cases.id"), index=True)
    message_id = Column(Integer, ForeignKey("ai_agent.inbound_messages.id"), index=True)
    reason = Column(String(50), nullable=False, index=True)
    summary = Column(Text)
    payload = Column(JsonType, default=dict)
    status = Column(String(20), nullable=False, default=ReviewStatus.OPEN, index=True)
    resolution = Column(JsonType)
    resolved_by = Column(String(255))
    resolved_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    case = relationship("IntakeCase")


class PortalActionRun(AgentBase):
    """Ledger of every Broker Portal write: who asked, what changed, what was verified, and how to undo it."""

    __tablename__ = "portal_action_runs"

    id = Column(Integer, primary_key=True)
    case_id = Column(Integer, ForeignKey("ai_agent.intake_cases.id"), index=True)
    action_id = Column(String(100), nullable=False, index=True)
    channel = Column(String(20), nullable=False, default="ask_max")  # ask_max | email | review | bulk | undo
    actor = Column(String(255), nullable=False, default="agent")
    portal_numeric_id = Column(String(40), index=True)
    portal_display_id = Column(String(100))
    slots = Column(JsonType, default=dict)
    status = Column(String(20), nullable=False, default="executed", index=True)  # executed | failed | undone
    error = Column(Text)
    summary = Column(Text)
    before = Column(JsonType)
    after = Column(JsonType)
    verification = Column(JsonType)
    new_version = Column(JsonType)
    undo = Column(JsonType)  # {"action_id": ..., "slots": {...}} when the change can be reversed
    undo_of_run_id = Column(Integer, index=True)
    undone_at = Column(DateTime(timezone=True))
    undone_by = Column(String(255))
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class AgentSetting(AgentBase):
    __tablename__ = "agent_settings"

    key = Column(String(100), primary_key=True)
    value = Column(JsonType)
    updated_by = Column(String(255))
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AuditLog(AgentBase):
    __tablename__ = "audit_log"

    id = Column(Integer, primary_key=True)
    case_id = Column(Integer, index=True)
    entity_type = Column(String(50), nullable=False)
    entity_id = Column(String(100))
    action = Column(String(100), nullable=False)
    actor = Column(String(255), nullable=False, default="agent")
    details = Column(JsonType, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class AgentJob(AgentBase):
    __tablename__ = "jobs"
    __table_args__ = (UniqueConstraint("dedupe_key", name="uq_jobs_dedupe_key"),)

    id = Column(Integer, primary_key=True)
    job_type = Column(String(50), nullable=False, index=True)
    payload = Column(JsonType, default=dict)
    status = Column(String(20), nullable=False, default=JobStatus.QUEUED, index=True)
    attempts = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=5)
    run_after = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    locked_at = Column(DateTime(timezone=True))
    locked_by = Column(String(100))
    last_error = Column(Text)
    dedupe_key = Column(String(500))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    finished_at = Column(DateTime(timezone=True))


class AiMaf(AgentBase):
    """Canonical MAF payload received from the client (attachment, email text, or portal form)."""

    __tablename__ = "ai_maf"

    id = Column(Integer, primary_key=True)
    case_id = Column(Integer, ForeignKey("ai_agent.intake_cases.id", ondelete="CASCADE"), index=True, nullable=False)
    case_ref = Column(String(20), index=True)
    message_id = Column(Integer, ForeignKey("ai_agent.inbound_messages.id"), index=True)
    attachment_id = Column(Integer, ForeignKey("ai_agent.intake_attachments.id"), index=True)
    source = Column(String(30), nullable=False, default="attachment")  # attachment | email_text | portal_form | review
    status = Column(String(30), nullable=False, default="received")
    overall_confidence = Column(Float)
    data = Column(JsonType, default=dict)
    raw_text = Column(Text)
    context = Column(JsonType, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    case = relationship("IntakeCase")
