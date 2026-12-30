"""
Individual underwriting intake API (Frontline Intake Agent, Phase 1).

Channels:
  POST /intake/graph/webhook          Microsoft Graph change notifications for the agent mailbox
  POST /intake/portal/submissions     Broker Portal case submissions (members, plan, documents)
  POST /intake/demo/email             Demo only (DEMO_SIMULATE_EMAIL): run a pretend email through the agent
Case + MAF:
  GET  /intake/cases, /intake/cases/{ref}, /intake/cases/{ref}/maf-prefill
  POST /intake/cases/{ref}/maf-confirm, /intake/cases/{ref}/maf-link
  GET  /intake/maf-template, /intake/maf-link/verify
  GET/POST /intake/public/maf   (signed token — no X-Intake-Key; client form)
Review queue + Control Center (Phase 1 slice):
  GET/POST /intake/review-queue, GET/PUT /agent-settings
"""
import json
from typing import Any, Dict, Iterator, List, Optional, Tuple

from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session, object_session

from app.agents.db import AgentDatabaseNotConfigured, get_agent_db
from app.agents.intake.conversation import strip_quoted
from app.agents.intake.envelope import AttachmentInput
from app.agents.intake.portal_adapter import PortalSubmission, envelope_from_portal
from app.agents.models import (
    AgentJob,
    AiMaf,
    AuditLog,
    CensusFingerprint,
    ExtractionResult,
    InboundMessage,
    IntakeAttachment,
    IntakeCase,
    IntakeMember,
    OutboundRequest,
    PortalActionRun,
    ReviewItem,
    ReviewStatus,
)
from app.agents.queue import JobType, enqueue
from app.agents.storage import save_bytes
from app.config import settings

router = APIRouter()
settings_router = APIRouter()


def agent_db() -> Iterator[Session]:
    try:
        yield from get_agent_db()
    except AgentDatabaseNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))


def require_intake_key(x_intake_key: Optional[str] = Header(default=None)) -> None:
    if settings.INTAKE_API_KEY and x_intake_key != settings.INTAKE_API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing X-Intake-Key")


def require_admin(x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)) -> None:
    """Audit log and agent activity are for portal administrators only, not brokers (BRM)."""
    from app.integrations.portal_session import is_admin

    if not is_admin(db, x_user_id):
        raise HTTPException(status_code=403, detail="Only administrators can view the audit log and agent activity.")


def _get_case(db: Session, case_ref: str) -> IntakeCase:
    key = (case_ref or "").strip().upper()
    if key.startswith("CS") and not key.startswith("CS-"):
        key = "CS-" + key[2:]
    case = db.query(IntakeCase).filter(IntakeCase.case_ref == key).first()
    if case is None:
        case = db.query(IntakeCase).filter(IntakeCase.portal_case_id == key).first()
    if case is None:
        from sqlalchemy import cast
        from sqlalchemy.dialects.postgresql import JSONB

        case = (
            db.query(IntakeCase)
            .filter(cast(IntakeCase.details, JSONB)["previous_case_refs"].contains([key]))
            .order_by(IntakeCase.id.desc())
            .first()
        )
    if case is None and key.isdigit():
        for row in db.query(IntakeCase).filter(IntakeCase.portal_case_id.isnot(None)).all():
            details = row.details or {}
            if str(details.get("portal_numeric_id") or "") == key or str(row.portal_case_id or "") == key:
                case = row
                break
    if case is None:
        raise HTTPException(status_code=404, detail=f"Case {case_ref} not found")
    return case


def _lock_case(db: Session, case: IntakeCase) -> None:
    """Re-read the case under a row lock before a slow read-modify-write, so a concurrent writer is not overwritten."""
    from sqlalchemy.exc import DBAPIError

    try:
        db.refresh(case, with_for_update={"nowait": True})
    except DBAPIError:
        db.rollback()
        raise HTTPException(status_code=409, detail="This case is being updated right now. Try again in a moment.")


def _iso(value) -> Optional[str]:
    return value.isoformat() if value else None


def _display_items(items: Any) -> List[str]:
    """Request items as UI strings; attachment entries ({kind, path, filename, …}) become 'Attached: name'."""
    out: List[str] = []
    for item in items or []:
        if isinstance(item, dict):
            name = item.get("filename") or item.get("name") or item.get("label") or item.get("path")
            if not name:
                continue
            out.append(f"Attached: {name}" if item.get("kind") == "attachment" else str(name))
        elif item not in (None, ""):
            out.append(str(item))
    return out


def _mask_id(value: Any) -> Optional[str]:
    from app.agents.intake.id_extractor import mask

    return mask(str(value)) if value else None


def _current_confirmation(case: IntakeCase) -> Any:
    from app.agents.intake.confirmation import current_block

    return current_block(case)


def _confirmation_view(block: Any, db: Optional[Session] = None) -> Optional[Dict[str, Any]]:
    """The confirm-case checklist for the case page (no internals such as the list of files already read)."""
    if not isinstance(block, dict) or not block.get("items"):
        return None
    from app.agents.intake.confirmation import _required_doc_types

    wanted = _required_doc_types(db) if db is not None else None

    def _required(i: Dict[str, Any]) -> bool:
        if wanted is None:
            return bool(i.get("required"))
        return bool(i.get("doc_type")) and (i.get("key") in wanted or i.get("doc_type") in wanted)

    items = [
        {
            "key": i.get("key"),
            "label": i.get("label"),
            "member": i.get("member"),
            "status": i.get("status"),
            "reason": i.get("reason"),
            "required": _required(i),
            "optional": bool(i.get("doc_type")) and not _required(i),
            "files": len(i.get("attachment_ids") or []),
        }
        for i in block.get("items") or []
    ]
    required = [i for i in items if i["required"]]
    return {
        "stage": block.get("stage"),
        "portal_status": block.get("portal_status"),
        "portal_case_number": block.get("portal_case_number"),
        "started_at": block.get("started_at"),
        "analysed_at": block.get("analysed_at"),
        "sent_at": block.get("sent_at"),
        "sent_by": block.get("sent_by"),
        "broker_asked_at": block.get("broker_asked_at"),
        "confirmed_at": block.get("confirmed_at"),
        "awaiting_client_approval": block.get("stage") == "analysed" and not block.get("client_approved_at"),
        "client_approved_at": block.get("client_approved_at"),
        "broker_confirm_email_sent_at": block.get("broker_confirm_email_sent_at"),
        "broker_confirm_kind": block.get("broker_confirm_kind"),
        "broker_email": block.get("broker_email"),
        "broker_name": block.get("broker_name"),
        "broker_company": block.get("broker_company"),
        "reminder_count": block.get("reminder_count") or 0,
        "items": items,
        "missing": [i["label"] for i in required if i["status"] != "verified"],
        "verified": sum(1 for i in required if i["status"] == "verified"),
        "required": len(required),
        "events": list(block.get("events") or [])[-8:],
    }


def _case_summary(case: IntakeCase, *, include_members: bool = True) -> Dict[str, Any]:
    from app.integrations.portal_case_sync import ORIGIN_AGENT, SOURCE_LABELS, case_origin, case_source

    details = case.details or {}
    origin = case_origin(case)
    source = case_source(case)
    sync_meta = details.get("portal_sync") or {}
    members = list(case.members) if include_members else []
    confidences = [m.confidence for m in members if m.confidence is not None]
    census = int(sync_meta.get("census_volume") or 0) or (len(members) if include_members else 0)
    if not census and not include_members:
        # Avoid lazy-loading members on list endpoints — use stored census only
        census = int(sync_meta.get("census_volume") or 0)
        if not census:
            session = object_session(case)
            if session is not None and case.id:
                from sqlalchemy import func

                census = (
                    session.query(func.count(IntakeMember.id)).filter(IntakeMember.case_id == case.id).scalar() or 0
                )
    return {
        "case_ref": case.case_ref,
        "portal_case_id": case.portal_case_id,
        "channel": case.channel,
        "origin": origin,
        "origin_label": "Agent" if origin == ORIGIN_AGENT else "Broker Portal",
        "source": source,
        "source_label": SOURCE_LABELS[source],
        "status": case.status,
        "broker": {"id": case.broker_id, "name": case.broker_name, "email": case.broker_email},
        "client": {"name": case.client_name, "email": case.client_email},
        "plan_requested": case.plan_requested,
        "emirate": case.emirate,
        "member_count": census,
        "members": (
            [{"full_name": m.full_name, "dob": _iso(m.dob), "relation": m.relation, "confidence": m.confidence} for m in members]
            if include_members
            else []
        ),
        "confidence": min(confidences) if confidences else None,
        "has_maf": bool(details.get("maf_prefill")),
        "maf_confirmed_by": details.get("maf_confirmed_by"),
        "triage": details.get("triage"),
        "triage_override": details.get("triage_override"),
        "confirmation": _confirmation_view(_current_confirmation(case), object_session(case)),
        "subject": details.get("original_subject"),
        # Active Cases columns (Broker Portal /api/case/gets)
        "portal_display_status": sync_meta.get("display_status"),
        "broker_company_name": sync_meta.get("broker_company") or case.broker_name,
        "display_issuance_date": sync_meta.get("display_issuance_date") or sync_meta.get("policy_start"),
        "census_volume": census,
        "display_total_premium": sync_meta.get("display_total_premium") or (
            str(sync_meta["total_premium"]) if sync_meta.get("total_premium") not in (None, "") else None
        ),
        "assigned_to": sync_meta.get("assigned_to"),
        "assigned_to_agent": sync_meta.get("assigned_to_agent"),
        "created_at": _iso(case.created_at),
        "last_activity_at": _iso(case.last_activity_at),
    }


_UNSET = object()


def _review_dict(item: ReviewItem, include_payload: bool = False, case_ref: Any = _UNSET) -> Dict[str, Any]:
    payload = dict(item.payload or {})
    envelope = payload.pop("envelope", None)
    data = {
        "id": item.id,
        "reason": item.reason,
        "summary": item.summary,
        "status": item.status,
        "case_id": item.case_id,
        "case_ref": (item.case.case_ref if item.case else None) if case_ref is _UNSET else case_ref,
        "message_id": item.message_id,
        "payload": payload,
        "created_at": _iso(item.created_at),
        "resolved_by": item.resolved_by,
        "resolution": item.resolution,
    }
    if envelope and include_payload:
        data["message"] = {
            "from": envelope.get("sender_email"),
            "subject": envelope.get("subject"),
            "body": (envelope.get("latest_text") or envelope.get("body_text") or "")[:5000],
            "attachments": [a.get("filename") for a in envelope.get("attachments") or []],
        }
    return data


# ---------------------------------------------------------------------------
# Channels
# ---------------------------------------------------------------------------


@router.post("/graph/webhook")
async def graph_webhook(request: Request, validationToken: Optional[str] = Query(default=None), db: Session = Depends(agent_db)):
    """Graph subscription handshake + new-mail notifications. Only enqueues; the worker does the work."""
    if validationToken:
        return PlainTextResponse(validationToken)
    body = await request.json()
    queued = 0
    for notification in body.get("value", []):
        if not settings.GRAPH_CLIENT_STATE or notification.get("clientState") != settings.GRAPH_CLIENT_STATE:
            print("DEBUG: Graph notification with invalid clientState ignored")
            continue
        message_id = (notification.get("resourceData") or {}).get("id")
        if message_id and enqueue(db, JobType.PROCESS_EMAIL, {"graph_message_id": message_id}, dedupe_key=f"email:{message_id}"):
            queued += 1
    db.commit()
    return JSONResponse({"queued": queued}, status_code=202)


