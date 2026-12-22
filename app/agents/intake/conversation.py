"""
Conversational replies from the intake assistant.

The assistant (named in agent settings, default "Max AI") answers greetings, vague messages and
questions the way an experienced health insurance advisor would: it finds out what the sender
needs, explains the next step and asks only for what the rules say is still missing, a few
items at a time. It never quotes prices, promises cover or gives medical advice. Anything it
cannot answer reliably gets a short holding reply plus a human_handoff review item.

The LLM only writes the reply text and flags a hand-off; the case facts and the list of what is
missing come from the pipeline.
"""
import html
import re
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.models import (
    CaseStatus,
    EmailClassification,
    InboundMessage,
    IntakeCase,
    OutboundRequest,
    RequestStatus,
    RequestType,
    ReviewItem,
    ReviewReason,
    ReviewStatus,
)

QUOTE_DETAILS = (
    "for each person to be covered: full name, date of birth, gender, nationality, and the emirate that issued the visa "
    "(relationship to the main applicant helps too). For a family or several people, a member list (census) file is fine. "
    "If they already have a current Table of Benefits (TOB) PDF from their existing cover, ask them to attach it as well "
    "(optional but recommended — it helps match benefits)."
)

_STATUS_CONTEXT = {
    CaseStatus.ENQUIRY: "No quotation request yet. Find out what the sender needs before asking for anything.",
    CaseStatus.RECEIVED: "Request received and being checked.",
    CaseStatus.AWAITING_INFO: "Waiting for the missing details listed below before the case can be set up.",
    CaseStatus.READY_FOR_MAF: "All member details received. The Broker Portal case is being set up; next we send the quotation "
    "offer letter and ask the client to complete a Medical Application Form (secure link or attach the filled MAF PDF).",
    CaseStatus.MAF_SENT: "Case set up and offer letter issued where available. The secure Medical Application Form link has been sent "
    "(no login required). We only have the MAF once they submit via that link or attach the completed form PDF — "
    "saying they filled it is not enough if we have no form data yet.",
    CaseStatus.MAF_RECEIVED: "Medical Application Form received and saved on the case; the team is checking it.",
    CaseStatus.READY_FOR_UNDERWRITING: "MAF and case details are complete. The offer letter has been shared where generated; "
    "underwriting will confirm final terms.",
    CaseStatus.ON_HOLD: "A colleague is reviewing the case.",
}

_FALLBACK_GREETING = (
    "Thank you for getting in touch with MaxHealth. This is {name} from our individual health insurance team.\n\n"
    "Could you tell me a little about what you're looking for? For example, a new health insurance quotation for yourself or "
    "your family, or an update on a request you've already sent us."
)

_FALLBACK_HOLDING = (
    "Thank you for your message. This is {name} from MaxHealth's individual health insurance team. I've passed your question "
    "to a colleague, who will get back to you shortly."
)

_SIGNOFF = re.compile(r"^(((best|kind|warm|warmest|with)\s+)?(regards|wishes)|sincerely|yours (sincerely|truly)|cheers)\s*[,.!]?$", re.IGNORECASE)

_QUOTE_LINE = re.compile(r"^\s*(on .{0,200}wrote:|from:\s|sent:\s|-{2,}\s*original message|_{5,})", re.IGNORECASE)


def persona(assistant_name: str) -> str:
    return (
        f"You are {assistant_name}, writing on behalf of MaxHealth's individual health insurance team (a UAE insurance broker). "
        "You write emails to insurance brokers and to clients the way a warm, experienced health insurance advisor would: "
        "natural, friendly, clear and short, never robotic or form-like. Use plain sentences, not bullet lists unless several "
        "items are needed. Match the sender: brokers get a professional, efficient tone; clients get a reassuring tone with "
        "simple explanations. Reply in the language the sender writes in. "
        "Rules you never break: no prices, premiums or discounts; no promises about cover, benefits, waiting periods or "
        "acceptance (underwriters decide); no medical advice; never invent policy facts or case details; never ask again for "
        "something already provided. "
        "Never mention AI, bots, automation, triage rules, critical/green flags, that a case was not created automatically, "
        "or that a human must intervene — those are internal. If you introduce yourself, say you are from MaxHealth's "
        "individual health insurance team (not an AI or digital assistant)."
    )


