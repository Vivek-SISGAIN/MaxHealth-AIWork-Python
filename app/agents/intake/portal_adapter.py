"""
Broker Portal channel adapter.

The portal posts a submission (members, plan, uploaded documents) to /intake/portal/submissions.
Members and plan are already structured, so no email classification or thread matching is needed.
"""
from typing import List, Optional

from pydantic import BaseModel, Field

from app.agents.intake.envelope import AttachmentInput, IntakeEnvelope, MemberInput


class PortalBroker(BaseModel):
    id: Optional[str] = None
    name: Optional[str] = None
    email: Optional[str] = None


class PortalClient(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None


class PortalSubmission(BaseModel):
    submission_id: str = Field(..., description="Unique id from the portal; repeated submissions with the same id are ignored")
    portal_case_id: Optional[str] = None
    case_ref: Optional[str] = None
    broker: PortalBroker = Field(default_factory=PortalBroker)
    client: PortalClient = Field(default_factory=PortalClient)
    plan_requested: Optional[str] = None
    emirate: Optional[str] = None
    members: List[MemberInput] = Field(default_factory=list)
    notes: Optional[str] = None


def envelope_from_portal(submission: PortalSubmission, attachments: List[AttachmentInput]) -> IntakeEnvelope:
    return IntakeEnvelope(
        channel="portal",
        source_message_id=f"portal:{submission.submission_id}",
        portal_case_id=submission.portal_case_id,
        case_ref=submission.case_ref,
        sender_email=(submission.broker.email or "").lower() or None,
        sender_name=submission.broker.name,
        body_text=submission.notes,
        broker_id=submission.broker.id,
        broker_name=submission.broker.name,
        broker_email=(submission.broker.email or "").lower() or None,
        client_name=submission.client.name,
        client_email=submission.client.email,
        plan_requested=submission.plan_requested,
        emirate=submission.emirate,
        members=[m.model_copy(update={"confidence": 1.0}) for m in submission.members],
        attachments=attachments,
    )