@router.post("/portal/submissions", dependencies=[Depends(require_intake_key)])
async def portal_submission(
    submission: str = Form(..., description="PortalSubmission as JSON"),
    files: List[UploadFile] = File(default=[]),
    document_types: Optional[str] = Form(default=None, description="Optional JSON list of declared types, same order as files (census / maf / medical_report / other)"),
    sync: bool = Query(default=False, description="Process immediately instead of queueing (testing only)"),
    db: Session = Depends(agent_db),
):
    try:
        parsed = PortalSubmission.model_validate(json.loads(submission))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid submission: {exc}")
    declared: List[Optional[str]] = []
    if document_types:
        try:
            declared = list(json.loads(document_types))
        except json.JSONDecodeError:
            raise HTTPException(status_code=422, detail="document_types must be a JSON list")

    attachments = []
    for idx, upload in enumerate(files):
        content = await upload.read()
        if len(content) > settings.MAX_UPLOAD_SIZE * 3:
            raise HTTPException(status_code=413, detail=f"{upload.filename} is too large")
        meta = save_bytes(content, upload.filename or f"document_{idx + 1}")
        attachments.append(
            AttachmentInput(content_type=upload.content_type, declared_doc_type=declared[idx] if idx < len(declared) else None, **meta)
        )
    envelope = envelope_from_portal(parsed, attachments)

    if sync:
        from app.agents.intake.pipeline import process_envelope

        outcome = process_envelope(db, envelope)
        db.commit()
        return {"queued": False, "outcome": outcome.outcome, "case_ref": outcome.case_ref, "review_item_id": outcome.review_item_id, "details": outcome.details}

    job = enqueue(
        db,
        JobType.PROCESS_PORTAL_SUBMISSION,
        {"envelope": envelope.model_dump(mode="json")},
        dedupe_key=f"portal:{parsed.submission_id}",
    )
    db.commit()
    if job is None:
        return JSONResponse({"queued": False, "detail": "submission already received"}, status_code=200)
    return JSONResponse({"queued": True, "job_id": job.id, "attachments": len(attachments)}, status_code=202)


@router.post("/demo/email", dependencies=[Depends(require_intake_key)])
async def demo_email(
    from_email: str = Form(...),
    body: str = Form(...),
    subject: str = Form(default=""),
    from_name: Optional[str] = Form(default=None),
    thread_id: Optional[str] = Form(default=None, description="Same value for every message of one conversation"),
    files: List[UploadFile] = File(default=[]),
    db: Session = Depends(agent_db),
):
    """Demo only (DEMO_SIMULATE_EMAIL): run an email through the agent as if it reached the mailbox, and return its replies."""
    if not settings.DEMO_SIMULATE_EMAIL:
        raise HTTPException(status_code=404, detail="Not found")
    from datetime import datetime, timezone
    from uuid import uuid4

    from sqlalchemy import func

    from app.agents.intake.conversation import html_to_text
    from app.agents.intake.envelope import IntakeEnvelope
    from app.agents.intake.pipeline import process_envelope

    attachments = []
    for idx, upload in enumerate(files):
        content = await upload.read()
        if len(content) > settings.MAX_UPLOAD_SIZE * 3:
            raise HTTPException(status_code=413, detail=f"{upload.filename} is too large")
        attachments.append(AttachmentInput(content_type=upload.content_type, **save_bytes(content, upload.filename or f"attachment_{idx + 1}")))

    sender = from_email.strip().lower()
    envelope = IntakeEnvelope(
        channel="email",
        source_message_id=f"<demo-{uuid4().hex}@demo.maxhealth>",
        conversation_id=thread_id or f"demo-{uuid4().hex}",
        sender_email=sender,
        sender_name=(from_name or "").strip() or None,
        to=[settings.AGENT_MAILBOX or "intake@maxhealth.ae"],
        subject=subject.strip(),
        body_text=body,
        latest_text=body,
        received_at=datetime.now(timezone.utc),
        broker_email=sender,
        broker_name=(from_name or "").strip() or None,
        attachments=attachments,
    )
    before = db.query(func.max(OutboundRequest.id)).scalar() or 0
    outcome = process_envelope(db, envelope)
    db.commit()
    replies = db.query(OutboundRequest).filter(OutboundRequest.id > before).order_by(OutboundRequest.id).all()
    reviews = db.query(ReviewItem).filter(ReviewItem.message_id == outcome.message_id, ReviewItem.status == ReviewStatus.OPEN).all() if outcome.message_id else []
    return {
        "thread_id": envelope.conversation_id,
        "outcome": outcome.outcome,
        "case_ref": outcome.case_ref,
        "review_item_id": outcome.review_item_id,
        "details": outcome.details,
        "replies": [
            {"id": r.id, "type": r.request_type, "status": r.status, "to": r.to_email, "subject": r.subject, "text": html_to_text(r.body)}
            for r in replies
        ],
        "reviews": [{"id": r.id, "reason": r.reason, "summary": r.summary} for r in reviews],
    }


@router.post("/email/import", dependencies=[Depends(require_intake_key)])
async def import_email(
    message_id: str = Form(..., description="Id of the email in the source mailbox; importing the same email twice is ignored"),
    from_email: str = Form(...),
    body: str = Form(...),
    subject: str = Form(default=""),
    from_name: Optional[str] = Form(default=None),
    conversation_id: Optional[str] = Form(default=None),
    received_at: Optional[str] = Form(default=None, description="ISO 8601"),
    mailbox: Optional[str] = Form(default=None, description="Mailbox the email was received in"),
    owner_user_id: Optional[str] = Form(default=None, description="Portal user whose Outlook should send replies"),
    client_name: Optional[str] = Form(default=None, description="Client (company or person) the case is for"),
    industry: Optional[str] = Form(default=None, description="Client industry, e.g. Airline"),
    policy_effective_date: Optional[str] = Form(default=None, description="Policy start date, yyyy-mm-dd"),
    quotation_for: Optional[str] = Form(default=None, description="new_client | existing_client | renewal"),
    current_insurer: Optional[str] = Form(default=None),
    target_premium: Optional[str] = Form(default=None),
    expiring_premium: Optional[str] = Form(default=None),
    files: List[UploadFile] = File(default=[]),
    db: Session = Depends(agent_db),
):
    """Hand a real email from a connected staff mailbox (Outlook) to the agent. Same pipeline as the agent mailbox."""
    from datetime import datetime, timezone

    from sqlalchemy import func

    from app.agents.intake.conversation import html_to_text
    from app.agents.intake.envelope import IntakeEnvelope
    from app.agents.intake.pipeline import process_envelope

    try:
        received = datetime.fromisoformat(received_at.replace("Z", "+00:00")) if received_at else datetime.now(timezone.utc)
    except ValueError:
        raise HTTPException(status_code=422, detail="received_at must be ISO 8601")

    attachments = []
    for idx, upload in enumerate(files):
        content = await upload.read()
        if len(content) > settings.MAX_UPLOAD_SIZE * 3:
            raise HTTPException(status_code=413, detail=f"{upload.filename} is too large")
        attachments.append(AttachmentInput(content_type=upload.content_type, **save_bytes(content, upload.filename or f"attachment_{idx + 1}")))

    sender = from_email.strip().lower()
    # Graph message id (raw AAMk…) is required so the agent can createReply in-thread.
    graph_id = (message_id or "").strip()
    if graph_id.lower().startswith("outlook:"):
        graph_id = graph_id.split(":", 1)[1].strip()
    envelope = IntakeEnvelope(
        channel="email",
        source_message_id=f"outlook:{graph_id or message_id}",
        graph_message_id=graph_id or None,
        conversation_id=conversation_id or (f"outlook:{graph_id}" if graph_id else None),
        sender_email=sender,
        sender_name=(from_name or "").strip() or None,
        to=[m for m in (mailbox, settings.AGENT_MAILBOX) if m][:1],
        subject=subject.strip(),
        body_text=body,
        latest_text=body,
        received_at=received,
        broker_email=sender,
        broker_name=(from_name or "").strip() or None,
        owner_user_id=(owner_user_id or "").strip().lower() or None,
        client_name=(client_name or "").strip() or None,
        industry=(industry or "").strip() or None,
        policy_effective_date=(policy_effective_date or "").strip() or None,
        quotation_for=(quotation_for or "").strip().lower() or None,
        current_insurer=(current_insurer or "").strip() or None,
        target_premium=(target_premium or "").strip() or None,
        expiring_premium=(expiring_premium or "").strip() or None,
        attachments=attachments,
    )
    before = db.query(func.max(OutboundRequest.id)).scalar() or 0
    outcome = process_envelope(db, envelope)
    db.commit()
    replies = db.query(OutboundRequest).filter(OutboundRequest.id > before).order_by(OutboundRequest.id).all()
    return {
        "outcome": outcome.outcome,
        "case_ref": outcome.case_ref,
        "review_item_id": outcome.review_item_id,
        "replies": [
            {"id": r.id, "type": r.request_type, "status": r.status, "to": r.to_email, "subject": r.subject, "text": html_to_text(r.body)}
            for r in replies
        ],
    }


# ---------------------------------------------------------------------------
# Cases and MAF
# ---------------------------------------------------------------------------


