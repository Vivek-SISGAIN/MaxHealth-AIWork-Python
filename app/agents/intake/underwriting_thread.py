"""
The underwriting / internal team (``manual_intervention_email``) writing on a case thread.

They get the "Underwriting review needed" email for a critical case and may reply with questions. Max answers them
from what is on the case (MAF answers, triage reasons, documents, conversation), and when they need something only the
broker or client can give, Max asks the broker on the broker's own thread (client-safe wording) and passes the answer
and files back to the team when the broker replies.

A decision written in the email ("approved", "decline") is noted on the review item but not acted on: the case is
released or closed with Proceed / Decline in the Max review queue.
"""
from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.models import (
    CaseStatus,
    InboundMessage,
    IntakeAttachment,
    IntakeCase,
    RequestType,
    ReviewItem,
    ReviewReason,
    ReviewStatus,
)

ASK_KEY = "underwriting_ask"


def team_addresses(cfg: Any) -> set:
    raw = str(getattr(cfg, "manual_intervention_email", "") or "")
    return {a.strip().lower() for a in re.split(r"[,;\s]+", raw) if "@" in a}


def is_team_sender(cfg: Any, case: Optional[IntakeCase], sender_email: Optional[str]) -> bool:
    sender = (sender_email or "").strip().lower()
    if not sender or case is None or sender not in team_addresses(cfg):
        return False
    # The same address can also be the case's own broker / client (test setups): then it is that person writing.
    return sender not in {(case.broker_email or "").strip().lower(), (case.client_email or "").strip().lower()}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _maf_lines(case: IntakeCase) -> List[str]:
    from app.services.document_intelligence.maf_schema import MAF_FIELDS

    labels = {f["path"]: f["label"] for f in MAF_FIELDS}
    maf = (case.details or {}).get("maf_prefill") or {}
    out: List[str] = []
    for i, member in enumerate(maf.get("members") or []):
        fields = member.get("fields") or {}
        name = (fields.get("personal.full_name") or {}).get("value") or f"member {i + 1}"
        out.append(f"MAF - {name}:")
        for path, field in fields.items():
            value = (field or {}).get("value")
            if value not in (None, "", []):
                out.append(f"  {labels.get(path, path)}: {value}")
        if member.get("bmi"):
            out.append(f"  BMI: {member['bmi']}")
        yes = [d for d in member.get("declarations") or [] if d.get("answer") is True]
        out.append("  Section B answered YES: " + ("; ".join(
            f"{d.get('code')} {str(d.get('question') or '')[:90]} - details: {d.get('details') or 'none given'}" for d in yes
        ) if yes else "none"))
        if member.get("missing_required"):
            out.append("  Not filled on the form: " + ", ".join(labels.get(p, p) for p in member["missing_required"]))
    return out or ["MAF: not received yet"]


def _facts(db: Session, case: IntakeCase) -> str:
    from app.integrations.graph_mail import is_signature_image

    details = case.details or {}
    triage = details.get("triage") or {}
    block = details.get("confirmation") or {}
    lines = [
        f"Case {case.case_ref} (Broker Portal case {case.portal_case_id or 'not created'}), status {case.status}",
        f"Client: {case.client_name or 'unknown'}; plan: {case.plan_requested or 'not stated'}; emirate: {case.emirate or 'not stated'}",
        f"Broker: {case.broker_name or ''} <{case.broker_email or 'unknown'}>",
        "Members: " + "; ".join(
            f"{m.full_name} ({m.relation or 'relation unknown'}, DOB {m.dob.isoformat() if m.dob else 'unknown'}, "
            f"{m.gender or 'gender unknown'}, {m.nationality or 'nationality unknown'})"
            for m in case.members
        ),
        f"Triage: {triage.get('level') or 'not run'}" + (
            " - " + "; ".join(f"{r.get('label')}: {r.get('detail')}" for r in triage.get("reasons") or []) if triage.get("reasons") else ""
        ),
    ]
    lines += _maf_lines(case)
    files = [
        f"{a.filename} ({a.doc_type or 'unclassified'})"
        for a in db.query(IntakeAttachment).filter(IntakeAttachment.case_id == case.id).order_by(IntakeAttachment.id)
        if a.filename and not is_signature_image({"name": a.filename, "contentType": a.content_type or ""})
    ]
    lines.append("Documents on the case: " + (", ".join(files) or "none"))
    if block.get("items"):
        lines.append("Confirmation documents: " + "; ".join(f"{i.get('label')}: {i.get('status')}" for i in block["items"]))
    ask = details.get(ASK_KEY) or {}
    if ask.get("open"):
        lines.append(f"Already asked the broker on {ask.get('asked_at')}: " + "; ".join(ask.get("items") or []))
    return "\n".join(lines)