def signature_html(assistant_name: str) -> str:
    """Short close before the corporate MaxHealth signature block is added at send time."""
    return f"Kind regards,<br/>{html.escape(assistant_name)}"


def text_to_html(text: str) -> str:
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    return "".join(f"<p>{html.escape(p, quote=False).replace(chr(10), '<br/>')}</p>" for p in paragraphs)


def html_to_text(body: Optional[str]) -> str:
    text = re.sub(r"(?i)<br\s*/?>", "\n", body or "")
    text = re.sub(r"(?i)</p>", "\n\n", text)
    text = re.sub(r"(?i)</li>", "\n", text)
    text = re.sub(r"(?i)<li>", "- ", text)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def strip_signoff(text: str) -> str:
    """The signature is added by code; drop one the model wrote anyway."""
    paragraphs = [p for p in re.split(r"\n\s*\n", (text or "").strip()) if p.strip()]
    while paragraphs and _SIGNOFF.match(paragraphs[-1].strip().splitlines()[0].strip()):
        paragraphs.pop()
    if paragraphs:
        lines = paragraphs[-1].splitlines()
        for i, line in enumerate(lines):
            if i and _SIGNOFF.match(line.strip()):
                paragraphs[-1] = "\n".join(lines[:i]).rstrip()
                break
    return "\n\n".join(paragraphs)


def strip_quoted(text: Optional[str]) -> str:
    """Latest part of an email: cut at the first quoted-reply marker."""
    kept: List[str] = []
    for line in (text or "").splitlines():
        if _QUOTE_LINE.match(line) or line.lstrip().startswith(">"):
            break
        kept.append(line)
    return "\n".join(kept).strip()


def contact_type(case: Optional[IntakeCase]) -> str:
    return ((case.details or {}).get("contact_type") if case else None) or "unknown"


def has_written_before(db: Session, case: IntakeCase) -> bool:
    return (
        db.query(OutboundRequest.id)
        .filter(
            OutboundRequest.case_id == case.id,
            OutboundRequest.status.in_((RequestStatus.QUEUED, RequestStatus.SENT, RequestStatus.FULFILLED)),
        )
        .first()
        is not None
    )


def _history(db: Session, case: IntakeCase, exclude_message_id: Optional[int], limit: int = 8) -> str:
    entries = []
    for m in db.query(InboundMessage).filter(InboundMessage.case_id == case.id, InboundMessage.id != (exclude_message_id or 0)):
        entries.append((m.received_at, f"[{m.sender_name or m.sender_email} wrote] {strip_quoted(m.body_text)[:800]}"))
    for r in db.query(OutboundRequest).filter(OutboundRequest.case_id == case.id, OutboundRequest.status != RequestStatus.CANCELLED):
        status = "draft awaiting approval" if r.status == RequestStatus.PENDING_REVIEW else "sent"
        entries.append((r.created_at, f"[MaxHealth {status}] {html_to_text(r.body)[:800]}"))
    entries = [e for e in entries if e[0] is not None]
    entries.sort(key=lambda e: e[0].replace(tzinfo=None))
    return "\n\n".join(text for _, text in entries[-limit:]) or "none (this is the first message)"