@router.get("/cases", dependencies=[Depends(require_intake_key)])
def list_cases(
    status: Optional[str] = None,
    channel: Optional[str] = None,
    origin: Optional[str] = None,
    source: Optional[str] = Query(default=None, description="max_chat | email (agent cases only)"),
    q: Optional[str] = None,
    triage: Optional[str] = Query(default=None, description="green | critical | none"),
    date_from: Optional[str] = Query(default=None, description="Last activity from (yyyy-mm-dd, Dubai)"),
    date_to: Optional[str] = Query(default=None, description="Last activity to (yyyy-mm-dd, Dubai)"),
    sort: str = Query(default="activity", description="activity | created"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, le=2000),
    db: Session = Depends(agent_db),
):
    """Fast list from intake DB. Origin is filtered in SQL so Source filter is correct."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import func, or_, text

    from app.agents.models import CaseStatus
    from app.integrations.portal_case_sync import ORIGIN_AGENT, ORIGIN_BROKER_PORTAL, individual_case_clause

    query = db.query(IntakeCase).filter(individual_case_clause())
    wanted_status = "_".join((status or "").strip().lower().split())
    if wanted_status == "open":
        query = query.filter(IntakeCase.status != CaseStatus.CLOSED)
    elif wanted_status:
        query = query.filter(IntakeCase.status == wanted_status)
    if channel:
        query = query.filter(IntakeCase.channel == channel)
    want = (origin or "").strip().lower()
    # details is JSON/JSONB — use Postgres JSON operators (SQLAlchemy .contains maps to LIKE on JSON)
    if want == ORIGIN_BROKER_PORTAL:
        query = query.filter(
            text(
                "(details->>'origin' = :bp_origin OR (details->>'synced_from_portal')::boolean IS TRUE)"
            ).bindparams(bp_origin=ORIGIN_BROKER_PORTAL)
        )
    elif want == ORIGIN_AGENT:
        query = query.filter(
            text(
                "("
                "details->>'origin' = :ag_origin "
                "OR ("
                "channel = 'email' "
                "AND coalesce(details->>'origin','') <> :bp_origin "
                "AND coalesce((details->>'synced_from_portal')::boolean, false) IS NOT TRUE"
                ")"
                ")"
            ).bindparams(ag_origin=ORIGIN_AGENT, bp_origin=ORIGIN_BROKER_PORTAL)
        )
    want_source = (source or "").strip().lower()
    if want_source in ("max_chat", "email"):
        from_chat = (
            "(details->>'intake_source' = 'max_chat' "
            "OR (coalesce(details->>'intake_source','') = '' AND coalesce(details->>'source_message_id','') ILIKE '%maxai-%'))"
        )
        query = query.filter(text(from_chat if want_source == "max_chat" else f"NOT {from_chat}"))
    level = (triage or "").strip().lower()
    if level in ("green", "critical"):
        query = query.filter(text("details->'triage'->>'level' = :tl").bindparams(tl=level))
    elif level == "none":
        query = query.filter(text("coalesce(details->'triage'->>'level', '') NOT IN ('green', 'critical')"))
    activity = func.coalesce(IntakeCase.last_activity_at, IntakeCase.updated_at, IntakeCase.created_at)
    for raw, op in ((date_from, ">="), (date_to, "<")):
        try:
            day = datetime.strptime((raw or "").strip(), "%Y-%m-%d").replace(tzinfo=timezone(timedelta(hours=4)))
        except ValueError:
            continue
        query = query.filter(activity >= day if op == ">=" else activity < day + timedelta(days=1))
    if q and q.strip():
        like = f"%{_escape_like(' '.join(q.split()))}%"
        query = query.filter(
            or_(
                IntakeCase.case_ref.ilike(like, escape="\\"),
                IntakeCase.portal_case_id.ilike(like, escape="\\"),
                IntakeCase.client_name.ilike(like, escape="\\"),
                IntakeCase.client_email.ilike(like, escape="\\"),
                IntakeCase.broker_name.ilike(like, escape="\\"),
                IntakeCase.broker_email.ilike(like, escape="\\"),
                IntakeCase.status.ilike(like.replace(" ", "_"), escape="\\"),
                text("details->'portal_sync'->>'display_status' ILIKE :ql ESCAPE '\\'").bindparams(ql=like),
                text("details->'portal_sync'->>'broker_company' ILIKE :qc ESCAPE '\\'").bindparams(qc=like),
            )
        )
    total = query.count()
    order = IntakeCase.created_at.desc() if sort == "created" else activity.desc()
    rows = query.order_by(order, IntakeCase.id.desc()).offset(offset).limit(limit).all()
    return {
        "items": [_case_summary(c, include_members=False) for c in rows],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_PORTAL_STATUS_CODES = {"draft": 1, "offered": 2, "confirmed": 3, "lost": 4, "emailed": 5}


@router.get("/portal-cases/active", dependencies=[Depends(require_intake_key)])
def list_active_portal_cases(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    keyword: str = Query(default=""),
    status: str = Query(default="", description="Portal status: draft | offered | emailed | confirmed | lost"),
    date_from: str = Query(default="", description="Issuance date from (yyyy-mm-dd)"),
    date_to: str = Query(default="", description="Issuance date to (yyyy-mm-dd)"),
    db: Session = Depends(agent_db),
):
    """
    Live Active Cases page — same POST /api/case/gets the Broker Portal frontend uses.
    Read-only (fast). Agent-created cases on this page are tagged via intake DB lookup.
    The portal ignores `keyword`, so the search goes to the field it matches: a case number to caseNumber, otherwise
    client name, then broker company, then broker name (the first that finds anything).
    """
    import re as _re
    from app.integrations.broker_case_create import BrokerCaseCreateError, BrokerCaseCreator
    from app.integrations.portal_case_sync import (
        ORIGIN_AGENT,
        SOURCE_LABELS,
        _filter_payload,
        case_origin,
        case_source,
        tag_individual,
    )

    try:
        creator = BrokerCaseCreator()
        creator.ensure_auth()
        base_payload = _filter_payload(page, page_size, include_archived=False, individual_only=True)
        status_code = _PORTAL_STATUS_CODES.get(status.strip().lower())
        if status_code:
            base_payload["status"] = status_code
        if _re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_from.strip()):
            base_payload["issuanceStartDate"] = date_from.strip()
        if _re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_to.strip()):
            base_payload["issuanceEndDate"] = date_to.strip()

        def _fetch(extra: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], int]:
            resp = creator.http.post(
                f"{creator.broker_base}/api/case/gets",
                headers=creator._headers(),
                json={**base_payload, **extra},
            )
            body = creator._unwrap(resp, expect_success=True)
            data = body.get("data") if isinstance(body, dict) else {}
            rows = tag_individual([i for i in ((data or {}).get("items") or []) if isinstance(i, dict)])
            return rows, int((data or {}).get("totalRecordCount") or 0)

        term = " ".join(keyword.split())
        if not term:
            attempts: List[Dict[str, Any]] = [{}]
        elif _re.search(r"\d{3,}", term) or _re.match(r"(?i)^cs[-\s]?\d", term):
            attempts = [{"caseNumber": term.upper().replace(" ", "")}]
        else:
            attempts = [{"clientName": term}, {"brokerCompanyName": term}, {"brokerName": term}]
        items, total = [], 0
        for extra in attempts:
            items, total = _fetch(extra)
            if total:
                break
    except BrokerCaseCreateError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Active Cases fetch failed: {exc}") from exc

    summaries = []
    raw_rows: List[Dict[str, Any]] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        raw_rows.append(row)
        display = (row.get("caseNumber") or "").strip().upper()
        if display.startswith("CS") and not display.startswith("CS-"):
            display = "CS-" + display[2:]
        summaries.append(
            {
                "case_ref": display or f"CS-{row.get('id')}",
                "portal_case_id": display or str(row.get("id")),
                "channel": "portal",
                "origin": "broker_portal",
                "origin_label": "Broker Portal",
                "source": "broker_portal",
                "source_label": "Broker Portal",
                "status": "enquiry",
                "broker": {"id": None, "name": row.get("brokerCompanyName") or row.get("brokerName"), "email": None},
                "client": {"name": row.get("clientName"), "email": None},
                "plan_requested": row.get("networkName"),
                "emirate": row.get("clientStateName"),
                "member_count": int(row.get("censusVolume") or 0),
                "members": [],
                "confidence": None,
                "has_maf": False,
                "maf_confirmed_by": None,
                "triage": None,
                "triage_override": None,
                "subject": None,
                "portal_display_status": row.get("displayStatus"),
                "broker_company_name": row.get("brokerCompanyName"),
                "display_issuance_date": row.get("displayIssuanceDate"),
                "census_volume": int(row.get("censusVolume") or 0),
                "display_total_premium": row.get("displayTotalPremium"),
                "assigned_to": row.get("assignedTo"),
                "assigned_to_agent": row.get("assignedToAgent"),
                "created_at": None,
                "last_activity_at": None,
            }
        )

    # Tag agent-created cases that also exist on Active Cases
    refs = [s["case_ref"] for s in summaries if s.get("case_ref")]
    if refs:
        for row in db.query(IntakeCase).filter(IntakeCase.case_ref.in_(refs)).all():
            if case_origin(row) != ORIGIN_AGENT:
                continue
            for s in summaries:
                if s["case_ref"] == row.case_ref:
                    s["origin"] = "agent"
                    s["origin_label"] = "Agent"
                    s["source"] = case_source(row)
                    s["source_label"] = SOURCE_LABELS[s["source"]]
                    s["channel"] = row.channel or s["channel"]
                    s["status"] = row.status or s["status"]
                    s["triage"] = (row.details or {}).get("triage")
                    break

    # Auto-ingest this page into MaxAI (async worker) — no manual sync required
    if raw_rows:
        try:
            from app.agents.queue import JobType, enqueue

            enqueue(
                db,
                JobType.UPSERT_PORTAL_ROWS,
                payload={"rows": raw_rows},
                dedupe_key=f"portal_page:{page}:{page_size}:{status}:{date_from}:{date_to}:{keyword.strip()[:40]}",
                max_attempts=2,
            )
            db.commit()
        except Exception as exc:
            print(f"DEBUG: enqueue portal upsert failed: {exc}")

    return {
        "items": summaries,
        "page": page,
        "page_size": page_size,
        "total": total,
        "source": "broker_portal_active",
    }


@router.post("/portal-cases/sync", dependencies=[Depends(require_intake_key)])
def sync_portal_cases_endpoint(
    include_archived: bool = Query(default=False),
    db: Session = Depends(agent_db),
):
    """Pull Broker Portal Active Cases into intake so Ask Max can answer on broker-created cases."""
    from app.integrations.broker_case_create import BrokerCaseCreateError
    from app.integrations.portal_case_sync import sync_portal_cases

    try:
        # Page through full Active list (~25k); 200 × 500 pages covers up to 100k
        return sync_portal_cases(db, include_archived=include_archived, page_size=200, max_pages=500)
    except BrokerCaseCreateError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Portal sync failed: {exc}") from exc


class ClearCasesRequest(BaseModel):
    confirm: str = Field(..., description="Type CLEAR to delete agent-created intake cases only")
    requested_by: Optional[str] = Field(
        default=None, description="Signed-in user who cleared the cases (for the audit log)"
    )


@router.post("/cases/clear", dependencies=[Depends(require_intake_key)])
def clear_all_cases(body: ClearCasesRequest, db: Session = Depends(agent_db)):
    """
    Delete agent-origin intake cases and their related rows only.

    Does NOT delete Broker Portal–synced cases, agent settings, or the audit log.
    Broker Portal data on .NET / Postgres portal DB is never touched.
    """
    if body.confirm.strip().upper() != "CLEAR":
        raise HTTPException(
            status_code=400,
            detail='Send {"confirm":"CLEAR"} to delete agent intake cases.',
        )

    from sqlalchemy import text

    from app.integrations.portal_case_sync import ORIGIN_AGENT, ORIGIN_BROKER_PORTAL, case_origin

    # Same origin filter as GET /intake/cases?origin=agent
    agent_rows = (
        db.query(IntakeCase)
        .filter(
            text(
                "("
                "details->>'origin' = :ag_origin "
                "OR ("
                "channel = 'email' "
                "AND coalesce(details->>'origin','') <> :bp_origin "
                "AND coalesce((details->>'synced_from_portal')::boolean, false) IS NOT TRUE"
                ")"
                ")"
            ).bindparams(ag_origin=ORIGIN_AGENT, bp_origin=ORIGIN_BROKER_PORTAL)
        )
        .all()
    )
    # Extra safety: never delete an explicitly broker_portal row even if SQL matched oddly
    case_ids = [c.id for c in agent_rows if case_origin(c) == ORIGIN_AGENT]
    if not case_ids:
        return {"ok": True, "deleted": {"intake_cases": 0}, "scope": "agent_only"}

    def _del(model, col) -> int:
        return db.query(model).filter(col.in_(case_ids)).delete(synchronize_session=False)

    # Child tables first — portal_action_runs / review_items have FKs without ON DELETE CASCADE
    counts = {
        "portal_action_runs": _del(PortalActionRun, PortalActionRun.case_id),
        "review_items": _del(ReviewItem, ReviewItem.case_id),
        "ai_maf": _del(AiMaf, AiMaf.case_id),
        "extraction_results": _del(ExtractionResult, ExtractionResult.case_id),
        "census_fingerprints": _del(CensusFingerprint, CensusFingerprint.case_id),
        "outbound_requests": _del(OutboundRequest, OutboundRequest.case_id),
        "intake_attachments": _del(IntakeAttachment, IntakeAttachment.case_id),
        "inbound_messages": _del(InboundMessage, InboundMessage.case_id),
        "intake_members": _del(IntakeMember, IntakeMember.case_id),
        "intake_cases": db.query(IntakeCase)
        .filter(IntakeCase.id.in_(case_ids))
        .delete(synchronize_session=False),
    }
    # Drop jobs that point at these cases (payload JSON); leave unrelated jobs alone
    id_set = set(case_ids)
    job_ids: List[int] = []
    for job in db.query(AgentJob.id, AgentJob.payload).yield_per(200):
        payload = job.payload if isinstance(job.payload, dict) else {}
        cid = payload.get("case_id") or payload.get("intake_case_id")
        try:
            if cid is not None and int(cid) in id_set:
                job_ids.append(int(job.id))
        except (TypeError, ValueError):
            continue
    counts["jobs"] = (
        db.query(AgentJob).filter(AgentJob.id.in_(job_ids)).delete(synchronize_session=False)
        if job_ids
        else 0
    )

    from app.agents.audit import audit

    audit(
        db,
        "agent_cases_cleared",
        "system",
        None,
        actor=f"user:{(body.requested_by or '').strip() or 'portal user'}",
        details={"deleted": counts, "scope": "agent_only", "case_ids": case_ids[:100]},
    )
    db.commit()
    return {"ok": True, "deleted": counts, "scope": "agent_only"}


# ---------------------------------------------------------------------------
# Audit log: who changed what, when, and from where
# ---------------------------------------------------------------------------


def _audit_row_payload(row: AuditLog, case_ref: Optional[str]) -> Dict[str, Any]:
    details = dict(row.details or {})
    request = details.pop("request", None)
    return {
        "id": row.id,
        "at": _iso(row.created_at),
        "action": row.action,
        "actor": row.actor,
        "entity_type": row.entity_type,
        "entity_id": row.entity_id,
        "case_ref": case_ref,
        "case_id": row.case_id,
        "details": details,
        "request": request,
    }


def _parse_audit_bound(value: Optional[str], *, end: bool) -> Any:
    """Parse a filter bound. A bare date means the whole day: 'until' is exclusive of the next day."""
    from datetime import date, datetime, timedelta, timezone

    if not value or not value.strip():
        return None
    text = value.strip()
    try:
        if len(text) == 10:
            day = date.fromisoformat(text)
            start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
            return start + timedelta(days=1) if end else start
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Invalid date: {value}")
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@router.get("/audit", dependencies=[Depends(require_intake_key), Depends(require_admin)])
def list_audit(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    q: str = Query(default=""),
    action: str = Query(default=""),
    actor: str = Query(default=""),
    entity_type: str = Query(default=""),
    case_ref: str = Query(default=""),
    since: Optional[str] = Query(default=None),
    until: Optional[str] = Query(default=None),
    db: Session = Depends(agent_db),
):
    from sqlalchemy import String, cast, or_

    query = db.query(AuditLog, IntakeCase.case_ref).outerjoin(IntakeCase, IntakeCase.id == AuditLog.case_id)
    if action.strip():
        query = query.filter(AuditLog.action == action.strip())
    if entity_type.strip():
        query = query.filter(AuditLog.entity_type == entity_type.strip())
    if actor.strip():
        query = query.filter(AuditLog.actor.ilike(f"%{actor.strip()}%"))
    if case_ref.strip():
        query = query.filter(IntakeCase.case_ref.ilike(f"%{case_ref.strip()}%"))
    start = _parse_audit_bound(since, end=False)
    stop = _parse_audit_bound(until, end=True)
    if start is not None:
        query = query.filter(AuditLog.created_at >= start)
    if stop is not None:
        query = query.filter(AuditLog.created_at < stop)
    term = q.strip()
    if term:
        like = f"%{term}%"
        query = query.filter(
            or_(
                AuditLog.action.ilike(like),
                AuditLog.actor.ilike(like),
                AuditLog.entity_id.ilike(like),
                IntakeCase.case_ref.ilike(like),
                cast(AuditLog.details, String).ilike(like),  # includes the recorded IP / browser
            )
        )
    total = query.count()
    rows = query.order_by(AuditLog.id.desc()).offset(offset).limit(limit).all()
    return {
        "items": [_audit_row_payload(row, ref) for row, ref in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/audit/facets", dependencies=[Depends(require_intake_key), Depends(require_admin)])
def audit_facets(db: Session = Depends(agent_db)):
    def distinct(column):
        return [value for (value,) in db.query(column).filter(column.isnot(None)).distinct().order_by(column).all()]

    return {
        "actions": distinct(AuditLog.action),
        "actors": distinct(AuditLog.actor),
        "entity_types": distinct(AuditLog.entity_type),
    }


@router.get("/cases/{case_ref}", dependencies=[Depends(require_intake_key)])
def get_case(
    case_ref: str,
    background_tasks: BackgroundTasks,
    refresh: Optional[bool] = Query(default=None),
    db: Session = Depends(agent_db),
):
    from app.integrations.portal_case_context import ensure_intake_case, hydrate_case_from_portal, resolve_numeric_id
    from app.services.broker_comms import flush_queued_outbound, reconcile_shadow_drafts

    try:
        case = _get_case(db, case_ref)
    except HTTPException:
        try:
            case = ensure_intake_case(db, case_ref)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # Live Broker Portal context + maintenance:
    # - refresh=false: instant local read using stored portal_context (no portal calls, no global reconcile)
    # - refresh=true: force live parallel portal fetch now
    # - refresh=None: reuse stored portal_context if hydrated within 60s, else fetch live
    portal_bundle: Dict[str, Any] = (case.details or {}).get("portal_context") or {}
    mutated = False
    from app.agents import working as _working

    busy = _working.current(db, [case.case_ref]).get(case.case_ref.upper())
    if busy:
        refresh = False  # Max holds this case while it reads an email: show it, change nothing
    if refresh is not False:
        try:
            max_age = None if refresh is True else 60.0
            prev_hydrated = portal_bundle.get("hydrated_at")
            portal_bundle = hydrate_case_from_portal(db, case, max_age_seconds=max_age) or portal_bundle
            new_hydrated = ((case.details or {}).get("portal_context") or {}).get("hydrated_at")
            if new_hydrated and new_hydrated != prev_hydrated:
                mutated = True
        except Exception as exc:
            db.rollback()
            portal_bundle = (case.details or {}).get("portal_context") or {}
            print(f"DEBUG: portal hydrate failed for {case_ref}: {exc}")
        if flush_queued_outbound(db, case_id=case.id):
            mutated = True
        try:
            from app.agents.intake import confirmation

            nid = resolve_numeric_id(case)
            ov = (portal_bundle or {}).get("overview") if isinstance(portal_bundle, dict) else None
            if nid and confirmation.stage_of(case) is None and confirmation.is_emailed_status(nid, ov):
                if confirmation.analyse(db, case, trigger="case_open", note="Analysed when case was opened"):
                    mutated = True
        except Exception as exc:
            db.rollback()
            print(f"DEBUG: confirmation auto-analyse on case open failed for {case_ref}: {exc}")
        if mutated:
            db.commit()
            case = _get_case(db, case.case_ref)
    # An offer letter generated earlier on the Broker Portal must show under Documents. Done after the
    # response (no added latency); the UI re-reads while `documents_syncing` is true.
    documents_syncing = False
    try:
        from app.agents.case_documents import is_syncing, mark_sync_started, needs_offer_letter_check, sync_in_background

        if resolve_numeric_id(case) and needs_offer_letter_check(case) and not is_syncing(case) and not busy:
            mark_sync_started(db, case)
            background_tasks.add_task(sync_in_background, case.case_ref)
        documents_syncing = is_syncing(case)
    except Exception:
        documents_syncing = False
    messages = db.query(InboundMessage).filter(InboundMessage.case_id == case.id).order_by(InboundMessage.id).all()
    attachments = db.query(IntakeAttachment).filter(IntakeAttachment.case_id == case.id).order_by(IntakeAttachment.id).all()
    requests = db.query(OutboundRequest).filter(OutboundRequest.case_id == case.id).order_by(OutboundRequest.id).all()
    graph_ids = {m.graph_message_id: m.id for m in messages if m.graph_message_id}
    reviews = db.query(ReviewItem).filter(ReviewItem.case_id == case.id).order_by(ReviewItem.id).all()
    history = db.query(AuditLog).filter(AuditLog.case_id == case.id).order_by(AuditLog.id).all()
    stored = (case.details or {}).get("portal_context") or {}
    members_payload = [
        {
            "full_name": m.full_name,
            "dob": _iso(m.dob),
            "gender": m.gender,
            "relation": m.relation,
            "nationality": m.nationality,
            "emirate": m.emirate,
            "category": m.category,
            "source": m.source,
            "confidence": m.confidence,
            "emirates_id": _mask_id((m.extra or {}).get("emirates_id")),
            "passport_number": _mask_id((m.extra or {}).get("passport_number")),
            "id_expiry": (m.extra or {}).get("emirates_id_expiry") or (m.extra or {}).get("passport_expiry"),
        }
        for m in case.members
    ]
    if not members_payload and portal_bundle.get("members"):
        members_payload = [
            {
                "full_name": m.get("full_name"),
                "dob": m.get("dob").isoformat() if hasattr(m.get("dob"), "isoformat") else m.get("dob"),
                "gender": m.get("gender"),
                "relation": m.get("relation"),
                "nationality": m.get("nationality"),
                "emirate": m.get("emirate"),
                "category": m.get("category"),
                "source": "portal",
                "confidence": m.get("confidence"),
            }
            for m in portal_bundle["members"]
        ]
    case_details = case.details or {}
    return {
        **_case_summary(case),
        "members": members_payload,
        # What the broker's forwarded conversation and any passports / Emirates IDs told us
        "thread_context": case_details.get("thread_context"),
        "thread_history": case_details.get("thread_history") or [],
        "identity_documents": case_details.get("identity_documents") or [],
        "identity_conflicts": case_details.get("identity_conflicts") or [],
        "unmatched_identity_documents": case_details.get("unmatched_identity_documents") or [],
        "client_phone": case_details.get("client_phone"),
        "current_insurer": case_details.get("current_insurer"),
        "target_premium": case_details.get("target_premium"),
        "policy_effective_date": case_details.get("policy_effective_date"),
        "policy_effective_date_source": case_details.get("policy_effective_date_source"),
        "portal_push_error": case_details.get("portal_push_error"),
        "portal_tobs": portal_bundle.get("tobs") or stored.get("tobs") or [],
        "portal_variations": portal_bundle.get("variations") or stored.get("variations") or [],
        "portal_loadings": portal_bundle.get("loadings") or stored.get("loadings") or None,
        "portal_overview": portal_bundle.get("overview") or stored.get("overview") or {},
        "documents_syncing": documents_syncing,
        "max_working": busy,
        "messages": [
            {
                "id": m.id,
                "channel": m.channel,
                "from": m.sender_email,
                "subject": m.subject,
                "body": strip_quoted(m.body_text)[:3000],
                "received_at": _iso(m.received_at),
                "classification": m.classification,
                "confidence": m.classification_confidence,
                "match_method": m.match_method,
                "status": m.status,
            }
            for m in messages
        ],
        "attachments": [
            {
                "id": a.id,
                "filename": a.filename,
                "doc_type": a.doc_type,
                "content_type": a.content_type,
                "size_bytes": a.size_bytes,
                "confidence": a.doc_type_confidence,
                "extraction": a.extraction_status,
            }
            for a in attachments
        ],
        "requests": [
            {
                "id": r.id,
                "type": r.request_type,
                "channel": r.channel,
                "status": r.status,
                "to": r.to_email,
                "subject": r.subject,
                "body": r.body,
                "items": _display_items(r.items),
                "reminders": r.reminder_count,
                "sent_at": _iso(r.sent_at),
                "next_reminder_at": _iso(r.next_reminder_at),
                "created_at": _iso(r.created_at),
                "error": r.error,
                "reply_to_message_id": graph_ids.get(r.reply_to_graph_message_id) if r.reply_to_graph_message_id else None,
            }
            for r in requests
        ],
        "reviews": [_review_dict(r) for r in reviews],
        "history": [_audit_row_payload(h, case.case_ref) for h in history],
        "ai_maf": [
            {
                "id": row.id,
                "source": row.source,
                "status": row.status,
                "overall_confidence": row.overall_confidence,
                "data": row.data,
                "context": row.context,
                "message_id": row.message_id,
                "attachment_id": row.attachment_id,
                "created_at": _iso(row.created_at),
            }
            for row in db.query(AiMaf).filter(AiMaf.case_id == case.id).order_by(AiMaf.id.desc()).all()
        ],
    }


@router.get("/maf-template", dependencies=[Depends(require_intake_key)])
def maf_template():
    from app.services.document_intelligence.maf_schema import field_definitions

    return field_definitions()


@router.get("/cases/{case_ref}/attachments/{attachment_id}", dependencies=[Depends(require_intake_key)])
def download_attachment(
    case_ref: str,
    attachment_id: int,
    disposition: str = Query(default="attachment", pattern="^(attachment|inline)$"),
    db: Session = Depends(agent_db),
):
    """Download or inline-view a case document stored by the intake agent."""
    case = _get_case(db, case_ref)
    row = (
        db.query(IntakeAttachment)
        .filter(IntakeAttachment.id == attachment_id, IntakeAttachment.case_id == case.id)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Attachment not found on this case")
    path = Path(row.storage_path or "")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Attachment file is missing from storage")
    filename = row.filename or path.name
    media = row.content_type or "application/octet-stream"
    return FileResponse(
        path,
        media_type=media,
        filename=filename,
        content_disposition_type=disposition,
    )


@router.get("/cases/{case_ref}/maf-prefill", dependencies=[Depends(require_intake_key)])
def maf_prefill(case_ref: str, db: Session = Depends(agent_db)):
    """Pre-filled MAF for the portal screen. Fields with needs_review=true must be checked by the user."""
    from app.services.document_intelligence.maf_schema import field_definitions

    case = _get_case(db, case_ref)
    prefill = (case.details or {}).get("maf_prefill")
    if not prefill:
        raise HTTPException(status_code=404, detail=f"No MAF has been read for case {case.case_ref} yet")
    return {
        "case_ref": case.case_ref,
        "status": case.status,
        "template": field_definitions(),
        "prefill": prefill,
        "confirmed_by": (case.details or {}).get("maf_confirmed_by"),
    }


class MafConfirmRequest(BaseModel):
    confirmed_by: str
    corrections: Dict[str, Any] = Field(default_factory=dict, description="field_path -> corrected value, e.g. members[0].physical.weight_kg")


@router.post("/cases/{case_ref}/maf-confirm", dependencies=[Depends(require_intake_key)])
def maf_confirm(case_ref: str, body: MafConfirmRequest, db: Session = Depends(agent_db)):
    from app.agents.intake.pipeline import confirm_maf

    case = _get_case(db, case_ref)
    if not (case.details or {}).get("maf_prefill"):
        raise HTTPException(status_code=409, detail="No MAF to confirm for this case")
    confirm_maf(db, case, body.confirmed_by, body.corrections)
    db.commit()
    return {"case_ref": case.case_ref, "status": case.status}


class MafLinkRequest(BaseModel):
    requested_by: str


@router.post("/cases/{case_ref}/maf-link", dependencies=[Depends(require_intake_key)])
def send_maf_link(case_ref: str, body: MafLinkRequest, db: Session = Depends(agent_db)):
    """Broker-initiated MAF link to the client (sent directly, or drafted for approval in shadow mode)."""
    from app.agents.audit import audit
    from app.agents.intake.pipeline import IntakeConfig
    from app.agents.models import CaseStatus
    from app.services import broker_comms

    case = _get_case(db, case_ref)
    if not settings.MAF_LINK_SECRET:
        raise HTTPException(status_code=503, detail="MAF_LINK_SECRET is not configured")
    request = broker_comms.send_maf_link(db, case, IntakeConfig.load(db))
    if case.status in (CaseStatus.RECEIVED, CaseStatus.READY_FOR_MAF):
        case.status = CaseStatus.MAF_SENT
    audit(db, "maf_link_requested", "case", case.case_ref, case_id=case.id, actor=f"user:{body.requested_by}")
    db.commit()
    return {"case_ref": case.case_ref, "request_id": request.id, "request_status": request.status, "to": request.to_email}


_CONFIRMATION_VIEWS = {
    "to_send": ("analysed",),
    "in_progress": ("collecting", "pending_approval", "manual"),
    "done": ("confirmed", "closed"),
}
_CONFIRM_SYNC_LAST: Dict[str, float] = {}


def _confirmation_scope_clause(db: Session, x_user_id: Optional[str]):
    """Admins see every case's confirmation; a signed-in broker sees only their own broker/company cases."""
    from sqlalchemy import cast, false, func, or_
    from sqlalchemy.dialects.postgresql import JSONB
    from app.integrations.portal_session import get_session, is_admin

    me = (x_user_id or "").strip().lower()
    if not me or is_admin(db, me):
        return None
    sess = get_session(db, me)
    profile = (sess or {}).get("profile") or {}
    dir_hit: Dict[str, Any] = {}
    try:
        from app.integrations import broker_directory

        dir_hit = broker_directory.find(db, me) or {}
    except Exception:
        dir_hit = {}

    d = cast(IntakeCase.details, JSONB)
    clauses = [
        func.lower(func.coalesce(IntakeCase.broker_email, "")) == me,
        func.lower(func.coalesce(IntakeCase.broker_id, "")) == me,
        func.lower(func.coalesce(d["owner_user_id"].astext, "")) == me,
        func.lower(func.coalesce(d["broker_user_id"].astext, "")) == me,
        func.lower(func.coalesce(d["assigned_broker_email"].astext, "")) == me,
        func.lower(func.coalesce(d["confirmation"]["broker_email"].astext, "")) == me,
    ]
    generic_companies = {"", "maxhealth", "max health"}
    for raw_comp in (profile.get("company_name"), dir_hit.get("broker_name")):
        comp = str(raw_comp or "").strip().lower()
        if comp and comp not in generic_companies:
            clauses.extend([
                func.lower(func.trim(func.coalesce(d["portal_sync"]["broker_company"].astext, ""))) == comp,
                func.lower(func.trim(func.coalesce(d["confirmation"]["broker_company"].astext, ""))) == comp,
                func.lower(func.trim(func.coalesce(IntakeCase.broker_name, ""))) == comp,
            ])
    generic_names = {"", "max ai", "maxai", "maxai .", "admin", "maxhealth admin", "maxhealth", "web admin"}
    for raw_name in (profile.get("name"), dir_hit.get("agent_name")):
        nm = str(raw_name or "").strip().lower()
        if nm and nm not in generic_names and nm != me:
            clauses.extend([
                func.lower(func.trim(func.coalesce(d["portal_sync"]["broker_name"].astext, ""))) == nm,
                func.lower(func.trim(func.coalesce(d["portal_sync"]["assigned_to_agent"].astext, ""))) == nm,
                func.lower(func.trim(func.coalesce(d["confirmation"]["broker_name"].astext, ""))) == nm,
                func.lower(func.trim(func.coalesce(IntakeCase.broker_name, ""))) == nm,
            ])
    return or_(*clauses) if clauses else false()