_SYSTEM = (
    "You are {name}, MaxHealth's intake assistant. A member of MaxHealth's own underwriting / medical team replied on the "
    "internal 'Underwriting review needed' email for a case that was held as critical. They are colleagues, so be direct "
    "and precise; internal terms (triage, critical, rules, declarations) are fine. Return JSON:\n"
    "{{\"reply\": str, \"ask_broker\": [str], \"decision\": \"proceed\"|\"decline\"|null, \"decision_note\": str|null}}\n"
    "- reply: the email body for the team, starting with 'Hi <first name>,' when known, short paragraphs, no signature. "
    "Answer every question from the case facts only. Quote the MAF answers exactly as recorded. When something is not on "
    "file, say so plainly; never guess or invent medical details.\n"
    "- ask_broker: items the team wants from the broker / client (e.g. 'Latest medical report for the high blood pressure "
    "treatment, from the treating doctor', 'Confirmation of current medication and dosage'). Client-safe wording: never "
    "mention critical, rules, triage or AI. Empty list when they only asked you. When you add items, say in the reply that "
    "you have asked the broker and will send the answer and files back on this thread.\n"
    "- decision: only when the latest email clearly states the underwriting outcome (accept / approve / proceed, or decline "
    "/ reject). Then say in the reply that you noted it and that the case is released or closed with Proceed or Decline on "
    "the review item in Max (review queue). null otherwise.\n"
    "- Never promise cover, premiums or loadings yourself."
)


def handle(db: Session, case: IntakeCase, message: InboundMessage, cfg: Any) -> str:
    from app.agents.intake.conversation import _history, signature_html, strip_quoted, strip_signoff, text_to_html
    from app.agents.llm import complete_json, truncate
    from app.services import broker_comms

    latest = strip_quoted(message.body_text) or (message.body_text or "")
    user = (
        f"Case facts:\n{_facts(db, case)}\n\n"
        f"Conversation on this case (oldest first):\n{_history(db, case, message.id, limit=10)}\n\n"
        f"Latest email from {message.sender_name or ''} <{message.sender_email}>, subject '{message.subject or ''}':\n"
        f"{truncate(latest, cfg.max_llm_input_chars // 2)}"
    )
    try:
        data = complete_json(_SYSTEM.format(name=cfg.assistant_name), truncate(user, cfg.max_llm_input_chars), temperature=0.2)
    except Exception as exc:
        print(f"DEBUG: underwriting reply for {case.case_ref} unavailable: {exc}")
        data = {"reply": "Hi,\n\nThanks for your message. I could not read the case details just now; a colleague will "
                         "follow up on this thread shortly.", "ask_broker": [], "decision": None}

    asks = [str(a).strip() for a in data.get("ask_broker") or [] if str(a).strip()][:8]
    if asks:
        _ask_broker(db, case, cfg, asks, message)
    decision = data.get("decision") if data.get("decision") in ("proceed", "decline") else None
    if decision:
        _note_decision(db, case, message, decision, data.get("decision_note"))

    reply = strip_signoff(data.get("reply") or "")
    if reply:
        body = f"{text_to_html(reply)}<p>{signature_html(cfg.assistant_name)}<br/><small>Reference: {html.escape(case.case_ref)}</small></p>"
        broker_comms.store_request(
            db, case, RequestType.CONVERSATION, [], message.sender_email, broker_comms._graph_id_from_message(message),
            broker_comms.reply_subject(db, case, message), body, 0, True,
        )
    audit(db, "underwriting_team_message", "case", case.case_ref, case_id=case.id,
          details={"message_id": message.id, "from": message.sender_email, "asked_broker": asks, "decision": decision})
    return "underwriting_team_answered"


def _broker_message(db: Session, case: IntakeCase, cfg: Any) -> Optional[InboundMessage]:
    from app.services import broker_comms

    team = team_addresses(cfg)
    for row in db.query(InboundMessage).filter(InboundMessage.case_id == case.id).order_by(InboundMessage.id.desc()):
        if (row.sender_email or "").strip().lower() not in team and broker_comms._graph_id_from_message(row):
            return row
    return None