def _case_facts(case: IntakeCase, missing: List[str]) -> str:
    members = [
        f"- {m.full_name or 'name missing'} ({m.relation or 'relation unknown'}, DOB {m.dob.isoformat() if m.dob else 'missing'})"
        for m in case.members
    ]
    lines = [
        f"Case reference: {case.case_ref}",
        f"Stage: {_STATUS_CONTEXT.get(case.status, case.status)}",
        f"Client: {case.client_name or 'not known yet'}; plan: {case.plan_requested or 'not stated'}; emirate: {case.emirate or 'not stated'}",
        "People to be covered:\n" + ("\n".join(members) if members else "none given yet"),
        "Documents already on file: " + (_documents_on_file(case) or "none"),
    ]
    if case.status == CaseStatus.ENQUIRY:
        lines.append(f"Details needed for a quotation (only once they want a quote; names and dates of birth first): {QUOTE_DETAILS}")
    elif missing:
        lines.append("Still missing (rules): " + "; ".join(missing))
    return "\n".join(lines)


_DOC_LABELS = {
    "census": "member list (census)",
    "tob": "Table of Benefits (TOB)",
    "maf": "Medical Application Form",
    "medical_report": "medical report",
    "id_document": "passport / Emirates ID",
    "kyc": "KYC form",
}


def _documents_on_file(case: IntakeCase) -> str:
    details = case.details or {}
    kinds = {a.doc_type for a in case.attachments or [] if a.doc_type}
    if details.get("tob_received") or details.get("tob_analysis"):
        kinds.add("tob")
    if details.get("maf_prefill"):
        kinds.add("maf")
    labels = [label for kind, label in _DOC_LABELS.items() if kind in kinds]
    if "offer_letter" in kinds or details.get("offer_letter_generated_at"):
        labels.append("offer letter issued")
    return ", ".join(labels)


def _record_contact(case: IntakeCase, message: InboundMessage, sender_type: Optional[str]) -> None:
    if sender_type not in ("broker", "client"):
        return
    details = dict(case.details or {})
    details.setdefault("contact_type", sender_type)
    case.details = details
    if sender_type == "client" and not case.client_email:
        case.client_email = message.sender_email
        case.client_name = case.client_name or message.sender_name