def _small_lookup(db: Session, rows: List[Dict[str, Any]]) -> Dict[str, IntakeCase]:
    """Targeted lookup for a small batch of portal rows (avoids scanning all 25k intake_cases)."""
    from app.integrations.portal_case_sync import lookup_for_rows

    return lookup_for_rows(db, rows)


def _live_catchup_confirmations(
    db: Session, x_user_id: Optional[str], *, force: bool = False, max_analyse: int = 2
) -> None:
    """Pull the newest Active Cases using the viewer's own portal session and analyse any newly Emailed ones.
    UAT Drafts with an offer letter are left to the worker: that portal check takes seconds per case."""
    import time as _time
    from datetime import datetime, timedelta, timezone

    from app.agents.settings_store import get_setting

    key = (x_user_id or "_anon_").strip().lower()
    now_m = _time.monotonic()
    if not force and now_m - _CONFIRM_SYNC_LAST.get(key, 0.0) < 90.0:
        return
    _CONFIRM_SYNC_LAST[key] = now_m
    try:
        from app.agents.intake import confirmation
        from app.integrations.broker_case_create import BrokerCaseCreator
        from app.integrations.portal_case_sync import _filter_payload, fetch_portal_cases_page, tag_individual, upsert_portal_case

        if not confirmation.enabled(db):
            return
        creator = BrokerCaseCreator()
        creator.ensure_auth()
        rows, _total = fetch_portal_cases_page(creator, page_no=1, page_size=25, include_archived=False)
        try:
            ep = _filter_payload(1, 15, include_archived=False, individual_only=True)
            ep["status"] = 5  # Emailed anywhere in Active Cases (even older pages)
            eresp = creator.http.post(f"{creator.broker_base}/api/case/gets", headers=creator._headers(), json=ep, timeout=8.0)
            ebody = creator._unwrap(eresp, expect_success=True)
            edata = ebody.get("data") if isinstance(ebody, dict) else ebody
            erows = tag_individual([r for r in ((edata.get("items") if isinstance(edata, dict) else None) or []) if isinstance(r, dict)])
            seen_ids = {r.get("id") for r in rows if isinstance(r, dict)}
            for er in erows:
                if isinstance(er, dict) and er.get("id") not in seen_ids:
                    rows.append(er)
                    seen_ids.add(er.get("id"))
        except Exception:
            pass
        if not rows:
            return
        index = _small_lookup(db, rows)
        touched_cases: List[IntakeCase] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            c, _act = upsert_portal_case(db, row, index=index)
            if c is not None:
                touched_cases.append(c)
        db.commit()
        try:
            window_days = int(get_setting(db, "confirm_watch_days") or 60)
        except (TypeError, ValueError):
            window_days = 60
        since = datetime.now(timezone.utc) - timedelta(days=max(window_days, 1))
        analysed_emailed = 0
        for c in touched_cases:
            if analysed_emailed >= max_analyse:
                break
            disp = str(((c.details or {}).get("portal_sync") or {}).get("display_status") or "").lower()
            blk = confirmation.block_of(c)
            needs_repair = blk.get("stage") == confirmation.STAGE_ANALYSED and not blk.get("portal_status")
            issued = confirmation._issued_on(c)
            if not needs_repair and issued is not None and issued < since:
                continue
            if needs_repair or (confirmation.stage_of(c) is None and ("emailed" in disp or "offered" in disp)):
                try:
                    confirmation.analyse(
                        db,
                        c,
                        trigger="portal_watch",
                        note=f"Analysed: the case is {((c.details or {}).get('portal_sync') or {}).get('display_status') or 'Emailed'} on the Broker Portal",
                    )
                    analysed_emailed += 1
                except Exception as exc:
                    print(f"DEBUG: live confirmation analyse failed for {c.case_ref}: {exc}")
        if analysed_emailed:
            db.commit()
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        print(f"DEBUG: live confirmation catch-up skipped ({key}): {exc}")


