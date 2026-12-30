"""
Broker / client communication for the intake agent.

- What to ask for comes from rules (the pipeline passes the exact items); the assistant persona
  (conversation.py) only writes the greeting and the text around that list, so every request is consistent.
- Conversational replies (RequestType.CONVERSATION) are stored and sent the same way but never get reminders.
- Email-channel requests are replies in the broker's own thread with [MH-xxxxxx] in the subject.
  Portal-channel requests become a portal task plus an email to the broker.
- Shadow mode (auto_send = False): drafts wait in the review queue until a human approves them.
- Unanswered requests get reminders; after max_reminders they are escalated to a human.
"""
import html
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.intake.thread_matching import tag_subject
from app.agents.models import (
    AgentJob,
    Channel,
    InboundMessage,
    IntakeCase,
    JobStatus,
    OutboundRequest,
    RequestStatus,
    RequestType,
    ReviewItem,
    ReviewReason,
    ReviewStatus,
)
from app.agents.queue import JobType, enqueue
from app.agents.intake.contacts import outbound_contact
from app.agents.settings_store import OutboundRecipientBlocked, assert_outbound_recipients_allowed, get_setting

OPEN_STATUSES = (RequestStatus.PENDING_REVIEW, RequestStatus.QUEUED, RequestStatus.SENT)

_FALLBACK_TEXT = {
    RequestType.MISSING_INFO: (
        "Thank you for your request. To proceed with the quotation we need the following information:",
        "Please reply to this email with the details above and we will continue straight away.",
    ),
    RequestType.MAF_LINK: (
        "To proceed with medical underwriting, your client needs to complete the Medical Application Form. Please share the "
        "secure link below with them — no portal login is required, they open the link and submit the form online. "
        "Alternatively, reply to this email with the completed MAF PDF attached so we can save it on the case. "
        "Optional: your client can upload their current Table of Benefits (TOB) PDF on the form before submitting, or you can reply with it attached:",
        "The link is personal to this case and expires after {ttl} hours. We only receive the MAF when it is submitted via the link "
        "or the completed form is attached — telling us it was filled elsewhere does not send us the data. Contact us if you need help.",
    ),
    RequestType.OFFER_LETTER: (
        "Thank you. We have set up the MaxHealth case and prepared the quotation offer letter. "
        "Please find the offer letter PDF attached to this email, ready for you to share with your client.",
        "If anything looks incorrect, reply to this email and we will update the quotation. "
        "We may still need a Medical Application Form from your client for underwriting.",
    ),
    RequestType.MAF_RECEIVED_ACK: (
        "Thank you — we have received the completed Medical Application Form and saved it against the MaxHealth case. "
        "Our team will review the details and continue with underwriting.",
        "No further action is needed from you on the MAF unless we write back with a clarification.",
    ),
    RequestType.CONFIRMATION_DOCS: (
        "Thank you for taking the quotation forward. To confirm the case with MaxHealth we need the following documents:",
        "You can reply on this email or send them in a new email, all together or in parts. I will read each one, tell you "
        "what is still missing and confirm the case as soon as everything is in.",
    ),
    RequestType.CASE_CONFIRMED: (
        "Good news: the case has been confirmed with MaxHealth.",
        "Our team will continue with the policy issuance and come back to you if anything else is needed.",
    ),
}