def respond(
    db: Session, case: IntakeCase, message: InboundMessage, cfg: Any, missing: Optional[List[str]] = None
) -> Dict[str, Any]:
    """Write (and queue) the assistant's reply to an inbound email. Returns what was done."""
    from app.agents.llm import complete_json, truncate
    from app.services import broker_comms

    first_contact = not has_written_before(db, case)
    latest = strip_quoted(message.body_text) or (message.body_text or "")
    system = persona(cfg.assistant_name) + (
        "\n\nDecide how to answer the latest email and return JSON:\n"
        "{\"reply_needed\": bool, \"reply\": str, \"sender_type\": \"broker\"|\"client\"|\"unknown\", "
        "\"handoff\": bool, \"handoff_reason\": str|null}\n"
        "- reply: the email body only, starting with a greeting using the sender's first name when known (e.g. 'Hi Ahmed,'), "
        "paragraphs separated by a blank line, no signature, no subject. Usually 2-5 short sentences.\n"
        "- Greetings or vague messages: greet them, introduce yourself briefly and ask what they need (e.g. a quotation for "
        "themselves or family, or an update on an existing request). Do not ask for personal data until they want a quote.\n"
        "- They want a quote: thank them, then ask conversationally who should be covered with each person's full name, "
        "date of birth, gender, nationality and emirate of visa; mention a member list file is fine for families; also "
        "politely ask for their current Table of Benefits (TOB) PDF if they have one (optional) — unless the case facts "
        "list a TOB already on file.\n"
        "- They resend details or files we already hold (case facts show the same people / documents): confirm we already "
        "have them on the existing request (give the reference) and say what happens next; do not ask for them again.\n"
        "- 'How much does it cost?': explain briefly that the premium depends on each person's age, the emirate, the plan "
        "and the health declarations, so the team prepares options once the details are in; then ask for the next detail. "
        "Do not give any figure.\n"
        "- Questions about the process or their case: answer from the case facts only, then guide them to the next step.\n"
        "- If the case is waiting for a Medical Application Form and they say they already filled/submitted/completed it "
        "but case facts show no MAF received yet: politely explain we only receive it when they use the secure link we "
        "emailed (no login) or attach the completed MAF PDF to a reply; ask them to do one of those now.\n"
        "- reply_needed false only when no answer is expected (e.g. 'thanks', 'ok noted', auto-replies).\n"
        "- handoff true (with a short holding reply saying a colleague will get back to them) for complaints, claims, "
        "cancellations or refunds, discount or price negotiation, detailed policy wording or benefit questions, urgent "
        "medical matters, requests to speak to a person, or anything you cannot answer from the facts given.\n"
        "- sender_type: broker if they write on behalf of a client or from a brokerage, client if asking for themselves or family."
    )
    maf_received = bool((case.details or {}).get("maf_prefill"))
    user = (
        f"Introduce yourself: {'yes, this is our first reply' if first_contact else 'no, we have written before'}\n"
        f"Known sender type: {contact_type(case)}\n"
        f"MAF data on file: {'yes' if maf_received else 'no'}\n"
        f"Case facts:\n{_case_facts(case, missing or [])}\n\n"
        f"Earlier conversation (oldest first):\n{_history(db, case, message.id)}\n\n"
        f"Latest email from {message.sender_name or ''} <{message.sender_email or ''}>, subject '{message.subject or ''}':\n"
        f"{truncate(latest, cfg.max_llm_input_chars // 2)}"
    )
    try:
        data = complete_json(system, user, temperature=0.4)
    except Exception as exc:
        print(f"DEBUG: conversation reply for {case.case_ref} unavailable: {exc}")
        if case.status != CaseStatus.ENQUIRY:
            return {"action": "none", "reason": "llm unavailable"}
        if message.classification == EmailClassification.QUERY:
            data = {"reply_needed": True, "reply": _FALLBACK_HOLDING.format(name=cfg.assistant_name), "handoff": True,
                    "handoff_reason": "question received while the assistant was unavailable"}
        else:
            data = {"reply_needed": True, "reply": _FALLBACK_GREETING.format(name=cfg.assistant_name)}

    _record_contact(case, message, data.get("sender_type"))
    handoff = bool(data.get("handoff"))
    reply = strip_signoff(data.get("reply") or "")
    if handoff:
        reason = (data.get("handoff_reason") or "needs a colleague").strip()
        db.add(
            ReviewItem(
                case_id=case.id,
                message_id=message.id,
                reason=ReviewReason.HUMAN_HANDOFF,
                summary=f"{message.sender_name or message.sender_email} needs a colleague ({case.case_ref}): {reason}",
                payload={
                    "case_ref": case.case_ref,
                    "reason": reason,
                    "envelope": {"sender_email": message.sender_email, "subject": message.subject, "latest_text": latest[:4000]},
                },
                status=ReviewStatus.OPEN,
            )
        )
        audit(db, "human_handoff", "case", case.case_ref, case_id=case.id, details={"reason": reason, "message_id": message.id})
        if reply and not re.search(r"colleague|get back to you|be in touch", reply, re.IGNORECASE):
            reply += "\n\nI've passed your message to a colleague, who will get back to you shortly."
    if not reply or (not data.get("reply_needed", True) and not handoff):
        audit(db, "conversation_no_reply", "case", case.case_ref, case_id=case.id, details={"message_id": message.id})
        return {"action": "handoff" if handoff else "none"}

    body = f"{text_to_html(reply)}<p>{signature_html(cfg.assistant_name)}<br/><small>Reference: {html.escape(case.case_ref)}</small></p>"
    request = broker_comms.store_request(
        db,
        case,
        RequestType.CONVERSATION,
        [],
        to_email=message.sender_email,
        reply_to_graph_id=broker_comms._graph_id_from_message(message),
        subject=broker_comms.reply_subject(db, case, message),
        body=body,
        reminder_count=0,
        # Both toggles must be on to send without approval (shadow mode if either is off).
        auto_send=bool(cfg.auto_send and cfg.auto_send_conversation),
    )
    return {
        "action": "handoff" if handoff else ("queued" if (cfg.auto_send and cfg.auto_send_conversation) else "draft"),
        "request_id": request.id,
    }