def _bg_catchup_confirmations(user_email: Optional[str]) -> None:
    from app.agents.db import agent_session
    from app.integrations.portal_session import acting_as

    try:
        with acting_as(user_email), agent_session() as bdb:
            _live_catchup_confirmations(bdb, user_email, force=False, max_analyse=4)
    except Exception as exc:
        print(f"DEBUG: bg confirmation catch-up failed: {exc}")


@router.get("/confirmations", dependencies=[Depends(require_intake_key)])
def list_confirmations(
    background_tasks: BackgroundTasks,
    view: str = Query(default="to_send"),
    q: Optional[str] = Query(default=None),
    since: Optional[str] = Query(default=None, description="ISO time the page was last opened; counts what is new since"),
    refresh: bool = Query(default=False, description="Force live Broker Portal catch-up now"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    x_user_id: Optional[str] = Header(default=None),
    db: Session = Depends(agent_db),
):
    """Cases with a confirm-case checklist: what is missing per case, and whether the request went to the broker."""
    from sqlalchemy import cast, func, or_
    from sqlalchemy.dialects.postgresql import JSONB

    if refresh:
        _live_catchup_confirmations(db, x_user_id, force=True, max_analyse=3)
    elif not since:
        background_tasks.add_task(_bg_catchup_confirmations, x_user_id)

    scope_clause = _confirmation_scope_clause(db, x_user_id)
    stage = cast(IntakeCase.details, JSONB)["confirmation"]["stage"].astext
    has_items = func.jsonb_array_length(func.coalesce(cast(IntakeCase.details, JSONB)["confirmation"]["items"], cast("[]", JSONB))) > 0

    from app.integrations.portal_case_sync import individual_case_clause

    def _scoped(qry):
        qry = qry.filter(individual_case_clause())
        return qry.filter(scope_clause) if scope_clause is not None else qry

    counts = {
        name: _scoped(db.query(func.count(IntakeCase.id)).filter(stage.in_(stages), has_items)).scalar() or 0
        for name, stages in _CONFIRMATION_VIEWS.items()
    }
    new_count = 0
    if since:
        conf = cast(IntakeCase.details, JSONB)["confirmation"]
        cutoff = since.replace("Z", "+00:00")
        new_count = (
            _scoped(
                db.query(func.count(IntakeCase.id)).filter(
                    stage == "analysed",
                    has_items,
                    # something still missing, and Max analysed it (or the broker wrote in) after the page was last opened
                    func.jsonb_array_length(func.coalesce(conf["items"], cast("[]", JSONB))) > 0,
                    or_(conf["first_analysed_at"].astext > cutoff, conf["broker_asked_at"].astext > cutoff),
                )
            ).scalar()
            or 0
        )
    counts["new"] = new_count
    query = _scoped(db.query(IntakeCase).filter(stage.in_(_CONFIRMATION_VIEWS.get(view, _CONFIRMATION_VIEWS["to_send"])), has_items))
    if q and q.strip():
        like = f"%{_escape_like(' '.join(q.split()))}%"
        det = cast(IntakeCase.details, JSONB)
        query = query.filter(or_(*(
            col.ilike(like, escape="\\")
            for col in (
                IntakeCase.case_ref, IntakeCase.portal_case_id, IntakeCase.client_name, IntakeCase.client_email,
                IntakeCase.broker_name, IntakeCase.broker_email,
                det["confirmation"]["broker_email"].astext, det["confirmation"]["broker_company_name"].astext,
                det["confirmation"]["portal_status"].astext, det["portal_sync"]["display_status"].astext,
                det["portal_sync"]["broker_company"].astext, det["confirmation_send_to"].astext,
            )
        )))
    total = query.count()
    asked = cast(IntakeCase.details, JSONB)["confirmation"]["broker_asked_at"].astext
    rows = query.order_by(asked.desc().nullslast(), IntakeCase.updated_at.desc()).offset(offset).limit(limit).all()
    from app.agents import working as _working

    busy = _working.current(db, [c.case_ref for c in rows])
    items = []
    for case in rows:
        summary = _case_summary(case, include_members=False)
        conf = summary.get("confirmation") or {}
        sync_st = summary.get("portal_display_status")
        conf_st = conf.get("portal_status")
        effective_st = conf_st if (str(sync_st or "").lower() == "draft" and str(conf_st or "").lower().startswith("emailed")) else (sync_st or conf_st)
        items.append({
            "case_ref": case.case_ref,
            "portal_case_id": case.portal_case_id,
            "origin_label": summary.get("origin_label"),
            "client": case.client_name,
            "broker_name": case.broker_name or conf.get("broker_name"),
            "broker_company": conf.get("broker_company") or summary.get("broker_company_name"),
            "broker_email": (case.broker_email or conf.get("broker_email") or None),
            "client_email": (case.client_email or (block_of_case(case) or {}).get("client_email") or None),
            "send_to": (case.details or {}).get("confirmation_send_to"),
            "portal_status": effective_st,
            "confirmation": conf,
            "max_working": busy.get((case.case_ref or "").upper()),
        })
    return {"view": view, "counts": counts, "total": total, "items": items}


class ConfirmationSendRequest(BaseModel):
    requested_by: Optional[str] = None
    to_email: Optional[str] = None
    client_approved: bool = False


@router.post("/cases/{case_ref}/confirmation/analyse", dependencies=[Depends(require_intake_key)])
def analyse_confirmation(case_ref: str, body: ConfirmationSendRequest, db: Session = Depends(agent_db)):
    """Work out the missing confirmation documents now (sends nothing)."""
    from app.agents import working
    from app.agents.intake import confirmation

    case = _get_case(db, case_ref)
    if working.current(db, [case.case_ref]):
        raise HTTPException(status_code=409, detail="Max is reading an email for this case right now. It will update the checklist in a moment.")
    _lock_case(db, case)
    try:
        block = confirmation.analyse(db, case, trigger="manual_analyse", note=f"Analysed on request{(' by ' + body.requested_by) if body.requested_by else ''}")
    except Exception as exc:
        raise HTTPException(status_code=409, detail=str(exc)[:500])
    if block is None:
        raise HTTPException(status_code=409, detail="Confirmation documents are off, or the case has no Broker Portal id.")
    db.commit()
    return {"case_ref": case.case_ref, "confirmation": _confirmation_view(block_of_case(case), db)}


@router.post("/cases/{case_ref}/confirmation/send", dependencies=[Depends(require_intake_key)])
def send_confirmation_request(
    case_ref: str, body: ConfirmationSendRequest, x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)
):
    """A person sends this broker the list of documents needed to confirm the case; Max then follows it up."""
    from app.agents import working
    from app.agents.intake import confirmation

    case = _get_case(db, case_ref)
    if working.current(db, [case.case_ref]):
        raise HTTPException(status_code=409, detail="Max is reading an email for this case right now. Try again once it has finished.")
    _lock_case(db, case)
    try:
        if body.client_approved:
            if confirmation.stage_of(case) is None:
                confirmation.analyse(db, case, trigger="manual_approval", note="Client approval recorded")
            confirmation.mark_client_approved(
                case,
                by=body.requested_by or x_user_id,
                note="Client approval recorded" + (f" by {body.requested_by}" if body.requested_by else ""),
            )
        confirmation.send_request(db, case, to_email=body.to_email, by=body.requested_by, sender_email=x_user_id)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    db.commit()
    sent = (
        db.query(OutboundRequest)
        .filter(OutboundRequest.case_id == case.id, OutboundRequest.request_type == "confirmation_docs")
        .order_by(OutboundRequest.id.desc())
        .first()
    )
    if sent is not None and sent.status != "sent":
        # Never leave a request half-sent without telling the person who pressed the button.
        raise HTTPException(status_code=502, detail=f"The email was not sent ({sent.status}): {str(sent.error or 'unknown error')[:300]}")
    return {
        "case_ref": case.case_ref,
        "to": sent.to_email if sent else case.broker_email,
        "request_status": sent.status if sent else None,
        "confirmation": _confirmation_view(block_of_case(case), db),
    }