def _split_request_items(items: Optional[List[Any]]) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Separate human-readable bullet items from file attachment descriptors."""
    texts: List[str] = []
    files: List[Dict[str, Any]] = []
    for item in items or []:
        if isinstance(item, dict) and str(item.get("kind") or "").lower() == "attachment":
            files.append(item)
        elif item is not None and str(item).strip():
            texts.append(str(item))
    return texts, files


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Composing
# ---------------------------------------------------------------------------


def _draft_text(
    db: Session, case: IntakeCase, request_type: str, items: List[str], reminder: int, greeting_name: Optional[str], cfg: Any,
    inbound: Optional[InboundMessage] = None,
) -> Tuple[str, str, str]:
    """The assistant writes the greeting and the text around the item list (the list itself comes from rules)."""
    from app.agents.intake import conversation
    from app.config import settings

    text_items, _files = _split_request_items(items)
    fallback = _FALLBACK_TEXT.get(request_type) or (
        "Thank you for your message regarding this MaxHealth case.",
        "Please reply if you need any help.",
    )
    intro, closing = fallback
    closing = closing.format(ttl=settings.MAF_LINK_TTL_HOURS)
    greeting = f"Dear {greeting_name or 'Sir/Madam'},"
    try:
        from app.agents.llm import complete_json, truncate

        system = conversation.persona(cfg.assistant_name) + (
            "\n\nThe recipient is the BROKER: we only ever correspond with brokers, never with their clients directly. Address the "
            "broker, refer to the client in the third person ('your client', or by name) and, when a link or document is for the "
            "client, ask the broker to pass it on."
            "\n\nWrite an email about an individual medical insurance case. A list of items will be inserted between your two "
            "paragraphs (do not repeat the list). Return JSON {\"greeting\": str, \"before_list\": str, \"after_list\": str}.\n"
            "greeting: e.g. 'Hi Ahmed,' or 'Dear Ms Khan,'. before_list: 1-3 sentences; if they wrote to us, acknowledge or "
            "answer what they said first, then lead naturally into the list. after_list: one short, friendly closing sentence. "
            "No signature."
        )
        if request_type == RequestType.MISSING_INFO:
            purpose = "ask for the missing details listed so the case can move forward"
        elif request_type == RequestType.MAF_LINK:
            purpose = (
                f"ask the broker to share the secure link listed with their client so the client can complete the Medical Application "
                f"Form (valid {settings.MAF_LINK_TTL_HOURS} hours, no login required), or to reply with the completed MAF PDF attached; "
                "stress that we only receive the form when it is submitted via the link or the file is attached — saying it was "
                "filled is not enough; this is the next step before underwriting. "
                "Also mention the client can upload their current Table of Benefits (TOB) PDF on the MAF form (optional) or the broker "
                "can reply with it attached — it helps match benefits and plan variations"
            )
        elif request_type == RequestType.OFFER_LETTER:
            purpose = (
                "tell the broker the MaxHealth case is set up and the quotation offer letter PDF is attached to this email, ready to "
                "share with their client; ask them to review it and reply if anything needs changing; do not invent premiums"
            )
        elif request_type == RequestType.CONFIRMATION_DOCS:
            purpose = (
                "the client has accepted (or the offer was just emailed) and the broker now needs to send the documents listed so "
                "the case can be confirmed; say the documents can come in a reply on this email or in a new email, all at once or "
                "in parts, and that you will check each one and tell them what is still missing; if reminder number > 0 it is a "
                "polite chase for what is still outstanding"
            )
        elif request_type == RequestType.MAF_RECEIVED_ACK:
            purpose = (
                "confirm we received and saved the completed Medical Application Form on the case and that underwriting will continue; "
                "no need to fill the online link again unless we ask"
            )
        else:
            purpose = "continue the case correspondence clearly and briefly"
        latest = conversation.strip_quoted(inbound.body_text) if inbound is not None else ""
        user = (
            f"Purpose: {purpose}.\n"
            f"Introduce yourself: {'no' if conversation.has_written_before(db, case) else 'yes, first email from us'}\n"
            f"Reminder number: {reminder} (0 = first message; if > 0, it is a polite follow-up).\n"
            f"Recipient: {greeting_name or 'not known'} ({conversation.contact_type(case)}). Client: {case.client_name or 'not known'}.\n"
            f"Items: {text_items}\n"
            f"Their latest message: {truncate(latest, 2000) if latest else 'none'}"
        )
        data = complete_json(system, user, temperature=0.4)
        greeting = (data.get("greeting") or greeting).strip()
        intro = (data.get("before_list") or intro).strip()
        closing = conversation.strip_signoff(data.get("after_list") or "") or closing
    except Exception as exc:
        print(f"DEBUG: using fallback wording for {case.case_ref}: {exc}")
        if reminder:
            intro = f"This is a gentle reminder regarding case {case.case_ref}. " + intro
    return greeting, intro, closing


def render_html(
    greeting: str, intro: str, items: List[Any], closing: str, case_ref: str, assistant_name: str, link_items: bool = False
) -> str:
    from app.agents.intake.conversation import signature_html, text_to_html

    text_items, _files = _split_request_items(items)

    def item_html(item: str) -> str:
        if link_items and item.strip().lower().startswith(("http://", "https://")):
            safe = html.escape(item, quote=True)
            return f'<li><a href="{safe}">{safe}</a></li>'
        if link_items and "http" in item:
            import re

            escaped = html.escape(item)
            linked = re.sub(r"(https?://[^\s<]+)", lambda m: f'<a href="{m.group(1)}">{m.group(1)}</a>', escaped)
            return f"<li>{linked}</li>"
        return f"<li>{html.escape(item)}</li>"

    list_html = f"<ul>{''.join(item_html(i) for i in text_items)}</ul>" if text_items else ""
    return (
        f"<p>{html.escape(greeting)}</p>"
        f"{text_to_html(intro)}"
        f"{list_html}"
        f"{text_to_html(closing)}"
        f"<p>{signature_html(assistant_name)}<br/><small>Reference: {html.escape(case_ref)}</small></p>"
    )


def _base_subject(db: Session, case: IntakeCase) -> str:
    original = (case.details or {}).get("original_subject")
    if original:
        return original if original.lower().startswith("re:") else f"RE: {original}"
    return f"MaxHealth individual medical insurance - {case.client_name or 'your request'}"


def reply_subject(db: Session, case: IntakeCase, message: Optional[InboundMessage] = None) -> str:
    subject = (message.subject or "").strip() if message is not None else ""
    if not subject:
        return tag_subject(_base_subject(db, case), case.case_ref)
    return tag_subject(subject if subject.lower().startswith("re:") else f"RE: {subject}", case.case_ref)


def _graph_id_from_message(message: Optional[InboundMessage]) -> Optional[str]:
    if message is None:
        return None
    gid = (message.graph_message_id or "").strip()
    if gid:
        return gid
    # Older imports stored Graph id only as outlook:{id} on internet_message_id.
    src = (message.internet_message_id or "").strip()
    if src.lower().startswith("outlook:"):
        raw = src.split(":", 1)[1].strip()
        return raw or None
    return None


def _latest_broker_message(db: Session, case: IntakeCase) -> Optional[InboundMessage]:
    rows = (
        db.query(InboundMessage)
        .filter(InboundMessage.case_id == case.id)
        .order_by(InboundMessage.id.desc())
        .all()
    )
    for row in rows:
        if _graph_id_from_message(row):
            return row
    return None


# ---------------------------------------------------------------------------
# Creating requests
# ---------------------------------------------------------------------------


def _create_request(
    db: Session,
    case: IntakeCase,
    request_type: str,
    items: List[Any],
    to_email: Optional[str],
    reply_to_graph_id: Optional[str],
    reminder_count: int,
    auto_send: bool,
    cfg: Any,
    inbound: Optional[InboundMessage] = None,
) -> OutboundRequest:
    to_client = bool(to_email) and to_email == case.client_email
    greeting_name = case.client_name if to_client else case.broker_name
    greeting, intro, closing = _draft_text(db, case, request_type, items, reminder_count, greeting_name, cfg, inbound)
    body = render_html(
        greeting, intro, items, closing, case.case_ref, cfg.assistant_name,
        link_items=request_type in (RequestType.MAF_LINK, RequestType.CONFIRMATION_DOCS),
    )
    subject = reply_subject(db, case, inbound) if inbound is not None else tag_subject(_base_subject(db, case), case.case_ref)
    if reminder_count:
        subject = f"Reminder: {subject}"
    return store_request(db, case, request_type, items, to_email, reply_to_graph_id, subject, body, reminder_count, auto_send)


def _draft_review_payload(request: OutboundRequest) -> Dict[str, Any]:
    return {
        "request_id": request.id,
        "to": request.to_email,
        "subject": request.subject,
        "body": request.body,
        "items": list(request.items or []),
    }


def _draft_reviews_for(db: Session, request_id: int, status: Optional[str] = None):
    rows = db.query(ReviewItem).filter(ReviewItem.reason == ReviewReason.DRAFT_MESSAGE)
    if status:
        rows = rows.filter(ReviewItem.status == status)
    return [r for r in rows.all() if (r.payload or {}).get("request_id") == request_id]


def _has_open_draft_review(db: Session, request_id: int) -> bool:
    return bool(_draft_reviews_for(db, request_id, ReviewStatus.OPEN))


def _was_human_approved(db: Session, request_id: int) -> bool:
    """True once a reviewer has approved this outbound — never pull it back into shadow mode."""
    return bool(_draft_reviews_for(db, request_id, ReviewStatus.APPROVED))


def _cancel_send_jobs(db: Session, request_id: int) -> None:
    """Stop the worker sending a message that has been pulled back into shadow mode."""
    for job in db.query(AgentJob).filter(
        AgentJob.job_type == JobType.SEND_OUTBOUND,
        AgentJob.status.in_((JobStatus.QUEUED, JobStatus.RUNNING)),
    ):
        if (job.payload or {}).get("request_id") == request_id:
            job.status = JobStatus.FAILED
            job.finished_at = _now()
            job.last_error = "cancelled: moved to pending_review (auto-send off)"
            job.locked_at = None
            job.locked_by = None


def close_stale_draft_reviews(db: Session) -> int:
    """Close open draft reviews whose outbound request is already sent or cancelled."""
    closed = 0
    now = _now()
    for review in db.query(ReviewItem).filter(ReviewItem.reason == ReviewReason.DRAFT_MESSAGE, ReviewItem.status == ReviewStatus.OPEN):
        request_id = (review.payload or {}).get("request_id")
        request = db.get(OutboundRequest, request_id) if request_id else None
        if request is None or request.status not in (RequestStatus.SENT, RequestStatus.CANCELLED, RequestStatus.FULFILLED, RequestStatus.FAILED):
            # Also close duplicates when another draft for the same request was already approved.
            if request_id and _was_human_approved(db, int(request_id)):
                review.status = ReviewStatus.APPROVED
                review.resolved_by = "agent"
                review.resolved_at = now
                review.resolution = {"action": "approve", "outcome": "superseded_duplicate"}
                closed += 1
            continue
        review.status = ReviewStatus.APPROVED if request.status in (RequestStatus.SENT, RequestStatus.FULFILLED) else ReviewStatus.REJECTED
        review.resolved_by = "agent"
        review.resolved_at = now
        review.resolution = {"action": "sync", "request_status": request.status}
        closed += 1
    return closed


def reconcile_shadow_drafts(db: Session) -> int:
    """
    Pull orphaned queued outbound messages back into the review queue when auto-send
    is off — but never undo a human approval (that was cancelling send jobs and
    recreating review items on every page refresh).
    """
    close_stale_draft_reviews(db)
    auto_send = bool(get_setting(db, "auto_send"))
    auto_conversation = bool(get_setting(db, "auto_send_conversation"))
    promoted = 0
    for request in db.query(OutboundRequest).filter(OutboundRequest.status == RequestStatus.QUEUED).all():
        if _was_human_approved(db, request.id):
            continue
        should_auto = auto_send and (auto_conversation if request.request_type == RequestType.CONVERSATION else True)
        if should_auto:
            continue
        case = db.get(IntakeCase, request.case_id)
        if case is None:
            continue
        request.status = RequestStatus.PENDING_REVIEW
        _cancel_send_jobs(db, request.id)
        if not _has_open_draft_review(db, request.id):
            db.add(
                ReviewItem(
                    case_id=case.id,
                    reason=ReviewReason.DRAFT_MESSAGE,
                    summary=f"Draft {request.request_type.replace('_', ' ')} to {request.to_email or 'portal task'} for {case.case_ref}",
                    payload=_draft_review_payload(request),
                    status=ReviewStatus.OPEN,
                )
            )
        audit(
            db,
            "outbound_request_shadow_reconciled",
            "outbound_request",
            request.id,
            case_id=case.id,
            details={"from_status": RequestStatus.QUEUED},
        )
        promoted += 1
    return promoted


def _hold_blocked_outbound(db: Session, request: OutboundRequest, reason: str) -> None:
    """Keep a blocked recipient as a draft. Do not retry, or a Gmail/client address would go out later."""
    request.status = RequestStatus.PENDING_REVIEW
    request.error = reason[:500]
    request.next_reminder_at = None
    if not _draft_reviews_for(db, request.id, ReviewStatus.OPEN):
        db.add(
            ReviewItem(
                case_id=request.case_id,
                reason=ReviewReason.DRAFT_MESSAGE,
                summary=f"Blocked {request.request_type.replace('_', ' ')} to {request.to_email or 'unknown'}",
                payload=_draft_review_payload(request),
                status=ReviewStatus.OPEN,
            )
        )
    audit(
        db,
        "outbound_request_blocked",
        "outbound_request",
        request.id,
        case_id=request.case_id,
        details={"to": request.to_email, "error": reason[:500]},
    )


def _send_now(db: Session, request: OutboundRequest, case: IntakeCase) -> Dict[str, Any]:
    """Deliver immediately and mark SENT. Raises on hard failure."""
    result = _deliver(db, request, case)
    now = _now()
    request.status = RequestStatus.SENT
    request.sent_at = now
    request.error = None
    if request.request_type in RequestType.TRACKED:
        request.next_reminder_at = now + timedelta(hours=int(get_setting(db, "reminder_interval_hours")))
    else:
        request.next_reminder_at = None
    audit(db, "outbound_request_sent", "outbound_request", request.id, case_id=request.case_id, details={**result, "via": "sync"})
    return result


def flush_queued_outbound(db: Session, *, case_id: Optional[int] = None) -> int:
    """
    Send any outbound messages stuck in queued (worker not running / previous sync failed).
    Safe to call from API reads; only touches QUEUED rows.
    """
    q = db.query(OutboundRequest).filter(OutboundRequest.status == RequestStatus.QUEUED)
    if case_id is not None:
        q = q.filter(OutboundRequest.case_id == case_id)
    sent = 0
    for request in q.order_by(OutboundRequest.id).all():
        case = db.get(IntakeCase, request.case_id)
        if case is None:
            continue
        try:
            _send_now(db, request, case)
            sent += 1
        except OutboundRecipientBlocked as exc:
            _hold_blocked_outbound(db, request, str(exc))
        except Exception as exc:
            request.error = str(exc)[:500]
            # Keep queued and ensure a worker job exists for retry.
            enqueue(
                db,
                JobType.SEND_OUTBOUND,
                {"request_id": request.id},
                dedupe_key=f"outbound:{request.id}:flush:{int(_now().timestamp())}",
            )
            audit(
                db,
                "outbound_request_send_failed",
                "outbound_request",
                request.id,
                case_id=request.case_id,
                details={"error": str(exc)[:500]},
            )
    return sent


def store_request(
    db: Session,
    case: IntakeCase,
    request_type: str,
    items: List[str],
    to_email: Optional[str],
    reply_to_graph_id: Optional[str],
    subject: str,
    body: str,
    reminder_count: int,
    auto_send: bool,
) -> OutboundRequest:
    """Save an outbound message: send now when auto_send, or draft for review (shadow mode)."""
    request = OutboundRequest(
        case_id=case.id,
        channel=case.channel,
        request_type=request_type,
        items=items,
        to_email=to_email,
        subject=subject,
        body=body,
        reply_to_graph_message_id=reply_to_graph_id,
        reminder_count=reminder_count,
        status=RequestStatus.QUEUED if auto_send else RequestStatus.PENDING_REVIEW,
    )
    db.add(request)
    db.flush()

    if auto_send:
        try:
            _send_now(db, request, case)
        except OutboundRecipientBlocked as exc:
            _hold_blocked_outbound(db, request, str(exc))
        except Exception as exc:
            request.status = RequestStatus.QUEUED
            request.error = str(exc)[:500]
            enqueue(
                db,
                JobType.SEND_OUTBOUND,
                {"request_id": request.id},
                dedupe_key=f"outbound:{request.id}:retry:{int(_now().timestamp())}",
            )
            audit(
                db,
                "outbound_request_send_deferred",
                "outbound_request",
                request.id,
                case_id=case.id,
                details={"error": str(exc)[:500]},
            )
    else:
        db.add(
            ReviewItem(
                case_id=case.id,
                reason=ReviewReason.DRAFT_MESSAGE,
                summary=f"{'Reminder' if reminder_count else 'Draft'} {request_type.replace('_', ' ')} to {to_email or 'portal task'} for {case.case_ref}",
                payload=_draft_review_payload(request),
                status=ReviewStatus.OPEN,
            )
        )
    audit(
        db,
        "outbound_request_created",
        "outbound_request",
        request.id,
        case_id=case.id,
        details={"type": request_type, "items": items, "to": to_email, "auto_send": auto_send, "reminder": reminder_count, "status": request.status},
    )
    return request


def _supersede_open(db: Session, case_id: int, request_type: str, reason: str) -> None:
    for request in db.query(OutboundRequest).filter(
        OutboundRequest.case_id == case_id,
        OutboundRequest.request_type == request_type,
        OutboundRequest.status.in_(OPEN_STATUSES),
    ):
        request.status = RequestStatus.CANCELLED
        request.next_reminder_at = None
        request.error = reason
        _close_draft_review(db, request.id, reason)


def _close_draft_review(db: Session, request_id: int, reason: str) -> None:
    for review in db.query(ReviewItem).filter(ReviewItem.reason == ReviewReason.DRAFT_MESSAGE, ReviewItem.status == ReviewStatus.OPEN):
        if (review.payload or {}).get("request_id") == request_id:
            review.status = ReviewStatus.REJECTED
            review.resolved_by = "agent"
            review.resolved_at = _now()
            review.resolution = {"action": "superseded", "reason": reason}


def request_missing_info(db: Session, case: IntakeCase, items: List[str], cfg: Any, reply_to: Optional[InboundMessage] = None) -> OutboundRequest:
    """One consolidated request to the broker for everything missing (replaces any earlier open request)."""
    from app.integrations.tob_processing import with_tob_ask

    _supersede_open(db, case.id, RequestType.MISSING_INFO, "superseded by a newer request")
    reply_message = reply_to if (reply_to is not None and _graph_id_from_message(reply_to)) else None
    if reply_message is None and case.channel == Channel.EMAIL:
        reply_message = _latest_broker_message(db, case)
    return _create_request(
        db,
        case,
        RequestType.MISSING_INFO,
        with_tob_ask(items, case),
        to_email=reply_to.sender_email if (reply_to is not None and reply_to.sender_email) else case.broker_email,
        reply_to_graph_id=_graph_id_from_message(reply_message),
        reminder_count=0,
        auto_send=cfg.auto_send,
        cfg=cfg,
        inbound=reply_to,
    )


def ask_for_case_reference(
    db: Session,
    *,
    to_email: Optional[str],
    reply_to: Optional[InboundMessage],
    cfg: Any,
    ambiguous_refs: Optional[List[str]] = None,
) -> OutboundRequest:
    """Ask the broker which case an unattached follow-up / document belongs to. Never invent a case.

    Drafted for review when auto_send is off. When auto_send is on, attempts Graph send (no case owner).
    """
    refs = [r for r in (ambiguous_refs or []) if r]
    if refs:
        listed = ", ".join(refs[:8])
        intro = (
            f"Thanks — I received your message with documents, but it could belong to more than one case "
            f"({listed}). Please reply with the single case reference (for example CS-080926-R109750-V3) "
            f"so I can attach and analyse the files on the right case."
        )
        subject = "Which case should these documents go on?"
    else:
        intro = (
            "Thanks — I received your message"
            + ", but I could not tell which quotation case it belongs to. "
            "Please reply with the case reference (for example CS-080926-R109750-V3). "
            "I will not save these documents on a case until you confirm."
        )
        subject = "Which MaxHealth case is this for?"
    if reply_to and reply_to.subject:
        subject = tag_subject(f"Re: {reply_to.subject}", "case-ref-needed")
    body = (
        f"<p>Hello,</p><p>{intro}</p>"
        f"<p>Kind regards,<br/>{getattr(cfg, 'assistant_name', None) or 'Max AI'}</p>"
    )
    request = OutboundRequest(
        case_id=None,
        channel=Channel.EMAIL,
        request_type=RequestType.CONVERSATION,
        items=["case_reference_needed"],
        to_email=to_email or (reply_to.sender_email if reply_to else None),
        subject=subject,
        body=body,
        reply_to_graph_message_id=_graph_id_from_message(reply_to) if reply_to else None,
        reminder_count=0,
        status=RequestStatus.PENDING_REVIEW,
    )
    db.add(request)
    db.flush()

    db.add(
        ReviewItem(
            case_id=None,
            message_id=reply_to.id if reply_to else None,
            reason=ReviewReason.DRAFT_MESSAGE if not cfg.auto_send else ReviewReason.QUERY_EMAIL,
            summary=(
                f"Ask broker for case reference"
                + (f" (ambiguous: {', '.join(refs[:5])})" if refs else "")
                + f" → {request.to_email or 'unknown'}"
            ),
            payload={**_draft_review_payload(request), "kind": "need_case_ref", "ambiguous_refs": refs},
            status=ReviewStatus.OPEN,
        )
    )

    if cfg.auto_send and request.to_email:
        try:
            assert_outbound_recipients_allowed(db, [request.to_email])
            from app.integrations.graph_mail import GraphMailClient

            GraphMailClient().send_mail(
                [request.to_email],
                request.subject or subject,
                request.body or body,
            )
            request.status = RequestStatus.SENT
            request.sent_at = _now()
        except OutboundRecipientBlocked as exc:
            _hold_blocked_outbound(db, request, str(exc))
        except Exception as exc:
            request.status = RequestStatus.QUEUED
            request.error = str(exc)[:500]
            # Keep the review item so ops can approve / send when Graph is unavailable.
            print(f"DEBUG: ask_for_case_reference send deferred: {exc}")

    audit(
        db,
        "case_ref_requested",
        "outbound_request",
        request.id,
        details={"to": request.to_email, "ambiguous": refs, "auto_send": bool(cfg.auto_send), "status": request.status},
    )
    return request


def send_maf_link(db: Session, case: IntakeCase, cfg: Any) -> OutboundRequest:
    """Send the secure MAF link to the client (or to the broker to forward when no client email is known)."""
    from app.agents.maf_link import build_link
    from app.integrations.tob_processing import with_tob_ask

    _supersede_open(db, case.id, RequestType.MAF_LINK, "superseded by a new MAF link")
    recipient = outbound_contact(case.broker_email, case.client_email)
    link, expires_at = build_link(case.case_ref, recipient or "")
    details = dict(case.details or {})
    details["maf_link_expires_at"] = expires_at
    details["maf_link_recipient"] = recipient
    case.details = details
    # Keep MAF (and later follow-ups) in the same Outlook conversation as the intake thread.
    reply_message = _latest_broker_message(db, case) if case.channel == Channel.EMAIL else None
    return _create_request(
        db,
        case,
        RequestType.MAF_LINK,
        with_tob_ask([link], case, for_maf_link=True),
        to_email=recipient,
        reply_to_graph_id=_graph_id_from_message(reply_message),
        reminder_count=0,
        auto_send=cfg.auto_send,
        cfg=cfg,
        inbound=reply_message,
    )


def acknowledge_maf_received(db: Session, case: IntakeCase, cfg: Any, *, source: str = "attachment") -> Optional[OutboundRequest]:
    """Tell the client we saved their filled MAF (link submit or attached PDF)."""
    details = dict(case.details or {})
    if details.get("maf_received_ack_sent_at"):
        return None
    if (details.get("confirmation") or {}).get("stage") == "collecting" and source in ("attachment", "email_text", "email"):
        return None  # the confirmation checklist reply already says the MAF arrived
    recipient = outbound_contact(case.broker_email, case.client_email)
    if not recipient:
        return None
    reply_message = _latest_broker_message(db, case) if case.channel == Channel.EMAIL else None
    request = _create_request(
        db,
        case,
        RequestType.MAF_RECEIVED_ACK,
        [f"MAF source: {source}", f"Case: {case.case_ref}"],
        to_email=recipient,
        reply_to_graph_id=_graph_id_from_message(reply_message),
        reminder_count=0,
        auto_send=cfg.auto_send,
        cfg=cfg,
        inbound=reply_message,
    )
    details["maf_received_ack_sent_at"] = _now().isoformat()
    details["maf_received_ack_source"] = source
    case.details = details
    return request


def _confirmation_recipient(case: IntakeCase, reply_to: Optional[InboundMessage]) -> Optional[str]:
    if reply_to is not None and (reply_to.sender_email or "").strip():
        return reply_to.sender_email
    chosen = str((case.details or {}).get("confirmation_send_to") or "").strip()
    if "@" in chosen:
        return chosen
    return outbound_contact(case.broker_email, case.client_email)


def _confirmation_reply_target(db: Session, case: IntakeCase, reply_to: Optional[InboundMessage]) -> Optional[InboundMessage]:
    if reply_to is not None and _graph_id_from_message(reply_to):
        return reply_to
    return _latest_broker_message(db, case) if case.channel == Channel.EMAIL else None


def _confirmation_subject(db: Session, case: IntakeCase, target: Optional[InboundMessage], head: str) -> str:
    if target is not None:
        return reply_subject(db, case, target)
    display = (case.details or {}).get("confirmation", {}).get("portal_case_number") or case.portal_case_id or case.case_ref
    return tag_subject(f"{head} - {case.client_name or 'your client'} ({display})", case.case_ref)


def request_confirmation_documents(
    db: Session,
    case: IntakeCase,
    cfg: Any,
    lines: List[str],
    *,
    reply_to: Optional[InboundMessage] = None,
    update: bool = False,
    notes: Optional[List[str]] = None,
    verified: Optional[List[str]] = None,
    team: Optional[List[str]] = None,
    reminder: int = 0,
) -> Optional[OutboundRequest]:
    """Ask the broker for the documents that confirm the case. ``update`` = the answer to a message that carried documents
    (what was read, what is still needed); otherwise it is the first request (or a reminder when ``reminder`` > 0)."""
    to_email = _confirmation_recipient(case, reply_to)
    if not to_email:
        audit(db, "confirmation_no_recipient", "case", case.case_ref, case_id=case.id)
        return None
    _supersede_open(db, case.id, RequestType.CONFIRMATION_DOCS, "superseded by a newer confirmation message")
    target = _confirmation_reply_target(db, case, reply_to)
    items: List[Any] = []
    if update:
        items += [f"Checked: {n}" for n in (notes or [])[:6]]
    if verified:
        items.append("Already received and verified: " + ", ".join(verified))
    if team:
        items += [f"With our team: {t}" for t in team]
    items += list(lines)
    if update:
        greeting = f"Dear {case.broker_name or 'Sir/Madam'},"
        intro = (
            f"Thank you, I have read what you sent for {case.client_name or case.case_ref}. "
            + ("Here is where the documents to confirm the case stand:" if lines else "Here is where things stand:")
        )
        closing = (
            "Please send what is outstanding as a reply on this email or in a new email, all together or in parts, and I will "
            "check it straight away. Once everything is in I will confirm the case."
            if lines
            else "Nothing more is needed from you right now. I will come back to you as soon as the case is confirmed."
        )
        body = render_html(greeting, intro, items, closing, case.case_ref, cfg.assistant_name, link_items=True)
        return store_request(
            db, case, RequestType.CONFIRMATION_DOCS if lines else RequestType.CONVERSATION, items, to_email,
            _graph_id_from_message(target),
            _confirmation_subject(db, case, target, "Confirmation documents"), body, 0, cfg.auto_send,
        )
    greeting, intro, closing = _draft_text(db, case, RequestType.CONFIRMATION_DOCS, items, reminder, case.broker_name, cfg, target)
    body = render_html(greeting, intro, items, closing, case.case_ref, cfg.assistant_name, link_items=True)
    subject = _confirmation_subject(db, case, target, "Documents needed to confirm")
    if reminder:
        subject = f"Reminder: {subject}"
    return store_request(
        db, case, RequestType.CONFIRMATION_DOCS, items, to_email, _graph_id_from_message(target), subject, body, reminder, cfg.auto_send
    )


def send_confirmation_update(
    db: Session,
    case: IntakeCase,
    cfg: Any,
    *,
    reply_to: Optional[InboundMessage],
    notes: List[str],
    summary: Dict[str, List[str]],
    lines: List[str],
    final: Optional[str] = None,
) -> Optional[OutboundRequest]:
    """Everything is in (or waiting on our team): tell the broker what happens next. No reminders."""
    to_email = _confirmation_recipient(case, reply_to)
    if not to_email:
        return None
    _supersede_open(db, case.id, RequestType.CONFIRMATION_DOCS, "documents complete")
    target = _confirmation_reply_target(db, case, reply_to)
    items: List[Any] = [f"Checked: {n}" for n in (notes or [])[:6]]
    if summary.get("verified"):
        items.append("Received and verified: " + ", ".join(summary["verified"]))
    items += [f"With our team: {t}" for t in summary.get("team") or []]
    if final == "pending":
        intro = "Thank you, every document we need is now with us and checked."
        closing = "I have passed the case to our team for the final confirmation and will tell you as soon as it is done."
    elif final == "manual":
        intro = "Thank you, every document we need is now with us and checked."
        closing = "Our team will complete the confirmation themselves and come back to you."
    else:
        intro = "Thank you, I have read what you sent. Nothing more is needed from you right now."
        closing = "Our team is reviewing the remaining item and I will come back to you as soon as the case is confirmed."
    body = render_html(f"Dear {case.broker_name or 'Sir/Madam'},", intro, items, closing, case.case_ref, cfg.assistant_name, link_items=True)
    return store_request(
        db, case, RequestType.CONVERSATION, items, to_email, _graph_id_from_message(target),
        _confirmation_subject(db, case, target, "Confirmation documents"), body, 0, cfg.auto_send,
    )


def send_case_confirmed_email(
    db: Session,
    case: IntakeCase,
    cfg: Any,
    *,
    reply_to: Optional[InboundMessage] = None,
    documents: Optional[List[str]] = None,
    verification: Any = None,
) -> Optional[OutboundRequest]:
    """Tell the broker the case is confirmed on the Broker Portal."""
    to_email = _confirmation_recipient(case, reply_to)
    if not to_email:
        return None
    target = _confirmation_reply_target(db, case, reply_to)
    display = (case.details or {}).get("confirmation", {}).get("portal_case_number") or case.portal_case_id or case.case_ref
    items: List[Any] = [f"Case: {display} - {case.client_name or ''}".strip(" -")]
    if documents:
        items.append(f"Documents filed with the confirmation: {len(documents)}")
    intro, closing = _FALLBACK_TEXT[RequestType.CASE_CONFIRMED]
    intro = f"Good news: {case.client_name or 'the case'} is now confirmed with MaxHealth. All the documents were received, checked and filed on the case."
    body = render_html(f"Dear {case.broker_name or 'Sir/Madam'},", intro, items, closing, case.case_ref, cfg.assistant_name)
    return store_request(
        db, case, RequestType.CASE_CONFIRMED, items, to_email, _graph_id_from_message(target),
        _confirmation_subject(db, case, target, "Case confirmed"), body, 0, cfg.auto_send,
    )


def send_broker_ready_to_confirm(
    db: Session,
    case: IntakeCase,
    cfg: Any,
    *,
    reply_to: Optional[InboundMessage] = None,
    items: Optional[List[str]] = None,
    kind: str = "green",
    notes: Optional[List[str]] = None,
) -> Optional[OutboundRequest]:
    """Tell the broker the case is ready and ask them to confirm it on the Broker Portal."""
    to_email = _confirmation_recipient(case, reply_to)
    if not to_email:
        audit(db, "confirmation_no_recipient", "case", case.case_ref, case_id=case.id)
        return None
    target = _confirmation_reply_target(db, case, reply_to)
    lines: List[Any] = [f"Checked: {n}" for n in (notes or [])[:6]]
    lines += list(items or [])
    if kind == "underwriting_cleared":
        intro = (
            f"Our underwriting review of {case.client_name or 'this case'} is complete. "
            "The case is ready for you to confirm on the Broker Portal."
        )
    else:
        intro = (
            f"The Medical Application Form for {case.client_name or 'this case'} has been checked and the case is green. "
            "No underwriting review is needed."
        )
    closing = (
        "Please open the case on the Broker Portal, upload the required confirmation documents, and confirm the case yourself. "
        "MaxHealth will not confirm it automatically."
    )
    body = render_html(f"Dear {case.broker_name or 'Sir/Madam'},", intro, lines, closing, case.case_ref, cfg.assistant_name)
    subject_head = "Underwriting complete - please confirm" if kind == "underwriting_cleared" else "Case is green - please confirm"
    return store_request(
        db, case, RequestType.CONVERSATION, lines, to_email, _graph_id_from_message(target),
        _confirmation_subject(db, case, target, subject_head), body, 0, cfg.auto_send,
    )


def send_offer_letter_email(
    db: Session,
    case: IntakeCase,
    cfg: Any,
    *,
    local_path: str,
    filename: str,
    file_url: Optional[str] = None,
) -> Optional[OutboundRequest]:
    """Email the generated offer letter PDF to the client (or broker if no client email)."""
    details = dict(case.details or {})
    if details.get("offer_letter_sent_at"):
        return None
    recipient = outbound_contact(case.broker_email, case.client_email)
    if not recipient:
        audit(db, "offer_letter_no_recipient", "case", case.case_ref, case_id=case.id)
        return None
    from pathlib import Path

    path = Path(local_path)
    if not path.is_file():
        raise FileNotFoundError(f"Offer letter file missing: {local_path}")

    reply_message = _latest_broker_message(db, case) if case.channel == Channel.EMAIL else None
    items: List[Any] = [
        {
            "kind": "attachment",
            "path": str(path),
            "filename": filename or path.name,
            "content_type": "application/pdf",
        }
    ]
    if file_url:
        items.append(f"Portal copy: {file_url}")
    request = _create_request(
        db,
        case,
        RequestType.OFFER_LETTER,
        items,
        to_email=recipient,
        reply_to_graph_id=_graph_id_from_message(reply_message),
        reminder_count=0,
        auto_send=cfg.auto_send,
        cfg=cfg,
        inbound=reply_message,
    )
    details["offer_letter_sent_at"] = _now().isoformat()
    details["offer_letter_filename"] = filename or path.name
    details["offer_letter_path"] = str(path)
    if file_url:
        details["offer_letter_file_url"] = file_url
    case.details = details
    audit(
        db,
        "offer_letter_emailed",
        "case",
        case.case_ref,
        case_id=case.id,
        details={"to": recipient, "filename": filename, "request_id": request.id},
    )
    return request


def notify_permission_denied(db: Session, case: IntakeCase, message: str, cfg: Any) -> Optional[OutboundRequest]:
    """Tell the broker, politely, that the Broker Portal refused their account for this request."""
    from app.agents.intake.conversation import signature_html, text_to_html

    to_email = (case.broker_email or "").strip()
    if not to_email:
        return None
    _supersede_open(db, case.id, RequestType.MANUAL_INTERVENTION, "permission re-checked")
    name = case.broker_name or "Sir/Madam"
    body = (
        f"<p>Dear {html.escape(name)},</p>"
        f"<p>Thank you for sending the details for {html.escape(case.client_name or 'your client')}.</p>"
        f"{text_to_html(message)}"
        f"<p>{signature_html(cfg.assistant_name)}<br/><small>Reference: {html.escape(case.case_ref)}</small></p>"
    )
    reply_message = _latest_broker_message(db, case) if case.channel == Channel.EMAIL else None
    subject = (
        reply_subject(db, case, reply_message)
        if reply_message is not None
        else tag_subject(f"About your request - {case.client_name or 'your client'}", case.case_ref)
    )
    return store_request(
        db, case, RequestType.MANUAL_INTERVENTION, [], to_email,
        _graph_id_from_message(reply_message), subject, body, 0, cfg.auto_send,
    )


def medical_documents_on_case(db: Session, case: IntakeCase) -> List[str]:
    """Medical reports already saved on the case. A critical hold asks for these only when none are on file."""
    from app.agents.models import DocType, IntakeAttachment

    names: List[str] = []
    rows = db.query(IntakeAttachment).filter(IntakeAttachment.case_id == case.id).order_by(IntakeAttachment.id).all()
    for row in rows:
        filename = (row.filename or "").strip()
        lowered = filename.lower().replace("_", " ")
        if (row.doc_type or "") == DocType.MEDICAL_REPORT or "medical report" in lowered:
            if filename and filename not in names:
                names.append(filename)
    return names


def request_manual_intervention(db: Session, case: IntakeCase, reasons: List[str], cfg: Any) -> Optional[OutboundRequest]:
    """
    Critical case: the case needs medical underwriting, which the broker requests from the Broker Portal.

    - Broker: why the case needs medical underwriting. Supporting medical documents are requested only when
      none are already on the case.
    - Internal inbox (manual_intervention_email): the same reasons, and whether the broker was asked for documents.
    A client writing directly (no broker) only gets a holding note; the reasons go to the internal inbox.
    """
    from app.agents.intake.conversation import signature_html, text_to_html

    internal = (getattr(cfg, "manual_intervention_email", "") or "").strip()
    to_broker = bool((case.broker_email or "").strip())
    external = (case.broker_email or case.client_email or "").strip()
    # Prefer notifying the person who wrote in; fall back to internal-only if somehow no contact.
    to_email = external or internal
    if not to_email:
        return None

    medical_docs = medical_documents_on_case(db, case)
    ask_for_medical_docs = not medical_docs

    _supersede_open(db, case.id, RequestType.MANUAL_INTERVENTION, "triage re-evaluated")

    # Detailed internal copy only when a dedicated UW inbox is configured AND it is not the same as the broker.
    send_internal_detail = bool(internal) and internal.lower() != (external or "").lower()
    if send_internal_detail:
        greeting = "Dear team,"
        intro = (
            f"Case {case.case_ref} for {case.client_name or 'the client'} ({len(case.members)} member(s)) needs medical "
            "underwriting. The Medical Application Form shows:"
        )
        if to_broker and ask_for_medical_docs:
            broker_note = (
                f"I have emailed the broker ({case.broker_email}) the same reasons and asked for the supporting medical "
                "documents; I will forward them to you here when they arrive. "
            )
        elif to_broker:
            broker_note = (
                "The supporting medical documents are already on the case: "
                + ", ".join(medical_docs)
                + ". "
            )
        else:
            broker_note = ""
        closing = (
            f"Please open case {case.case_ref} on the Broker Portal, click Send to Medical and submit it to medical "
            "underwriting. "
            + broker_note
            + "The case is on hold in Max until then. Reply to this email if you need anything on this case."
        )
        body = render_html(greeting, intro, reasons, closing, case.case_ref, cfg.assistant_name)
        subject = tag_subject(f"Underwriting review needed - {case.client_name or 'individual medical case'}", case.case_ref)
        store_request(db, case, RequestType.MANUAL_INTERVENTION, reasons, internal, None, subject, body, 0, cfg.auto_send)
        if to_broker:
            from app.agents.intake.underwriting_thread import ASK_KEY

            details = dict(case.details or {})
            if ask_for_medical_docs:
                details[ASK_KEY] = {
                    "open": True,
                    "items": ["Supporting medical documents for the underwriting review"],
                    "asked_at": _now().isoformat(),
                    "team_email": internal,
                    "team_message_id": None,
                }
            else:
                ask = dict(details.get(ASK_KEY) or {})
                if ask.get("open"):
                    ask["open"] = False
                    details[ASK_KEY] = ask
            case.details = details

    if external:
        name = case.broker_name or case.client_name or "Sir/Madam"
        who = case.client_name or "your client"
        if to_broker:
            if ask_for_medical_docs:
                closing = (
                    "Our team is sending the application to medical underwriting. To avoid delays, please reply to this email "
                    "with the supporting medical documents for the points above (for example medical reports, test results "
                    "and current prescriptions). Our medical underwriting team will review the application and come back to "
                    "you. Reply to this email if you have any questions."
                )
            else:
                closing = (
                    "Our team is sending the application to medical underwriting. The medical documents already sent for "
                    "this case are on file, so there is no need to send them again. Our medical underwriting team will "
                    "review the application and come back to you. Reply to this email if you have any questions."
                )
            client_body = render_html(
                f"Dear {name},",
                f"Thank you for the Medical Application Form for {who}. Based on the health information declared, this "
                "application needs a review by our medical underwriting team before cover can be confirmed:",
                reasons,
                closing,
                case.case_ref,
                cfg.assistant_name,
            )
        else:
            hold = (
                f"Thank you for the details on {who}. Our individual health insurance team is reviewing the application "
                "and will come back to you shortly with the next steps. No action is needed from you for now unless we ask."
            )
            client_body = (
                f"<p>Dear {html.escape(name)},</p>"
                f"{text_to_html(hold)}"
                f"<p>{signature_html(cfg.assistant_name)}<br/><small>Reference: {html.escape(case.case_ref)}</small></p>"
            )
        reply_message = _latest_broker_message(db, case) if case.channel == Channel.EMAIL else None
        subject = (
            reply_subject(db, case, reply_message)
            if reply_message is not None
            else tag_subject(
                f"Update on your individual medical insurance request - {case.client_name or 'your request'}",
                case.case_ref,
            )
        )
        return store_request(
            db,
            case,
            RequestType.MANUAL_INTERVENTION,
            [],
            external,
            _graph_id_from_message(reply_message),
            subject,
            client_body,
            0,
            cfg.auto_send,
        )

    return None


def close_requests(db: Session, case_id: int, request_type: str) -> int:
    """The broker/client provided what was asked: stop reminders and drop unsent drafts."""
    closed = 0
    for request in db.query(OutboundRequest).filter(
        OutboundRequest.case_id == case_id,
        OutboundRequest.request_type == request_type,
        OutboundRequest.status.in_(OPEN_STATUSES),
    ):
        if request.status == RequestStatus.SENT:
            request.status = RequestStatus.FULFILLED
        else:
            request.status = RequestStatus.CANCELLED
            _close_draft_review(db, request.id, "information received")
        request.next_reminder_at = None
        closed += 1
    return closed


def approve_request(
    db: Session,
    request_id: int,
    approved_by: str,
    subject: Optional[str] = None,
    body_html: Optional[str] = None,
    keep_review_id: Optional[int] = None,
) -> Tuple[OutboundRequest, str]:
    """Approve a draft and send it immediately. Returns (request, outcome) where outcome is sent | queued_for_sending | already_sent."""
    request = db.get(OutboundRequest, request_id)
    if request is None:
        raise ValueError(f"Outbound request {request_id} not found")
    if request.status == RequestStatus.SENT:
        return request, "already_sent"
    # Allow re-approve of a request that reconcile incorrectly left queued/pending after a prior approval.
    if request.status not in (RequestStatus.PENDING_REVIEW, RequestStatus.QUEUED):
        raise ValueError(f"Outbound request {request_id} is not waiting for approval (status={request.status})")
    if subject:
        request.subject = subject
    if body_html:
        request.body = body_html

    now = _now()
    for sibling in _draft_reviews_for(db, request.id, ReviewStatus.OPEN):
        if keep_review_id is not None and sibling.id == keep_review_id:
            continue
        sibling.status = ReviewStatus.APPROVED
        sibling.resolved_by = approved_by
        sibling.resolved_at = now
        sibling.resolution = {"action": "approve", "outcome": "superseded_duplicate"}

    audit(
        db,
        "outbound_request_approved",
        "outbound_request",
        request.id,
        case_id=request.case_id,
        actor=f"user:{approved_by}",
        details={"edited": bool(subject or body_html)},
    )

    case = db.get(IntakeCase, request.case_id)
    try:
        _send_now(db, request, case)
        return request, "sent"
    except OutboundRecipientBlocked as exc:
        _hold_blocked_outbound(db, request, str(exc))
        return request, "blocked"
    except Exception as exc:
        request.status = RequestStatus.QUEUED
        request.error = str(exc)[:500]
        # New dedupe key — a prior cancelled/failed outbound:{id} job would block re-enqueue.
        enqueue(
            db,
            JobType.SEND_OUTBOUND,
            {"request_id": request.id},
            dedupe_key=f"outbound:{request.id}:after-approve:{int(now.timestamp())}",
        )
        audit(
            db,
            "outbound_request_send_deferred",
            "outbound_request",
            request.id,
            case_id=request.case_id,
            details={"error": str(exc)[:500]},
        )
        return request, "queued_for_sending"


def cancel_request(db: Session, request_id: int, reason: str) -> None:
    request = db.get(OutboundRequest, request_id)
    if request is None:
        return
    request.status = RequestStatus.CANCELLED
    request.next_reminder_at = None
    request.error = reason
    _cancel_send_jobs(db, request_id)
    now = _now()
    for review in _draft_reviews_for(db, request_id, ReviewStatus.OPEN):
        review.status = ReviewStatus.REJECTED
        review.resolved_by = "agent"
        review.resolved_at = now
        review.resolution = {"action": "cancelled", "reason": reason}


# ---------------------------------------------------------------------------
# Sending (worker)
# ---------------------------------------------------------------------------


def _owner_user_id(case: IntakeCase) -> Optional[str]:
    details = case.details or {}
    return (details.get("owner_user_id") or case.broker_id or "").strip().lower() or None


def _deliver(db: Session, request: OutboundRequest, case: IntakeCase) -> Dict[str, Any]:
    from app.agents.email_brand import inline_brand_images, wrap_maxhealth_email
    from app.config import settings
    from app.integrations.broker_portal_client import get_broker_portal_client
    from app.integrations.graph_mail import GraphMailClient, GraphNotConfigured, shared_mailbox_configured
    from app.integrations.ops_outlook_send import OpsOutlookSendError, ops_send_configured, send_as_user

    result: Dict[str, Any] = {}
    if request.channel == Channel.PORTAL and case.portal_case_id and request.request_type == RequestType.MISSING_INFO:
        result["portal_task_id"] = get_broker_portal_client().create_task(
            case.portal_case_id, f"Information needed for case {case.case_ref}", list(request.items or []), assignee=case.broker_id
        )

    if not (request.to_email or request.reply_to_graph_message_id):
        return result
    # Safety lock: even a reply in the original thread must not leave for an outsider address.
    if request.to_email:
        assert_outbound_recipients_allowed(db, [request.to_email])
    elif not bool(get_setting(db, "allow_outbound_to_outsiders", user="")):
        raise OutboundRecipientBlocked("Outbound email blocked: recipient address is missing.")

    # MaxHealth branding (email shell + corporate signature) at send time; its images go inline.
    body_html = wrap_maxhealth_email(
        request.body or "",
        request.subject or "",
        include_team_signature=True,
    )

    _unused_text, file_attachments = _split_request_items(list(request.items or []))
    del _unused_text
    result["attachment_count"] = len(file_attachments)
    file_attachments = list(file_attachments) + inline_brand_images(body_html)

    # 1) Preferred: send as the broker who owns the case, via their Outlook connected on this backend.
    owner = _owner_user_id(case)
    if request.to_email and ops_send_configured():
        if not owner and not shared_mailbox_configured():
            raise OpsOutlookSendError(
                "This case has no linked Outlook owner. Connect Send mailbox in Integrations, "
                "then process a new email (or re-hand this one) so Max can send as you."
            )
    if request.to_email and ops_send_configured() and owner:
        try:
            # Prefer outbound mailbox; when reply_to is set send_mail uses createReply (inbox) to stay in-thread.
            sent = send_as_user(
                owner,
                [request.to_email],
                request.subject or "",
                body_html,
                reply_to_message_id=request.reply_to_graph_message_id,
                attachments=file_attachments or None,
                db=db,
            )
            result["email"] = "ops_user_outlook_reply" if request.reply_to_graph_message_id else "ops_user_outlook"
            result["from_mailbox"] = sent.get("mailbox")
            result["owner_user_id"] = owner
            result["purpose"] = sent.get("purpose")
            result["replied_to"] = sent.get("repliedTo") or request.reply_to_graph_message_id
            result["branded"] = True
            return result
        except OpsOutlookSendError as exc:
            result["ops_send_error"] = str(exc)[:500]
            # Fall through to shared Graph mailbox if configured.

    # 2) Fallback: shared agent Graph mailbox (env AGENT_OUTBOUND_MAILBOX / AGENT_MAILBOX).
    try:
        graph = GraphMailClient.for_outbound()
    except GraphNotConfigured:
        if settings.DEMO_SIMULATE_EMAIL:
            result["email"] = "simulated: mailbox not connected (demo mode)"
            result["branded"] = True
            return result
        if result.get("ops_send_error"):
            raise OpsOutlookSendError(
                f"Broker Outlook send failed ({result['ops_send_error']}) and Graph agent mailbox is not configured."
            )
        raise OpsOutlookSendError(
            "Cannot send email: connect Outlook (Send replies as me) in Integrations, "
            "or configure AGENT_OUTBOUND_MAILBOX / enable DEMO_SIMULATE_EMAIL for local tests."
        )

    try:
        if request.reply_to_graph_message_id and not graph.uses_separate_outbound:
            graph.reply_in_thread(
                request.reply_to_graph_message_id,
                request.subject,
                body_html,
                attachments=file_attachments or None,
            )
            result["email"] = "reply_in_thread"
            result["from_mailbox"] = graph.mailbox
            result["branded"] = True
        elif request.to_email:
            graph.send_mail(
                [request.to_email],
                request.subject,
                body_html,
                attachments=file_attachments or None,
            )
            result["email"] = "new_message_from_outbound" if graph.uses_separate_outbound else "new_message"
            result["from_mailbox"] = graph.mailbox
            result["branded"] = True
        else:
            inbound = GraphMailClient.for_inbound()
            inbound.reply_in_thread(
                request.reply_to_graph_message_id,
                request.subject,
                body_html,
                attachments=file_attachments or None,
            )
            result["email"] = "reply_in_thread_inbound_fallback"
            result["from_mailbox"] = inbound.mailbox
            result["branded"] = True
    except Exception as exc:
        if result.get("ops_send_error"):
            raise OpsOutlookSendError(
                f"Outlook send failed ({result['ops_send_error']}); shared mailbox fallback also failed: {exc}"
            ) from exc
        raise
    return result


def send_outbound_job(db: Session, payload: Dict[str, Any]) -> None:
    request = db.get(OutboundRequest, payload["request_id"])
    if request is None or request.status != RequestStatus.QUEUED:
        return
    case = db.get(IntakeCase, request.case_id)
    try:
        _send_now(db, request, case)
    except OutboundRecipientBlocked as exc:
        _hold_blocked_outbound(db, request, str(exc))
    except Exception as exc:
        request.error = str(exc)[:500]
        raise


def send_due_reminders(db: Session) -> int:
    """Remind once per interval; after max_reminders, escalate to a human instead."""
    from app.agents.intake.pipeline import IntakeConfig

    cfg = IntakeConfig.load(db)
    max_reminders = int(get_setting(db, "max_reminders"))
    due = (
        db.query(OutboundRequest)
        .filter(OutboundRequest.status == RequestStatus.SENT, OutboundRequest.next_reminder_at.isnot(None), OutboundRequest.next_reminder_at <= _now())
        .all()
    )
    for request in due:
        case = db.get(IntakeCase, request.case_id)
        request.next_reminder_at = None
        if (request.reminder_count or 0) >= max_reminders:
            db.add(
                ReviewItem(
                    case_id=case.id,
                    reason=ReviewReason.NO_RESPONSE,
                    summary=f"No response to the {request.request_type.replace('_', ' ')} request for {case.case_ref} after {request.reminder_count} reminder(s)",
                    payload={"request_id": request.id, "items": request.items},
                    status=ReviewStatus.OPEN,
                )
            )
            audit(db, "request_escalated", "outbound_request", request.id, case_id=case.id, details={"reminders": request.reminder_count})
            continue
        items_now = list(request.items or [])
        if request.request_type == RequestType.CONFIRMATION_DOCS:
            # Chase what is outstanding now (not the list from the first email); stop once confirmed / lost / complete.
            from app.agents.intake import confirmation

            fresh = confirmation.reminder_items(db, case, (request.reminder_count or 0) + 1)
            if fresh is None:
                request.status = RequestStatus.FULFILLED
                request.error = "nothing outstanding"
                continue
            items_now = fresh
        request.status = RequestStatus.CANCELLED
        request.error = "superseded by reminder"
        _create_request(
            db,
            case,
            request.request_type,
            items_now,
            to_email=request.to_email,
            reply_to_graph_id=request.reply_to_graph_message_id,
            reminder_count=(request.reminder_count or 0) + 1,
            auto_send=cfg.auto_send,
            cfg=cfg,
        )
    return len(due)