def _ask_broker(db: Session, case: IntakeCase, cfg: Any, items: List[str], team_message: InboundMessage) -> None:
    from app.services import broker_comms

    to_email = case.broker_email or case.client_email
    if not to_email:
        return
    thread = _broker_message(db, case, cfg)
    who = case.client_name or "your client"
    body = broker_comms.render_html(
        f"Dear {case.broker_name or 'Sir/Madam'},",
        f"To complete the review of {who}'s application, our team needs the following:",
        items,
        "Please reply to this email with the information or documents attached.",
        case.case_ref,
        cfg.assistant_name,
    )
    subject = broker_comms.reply_subject(db, case, thread) if thread is not None else broker_comms.tag_subject(
        f"Information needed - {case.client_name or 'your request'}", case.case_ref
    )
    broker_comms.store_request(
        db, case, RequestType.MISSING_INFO, items, to_email, broker_comms._graph_id_from_message(thread), subject, body, 0, cfg.auto_send
    )
    details = dict(case.details or {})
    details[ASK_KEY] = {
        "open": True,
        "items": items,
        "asked_at": _now(),
        "team_email": team_message.sender_email,
        "team_message_id": team_message.id,
    }
    case.details = details


def _note_decision(db: Session, case: IntakeCase, message: InboundMessage, decision: str, note: Optional[str]) -> None:
    review = (
        db.query(ReviewItem)
        .filter(ReviewItem.case_id == case.id, ReviewItem.reason == ReviewReason.CRITICAL_CASE, ReviewItem.status == ReviewStatus.OPEN)
        .first()
    )
    if review is None:
        return
    payload = dict(review.payload or {})
    payload["team_email_decision"] = {"decision": decision, "by": message.sender_email, "at": _now(), "note": note, "message_id": message.id}
    review.payload = payload


def forward_broker_reply(db: Session, message_id: Optional[int], cfg: Any) -> bool:
    """The broker answered what the team asked for: pass the text and files back on the team's thread."""
    from app.agents.intake.conversation import signature_html, strip_quoted, text_to_html
    from app.integrations.graph_mail import is_signature_image
    from app.services import broker_comms

    message = db.get(InboundMessage, message_id) if message_id else None
    case = db.get(IntakeCase, message.case_id) if message is not None and message.case_id else None
    if case is None:
        return False
    ask = (case.details or {}).get(ASK_KEY) or {}
    if not ask.get("open") or case.status != CaseStatus.ON_HOLD:
        return False
    if (message.sender_email or "").strip().lower() in team_addresses(cfg):
        return False
    files = [
        {"kind": "attachment", "path": a.storage_path, "filename": a.filename}
        for a in db.query(IntakeAttachment).filter(IntakeAttachment.message_id == message.id)
        if a.storage_path and a.filename and not is_signature_image({"name": a.filename, "contentType": a.content_type or ""})
    ]
    team_message = db.get(InboundMessage, ask.get("team_message_id")) if ask.get("team_message_id") else None
    said = strip_quoted(message.body_text)[:3000]
    text = (
        f"Hi,\n\nThe broker ({message.sender_name or message.sender_email}) replied about "
        f"{'; '.join(ask.get('items') or [])} for case {case.case_ref}.\n\n"
        + (f"Their message:\n{said}\n\n" if said else "")
        + (f"Attached: {', '.join(f['filename'] for f in files)}." if files
           else "No files were attached yet; I will forward them when they arrive.")
    )
    body = f"{text_to_html(text)}<p>{signature_html(cfg.assistant_name)}<br/><small>Reference: {html.escape(case.case_ref)}</small></p>"
    subject = broker_comms.reply_subject(db, case, team_message) if team_message is not None else broker_comms.tag_subject(
        f"Broker reply - {case.client_name or 'underwriting review'}", case.case_ref
    )
    broker_comms.store_request(
        db, case, RequestType.CONVERSATION, files, ask.get("team_email"), broker_comms._graph_id_from_message(team_message),
        subject, body, 0, True,
    )
    details = dict(case.details or {})
    details[ASK_KEY] = {**ask, "open": not files, "answered_at": _now(), "answer_message_id": message.id}
    case.details = details
    audit(db, "underwriting_answer_forwarded", "case", case.case_ref, case_id=case.id,
          details={"message_id": message.id, "files": [f["filename"] for f in files], "to": ask.get("team_email")})
    return True