def block_of_case(case: IntakeCase) -> Any:
    return (case.details or {}).get("confirmation")


@router.get("/maf-link/verify", dependencies=[Depends(require_intake_key)])
def verify_maf_link(token: str):
    from app.agents.maf_link import InvalidMafToken, verify_token

    try:
        data = verify_token(token)
    except InvalidMafToken as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    return {"case_ref": data["case"], "recipient": data["to"], "expires_at": data["exp"]}


# ---------------------------------------------------------------------------
# Public client MAF (signed link — no portal login, no X-Intake-Key)
# ---------------------------------------------------------------------------


def _public_maf_case(db: Session, token: str) -> tuple:
    from app.agents.maf_link import InvalidMafToken, verify_token

    try:
        data = verify_token(token)
    except InvalidMafToken as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    case = _get_case(db, data["case"])
    return case, data


@router.get("/public/maf")
def public_maf_form(token: str = Query(...), db: Session = Depends(agent_db)):
    """Client-facing MAF bootstrap: case members + template. Auth is the signed token only."""
    from app.integrations.tob_processing import case_has_tob
    from app.services.document_intelligence.maf_schema import field_definitions

    case, data = _public_maf_case(db, token)
    details = case.details or {}
    already = bool(details.get("maf_prefill"))
    return {
        "case_ref": case.case_ref,
        "client_name": case.client_name,
        "recipient": data.get("to"),
        "expires_at": data.get("exp"),
        "status": case.status,
        "already_submitted": already,
        "confirmed_by": details.get("maf_confirmed_by"),
        "needs_tob": not case_has_tob(case),
        "template": field_definitions(),
        "members": [
            {
                "full_name": m.full_name,
                "dob": _iso(m.dob),
                "gender": m.gender,
                "relation": m.relation,
                "nationality": m.nationality,
                "emirate": m.emirate,
            }
            for m in case.members
        ],
        "prefill": details.get("maf_prefill") if already else None,
    }


class PublicMafMember(BaseModel):
    fields: Dict[str, Any] = Field(default_factory=dict)
    declarations: List[Dict[str, Any]] = Field(default_factory=list)


class PublicMafSubmit(BaseModel):
    token: str
    members: List[PublicMafMember]


def _public_maf_finish(
    db: Session,
    case: IntakeCase,
    members: List[Dict[str, Any]],
    submitted_by: str,
    tob: Optional[tuple] = None,
) -> Dict[str, Any]:
    from app.agents.intake.pipeline import submit_client_maf
    from app.agents.models import CaseStatus
    from app.integrations.tob_processing import attach_client_tob, case_has_tob

    if (case.details or {}).get("maf_prefill") and case.status in (
        CaseStatus.MAF_RECEIVED,
        CaseStatus.READY_FOR_UNDERWRITING,
    ):
        raise HTTPException(status_code=409, detail="A Medical Application Form has already been received for this case")
    try:
        prefill = submit_client_maf(db, case, members, submitted_by=submitted_by)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    tob_uploaded = False
    if tob:
        content, filename, media = tob
        if content:
            try:
                attach_client_tob(db, case, content, filename, media)
                tob_uploaded = True
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))

    has_tob = case_has_tob(case)
    message = "Thank you. Your Medical Application Form has been received by MaxHealth."
    if tob_uploaded:
        message += " Your Table of Benefits was saved with the case."
    elif not has_tob:
        message += (
            " If you have a current Table of Benefits (TOB) PDF, reply to our email with it attached "
            "(optional but helpful)."
        )
    return {
        "ok": True,
        "case_ref": case.case_ref,
        "status": case.status,
        "members": len(prefill.get("members") or []),
        "tob_uploaded": tob_uploaded,
        "needs_tob": not has_tob,
        "message": message,
    }


