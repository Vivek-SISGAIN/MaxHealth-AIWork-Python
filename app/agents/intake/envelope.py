"""
IntakeEnvelope: the one shape every channel is converted into before the shared pipeline runs.

Adding a channel (e.g. the Direct Channel later) means writing one more adapter that produces this.
"""
from datetime import date, datetime
from typing import List, Optional

from pydantic import BaseModel, Field


class MemberInput(BaseModel):
    full_name: Optional[str] = None
    dob: Optional[date] = None
    gender: Optional[str] = None
    relation: Optional[str] = None
    nationality: Optional[str] = None
    emirate: Optional[str] = None
    category: Optional[str] = None
    confidence: Optional[float] = None
    extra: dict = Field(default_factory=dict)


class AttachmentInput(BaseModel):
    filename: str
    content_type: Optional[str] = None
    size_bytes: Optional[int] = None
    sha256: str
    storage_path: str
    # Set when the channel already knows the type (e.g. the portal's upload slot)
    declared_doc_type: Optional[str] = None
    # Where the file came from when it was not a direct attachment, e.g. "forwarded email 2: Re: Quote"
    origin: Optional[str] = None


class IntakeEnvelope(BaseModel):
    channel: str  # "email" | "portal"
    source_message_id: str  # email internetMessageId, or the portal submission id

    # Email threading
    graph_message_id: Optional[str] = None
    conversation_id: Optional[str] = None
    in_reply_to: Optional[str] = None
    references: List[str] = Field(default_factory=list)

    sender_email: Optional[str] = None
    sender_name: Optional[str] = None
    to: List[str] = Field(default_factory=list)
    cc: List[str] = Field(default_factory=list)
    subject: Optional[str] = None
    body_text: Optional[str] = None
    # Only the new part of the email (without the quoted history), used for classification
    latest_text: Optional[str] = None
    # Forwarded conversations: the whole chain (inline and attached emails) rendered for the LLM, and whether
    # the broker forwarded a thread. latest_text then holds only the broker's own note.
    thread_text: Optional[str] = None
    is_forward: bool = False
    thread_message_count: int = 0
    thread_participants: List[str] = Field(default_factory=list)
    received_at: Optional[datetime] = None

    # Known case identifiers (portal submissions always carry them)
    portal_case_id: Optional[str] = None
    case_ref: Optional[str] = None

    broker_id: Optional[str] = None
    broker_name: Optional[str] = None
    broker_email: Optional[str] = None
    # Portal user whose connected Outlook should send replies (login email / x-user-id)
    owner_user_id: Optional[str] = None
    # Max user (portal login email) the portal case is created as, i.e. the case's broker
    broker_user_id: Optional[str] = None
    client_name: Optional[str] = None
    client_email: Optional[str] = None
    industry: Optional[str] = None
    # Case essentials the portal's /api/case/add requires (typed in Max's New case form)
    policy_effective_date: Optional[str] = None
    quotation_for: Optional[str] = None  # new_client | existing_client | renewal
    current_insurer: Optional[str] = None
    target_premium: Optional[str] = None
    expiring_premium: Optional[str] = None
    plan_requested: Optional[str] = None
    emirate: Optional[str] = None

    members: List[MemberInput] = Field(default_factory=list)
    attachments: List[AttachmentInput] = Field(default_factory=list)