@router.post("/public/maf")
async def public_maf_submit(request: Request, db: Session = Depends(agent_db)):
    """
    Client submits the completed MAF (JSON or multipart).
    Multipart may include an optional `tob` file (PDF/image) alongside `token` + `members` JSON.
    """
    content_type = (request.headers.get("content-type") or "").lower()
    tob_payload: Optional[tuple] = None
    if "multipart/form-data" in content_type:
        form = await request.form()
        token = str(form.get("token") or "")
        members_raw = form.get("members")
        if hasattr(members_raw, "read"):
            members_raw = (await members_raw.read()).decode("utf-8")  # type: ignore[union-attr]
        members_raw = str(members_raw or "")
        tob_field = form.get("tob")
        if tob_field is not None and hasattr(tob_field, "filename") and tob_field.filename:
            tob_bytes = await tob_field.read()  # type: ignore[union-attr]
            tob_payload = (tob_bytes, str(tob_field.filename), getattr(tob_field, "content_type", None))
        if not token or not members_raw:
            raise HTTPException(status_code=422, detail="token and members are required")
        try:
            members_data = json.loads(members_raw)
            parsed = [PublicMafMember.model_validate(m) for m in members_data]
        except (json.JSONDecodeError, ValidationError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid members payload: {exc}") from exc
        case, data = _public_maf_case(db, token)
        result = _public_maf_finish(
            db,
            case,
            [m.model_dump() for m in parsed],
            submitted_by=str(data.get("to") or "maf-link"),
            tob=tob_payload,
        )
    else:
        try:
            body = PublicMafSubmit.model_validate(await request.json())
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        case, data = _public_maf_case(db, body.token)
        result = _public_maf_finish(
            db,
            case,
            [m.model_dump() for m in body.members],
            submitted_by=str(data.get("to") or "maf-link"),
        )
    db.commit()
    return result


# ---------------------------------------------------------------------------
# Triage (green / critical rules) and agent status
# ---------------------------------------------------------------------------


@router.get("/triage/metrics", dependencies=[Depends(require_intake_key)])
def triage_metrics():
    from app.agents.intake.triage import metric_catalog

    return metric_catalog()


class TriagePreview(BaseModel):
    rules: List[Dict[str, Any]]


@router.post("/triage/preview", dependencies=[Depends(require_intake_key)])
def triage_preview(body: TriagePreview, db: Session = Depends(agent_db)):
    """Dry run: how the given (unsaved) rules would classify every open case. Nothing is changed."""
    from app.agents.intake.triage import evaluate, validate_rules
    from app.agents.models import CaseStatus

    try:
        rules = validate_rules(body.rules)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    cases = db.query(IntakeCase).filter(IntakeCase.status.in_(CaseStatus.OPEN)).order_by(IntakeCase.id.desc()).limit(500).all()
    results = [{"case_ref": c.case_ref, "client": c.client_name, **evaluate(c, rules)} for c in cases if c.members]
    return {"checked": len(results), "critical": sum(r["level"] == "critical" for r in results), "cases": results}


class TriageRun(BaseModel):
    requested_by: str


@router.post("/cases/{case_ref}/triage", dependencies=[Depends(require_intake_key)])
def rerun_triage(case_ref: str, body: TriageRun, db: Session = Depends(agent_db)):
    """Re-check the case against the current rules and move it on (green) or hold it (critical)."""
    from app.agents.audit import audit
    from app.agents.intake.pipeline import IntakeConfig, advance_case
    from app.agents.models import CaseStatus

    case = _get_case(db, case_ref)
    if case.status in (CaseStatus.CLOSED, CaseStatus.ENQUIRY):
        raise HTTPException(status_code=409, detail=f"Case {case.case_ref} is {case.status}")
    audit(db, "triage_rerun_requested", "case", case.case_ref, case_id=case.id, actor=f"user:{body.requested_by}")
    outcome = advance_case(db, case, IntakeConfig.load(db))
    db.commit()
    return {"case_ref": case.case_ref, "status": case.status, "outcome": outcome, "triage": (case.details or {}).get("triage")}


class AskMaxHistoryTurn(BaseModel):
    role: str
    text: str
    case_ref: Optional[str] = None


class AskMaxRequest(BaseModel):
    message: str = Field(..., min_length=1)
    case_ref: Optional[str] = None
    requested_by: Optional[str] = None
    history: Optional[List[AskMaxHistoryTurn]] = None
    # Local storage paths from POST /intake/ask/stage-files (TOB / census attach from Ask Max UI).
    file_paths: Optional[List[str]] = None


def _ask_max_history(body: AskMaxRequest) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for h in body.history or []:
        row: Dict[str, Any] = {"role": h.role, "text": h.text}
        if h.case_ref:
            row["case_ref"] = h.case_ref
        out.append(row)
    return out


@router.post("/ask/stage-files", dependencies=[Depends(require_intake_key)])
async def ask_max_stage_files(files: List[UploadFile] = File(...)):
    """Stage Ask Max attachments onto agent storage so portal uploads can use local paths."""
    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded.")
    out: List[Dict[str, Any]] = []
    for upload in files[:8]:
        content = await upload.read()
        if len(content) > 25 * 1024 * 1024:
            raise HTTPException(status_code=413, detail=f"{upload.filename} is too large (max 25 MB)")
        meta = save_bytes(content, upload.filename or "attachment")
        out.append(
            {
                "filename": meta["filename"],
                "storage_path": meta["storage_path"],
                "size_bytes": meta["size_bytes"],
                "sha256": meta["sha256"],
            }
        )
    return {"files": out}


@router.post("/ask", dependencies=[Depends(require_intake_key)])
def ask_max(body: AskMaxRequest, db: Session = Depends(agent_db)):
    """Natural-language Ask Max console — members / TOBs / variations / portal actions."""
    from app.agents.intake.ask_max import answer_ask_max
    from app.integrations.portal_session import acting_user

    return answer_ask_max(
        db,
        message=body.message,
        case_ref=body.case_ref,
        requested_by=acting_user() or body.requested_by,
        history=_ask_max_history(body),
        file_paths=body.file_paths,
    )


def _memory_user() -> str:
    from app.integrations.portal_session import acting_user

    user = acting_user()
    if not user:
        raise HTTPException(status_code=401, detail="Sign in to Max to use conversation memory.")
    return user


@router.post("/ask/memory/fold", dependencies=[Depends(require_intake_key)])
def ask_memory_fold():
    """Session ended (tab closed / logout) or started (login): fold this broker's recent turns into their memory."""
    from app.agents.intake import ask_memory

    ask_memory.fold_async(_memory_user())
    return {"ok": True}


@router.get("/ask/memory", dependencies=[Depends(require_intake_key)])
def ask_memory_get(db: Session = Depends(agent_db)):
    """What Max remembers about the signed-in broker's earlier conversations, with a 'welcome back' recap.

    Turns not yet folded (tab closed without the fold call reaching us) are folded first, so the recap is current."""
    from app.agents.intake import ask_memory

    user = _memory_user()
    mem = ask_memory.load(db, user)
    if mem["pending"] and ask_memory.fold(db, user):
        db.commit()
        mem = ask_memory.load(db, user)
    recent = [p["text"] for p in mem["pending"] if p.get("role") == "user"][-3:]
    return {
        "summary": mem["summary"],
        "recap": mem.get("recap"),
        "cases": mem["cases"][:6],
        "recent_asks": recent,
        "last_session_at": mem.get("recap_session_at") or mem.get("updated_at"),
    }


@router.delete("/ask/memory", dependencies=[Depends(require_intake_key)])
def ask_memory_forget(db: Session = Depends(agent_db)):
    """The broker asks Max to forget their earlier conversations."""
    from app.agents.intake import ask_memory

    ask_memory.forget(db, _memory_user())
    db.commit()
    return {"ok": True}


@router.post("/ask/stream", dependencies=[Depends(require_intake_key)])
def ask_max_stream(body: AskMaxRequest, db: Session = Depends(agent_db)):
    """SSE stream for Ask Max — LLM plan stages live, then structured answer chunks."""
    import json
    import queue
    import threading

    from fastapi.responses import StreamingResponse
    from app.agents.db import agent_session
    from app.agents.intake.ask_max import answer_ask_max

    history = _ask_max_history(body)
    from app.integrations.portal_session import acting_as, acting_user

    user = acting_user()

    def events():
        def emit(obj: Dict[str, Any]) -> str:
            return f"data: {json.dumps(obj, default=str)}\n\n"

        progress_q: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()

        def on_progress(ev: Dict[str, Any]) -> None:
            progress_q.put(ev)

        result_box: Dict[str, Any] = {"result": None, "error": None}

        def worker() -> None:
            # Own session: the request session must not be shared across the generator + worker.
            try:
                with acting_as(user), agent_session() as wdb:
                    result_box["result"] = answer_ask_max(
                        wdb,
                        message=body.message,
                        case_ref=body.case_ref,
                        requested_by=user or body.requested_by,
                        history=history,
                        on_progress=on_progress,
                        file_paths=body.file_paths,
                    )
            except Exception as exc:
                result_box["error"] = str(exc)
            finally:
                progress_q.put(None)

        yield emit({"type": "status", "text": "Understanding your question…"})
        threading.Thread(target=worker, daemon=True).start()
        try:
            while True:
                item = progress_q.get()
                if item is None:
                    break
                yield emit(item)

            if result_box["error"]:
                yield emit({"type": "error", "text": result_box["error"]})
                yield emit({"type": "done"})
                return

            result = dict(result_box["result"] or {})
            # Stream summary immediately, then members in batches for progressive UI
            members = list(result.pop("members", None) or [])
            variations = list(result.pop("variations", None) or [])
            tobs = list(result.pop("tobs", None) or [])
            loadings = result.pop("loadings", None)
            yield emit(
                {
                    "type": "summary",
                    "text": result.get("text") or "",
                    "case_ref": result.get("case_ref"),
                    "actions": result.get("actions") or [],
                    "member_summary": result.get("member_summary"),
                    "case_card": result.get("case_card"),
                    "search": result.get("search"),
                    "meta": result.get("meta") or {},
                }
            )
            batch = 40
            for i in range(0, len(members), batch):
                yield emit(
                    {
                        "type": "members",
                        "items": members[i : i + batch],
                        "offset": i,
                        "total": len(members),
                    }
                )
            if loadings:
                yield emit({"type": "loadings", "data": loadings})
            if variations:
                yield emit({"type": "variations", "items": variations, "total": len(variations)})
            if tobs:
                yield emit({"type": "tobs", "items": tobs, "total": len(tobs)})
            yield emit({"type": "done"})
        except Exception as exc:
            yield emit({"type": "error", "text": str(exc)})
            yield emit({"type": "done"})

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/status", dependencies=[Depends(require_intake_key)])
def agent_status(db: Session = Depends(agent_db)):
    """What the portal needs to show whether the agent is live: mailbox, worker heartbeat, automation switches."""
    from sqlalchemy import func

    from app.agents.models import AgentJob, InboundMessage
    from app.agents.settings_store import get_setting

    outbound = settings.AGENT_OUTBOUND_MAILBOX or settings.AGENT_MAILBOX
    return {
        "mailbox": settings.AGENT_MAILBOX,
        "outbound_mailbox": outbound,
        "separate_outbound": bool(
            settings.AGENT_MAILBOX
            and outbound
            and settings.AGENT_MAILBOX.lower() != outbound.lower()
        ),
        "graph_configured": bool(settings.GRAPH_TENANT_ID and settings.GRAPH_CLIENT_ID and settings.GRAPH_CLIENT_SECRET and settings.AGENT_MAILBOX),
        "demo_email_enabled": bool(settings.DEMO_SIMULATE_EMAIL),
        "portal_mode": settings.BROKER_PORTAL_MODE,
        "portal_api_url": settings.BROKER_PORTAL_API_URL,
        "portal_ai_url": settings.BROKER_PORTAL_AI_URL,
        "portal_auth_configured": bool(
            settings.BROKER_PORTAL_API_TOKEN
            or (settings.BROKER_PORTAL_EMAIL and settings.BROKER_PORTAL_PASSWORD)
        ),
        "last_job_at": _iso(db.query(func.max(AgentJob.finished_at)).scalar()),
        "last_email_at": _iso(db.query(func.max(InboundMessage.received_at)).filter(InboundMessage.channel == "email").scalar()),
        "assistant_name": get_setting(db, "assistant_name"),
        "auto_send": bool(get_setting(db, "auto_send")),
        "auto_create_green_case": bool(get_setting(db, "auto_create_green_case")),
        "rules_active": sum(1 for r in get_setting(db, "triage_rules") or [] if r.get("enabled", True)),
    }


_REVIEW_WAIT_TEXT = {
    "unknown_sender": "Waiting for you in the Review queue: the sender is not a broker Max knows. Approve it to create the case.",
    "case_creation": "Waiting for approval in the Review queue before the case is created on the Broker Portal.",
    "low_confidence_classification": "Waiting for you in the Review queue: Max is not sure what this email is.",
    "low_confidence_extraction": "Waiting for you in the Review queue: Max could not read some details with confidence.",
    "duplicate_census": "Waiting for you in the Review queue: the members match an existing case.",
    "query_email": "Waiting for you in the Review queue: a question Max could not answer.",
    "processing_error": "Max hit an error reading this email; it is in the Review queue.",
}
_CASE_STATUS_TEXT = {
    "awaiting_info": "Asked the sender for the details still missing to create the Draft",
    "on_hold": "On hold: open the case to see why",
    "ready_for_maf": "Draft created on the Broker Portal",
    "maf_sent": "Draft created; MAF requested",
    "maf_received": "MAF received and read",
    "ready_for_underwriting": "MAF verified",
    "confirmed": "Case confirmed",
    "closed": "Case closed",
    "enquiry": "Answered the sender",
}


@router.get("/working", dependencies=[Depends(require_intake_key)])
def agent_working(minutes: int = Query(default=30, ge=1, le=240), db: Session = Depends(agent_db)):
    """What Max is doing with email right now (queued, being read) and what happened to the emails it just finished."""
    from datetime import datetime, timedelta, timezone

    from app.agents import working as _working

    waiting = (
        db.query(AgentJob)
        .filter(
            AgentJob.job_type.in_((JobType.PROCESS_EMAIL, JobType.IMPORT_OUTLOOK_PUSH, JobType.REPROCESS_ENVELOPE)),
            AgentJob.status == "queued",
        )
        .count()
    )
    since = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    messages = (
        db.query(InboundMessage)
        .filter(InboundMessage.channel == "email", InboundMessage.created_at >= since)
        .order_by(InboundMessage.id.desc())
        .limit(15)
        .all()
    )
    reviews = {
        r.message_id: r
        for r in db.query(ReviewItem).filter(ReviewItem.message_id.in_([m.id for m in messages] or [0])).order_by(ReviewItem.id).all()
    }
    recent = []
    for m in messages:
        case = m.case
        review = reviews.get(m.id)
        attention = False
        if m.status == "failed":
            text, attention = f"Failed: {(m.error or 'unknown error')[:160]}", True
        elif m.status == "ignored":
            text = "Ignored: not a case email"
        elif m.status == "in_review" or (review is not None and review.status == ReviewStatus.OPEN):
            text = _REVIEW_WAIT_TEXT.get(review.reason if review else "", "Waiting for you in the Review queue")
            attention = True
        elif case is not None:
            text = _CASE_STATUS_TEXT.get(case.status, f"Case updated ({case.status})")
            if m.classification == "new_case":
                text = f"Case {case.case_ref} created. {text}"
            attention = case.status == "on_hold"
        else:
            text = "Answered the sender"
        recent.append(
            {
                "id": m.id,
                "sender": m.sender_name or m.sender_email,
                "sender_email": m.sender_email,
                "subject": m.subject,
                "received_at": _iso(m.received_at or m.created_at),
                "case_ref": case.case_ref if case is not None else None,
                "outcome": text,
                "needs_attention": attention,
                "review_id": review.id if review is not None and review.status == ReviewStatus.OPEN else None,
            }
        )
    return {"working": _working.everything(db), "emails_waiting": waiting, "recent": recent}


# ---------------------------------------------------------------------------
# Review queue
# ---------------------------------------------------------------------------


@router.get("/review-queue", dependencies=[Depends(require_intake_key)])
def review_queue(
    status: str = ReviewStatus.OPEN,
    reason: Optional[str] = None,
    limit: int = Query(default=100, le=500),
    db: Session = Depends(agent_db),
):
    from app.services.broker_comms import reconcile_shadow_drafts

    reconcile_shadow_drafts(db)
    db.commit()
    query = db.query(ReviewItem).filter(ReviewItem.status == status)
    if reason:
        query = query.filter(ReviewItem.reason == reason)
    # Newest first — open backlog can be 10k+; ASC + limit hid fresh portal_action items.
    items = query.order_by(ReviewItem.id.desc()).limit(limit).all()
    # One query for every case ref: the agent DB is remote, so a lazy load per item cost ~0.1 s each.
    case_ids = {i.case_id for i in items if i.case_id}
    refs = dict(db.query(IntakeCase.id, IntakeCase.case_ref).filter(IntakeCase.id.in_(case_ids)).all()) if case_ids else {}
    return [_review_dict(item, include_payload=True, case_ref=refs.get(item.case_id)) for item in items]


class ReviewDecision(BaseModel):
    action: str = Field(..., description="approve | reject")
    resolved_by: str
    data: Dict[str, Any] = Field(
        default_factory=dict,
        description="classification / case_ref (classification reviews), attach_to_case_ref (duplicates), "
        "subject / body (draft edits), close_case (no response)",
    )


@router.post("/review-queue/{review_id}", dependencies=[Depends(require_intake_key)])
def resolve_review_item(review_id: int, decision: ReviewDecision, db: Session = Depends(agent_db)):
    from app.agents.intake.review import ReviewBlocked, ReviewError, resolve_review

    try:
        result = resolve_review(db, review_id, decision.action, decision.resolved_by, decision.data)
    except ReviewBlocked as exc:
        # Keep the failure, the missing-info request, and the still-open review.
        db.commit()
        raise HTTPException(status_code=400, detail=str(exc))
    except (ReviewError, ValueError) as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    db.commit()
    return result


# ---------------------------------------------------------------------------
# Portal action ledger: history, undo, bulk batches, portal health, routing feedback
# ---------------------------------------------------------------------------


@router.get("/cases/{case_ref}/portal-runs", dependencies=[Depends(require_intake_key)])
def case_portal_runs(case_ref: str, limit: int = Query(default=50, le=200), db: Session = Depends(agent_db)):
    """Every Broker Portal write made on this case: who, what, read-back result, and whether it can be undone."""
    from app.agents.intake.portal_actions.ledger import serialize_run
    from app.agents.models import PortalActionRun

    case = _get_case(db, case_ref)
    runs = (
        db.query(PortalActionRun)
        .filter(PortalActionRun.case_id == case.id)
        .order_by(PortalActionRun.id.desc())
        .limit(limit)
        .all()
    )
    return {"case_ref": case.case_ref, "runs": [serialize_run(r) for r in runs]}


@router.get("/portal-runs", dependencies=[Depends(require_intake_key), Depends(require_admin)])
def recent_portal_runs(
    limit: int = Query(default=60, le=300),
    channel: Optional[str] = Query(default=None),
    db: Session = Depends(agent_db),
):
    """Every Broker Portal change Max made, newest first, across all cases (the activity feed)."""
    from app.agents.intake.portal_actions.ledger import serialize_run
    from app.agents.models import IntakeCase, PortalActionRun

    q = db.query(PortalActionRun, IntakeCase.case_ref).outerjoin(IntakeCase, IntakeCase.id == PortalActionRun.case_id)
    if channel:
        q = q.filter(PortalActionRun.channel == channel)
    rows = q.order_by(PortalActionRun.id.desc()).limit(limit).all()
    return {"runs": [{**serialize_run(r), "case_ref": ref} for r, ref in rows]}


class PortalRunUndo(BaseModel):
    requested_by: Optional[str] = None


@router.post("/portal-runs/{run_id}/undo", dependencies=[Depends(require_intake_key)])
def undo_portal_run(run_id: int, body: PortalRunUndo, db: Session = Depends(agent_db)):
    """Undo a recorded change. Runs now when the undo action is set to auto; otherwise it is queued for approval."""
    from app.agents.intake.portal_actions.handlers import PortalActionError
    from app.agents.intake.portal_actions.ledger import request_undo

    try:
        result = request_undo(db, run_id, actor=f"user:{body.requested_by or 'ui'}")
    except PortalActionError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    db.commit()
    return result


class PortalBulkRequest(BaseModel):
    action_id: str
    slots: Dict[str, Any] = Field(default_factory=dict)
    case_refs: List[str] = Field(..., min_length=1, max_length=50)
    dry_run: bool = Field(default=True, description="true = show what would change; nothing is written")
    requested_by: Optional[str] = None


@router.post("/portal-actions/bulk", dependencies=[Depends(require_intake_key)])
def bulk_portal_action(body: PortalBulkRequest, db: Session = Depends(agent_db)):
    """Run one change over many cases. Auto actions run; approval actions queue one review item per case."""
    from app.agents.intake.portal_actions.handlers import PortalActionError
    from app.agents.intake.portal_actions.ledger import run_bulk

    try:
        result = run_bulk(
            db,
            action_id=body.action_id,
            slots=body.slots,
            case_refs=body.case_refs,
            actor=f"user:{body.requested_by or 'ui'}",
            dry_run=body.dry_run,
        )
    except PortalActionError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    db.commit()
    return result


@router.get("/portal-health", dependencies=[Depends(require_intake_key)])
def portal_health():
    """Broker Portal health from recent real traffic (server errors in the last few minutes)."""
    from app.agents.intake.portal_actions.handlers import portal_health_summary

    return portal_health_summary()


class AskMaxFeedback(BaseModel):
    message: str = Field(..., min_length=1)
    chosen_action_id: Optional[str] = None
    correct_action_id: Optional[str] = None
    case_ref: Optional[str] = None
    requested_by: Optional[str] = None
    note: Optional[str] = None


@router.post("/ask/feedback", dependencies=[Depends(require_intake_key)])
def ask_max_feedback(body: AskMaxFeedback, db: Session = Depends(agent_db)):
    """'Not this one': records what Max picked and what was meant. Feeds the routing review."""
    from app.agents.audit import audit

    case = _get_case(db, body.case_ref) if body.case_ref else None
    audit(
        db,
        "ask_max_feedback",
        "case" if case else "system",
        case.case_ref if case else "ask_max",
        case_id=case.id if case else None,
        actor=f"user:{body.requested_by}" if body.requested_by else "user:ask_max",
        details={
            "message": body.message[:500],
            "chosen_action_id": body.chosen_action_id,
            "correct_action_id": body.correct_action_id,
            "note": (body.note or "")[:500],
        },
    )
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Control Center: agent settings (Phase 1 slice)
# ---------------------------------------------------------------------------


@settings_router.get("", dependencies=[Depends(require_intake_key)])
def get_agent_settings(db: Session = Depends(agent_db)):
    from app.agents.settings_store import get_all_settings

    return get_all_settings(db)


class SettingsUpdate(BaseModel):
    updated_by: str
    values: Dict[str, Any] = {}
    # Settings to drop back to the shared default for this user
    reset: List[str] = []
    # "me" saves to the signed-in broker's own settings; "default" changes the shared defaults (administrators only)
    scope: str = "me"


@settings_router.put("", dependencies=[Depends(require_intake_key)])
def update_agent_settings(body: SettingsUpdate, db: Session = Depends(agent_db)):
    from app.agents.audit import audit
    from app.agents.settings_store import get_all_settings, get_setting, reset_user_setting, set_setting
    from app.integrations.portal_session import acting_user, is_admin

    user = acting_user()
    from app.agents.settings_store import SHARED_ONLY_KEYS

    if body.scope == "default":
        if not is_admin(db, user):
            raise HTTPException(status_code=403, detail="Only administrators can change the shared defaults.")
        owner = None
    else:
        owner = user  # no signed-in user (internal callers) edits the shared defaults, as before
    if any(key in SHARED_ONLY_KEYS for key in list(body.values) + list(body.reset)):
        if user and not is_admin(db, user):
            raise HTTPException(status_code=403, detail="Only administrators can change who Max may email.")

    changes = {}
    try:
        for key, value in body.values.items():
            changes[key] = {"from": get_setting(db, key), "to": value}
            key_owner = None if key in SHARED_ONLY_KEYS else owner
            set_setting(db, key, value, user or body.updated_by, user=key_owner)
        for key in body.reset:
            if key in SHARED_ONLY_KEYS:
                continue
            if owner:
                reset_user_setting(db, key, owner)
                changes[key] = {"from": get_setting(db, key), "to": "default"}
    except (KeyError, ValueError) as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    audit(
        db, "settings_updated", "agent_settings", "shared defaults" if owner is None else "own settings",
        actor=f"user:{user or body.updated_by}", details=changes,
    )
    db.commit()
    return get_all_settings(db)
