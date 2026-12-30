"""
Intake pipeline shared by every channel.

    envelope -> idempotency -> (email: thread match + classify) -> read documents
             -> members -> member-first new/existing (name+DOB; thread/sender cannot override)
             -> minimum data -> case create/update
             -> missing-info request | push to Broker Portal -> MAF link / MAF pre-fill
             -> (email, nothing else sent) conversational reply from the assistant

Case status: [enquiry ->] received -> awaiting_info -> ready_for_maf -> maf_sent -> maf_received
             -> ready_for_underwriting (hand-off to the Medical Underwriting Agent, Phase 2)

The LLM only classifies, extracts and drafts. Every decision here is a rule, and every step
is written to audit_log.
"""
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.intake import dedupe, rules, triage
from app.agents.intake.envelope import AttachmentInput, IntakeEnvelope, MemberInput
from app.agents.intake.maf_merge import merge_maf_prefills
from app.agents.intake.thread_matching import format_case_ref, normalize_subject, resolve_case_link
from app.agents.models import (
    AuditLog,
    CensusFingerprint,
    CaseStatus,
    Channel,
    DocType,
    EmailClassification,
    ExtractionResult,
    InboundMessage,
    IntakeAttachment,
    IntakeCase,
    IntakeMember,
    MessageStatus,
    OutboundRequest,
    RequestType,
    ReviewItem,
    ReviewReason,
    ReviewStatus,
)
from app.agents.settings_store import get_setting
from app.config import settings


@dataclass
class IntakeConfig:
    auto_create_case: bool
    auto_send: bool
    classification_threshold: float
    extraction_threshold: float
    min_member_fields: List[str]
    duplicate_overlap_threshold: float
    thread_subject_window_days: int
    send_maf_link_on_case_creation: bool
    max_llm_input_chars: int
    ignored_sender_patterns: List[str]
    auto_send_conversation: bool = True
    assistant_name: str = "Max AI"
    triage_rules: List[Dict[str, Any]] = field(default_factory=list)
    auto_create_green_case: bool = True
    manual_intervention_email: str = ""
    send_offer_letter_on_green_case: bool = True
    auto_confirm_maf_attachment: bool = True
    maf_attachment_auto_confirm_threshold: float = 0.75

    @classmethod
    def load(cls, db: Session) -> "IntakeConfig":
        return cls(
            auto_create_case=bool(get_setting(db, "auto_create_case")),
            auto_send=bool(get_setting(db, "auto_send")),
            classification_threshold=float(get_setting(db, "classification_confidence_threshold")),
            extraction_threshold=float(get_setting(db, "extraction_confidence_threshold")),
            min_member_fields=list(get_setting(db, "min_member_fields")),
            duplicate_overlap_threshold=float(get_setting(db, "duplicate_overlap_threshold")),
            thread_subject_window_days=int(get_setting(db, "thread_subject_window_days")),
            send_maf_link_on_case_creation=bool(get_setting(db, "send_maf_link_on_case_creation")),
            max_llm_input_chars=int(get_setting(db, "max_llm_input_chars")),
            ignored_sender_patterns=list(get_setting(db, "ignored_sender_patterns")),
            auto_send_conversation=bool(get_setting(db, "auto_send_conversation")),
            assistant_name=str(get_setting(db, "assistant_name") or "Max AI").strip() or "Max AI",
            triage_rules=list(get_setting(db, "triage_rules") or []),
            auto_create_green_case=bool(get_setting(db, "auto_create_green_case")),
            manual_intervention_email=str(get_setting(db, "manual_intervention_email") or ""),
            send_offer_letter_on_green_case=bool(get_setting(db, "send_offer_letter_on_green_case")),
            auto_confirm_maf_attachment=bool(get_setting(db, "auto_confirm_maf_attachment")),
            maf_attachment_auto_confirm_threshold=float(
                get_setting(db, "maf_attachment_auto_confirm_threshold") or 0.75
            ),
        )


@dataclass
class ProcessOptions:
    """Overrides used when a human resolves a review item and the message is re-run."""

    reprocess: bool = False
    skip_duplicate_check: bool = False
    skip_portal_actions: bool = False
    forced_classification: Optional[str] = None
    forced_case_ref: Optional[str] = None
    approved_by: Optional[str] = None
    assign_broker_email: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "ProcessOptions":
        data = data or {}
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class IntakeOutcome:
    outcome: str
    message_id: Optional[int] = None
    case_ref: Optional[str] = None
    review_item_id: Optional[int] = None
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class _DocResults:
    cover_members: List[MemberInput] = field(default_factory=list)
    cover_details: Dict[str, Any] = field(default_factory=dict)
    census_members: List[MemberInput] = field(default_factory=list)
    maf_prefill: Optional[Dict[str, Any]] = None
    maf_attachment_id: Optional[int] = None
    attachment_ids: List[int] = field(default_factory=list)
    doc_types: Dict[str, str] = field(default_factory=dict)
    tob_paths: List[str] = field(default_factory=list)
    # Passports / Emirates IDs read from attachments: {"attachment_id", "filename", **normalized identity}
    identities: List[Dict[str, Any]] = field(default_factory=list)
    # KYC form fields: {"attachment_id", "filename", "fields", "sources", "overall_confidence", "method"}
    kyc_extractions: List[Dict[str, Any]] = field(default_factory=list)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Job entry points (called by the worker)
# ---------------------------------------------------------------------------


def process_email_job(db: Session, payload: Dict[str, Any]) -> None:
    from app.agents.intake.email_adapter import envelope_from_graph, is_own_message, save_message_attachments
    from app.integrations.graph_mail import GraphMailClient

    client = GraphMailClient()
    message = client.get_message(payload["graph_message_id"])
    internet_id = message.get("internetMessageId") or message["id"]
    existing = db.query(InboundMessage).filter(InboundMessage.internet_message_id == internet_id).first()
    if existing and existing.status != MessageStatus.FAILED:
        print(f"DEBUG: email {internet_id} already processed (message #{existing.id}) - skipping")
        return

    envelope = envelope_from_graph(message, [])
    if is_own_message(envelope):
        return
    envelope.attachments = save_message_attachments(client, message)
    outcome = process_envelope(db, envelope)
    print(f"DEBUG: email {internet_id} -> {outcome.outcome} {outcome.case_ref or ''}")

    try:
        label = f"MaxHealth AI: {outcome.outcome}" + (f" {outcome.case_ref}" if outcome.case_ref else "")
        client.set_categories(message["id"], [label])
    except Exception as exc:
        print(f"DEBUG: could not tag email in Outlook: {exc}")


def process_portal_submission_job(db: Session, payload: Dict[str, Any]) -> None:
    envelope = IntakeEnvelope.model_validate(payload["envelope"])
    outcome = process_envelope(db, envelope)
    print(f"DEBUG: portal submission {envelope.source_message_id} -> {outcome.outcome} {outcome.case_ref or ''}")


def reprocess_envelope_job(db: Session, payload: Dict[str, Any]) -> None:
    envelope = IntakeEnvelope.model_validate(payload["envelope"])
    options = ProcessOptions.from_dict(payload.get("options"))
    options.reprocess = True
    outcome = process_envelope(db, envelope, options)
    print(f"DEBUG: reprocessed {envelope.source_message_id} -> {outcome.outcome} {outcome.case_ref or ''}")


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------


def _resolve_broker_user(db: Session, envelope: IntakeEnvelope) -> None:
    """Which Max user the portal case belongs to: a signed-in broker who sent/forwarded the email,
    else the user whose mailbox or chat it came through."""
    if envelope.broker_user_id:
        return
    from app.integrations.portal_session import known_user

    sender = (envelope.sender_email or "").strip().lower()
    if sender and known_user(db, sender):
        envelope.broker_user_id = sender
    elif envelope.owner_user_id:
        envelope.broker_user_id = envelope.owner_user_id.strip().lower()


def process_envelope(db: Session, envelope: IntakeEnvelope, options: Optional[ProcessOptions] = None) -> IntakeOutcome:
    from app.integrations.portal_session import acting_as

    _resolve_broker_user(db, envelope)
    # Everything Max does on the portal for this email runs as the case's broker.
    from app.agents import working

    try:
        with acting_as(envelope.broker_user_id):
            return _process_envelope(db, envelope, options)
    finally:
        working.finish_thread()


def _process_envelope(db: Session, envelope: IntakeEnvelope, options: Optional[ProcessOptions] = None) -> IntakeOutcome:
    options = options or ProcessOptions()
    cfg = IntakeConfig.load(db)

    # Brokers forward whole client conversations (inline or as attached .eml): open them up first so the
    # classifier, extractors and the case all see the full thread, while the broker's own note stays the instruction.
    if envelope.channel == Channel.EMAIL:
        try:
            from app.agents.intake.thread_context import expand_forwarded
            from app.agents.storage import save_bytes

            expand_forwarded(envelope, save_bytes, max_chars=max(cfg.max_llm_input_chars, 30000))
        except Exception as exc:
            print(f"DEBUG: forwarded-thread expansion failed for {envelope.source_message_id}: {exc}")

    # 1. Idempotency
    message = db.query(InboundMessage).filter(InboundMessage.internet_message_id == envelope.source_message_id).first()
    if message is not None:
        retryable = message.status == MessageStatus.FAILED or (options.reprocess and message.status == MessageStatus.IN_REVIEW)
        if not retryable:
            return IntakeOutcome("duplicate_message", message.id, details={"status": message.status})
        # Attachments stored by the earlier run (no case yet) are read again below.
        db.query(IntakeAttachment).filter(IntakeAttachment.message_id == message.id, IntakeAttachment.case_id.is_(None)).delete(
            synchronize_session=False
        )
    else:
        message = InboundMessage(internet_message_id=envelope.source_message_id)
        db.add(message)
    _fill_message(message, envelope)
    db.flush()
    outcome = _process(db, envelope, message, cfg, options)
    if envelope.channel == Channel.EMAIL and outcome.case_ref and outcome.outcome != "underwriting_team_answered":
        try:
            from app.agents.intake import underwriting_thread

            underwriting_thread.forward_broker_reply(db, outcome.message_id, cfg)
        except Exception as exc:
            print(f"DEBUG: passing the broker's answer to the underwriting team failed: {exc}")
    return outcome


def _fill_message(message: InboundMessage, envelope: IntakeEnvelope) -> None:
    message.channel = envelope.channel
    message.graph_message_id = envelope.graph_message_id
    message.conversation_id = envelope.conversation_id
    message.in_reply_to = envelope.in_reply_to
    message.references_header = " ".join(envelope.references) or None
    message.sender_email = envelope.sender_email
    message.sender_name = envelope.sender_name
    message.subject = envelope.subject
    message.normalized_subject = normalize_subject(envelope.subject)
    message.body_text = (envelope.body_text or "")[:100000]
    message.received_at = envelope.received_at or _now()
    message.status = MessageStatus.RECEIVED
    message.error = None


def _underwriting_team_message(
    db: Session, envelope: IntakeEnvelope, message: InboundMessage, case: IntakeCase, cfg: IntakeConfig
) -> IntakeOutcome:
    """Our underwriting team on a case thread: answer them; their text never changes members, MAF or portal data."""
    from app.agents import working
    from app.agents.intake import underwriting_thread

    working.start(case.case_ref, f"Answering {envelope.sender_name or envelope.sender_email} from the underwriting team")
    message.classification = EmailClassification.FOLLOW_UP
    message.classification_confidence = 1.0
    message.classification_reason = "underwriting team on the case thread"
    message.case_id = case.id
    case.last_activity_at = _now()
    docs = _process_attachments(db, envelope, message, case, cfg)
    for attachment_id in docs.attachment_ids:
        db.get(IntakeAttachment, attachment_id).case_id = case.id
    outcome = underwriting_thread.handle(db, case, message, cfg)
    message.status = MessageStatus.PROCESSED
    return IntakeOutcome(outcome, message.id, case.case_ref)


def _process(
    db: Session, envelope: IntakeEnvelope, message: InboundMessage, cfg: IntakeConfig, options: ProcessOptions
) -> IntakeOutcome:
    sender = (envelope.sender_email or "").lower()
    if envelope.channel == Channel.EMAIL and any(p in sender for p in cfg.ignored_sender_patterns):
        message.classification = EmailClassification.UNRELATED
        message.classification_confidence = 1.0
        message.classification_reason = "ignored sender pattern"
        message.status = MessageStatus.IGNORED
        audit(db, "message_ignored", "message", message.id, details={"reason": "ignored sender", "sender": sender})
        return IntakeOutcome("ignored", message.id)

    # 2. Find the existing case (forced by reviewer, portal ids, or email threading / body CS refs)
    case: Optional[IntakeCase] = None
    ambiguous_refs: List[str] = []
    confirmation_ambiguous = False
    if options.forced_case_ref:
        case = db.query(IntakeCase).filter(IntakeCase.case_ref == options.forced_case_ref.upper()).first()
        message.match_method = "reviewer" if case else None
    elif envelope.channel == Channel.PORTAL:
        case = _find_portal_case(db, envelope)
        message.match_method = "portal_ids" if case else None
    else:
        link = resolve_case_link(db, envelope, cfg.thread_subject_window_days)
        ambiguous_refs = list(link.ambiguous_refs or [])
        if link.case and not ambiguous_refs:
            case, message.match_method = link.case, link.method
        elif ambiguous_refs:
            message.match_method = "ambiguous_case_ref"
        else:
            # A brand new email (no thread, no CS number) from a broker whose case is waiting for confirmation documents.
            try:
                from app.agents.intake import confirmation

                waiting_case, waiting_refs = confirmation.match_collecting_case(db, envelope)
            except Exception as exc:
                waiting_case, waiting_refs = None, []
                print(f"DEBUG: confirmation case match failed: {exc}")
            if waiting_case is not None:
                case, message.match_method = waiting_case, "confirmation_sender"
            elif waiting_refs:
                ambiguous_refs = waiting_refs
                message.match_method = "ambiguous_case_ref"
                confirmation_ambiguous = True

    if case is not None and envelope.channel == Channel.EMAIL:
        from app.agents.intake import underwriting_thread

        if underwriting_thread.is_team_sender(cfg, case, envelope.sender_email):
            return _underwriting_team_message(db, envelope, message, case, cfg)

    from app.agents import working

    files = len(envelope.attachments or [])
    who = envelope.sender_name or envelope.sender_email or "the sender"
    if case is not None:
        working.start(
            case.case_ref,
            f"Reading the email from {who}" + (f" and checking {files} attachment(s)" if files else ""),
        )
    elif envelope.channel == Channel.EMAIL:
        # No case yet: a mailbox-level marker so the UI shows Max reading the email before any case exists.
        working.start(
            f"{working.EMAIL_PREFIX}{message.id}",
            f"Reading a new email from {who}"
            + (f" ({(envelope.subject or '').strip()[:90]})" if (envelope.subject or "").strip() else "")
            + (f" and {files} attachment(s)" if files else ""),
        )

    # 3. Email classification + extraction from the email text
    body_details: Dict[str, Any] = {}
    if envelope.channel == Channel.EMAIL:
        if options.forced_classification:
            classification, confidence, reason = options.forced_classification, 1.0, f"set by {options.approved_by or 'reviewer'}"
        else:
            try:
                body_details = analyse_email(
                    envelope, case.case_ref if case else None, cfg.max_llm_input_chars, list(case.members) if case else None
                )
            except Exception as exc:
                return _to_review(
                    db, message, envelope, ReviewReason.PROCESSING_ERROR, f"Email could not be analysed: {exc}", case=case
                )
            classification = body_details.get("classification")
            confidence = float(body_details.get("confidence") or 0)
            reason = body_details.get("reason")
            if classification not in EmailClassification.ALL:
                classification, confidence = EmailClassification.QUERY, 0.0
        if case is not None and classification != EmailClassification.UNRELATED:
            classification = EmailClassification.FOLLOW_UP
        message.classification = classification
        message.classification_confidence = confidence
        message.classification_reason = reason
        audit(
            db,
            "email_classified",
            "message",
            message.id,
            case_id=case.id if case else None,
            details={"classification": classification, "confidence": confidence, "reason": reason, "match": message.match_method},
        )

        if classification == EmailClassification.UNRELATED and confidence >= cfg.classification_threshold:
            message.status = MessageStatus.IGNORED
            return IntakeOutcome("ignored", message.id)
        # Possibly spam: a person decides. Anything else from a person gets a conversational reply below.
        if classification == EmailClassification.UNRELATED and case is None:
            return _to_review(
                db,
                message,
                envelope,
                ReviewReason.LOW_CONFIDENCE_CLASSIFICATION,
                f"Unsure what this email is ({classification}, confidence {confidence:.2f}): {reason}",
            )
        # A new-case mail is not a confirmation drop. When several open cases share this
        # sender, leave the mail unmatched so a new case can open. Thread/CS ambiguity still asks.
        if (
            confirmation_ambiguous
            and classification == EmailClassification.NEW_CASE
            and not options.forced_case_ref
        ):
            audit(
                db,
                "new_case_ignored_collecting_ambiguity",
                "message",
                message.id,
                details={"ambiguous_refs": ambiguous_refs[:8]},
            )
            ambiguous_refs = []
            confirmation_ambiguous = False
            message.match_method = None
        # New conversations only come from brokers we know; anyone else (e.g. a client writing directly) waits for a
        # person, whatever the auto-create settings say. Nothing is created or sent until it is approved.
        if case is None and not options.approved_by and not _sender_is_broker(db, envelope):
            return _to_review(
                db,
                message,
                envelope,
                ReviewReason.UNKNOWN_SENDER,
                f"New email from {envelope.sender_email or 'an unknown sender'}, who is not a broker on the portal "
                f"or a Max user ({classification}): {envelope.subject or '(no subject)'}",
                extra={"classification": classification},
            )

    # 4. Read attachments
    docs = _process_attachments(db, envelope, message, case, cfg)
    if docs.identities and docs.maf_prefill:
        from app.agents.intake.id_extractor import fill_maf_from_identity

        filled = fill_maf_from_identity(docs.maf_prefill, docs.identities)
        if filled:
            audit(db, "maf_filled_from_id", "message", message.id, details={"fields": filled})

    # 5. Members: portal structured > cover sheet > census > MAF > email / IDs / KYC.
    #    The same person is one row. A cover sheet is the member list; later documents only fill blanks.
    from app.agents.intake.member_identity import enrich_members, merge_member_sources

    new_members: List[MemberInput] = []
    member_source = None
    if envelope.members:
        new_members, member_source = merge_member_sources(envelope.members), "portal"
    elif docs.cover_members:
        # The cover sheet names the people to insure. Census and MAF may fill blanks only.
        new_members = enrich_members(docs.cover_members, docs.census_members)
        member_source = "cover_sheet"
    elif docs.census_members:
        new_members = merge_member_sources(docs.census_members)
        member_source = "census"
    elif body_details.get("members"):
        new_members, member_source = merge_member_sources(body_details["members"]), "email_body"
    elif docs.maf_prefill and (case is None or not case.members):
        # Forwarded thread with only filled Medical Application Forms: the forms name the people to insure.
        from_maf = _members_from_maf(docs.maf_prefill)
        if from_maf:
            new_members, member_source = merge_member_sources(from_maf), "maf"
    if not new_members and docs.identities and (case is None or not case.members):
        # Only passports / Emirates IDs were sent: they name (and date-of-birth) the people to insure.
        from_ids = _members_from_identities(docs.identities)
        if from_ids:
            new_members, member_source = merge_member_sources(from_ids), "id_document"
    if not new_members and docs.kyc_extractions and (case is None or not case.members):
        from_kyc = _members_from_kyc(docs.kyc_extractions)
        if from_kyc:
            new_members, member_source = merge_member_sources(from_kyc), "kyc"
    if new_members and docs.maf_prefill:
        maf_members = _members_from_maf(docs.maf_prefill)
        if member_source == "cover_sheet":
            new_members = enrich_members(new_members, maf_members)
        else:
            new_members = merge_member_sources(new_members, maf_members)

    is_new_case = case is None
    # Email with nothing to work on yet (a greeting, a question, "I need insurance"): start a conversation.
    conversation_only = envelope.channel == Channel.EMAIL and not new_members and not docs.attachment_ids

    # Follow-up / documents without a confident case link → ask for CS ref; never invent a case.
    if (
        envelope.channel == Channel.EMAIL
        and is_new_case
        and not options.forced_case_ref
        and (
            ambiguous_refs
            or (
                not conversation_only
                and message.classification
                in (
                    EmailClassification.FOLLOW_UP,
                    EmailClassification.QUERY,
                )
            )
            or (bool(docs.attachment_ids or docs.maf_prefill) and message.classification != EmailClassification.NEW_CASE)
        )
    ):
        from app.services import broker_comms

        broker_comms.ask_for_case_reference(
            db,
            to_email=envelope.sender_email,
            reply_to=message,
            cfg=cfg,
            ambiguous_refs=ambiguous_refs,
        )
        return _to_review(
            db,
            message,
            envelope,
            ReviewReason.QUERY_EMAIL,
            (
                f"Need case reference before attaching documents "
                f"(ambiguous: {', '.join(ambiguous_refs[:5])})."
                if ambiguous_refs
                else "Need case reference before attaching documents or follow-up data."
            ),
            case=None,
            extra={"kind": "need_case_ref", "ambiguous_refs": ambiguous_refs, "doc_types": docs.doc_types},
        )

    # 6. Member data decides new vs existing — not sender email / thread alone.
    #    Same mailbox can send many families. Same name+DOB on an open case → reuse it
    #    (any sender). Thread/CS link with a *different* census → detach and open a new case.
    interim_case = case
    if bool(new_members) and not options.skip_duplicate_check:
        incoming_keys = set(dedupe.member_keys(new_members))
        linked_keys: set = set()
        if case is not None and case.members:
            linked_keys = set(dedupe.member_keys([_member_input(m) for m in case.members]))

        # Thread/CS/sender matched a case, but attachments name a different family → new case.
        # (Forced reviewer case_ref is respected; empty linked_keys = enquiry shell still receiving census.)
        thread_methods = {
            "conversation_id",
            "in_reply_to",
            "subject_sender",
            "body_case_ref",
            "case_tag",
        }
        # A demo threshold above 1 lets a new mail open a new case for the same people.
        # A reply that quotes the case must still stay there when it names those same people.
        thread_same_family = min(float(cfg.duplicate_overlap_threshold), 0.8)
        if (
            case is not None
            and incoming_keys
            and linked_keys
            and envelope.channel == Channel.EMAIL
            and not options.forced_case_ref
            and (message.match_method or "") in thread_methods
        ):
            overlap_linked = dedupe.overlap_ratio(incoming_keys, linked_keys)
            if overlap_linked < thread_same_family:
                audit(
                    db,
                    "thread_case_detached_member_mismatch",
                    "message",
                    message.id,
                    case_id=case.id,
                    details={
                        "previous_case_ref": case.case_ref,
                        "match_method": message.match_method,
                        "overlap": overlap_linked,
                        "incoming_keys": sorted(incoming_keys)[:20],
                        "linked_keys": sorted(linked_keys)[:20],
                    },
                )
                case = None
                interim_case = None
                message.match_method = "member_mismatch_new_case"
                if message.classification != EmailClassification.UNRELATED:
                    message.classification = EmailClassification.NEW_CASE
                is_new_case = True

        duplicate = dedupe.find_duplicate(
            db,
            new_members,
            envelope.sender_email,
            cfg.duplicate_overlap_threshold,
            exclude_case_id=case.id if case else None,
        )
        if duplicate and _separate_portal_cases(case, duplicate.case):
            # The email names its own Broker Portal case: the same family quoted twice is two cases, not a repeat census.
            audit(
                db,
                "duplicate_census_ignored",
                "message",
                message.id,
                case_id=case.id,
                details={"case_ref": case.case_ref, "same_members_as": duplicate.case.case_ref, "overlap": duplicate.overlap},
            )
            duplicate = None
        if duplicate:
            audit(
                db,
                "duplicate_census_attached",
                "message",
                message.id,
                case_id=duplicate.case.id,
                details={
                    "overlap": duplicate.overlap,
                    "exact": duplicate.exact,
                    "same_sender": duplicate.same_sender,
                    "matched_case_ref": duplicate.case.case_ref,
                    "previous_case_ref": case.case_ref if case and case.id != duplicate.case.id else None,
                },
            )
            if interim_case is not None and interim_case.id != duplicate.case.id:
                case = _absorb_case_into(db, source=interim_case, target=duplicate.case)
            else:
                case = duplicate.case
            message.match_method = "census_fingerprint"
            if envelope.channel == Channel.EMAIL and message.classification != EmailClassification.UNRELATED:
                message.classification = EmailClassification.FOLLOW_UP
            is_new_case = False
        elif case is not None and incoming_keys and linked_keys:
            # Staying on the linked case only when members overlap enough.
            # Thread/CS replies use the same-family bar. A confirmation-sender match on a
            # brand new mail still uses the demo threshold, so the same files can open a new case.
            overlap_linked = dedupe.overlap_ratio(incoming_keys, linked_keys)
            stay_threshold = (
                thread_same_family
                if (message.match_method or "") in thread_methods
                else cfg.duplicate_overlap_threshold
            )
            if overlap_linked < stay_threshold and not options.forced_case_ref:
                audit(
                    db,
                    "member_mismatch_new_case",
                    "message",
                    message.id,
                    case_id=case.id,
                    details={
                        "previous_case_ref": case.case_ref,
                        "overlap": overlap_linked,
                    },
                )
                case = None
                message.match_method = "member_mismatch_new_case"
                if message.classification != EmailClassification.UNRELATED:
                    message.classification = EmailClassification.NEW_CASE
                is_new_case = True

    if is_new_case:
        status = CaseStatus.ENQUIRY if conversation_only else CaseStatus.RECEIVED
        case = _create_local_case(db, envelope, body_details, message, status)
        audit(
            db,
            "enquiry_started" if conversation_only else "case_created",
            "case",
            case.case_ref,
            case_id=case.id,
            details={"channel": envelope.channel, "members": len(new_members), "classification": message.classification},
        )
    else:
        _update_case_details(case, envelope, body_details)

    _apply_cover_sheet_details(case, docs)

    message.case_id = case.id
    case.last_activity_at = _now()
    for attachment_id in docs.attachment_ids:
        db.get(IntakeAttachment, attachment_id).case_id = case.id
    # Steps logged before the case existed belong to its history too.
    db.query(AuditLog).filter(
        AuditLog.case_id.is_(None),
        ((AuditLog.entity_type == "message") & (AuditLog.entity_id == str(message.id)))
        | ((AuditLog.entity_type == "attachment") & (AuditLog.entity_id.in_([str(a) for a in docs.attachment_ids] or ["-"]))),
    ).update({AuditLog.case_id: case.id}, synchronize_session=False)

    if new_members and member_source == "email_body" and not is_new_case and case.members:
        merged = _merge_members(case, new_members, member_source)
        db.flush()
        dedupe.save_fingerprint(db, case.id, [_member_input(m) for m in case.members], envelope.sender_email)
        audit(db, "members_updated", "case", case.case_ref, case_id=case.id, details={"source": member_source, "mode": "merged", **merged})
    elif new_members:
        replaced = _replace_members(db, case, new_members, member_source)
        dedupe.save_fingerprint(db, case.id, [_member_input(m) for m in case.members], envelope.sender_email)
        audit(db, "members_updated", "case", case.case_ref, case_id=case.id, details={"source": member_source, "count": len(case.members), "replaced": replaced})

    _collapse_case_members(db, case)
    _backfill_case_from_members(case)
    if docs.identities:
        try:
            _apply_identities(db, case, docs)
        except Exception as exc:
            print(f"DEBUG: applying ID documents failed for {case.case_ref}: {exc}")
    if docs.kyc_extractions:
        try:
            _apply_kyc(db, case, docs)
        except Exception as exc:
            print(f"DEBUG: applying KYC failed for {case.case_ref}: {exc}")
    # Raw email/text members → official census.xlsx in Documents (skip if a real census was uploaded).
    try:
        from app.integrations.census_xlsx import ensure_census_attachment_from_members

        ensure_census_attachment_from_members(db, case)
    except Exception as exc:
        print(f"DEBUG: synthetic census failed for {case.case_ref}: {exc}")

    if docs.maf_prefill is not None:
        _store_maf_prefill(
            db,
            case,
            docs,
            cfg,
            source="attachment",
            message_id=message.id,
            context={"subject": envelope.subject, "from": envelope.sender_email, "filenames": list(docs.doc_types)},
        )
    elif envelope.channel == Channel.EMAIL:
        _try_maf_from_email_text(db, case, envelope, message, docs, cfg)

    # TOB attached: extract benefits + plan variations (also runs again if TOB arrives after case create).
    if docs.tob_paths:
        from app.integrations.tob_processing import process_tob_for_case

        try:
            process_tob_for_case(db, case, docs.tob_paths)
            for attachment_id in docs.attachment_ids:
                att = db.get(IntakeAttachment, attachment_id)
                if att and att.doc_type == DocType.TOB:
                    att.extraction_status = "tob:processed"
        except Exception as exc:
            print(f"DEBUG: TOB processing failed for {case.case_ref}: {exc}")
            audit(db, "tob_processing_failed", "case", case.case_ref, case_id=case.id, details={"error": str(exc)[:1000]})

    if case.status == CaseStatus.ENQUIRY and not conversation_only:
        case.status = CaseStatus.RECEIVED
        audit(db, "enquiry_became_request", "case", case.case_ref, case_id=case.id, details={"members": len(case.members)})

    # Confirm-case automation: "the client accepted / proceed" on an Emailed case, or confirmation documents arriving.
    # Handled here (not by the portal-action router, whose plain "confirm" would skip the documents).
    confirm_docs_turn = False
    if envelope.channel == Channel.EMAIL and not is_new_case and not options.skip_portal_actions:
        try:
            from app.agents.intake import confirmation

            confirm_outcome = confirmation.begin(db, case, message, envelope, docs, body_details, cfg)
            if confirm_outcome:
                message.status = MessageStatus.PROCESSED
                audit(db, "confirmation_outcome", "case", case.case_ref, case_id=case.id, details={"outcome": confirm_outcome})
                return IntakeOutcome(confirm_outcome, message.id, case.case_ref, details={"doc_types": docs.doc_types})
            confirm_docs_turn = confirmation.is_collecting(case) and confirmation.has_confirmation_docs(db, docs)
        except Exception as exc:
            print(f"ERROR: confirmation step failed for {case.case_ref}: {exc}")
            audit(db, "confirmation_error", "case", case.case_ref, case_id=case.id, details={"error": str(exc)[:1000]})

    # Broker Portal action brain (assign variations, clone version, status, …).
    # Runs for email/Ask Max when the message is an operation on an existing case — never invents slots.
    if envelope.channel == Channel.EMAIL and not options.skip_portal_actions and not confirm_docs_turn:
        from app.agents.intake.portal_actions import handle_portal_intent

        census_path = None
        if docs.attachment_ids:
            for aid in docs.attachment_ids:
                att = db.get(IntakeAttachment, aid)
                if att and att.doc_type == DocType.CENSUS and att.storage_path:
                    census_path = att.storage_path
                    break
        portal_result = handle_portal_intent(
            db,
            case=case,
            message=message,
            envelope=envelope,
            cfg=cfg,
            body_details=body_details,
            has_new_census=bool(new_members),
            has_tob=bool(docs.tob_paths),
            tob_paths=list(docs.tob_paths),
            # Ask Max and Hand-to-Max both use email/import; channel gate uses allow_email.
            channel="email",
            census_file_path=census_path,
        )
        if portal_result and portal_result.handled:
            case = portal_result.case or case
            message.case_id = case.id
            message.status = MessageStatus.PROCESSED
            audit(
                db,
                "portal_action_outcome",
                "case",
                case.case_ref,
                case_id=case.id,
                details={"outcome": portal_result.outcome, **(portal_result.details or {})},
            )
            return IntakeOutcome(
                portal_result.outcome,
                message.id,
                case.case_ref,
                details={**(portal_result.details or {}), "portal_action_reply": portal_result.reply_text},
            )

    last_request_id = db.query(func.max(OutboundRequest.id)).filter(OutboundRequest.case_id == case.id).scalar() or 0
    if case.status == CaseStatus.ENQUIRY:
        outcome = "enquiry"
    else:
        _sync_documents_to_portal(case, docs)
        outcome = advance_case(db, case, cfg, options, reply_to=message)
        if envelope.channel == Channel.EMAIL and confirm_docs_turn:
            try:
                from app.agents.intake import confirmation

                confirm_result = confirmation.after_inbound(db, case, message, envelope, docs, cfg)
                if confirm_result:
                    outcome = confirm_result
            except Exception as exc:
                print(f"ERROR: confirmation documents step failed for {case.case_ref}: {exc}")
                audit(db, "confirmation_error", "case", case.case_ref, case_id=case.id, details={"error": str(exc)[:1000]})

    details: Dict[str, Any] = {"new_case": is_new_case, "doc_types": docs.doc_types}
    if envelope.channel == Channel.EMAIL:
        replied = (
            db.query(OutboundRequest.id)
            .filter(
                OutboundRequest.case_id == case.id,
                OutboundRequest.id > last_request_id,
                ~((OutboundRequest.request_type == RequestType.MANUAL_INTERVENTION) & (OutboundRequest.to_email != (envelope.sender_email or ""))),
            )
            .first()
        )
        if replied is None:
            from app.agents.intake import conversation

            missing = rules.check_minimum_data([_member_input(m) for m in case.members], cfg.min_member_fields).missing_items if case.members else []
            details["assistant_reply"] = conversation.respond(db, case, message, cfg, missing)
    message.status = MessageStatus.PROCESSED
    return IntakeOutcome(outcome, message.id, case.case_ref, details=details)


def advance_case(
    db: Session, case: IntakeCase, cfg: IntakeConfig, options: Optional[ProcessOptions] = None, reply_to: Optional[InboundMessage] = None
) -> str:
    """Move the case forward based on what it now has. Safe to call repeatedly."""
    from app.integrations.broker_case_create import PortalPermissionError
    from app.services import broker_comms

    options = options or ProcessOptions()
    if options.assign_broker_email and not (case.details or {}).get("assigned_broker_email"):
        case.details = {**(case.details or {}), "assigned_broker_email": options.assign_broker_email.strip().lower()}
    _collapse_case_members(db, case)
    members = [_member_input(m) for m in case.members]
    check = rules.check_minimum_data(members, cfg.min_member_fields)
    # Persist Individual-family normalisation (e.g. blank first row → principal) onto DB members.
    for orm_m, mi in zip(case.members or [], members):
        if mi.relation and not (getattr(orm_m, "relation", None) or "").strip():
            orm_m.relation = mi.relation
    family = rules.check_individual_family(members)
    details_now = dict(case.details or {})
    details_now["case_segment"] = "individual"
    details_now["family_units"] = {
        "family_count": family.get("family_count"),
        "principal_count": family.get("principal_count"),
        "person_count": family.get("person_count"),
        "principals": family.get("principals"),
        "spouses": family.get("spouses"),
        "children": family.get("children"),
        "target_group": family.get("target_group"),
        "total_members_for_recommendation": family.get("total_members_for_recommendation"),
        "ok": family.get("ok"),
    }
    case.details = details_now

    maf = details_now.get("maf_prefill")
    # Like the Broker Portal: only what the Draft case needs is asked for up front. The MAF is requested with the
    # confirmation documents once the offer is emailed.
    maf_missing = _maf_missing_items(maf) if maf else []
    missing = list(check.missing_items)
    # The portal case is titled by clientName; a census member's name is not the client.
    client_missing = not (case.client_name or "").strip() and not case.portal_case_id
    if client_missing:
        missing.append("Client name (the company or person this policy is for)")
    # The portal's case/add rejects these when absent (CaseHelper.ValidateAddCase) — ask, never assume.
    essentials = [] if case.portal_case_id else portal_case_essentials_missing(details_now)
    missing += essentials

    if not check.complete or client_missing or essentials:
        if case.status not in (CaseStatus.AWAITING_INFO,) or _items_changed(db, case, missing):
            case.status = CaseStatus.AWAITING_INFO
            broker_comms.request_missing_info(db, case, missing, cfg, reply_to=reply_to)
        audit(
            db,
            "minimum_data_incomplete",
            "case",
            case.case_ref,
            case_id=case.id,
            details={"missing": missing, "family_units": details_now.get("family_units")},
        )
        # A critical MAF still needs a person, even while the portal start date is being corrected.
        _ensure_stored_critical_review(db, case)
        return "awaiting_info"

    broker_comms.close_requests(db, case.id, RequestType.MISSING_INFO)

    # Ensure Documents has the official census sheet before portal push when members were typed.
    try:
        from app.integrations.census_xlsx import ensure_census_attachment_from_members

        ensure_census_attachment_from_members(db, case)
    except Exception as exc:
        print(f"DEBUG: synthetic census (advance) failed for {case.case_ref}: {exc}")

    # Minimum data complete: triage decides whether the agent may carry on by itself
    result = run_triage(db, case, cfg)
    # approved_by only records who let the email through. Critical underwriting is skipped
    # only after a critical-case review stores triage_override, which run_triage already applies.

    # Last safety net: same census already has a portal case → merge instead of creating another.
    if not case.portal_case_id and case.members and not options.skip_duplicate_check:
        duplicate = dedupe.find_duplicate(
            db,
            [_member_input(m) for m in case.members],
            case.broker_email or case.client_email,
            cfg.duplicate_overlap_threshold,
            exclude_case_id=case.id,
        )
        if duplicate and duplicate.case.portal_case_id and duplicate.case.id != case.id:
            audit(
                db,
                "duplicate_census_before_portal",
                "case",
                case.case_ref,
                case_id=duplicate.case.id,
                details={
                    "overlap": duplicate.overlap,
                    "exact": duplicate.exact,
                    "keeper": duplicate.case.case_ref,
                    "absorbed": case.case_ref,
                },
            )
            keeper = _absorb_case_into(db, source=case, target=duplicate.case)
            return advance_case(db, keeper, cfg, options, reply_to=reply_to)

    # Put a Draft on the Broker Portal even when the case is critical, so admin can see it there.
    # Offer letter / MAF automation still wait for a green result or a person's approval.
    portal_just_created = False
    if not case.portal_case_id:
        if cfg.auto_create_case or cfg.auto_create_green_case or options.approved_by:
            case_id = case.id
            case_ref = case.case_ref
            try:
                # Savepoint only: a full rollback would drop the inbound reply and any start date just applied.
                with db.begin_nested():
                    _push_case_to_portal(db, case, options.approved_by)
                portal_just_created = True
                if case.status == CaseStatus.ON_HOLD:
                    # Held only because an earlier create attempt failed; the Draft exists now.
                    case.status = CaseStatus.READY_FOR_MAF
            except PortalPermissionError as exc:
                # The broker's own account may not create cases: tell them, don't queue it for someone to force through.
                case = db.query(IntakeCase).filter(IntakeCase.id == case_id).one()
                broker_comms.notify_permission_denied(db, case, str(exc), cfg)
                case.status = CaseStatus.ON_HOLD
                if result["level"] == triage.CRITICAL:
                    _ensure_critical_review(db, case, result)
                return "portal_permission_denied"
            except Exception as exc:
                # Don't 500 the whole email import — keep the intake case, the reply, and queue approval/retry.
                print(f"ERROR: portal create failed for {case_ref}: {exc}")
                case = db.query(IntakeCase).filter(IntakeCase.id == case_id).one()
                case.details = {**(case.details or {}), "portal_push_error": str(exc)}
                audit(
                    db,
                    "case_portal_push_failed",
                    "case",
                    case.case_ref,
                    case_id=case.id,
                    details={"error": str(exc)[:1000]},
                )
                _ensure_case_creation_review(db, case)
                if case.status in (CaseStatus.RECEIVED, CaseStatus.AWAITING_INFO, CaseStatus.READY_FOR_MAF):
                    case.status = CaseStatus.ON_HOLD
                if result["level"] == triage.CRITICAL:
                    _ensure_critical_review(db, case, result)
                    case.status = CaseStatus.ON_HOLD
                return "portal_create_failed"
        elif result["level"] != triage.CRITICAL:
            _ensure_case_creation_review(db, case)
            if case.status in (CaseStatus.RECEIVED, CaseStatus.AWAITING_INFO):
                case.status = CaseStatus.READY_FOR_MAF
            return "pending_case_approval"

    if result["level"] == triage.CRITICAL:
        return _hold_critical(db, case, result, cfg)

    # GREEN case in portal → generate + email the offer letter (same PDF as the portal wizard).
    # Not for a case created on the Broker Portal or already in document collection: its offer has gone out already.
    from app.agents.intake import confirmation as _confirmation

    offer_already_out = bool((case.details or {}).get("synced_from_portal")) or _confirmation.stage_of(case) is not None
    if not offer_already_out and (portal_just_created or not (case.details or {}).get("offer_letter_sent_at")):
        triage_now = ((case.details or {}).get("triage") or {}).get("level")
        if triage_now == triage.GREEN and cfg.send_offer_letter_on_green_case and case.portal_case_id:
            try:
                _send_green_offer_letter(db, case, cfg)
            except Exception as exc:
                print(f"DEBUG: offer letter send failed for {case.case_ref}: {exc}")
                audit(
                    db,
                    "offer_letter_failed",
                    "case",
                    case.case_ref,
                    case_id=case.id,
                    details={"error": str(exc)[:1000]},
                )

    if maf:
        if case.status not in (CaseStatus.MAF_RECEIVED, CaseStatus.READY_FOR_UNDERWRITING, CaseStatus.CONFIRMED):
            case.status = CaseStatus.MAF_RECEIVED
        if maf_missing:
            # While confirmation documents are being collected the checklist reply already lists what the MAF lacks.
            from app.agents.intake import confirmation as _confirmation

            if _items_changed(db, case, maf_missing) and not _confirmation.is_collecting(case):
                broker_comms.request_missing_info(db, case, maf_missing, cfg, reply_to=reply_to)
            return "maf_incomplete"
        broker_comms.close_requests(db, case.id, RequestType.MAF_LINK)
        details_now = dict(case.details or {})
        triage_level = (details_now.get("triage") or {}).get("level")
        maf_source = details_now.get("maf_source") or (maf.get("source") if isinstance(maf, dict) else None)
        already_confirmed = bool(details_now.get("maf_confirmed_by"))
        # Ack once when an attached / emailed MAF lands (link form has its own thank-you page).
        if str(maf_source or "").lower() in ("attachment", "email_text", "email"):
            try:
                broker_comms.acknowledge_maf_received(db, case, cfg, source=str(maf_source or "attachment"))
            except Exception as exc:
                print(f"DEBUG: MAF received ack failed for {case.case_ref}: {exc}")
        if (
            not already_confirmed
            and triage_level == triage.GREEN
            and _maf_trusted_for_auto_confirm(maf, maf_source, cfg=cfg)
        ):
            confirm_by = (
                "client-portal-auto"
                if str(maf_source or "").lower() in ("portal_form", "public_maf", "client_form")
                else "maf-attachment-auto"
            )
            confirm_maf(db, case, confirmed_by=confirm_by, corrections=None)
            return "ready_for_underwriting"
        _confirmation.sync_maf_item(db, case)
        if already_confirmed or case.status == CaseStatus.READY_FOR_UNDERWRITING:
            return "ready_for_underwriting"
        return "maf_received"

    if case.status in (CaseStatus.RECEIVED, CaseStatus.AWAITING_INFO):
        case.status = CaseStatus.READY_FOR_MAF
    if _confirmation.stage_of(case) is not None:
        # The offer is out and Document Collection owns the case: its request asks for the MAF (with the online form
        # link), the same as for a case drafted on the Broker Portal, so no separate MAF email.
        return case.status
    if case.status == CaseStatus.READY_FOR_MAF and cfg.send_maf_link_on_case_creation:
        if not settings.MAF_LINK_SECRET:
            audit(db, "maf_link_not_configured", "case", case.case_ref, case_id=case.id, details={"hint": "set MAF_LINK_SECRET"})
            return case.status
        broker_comms.send_maf_link(db, case, cfg)
        case.status = CaseStatus.MAF_SENT
        return "maf_link_sent"
    return case.status


def run_triage(db: Session, case: IntakeCase, cfg: IntakeConfig) -> Dict[str, Any]:
    """Evaluate the triage rules, store the result on the case and release a case that is no longer critical."""
    from app.services import broker_comms

    result = triage.evaluate(case, cfg.triage_rules)
    details = dict(case.details or {})
    previous = details.get("triage") or {}
    override = details.get("triage_override") or {}
    matched = sorted(r["rule_id"] for r in result["reasons"])
    if result["level"] == triage.CRITICAL and override and set(matched) <= set(override.get("rule_ids") or []):
        result["level"] = triage.GREEN
        result["overridden_by"] = override.get("by")
    details["triage"] = result
    case.details = details

    if previous.get("level") != result["level"] or sorted(r["rule_id"] for r in previous.get("reasons") or []) != matched:
        audit(
            db,
            f"case_triaged_{result['level']}",
            "case",
            case.case_ref,
            case_id=case.id,
            details={"reasons": result["reasons"], "rules_checked": result["rules_checked"], "overridden_by": result.get("overridden_by")},
        )

    if result["level"] == triage.GREEN and previous.get("level") == triage.CRITICAL:
        if case.status == CaseStatus.ON_HOLD:
            case.status = CaseStatus.RECEIVED
        for review in db.query(ReviewItem).filter(
            ReviewItem.case_id == case.id, ReviewItem.reason == ReviewReason.CRITICAL_CASE, ReviewItem.status == ReviewStatus.OPEN
        ):
            review.status = ReviewStatus.APPROVED
            review.resolved_by = result.get("overridden_by") or "agent"
            review.resolved_at = _now()
            review.resolution = {"action": "approve", "note": "rules no longer match" if not result.get("overridden_by") else "approved"}
        broker_comms.close_requests(db, case.id, RequestType.MANUAL_INTERVENTION)
    return result


def _ensure_critical_review(db: Session, case: IntakeCase, result: Dict[str, Any]) -> None:
    """Open or refresh the critical-case review. Does not change case status or email the broker."""
    summary = f"{case.case_ref} flagged CRITICAL: " + "; ".join(r["label"] for r in result.get("reasons") or [])
    payload = {"case_ref": case.case_ref, "triage": result}
    review = (
        db.query(ReviewItem)
        .filter(ReviewItem.case_id == case.id, ReviewItem.reason == ReviewReason.CRITICAL_CASE, ReviewItem.status == ReviewStatus.OPEN)
        .first()
    )
    if review is None:
        db.add(ReviewItem(case_id=case.id, reason=ReviewReason.CRITICAL_CASE, summary=summary[:2000], payload=payload, status=ReviewStatus.OPEN))
    else:
        review.summary, review.payload = summary[:2000], payload


def _ensure_stored_critical_review(db: Session, case: IntakeCase) -> None:
    """Keep the underwriting review visible when the case is already known to be critical."""
    stored = (case.details or {}).get("triage") or {}
    if stored.get("level") != triage.CRITICAL or stored.get("overridden_by"):
        return
    _ensure_critical_review(db, case, stored)


def _hold_critical(db: Session, case: IntakeCase, result: Dict[str, Any], cfg: IntakeConfig) -> str:
    """Critical case: stop, open a review item and hand it to a broker / underwriter (once per set of reasons)."""
    from app.services import broker_comms

    case.status = CaseStatus.ON_HOLD
    _ensure_critical_review(db, case, result)

    signature = sorted(r["rule_id"] for r in result["reasons"])
    if (case.details or {}).get("triage_notified") != signature:
        broker_comms.request_manual_intervention(db, case, triage.explain(case, result), cfg)
        details = dict(case.details or {})
        details["triage_notified"] = signature
        case.details = details
    return "critical_hold"


def _maf_trusted_for_auto_confirm(
    maf: Any,
    maf_source: Optional[str],
    *,
    cfg: Optional[IntakeConfig] = None,
) -> bool:
    """
    Public form submits always auto-confirm on GREEN.
    Attached / emailed filled MAFs auto-confirm when enabled and confidence + completeness pass.
    """
    source = (maf_source or "").lower()
    if isinstance(maf, dict) and not source:
        source = str(maf.get("source") or "").lower()
    if source in ("portal_form", "public_maf", "client_form"):
        return True
    if source not in ("attachment", "email_text", "email"):
        return False
    if cfg is not None and not cfg.auto_confirm_maf_attachment:
        return False
    if not isinstance(maf, dict):
        return False
    members = maf.get("members") or []
    if not members:
        return False
    missing = []
    for member in members:
        missing.extend(member.get("missing_required") or [])
    if missing:
        return False
    try:
        confidence = float(maf.get("overall_confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    threshold = float(getattr(cfg, "maf_attachment_auto_confirm_threshold", 0.75) or 0.75)
    return confidence >= threshold


def confirm_maf(db: Session, case: IntakeCase, confirmed_by: str, corrections: Optional[Dict[str, Any]] = None) -> None:
    """Reviewer confirmed (and possibly corrected) the pre-filled MAF -> hand-off to underwriting."""
    corrections = corrections or {}
    for field_path, value in corrections.items():
        row = (
            db.query(ExtractionResult)
            .filter(ExtractionResult.case_id == case.id, ExtractionResult.field_path == field_path)
            .order_by(ExtractionResult.id.desc())
            .first()
        )
        if row is None:
            row = ExtractionResult(case_id=case.id, doc_type=DocType.MAF, field_path=field_path, value=None, confidence=None)
            db.add(row)
        row.corrected_value = value
        row.corrected_by = confirmed_by
        row.corrected_at = _now()
    details = dict(case.details or {})
    details["maf_confirmed_by"] = confirmed_by
    details["maf_confirmed_at"] = _now().isoformat()
    details["maf_corrections"] = corrections
    case.details = details
    case.status = CaseStatus.READY_FOR_UNDERWRITING
    # Keep AI MAF row status in sync so the portal does not look "pending verify".
    try:
        from app.agents.models import AiMaf

        for row in db.query(AiMaf).filter(AiMaf.case_id == case.id).order_by(AiMaf.id.desc()).limit(3):
            row.status = "confirmed"
    except Exception:
        pass
    audit(db, "maf_confirmed", "case", case.case_ref, case_id=case.id, actor=f"user:{confirmed_by}", details={"corrections": corrections})
    from app.agents.intake import confirmation

    confirmation.sync_maf_item(db, case)
    confirmation.maybe_finish(db, case)


def submit_client_maf(db: Session, case: IntakeCase, members_payload: List[Dict[str, Any]], submitted_by: str) -> Dict[str, Any]:
    """
    Client completed the public /maf form (signed link, no portal login).
    Persists to case.details.maf_prefill + ai_maf and moves the case to MAF_RECEIVED.
    """
    from app.services.document_intelligence.maf_schema import DECLARATIONS, MAF_FIELDS, MAF_TEMPLATE_VERSION
    from app.services import broker_comms

    if not members_payload:
        raise ValueError("At least one member is required")

    field_defs = {f["path"]: f for f in MAF_FIELDS}
    decl_defs = {d["code"]: d for d in DECLARATIONS}
    built_members: List[Dict[str, Any]] = []
    any_yes = False
    low_confidence: List[str] = []

    for idx, raw in enumerate(members_payload):
        raw_fields = raw.get("fields") or {}
        raw_decls = raw.get("declarations") or []
        fields: Dict[str, Any] = {}
        missing_required: List[str] = []
        gender = None
        for path, meta in field_defs.items():
            value = raw_fields.get(path)
            if value == "" or value is None:
                value = None
            if path == "personal.gender" and value is not None:
                gender = str(value)
            if meta.get("required") and value is None:
                # Shared application sections (plan / pregnancy / comments / signature)
                # are collected once on the applicant (member 0).
                if idx > 0 and str(path).split(".", 1)[0] in (
                    "plan",
                    "section_c",
                    "maternity",
                    "comments",
                    "signature",
                ):
                    continue
                if meta.get("condition") == "section_c":
                    # Resolved after the loop once any Section B Yes is known.
                    continue
                missing_required.append(path)
            fields[path] = {"value": value, "confidence": 1.0, "needs_review": False}

        declarations = []
        for d in DECLARATIONS:
            match = next((x for x in raw_decls if x.get("code") == d["code"]), None)
            answer = None if match is None else match.get("answer")
            if answer is True:
                any_yes = True
            if answer is None:
                missing_required.append(f"declarations.{d['code']}")
            declarations.append(
                {
                    "code": d["code"],
                    "question": decl_defs[d["code"]]["question"],
                    "answer": answer,
                    "details": (match or {}).get("details"),
                    "confidence": 1.0,
                    "needs_review": False,
                }
            )

        height = fields.get("physical.height_cm", {}).get("value")
        weight = fields.get("physical.weight_kg", {}).get("value")
        bmi = None
        try:
            if height and weight and float(height) > 0:
                bmi = round(float(weight) / ((float(height) / 100) ** 2), 1)
        except (TypeError, ValueError):
            bmi = None

        section_c_on = any(d.get("answer") is True for d in declarations)
        # Drop section_c required misses when no Section B Yes.
        if not section_c_on:
            missing_required = [p for p in missing_required if not str(p).startswith("section_c.")]
        built_members.append(
            {
                "fields": fields,
                "declarations": declarations,
                "bmi": bmi,
                "sections": {"maternity": True, "section_c": section_c_on},
                "missing_required": missing_required,
            }
        )
        low_confidence.extend(f"members[{idx}].{p}" for p in missing_required)

    # Section C is application-level on the PDF: required on the applicant only when any Yes.
    app_any_yes = any(
        any(d.get("answer") is True for d in (m.get("declarations") or [])) for m in built_members
    )
    for i, m in enumerate(built_members):
        miss = [p for p in (m.get("missing_required") or []) if not str(p).startswith("section_c.")]
        if i == 0 and app_any_yes:
            fields = m.get("fields") or {}
            for path, meta in field_defs.items():
                if meta.get("condition") != "section_c" or not meta.get("required"):
                    continue
                value = (fields.get(path) or {}).get("value")
                if value is None or value == "":
                    miss.append(path)
        m["missing_required"] = miss
        m["sections"] = {**(m.get("sections") or {}), "section_c": app_any_yes, "maternity": True}
        # Mirror shared answers from the applicant onto dependants for review screens.
        if i > 0 and built_members:
            shared = built_members[0].get("fields") or {}
            fields = m.get("fields") or {}
            for path, meta in field_defs.items():
                if str(path).split(".", 1)[0] in ("plan", "section_c", "maternity", "comments", "signature"):
                    fields[path] = shared.get(path) or {
                        "value": None,
                        "confidence": 1.0,
                        "needs_review": False,
                    }
            m["fields"] = fields

    low_confidence = [
        f"members[{i}].{p}"
        for i, m in enumerate(built_members)
        for p in (m.get("missing_required") or [])
    ]

    if any(m["missing_required"] for m in built_members):
        outstanding = []
        labels = {f["path"]: f["label"] for f in MAF_FIELDS}
        for i, m in enumerate(built_members):
            who = ((m["fields"].get("personal.full_name") or {}).get("value")) or f"member {i + 1}"
            for p in m["missing_required"]:
                if p.startswith("declarations."):
                    outstanding.append(f"{who}: declaration {p.split('.', 1)[1]}")
                else:
                    outstanding.append(f"{who}: {labels.get(p, p)}")
        raise ValueError("Please complete all required fields: " + "; ".join(outstanding[:12]))

    prefill = {
        "template_version": MAF_TEMPLATE_VERSION,
        "members": built_members,
        "low_confidence_fields": [],
        "overall_confidence": 1.0,
        "any_declaration_yes": any_yes,
    }
    docs = _DocResults(maf_prefill=prefill)
    _store_maf_prefill(
        db,
        case,
        docs,
        IntakeConfig.load(db),
        source="portal_form",
        raw_text=None,
        context={"submitted_by": submitted_by, "channel": "public_maf_link"},
    )
    broker_comms.close_requests(db, case.id, RequestType.MAF_LINK)
    audit(
        db,
        "maf_submitted_by_client",
        "case",
        case.case_ref,
        case_id=case.id,
        actor=f"client:{submitted_by}",
        details={"members": len(built_members), "any_declaration_yes": any_yes},
    )
    # Re-run green/critical MAF underwriting rules now that MAF data is on the case.
    cfg = IntakeConfig.load(db)
    advance_case(db, case, cfg, ProcessOptions())
    from app.agents.intake import confirmation

    confirmation.maybe_finish(db, case, cfg)
    return prefill


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------


def analyse_email(
    envelope: IntakeEnvelope, matched_case_ref: Optional[str], max_chars: int, case_members: Optional[List[IntakeMember]] = None
) -> Dict[str, Any]:
    """One LLM call: classify the email and pull case details typed in the body."""
    from app.agents.llm import complete_json, truncate
    from app.services.document_intelligence.census_extractor import parse_dob, resolve_gender

    system = (
        "You triage emails arriving in the individual medical insurance intake mailbox of MaxHealth, a UAE insurance broker. "
        "Brokers and clients write in: requests for individual health insurance quotations, census/member lists, Medical "
        "Application Forms, follow-ups, questions or just a first hello. Return JSON:\n"
        "{\"classification\": \"new_case\"|\"follow_up\"|\"query\"|\"enquiry\"|\"unrelated\", \"confidence\": 0-1, \"reason\": short text, "
        "\"client_name\": str|null, \"client_email\": str|null, \"plan_requested\": str|null, \"emirate\": str|null, "
        "\"members\": [{\"full_name\": str|null, \"dob\": \"YYYY-MM-DD\"|null, \"gender\": str|null, \"title\": str|null, "
        "\"relation\": str|null, \"nationality\": str|null, \"emirate\": str|null}], "
        "\"policy_effective_date\": \"YYYY-MM-DD\"|null, \"quotation_for\": \"new_client\"|\"existing_client\"|\"renewal\"|null, "
        "\"current_insurer\": str|null, \"target_premium\": str|null, \"industry\": str|null, \"accepts_offer\": true|false}\n"
        "accepts_offer = true only when the latest message says the client accepted / approved the quotation or offer, or that "
        "the client is ok with it, and wants to go ahead, proceed or confirm the case (e.g. 'client accepted, please proceed', "
        "'client is ok', 'client approved', 'we are happy to confirm', 'please confirm the case', 'signed quote attached'). "
        "False for questions, change requests, or a request for a new quotation. "
        "policy_effective_date = the policy start / inception / effective date only when the email states it. quotation_for = "
        "new_client when the client has no MaxHealth policy yet, existing_client when they already have one with us, renewal "
        "when the email asks to renew; null when not said. Never invent these. "
        "If gender is missing but title is Miss/Mrs/Ms, set gender Female; if Mr, set Male. "
        "client_name is the client the policy is for (a company, or a person only when the email says so explicitly, e.g. "
        "'client: John Smith' or 'Client name: …'), or a family the email text itself names as who the quote is for "
        "(e.g. 'quotation for the Fernandes family' -> 'Fernandes Family'); never copy a member's name from a census or "
        "attached member list into it, leave it null instead. "
        "new_case = a quotation request that names or lists the people to insure. follow_up = more information or documents "
        "for a request already sent. query = a question about insurance, the process or an existing request. enquiry = a "
        "person writing to us without a concrete request yet: greetings ('hi', 'hello'), vague or one-line messages, 'I need "
        "health insurance' without details. unrelated = automated notifications, newsletters, marketing, spam, out-of-office "
        "replies, delivery failures or internal mail. When a real person writes and you are unsure, prefer enquiry over "
        "unrelated. "
        "Members: only people to be insured who are listed in the email text itself (never the broker, sender or signatures); "
        "dates written dd/mm/yyyy are day-first; never invent values. "
        "This mailbox is for Individual / MaxWell (Broker Portal rules): 1 or 2 principals/families only. "
        "Set relation to principal, spouse, child, parents, or others; 'Spouse w/o Principal' counts as a family head. "
        "3+ principals is Micro-group/SME (not MaxWell). "
        "When current case members are given, this is a reply on that case: return only the people whose details appear in the "
        "latest message (ignore quoted earlier messages), with full_name written exactly as in the current member list when it "
        "is the same person (e.g. 'my daughter' or 'Lina' -> the matching listed name)."
    )
    forwarded = bool(envelope.thread_text)
    if forwarded:
        system += (
            "\n\nFORWARDED CONVERSATION. Only brokers write to us, never the client. This email is a broker forwarding a "
            "conversation they had with their client (and possibly insurers), either pasted below their note or attached as "
            "emails. The text starts with THE BROKER'S OWN MESSAGE: that is the instruction to us; the messages below it are "
            "evidence to read in full, oldest to newest, so you understand the whole story (who the client is, who needs cover, "
            "what plan or budget they want, dates, current insurer, what was already agreed or refused). Here the whole thread "
            "is source material: ignore the 'latest message only' rule above and take member details from anywhere in the thread, "
            "using the newest message when details conflict. If the broker wrote no note and the thread contains a request for "
            "cover with people named, classify new_case; if it is a chat with nothing concrete yet, enquiry. client_name / "
            "client_email must be the CLIENT (the person or company seeking cover) - never the broker who forwarded, anyone at "
            "MaxHealth, or an insurer. Extra JSON keys to add: "
            "\"thread_summary\": 3-6 plain sentences telling a colleague the whole story of the thread, "
            "\"broker_request\": what the broker asks us to do in their own note (null if none), "
            "\"policy_effective_date\": \"YYYY-MM-DD\"|null, \"current_insurer\": str|null, \"target_premium\": str|null, "
            "\"industry\": the client company's business sector if stated (e.g. 'Airline', 'Bank', 'Hospitality')|null, "
            "\"documents_mentioned\": [short names of documents the thread says are attached or needed, e.g. 'census', "
            "'current TOB', 'MAF', 'Emirates ID'], \"client_phone\": str|null."
        )
    attachments = ", ".join(
        f"{a.filename} (found in: {a.origin})" if a.origin else a.filename for a in envelope.attachments
    ) or "none"
    current = ""
    if case_members:
        lines = [
            f"- {m.full_name or 'name missing'} ({m.relation or 'relation unknown'}, DOB {m.dob.isoformat() if m.dob else 'missing'}, "
            f"{m.gender or 'gender unknown'})"
            for m in case_members
        ]
        current = "Current case members:\n" + "\n".join(lines) + "\n"
    user = (
        f"Already linked to case: {matched_case_ref or 'no'}\n"
        f"{current}"
        f"From: {envelope.sender_name or ''} <{envelope.sender_email or ''}>\n"
        f"Subject: {envelope.subject or ''}\n"
        f"Attachments: {attachments}\n\n"
    )
    if forwarded:
        user += f"Forwarded conversation (broker's note first, then the chain):\n{truncate(envelope.thread_text, max(max_chars, 24000))}"
    else:
        user += (
            f"Latest message:\n{truncate(envelope.latest_text or envelope.body_text, max_chars // 2)}\n\n"
            f"Full thread:\n{truncate(envelope.body_text, max_chars // 2)}"
        )
    data = complete_json(system, user)
    members = []
    for item in data.get("members") or []:
        if isinstance(item, dict) and (item.get("full_name") or item.get("dob")):
            title = (item.get("title") or "").strip() or None
            extra = {"title": title} if title else {}
            members.append(
                MemberInput(
                    full_name=(item.get("full_name") or "").strip() or None,
                    dob=parse_dob(item.get("dob")),
                    gender=resolve_gender(gender=item.get("gender"), title=title),
                    relation=item.get("relation"),
                    nationality=item.get("nationality"),
                    emirate=item.get("emirate"),
                    confidence=0.8,
                    extra=extra,
                )
            )
    data["members"] = members
    return data


def _find_portal_case(db: Session, envelope: IntakeEnvelope) -> Optional[IntakeCase]:
    query = db.query(IntakeCase).filter(IntakeCase.status != CaseStatus.CLOSED)
    if envelope.case_ref:
        case = query.filter(IntakeCase.case_ref == envelope.case_ref.upper()).first()
        if case:
            return case
    if envelope.portal_case_id:
        return query.filter(IntakeCase.portal_case_id == envelope.portal_case_id).first()
    return None


def _process_attachments(
    db: Session, envelope: IntakeEnvelope, message: InboundMessage, case: Optional[IntakeCase], cfg: IntakeConfig
) -> _DocResults:
    from app.services.document_intelligence.census_extractor import extract_census
    from app.services.document_intelligence.classifier import classify_attachment
    from app.services.document_intelligence.maf_extractor import extract_maf
    from app.services.document_intelligence.text import extract_text

    results = _DocResults()
    # Always store and read every file on this message. The same PDF may already sit on an
    # open case (a repeat send, or a new case split off that case). Skipping it leaves the
    # cover sheet, MAF and passport unread, and later moving the old row steals the file
    # from the case that already had it.

    waiting_for_maf = bool(
        case
        and case.status
        in (
            CaseStatus.MAF_SENT,
            CaseStatus.READY_FOR_MAF,
            CaseStatus.AWAITING_INFO,
            CaseStatus.RECEIVED,
        )
        and not (case.details or {}).get("maf_prefill")
    )

    # Confirmation documents still outstanding on this case (empty unless it is collecting them).
    expected_docs: List[str] = []
    if case is not None:
        try:
            from app.agents.intake import confirmation

            expected_docs = confirmation.expected_types(case)
        except Exception as exc:
            print(f"DEBUG: expected confirmation documents unavailable for {case.case_ref}: {exc}")

    for item in envelope.attachments:
        attachment = IntakeAttachment(
            message_id=message.id,
            case_id=case.id if case else None,
            filename=item.filename,
            content_type=item.content_type,
            size_bytes=item.size_bytes,
            sha256=item.sha256,
            storage_path=item.storage_path,
        )
        db.add(attachment)
        db.flush()
        results.attachment_ids.append(attachment.id)

        try:
            # Always best-effort text for every type (xlsx/csv/pdf/doc/jpeg/…). Never abort the mail.
            text = ""
            try:
                text = extract_text(item.storage_path) or ""
            except Exception as exc:
                print(f"DEBUG: text extract soft-fail for {item.filename}: {exc}")
                text = ""

            try:
                classified = classify_attachment(
                    item.storage_path, item.filename, item.declared_doc_type, text=text, expect=expected_docs or None
                )
                # The case is collecting confirmation documents: a TOB sent now is the signed copy we asked for,
                # not a new current TOB (which would re-run benefit extraction and plan variations).
                if (
                    expected_docs
                    and classified.get("doc_type") == DocType.TOB
                    and DocType.SIGNED_TOB in expected_docs
                ):
                    classified = {**classified, "doc_type": DocType.SIGNED_TOB, "method": "expected_signed_tob"}
            except Exception as exc:
                print(f"DEBUG: classify soft-fail for {item.filename}: {exc}")
                classified = {
                    "doc_type": DocType.OTHER,
                    "confidence": 0.3,
                    "method": "error",
                    "reason": str(exc)[:200],
                }

            # When a MAF link was already sent, bias PDFs with MAF wording toward DocType.MAF.
            if (
                waiting_for_maf
                and classified.get("doc_type") != DocType.MAF
                and item.filename.lower().endswith(".pdf")
                and text
                and _text_looks_like_maf(text)
            ):
                classified = {
                    "doc_type": DocType.MAF,
                    "confidence": max(float(classified.get("confidence") or 0), 0.8),
                    "method": "maf_waiting_heuristic",
                    "reason": "case awaiting MAF and document text matches MAF sections",
                }
            attachment.doc_type = classified["doc_type"]
            attachment.doc_type_confidence = classified["confidence"]
            results.doc_types[item.filename] = attachment.doc_type
            audit(
                db,
                "attachment_classified",
                "attachment",
                attachment.id,
                case_id=case.id if case else None,
                details=classified,
            )

            if attachment.doc_type == DocType.COVER_SHEET:
                from app.services.document_intelligence.cover_sheet import extract_cover_sheet

                cover = extract_cover_sheet(item.storage_path, text=text, filename=item.filename)
                results.cover_members.extend(cover.get("members") or [])
                for key in ("policy_effective_date", "client_name", "client_email", "client_phone", "emirate", "plan_requested"):
                    if cover.get(key) and not results.cover_details.get(key):
                        results.cover_details[key] = cover[key]
                attachment.extraction_status = f"cover_sheet:{len(cover.get('members') or [])}"
                audit(
                    db,
                    "cover_sheet_extracted",
                    "attachment",
                    attachment.id,
                    details={
                        "members": len(cover.get("members") or []),
                        "policy_effective_date": cover.get("policy_effective_date"),
                        "client_name": cover.get("client_name"),
                    },
                )
            elif attachment.doc_type == DocType.CENSUS:
                census = extract_census(item.storage_path, text=text)
                results.census_members.extend(census.get("members") or [])
                attachment.extraction_status = f"census:{len(census.get('members') or [])}"
                audit(
                    db,
                    "census_extracted",
                    "attachment",
                    attachment.id,
                    details={"method": census.get("method"), "members": len(census.get("members") or [])},
                )
            elif attachment.doc_type == DocType.MAF:
                try:
                    prefill = extract_maf(
                        item.storage_path,
                        cfg.extraction_threshold,
                        text=text,
                        max_chars=cfg.max_llm_input_chars,
                    )
                    results.maf_prefill = merge_maf_prefills(
                        results.maf_prefill, prefill.model_dump(mode="json")
                    )
                    results.maf_attachment_id = attachment.id
                    attachment.extraction_status = f"maf:{prefill.overall_confidence:.2f}"
                    audit(
                        db,
                        "maf_extracted",
                        "attachment",
                        attachment.id,
                        details={
                            "members": len(prefill.members),
                            "overall_confidence": prefill.overall_confidence,
                            "low_confidence": prefill.low_confidence_fields,
                        },
                    )
                except Exception as exc:
                    attachment.extraction_status = "maf:failed"
                    print(f"DEBUG: MAF extract soft-fail for {item.filename}: {exc}")
            elif attachment.doc_type == DocType.ID_DOCUMENT:
                try:
                    from app.agents.intake.id_extractor import extract_identity, identity_is_useful

                    identity = extract_identity(item.storage_path, item.filename)
                    results.identities.append(
                        {"attachment_id": attachment.id, "filename": item.filename, **identity}
                    )
                    attachment.extraction_status = f"id:{identity['kind']}:{identity['confidence']:.2f}"
                    audit(
                        db,
                        "id_document_read",
                        "attachment",
                        attachment.id,
                        details={
                            "kind": identity["kind"],
                            "name": identity.get("full_name"),
                            "useful": identity_is_useful(identity),
                            "expired": identity.get("expired"),
                            "confidence": identity["confidence"],
                        },
                    )
                except Exception as exc:
                    attachment.extraction_status = "id:failed"
                    print(f"DEBUG: ID extract soft-fail for {item.filename}: {exc}")
            elif attachment.doc_type == DocType.KYC:
                try:
                    from app.services.document_intelligence.kyc_extractor import extract_kyc

                    kyc = extract_kyc(item.storage_path, text=text, max_chars=cfg.max_llm_input_chars)
                    results.kyc_extractions.append(
                        {
                            "attachment_id": attachment.id,
                            "filename": item.filename,
                            "fields": kyc.get("fields") or {},
                            "sources": kyc.get("sources") or {},
                            "checked_labels": kyc.get("checked_labels") or [],
                            "overall_confidence": kyc.get("overall_confidence"),
                            "method": kyc.get("method"),
                        }
                    )
                    attachment.extraction_status = f"kyc:{float(kyc.get('overall_confidence') or 0):.2f}"
                    audit(
                        db,
                        "kyc_extracted",
                        "attachment",
                        attachment.id,
                        details={
                            "method": kyc.get("method"),
                            "gender": (kyc.get("fields") or {}).get("gender"),
                            "full_name": (kyc.get("fields") or {}).get("full_name"),
                            "checked_labels": kyc.get("checked_labels") or [],
                            "sources": kyc.get("sources") or {},
                            "overall_confidence": kyc.get("overall_confidence"),
                        },
                    )
                except Exception as exc:
                    attachment.extraction_status = "kyc:failed"
                    print(f"DEBUG: KYC extract soft-fail for {item.filename}: {exc}")
            elif attachment.doc_type == DocType.TOB:
                results.tob_paths.append(item.storage_path)
                attachment.extraction_status = "tob:queued"
                audit(db, "tob_attached", "attachment", attachment.id, details={"filename": item.filename})
            elif attachment.doc_type in DocType.CONFIRMATION_TYPES:
                # Read and verified by intake/confirmation.py (never mined for census members).
                attachment.extraction_status = "confirmation"
            else:
                # OTHER / unknown: still try to pull members if the file looks like a census.
                looks_like_members = bool(
                    text
                    and re.search(
                        r"\b(full\s*name|date\s*of\s*birth|d\.?o\.?b|principal|employee|relationship)\b",
                        text[:4000],
                        re.I,
                    )
                )
                if looks_like_members:
                    census = extract_census(item.storage_path, text=text)
                    if census.get("members"):
                        results.census_members.extend(census["members"])
                        attachment.doc_type = DocType.CENSUS
                        attachment.extraction_status = f"census:{len(census['members'])}"
                        results.doc_types[item.filename] = DocType.CENSUS
                        audit(
                            db,
                            "census_extracted",
                            "attachment",
                            attachment.id,
                            details={
                                "method": census.get("method"),
                                "members": len(census["members"]),
                                "via": "other_fallback",
                            },
                        )
                    else:
                        attachment.extraction_status = "stored"
                else:
                    attachment.extraction_status = "stored"
        except Exception as exc:
            # Absolute last resort — keep the file on the case; never break the whole email.
            attachment.extraction_status = "failed"
            results.doc_types[item.filename] = results.doc_types.get(item.filename) or "failed"
            audit(db, "attachment_failed", "attachment", attachment.id, details={"error": str(exc)[:1000]})
            print(f"DEBUG: attachment {item.filename} failed: {exc}")
    return results


def _members_from_maf(maf: Dict[str, Any]) -> List[MemberInput]:
    from app.services.document_intelligence.census_extractor import normalize_gender, parse_dob

    out: List[MemberInput] = []
    for member in maf.get("members") or []:
        fields = member.get("fields") or {}

        def value(path: str) -> Any:
            return (fields.get(path) or {}).get("value")

        name = value("personal.full_name") or " ".join(
            str(p).strip() for p in (value("personal.first_name"), value("personal.middle_name"), value("personal.family_name")) if p
        )
        dob = parse_dob(value("personal.dob"))
        if not (name or "").strip() or not dob:
            continue
        out.append(
            MemberInput(
                full_name=str(name).strip(),
                dob=dob,
                gender=normalize_gender(value("personal.gender")),
                relation=value("personal.relation"),
                nationality=value("personal.nationality"),
                confidence=0.75,
            )
        )
    return out


def _members_from_identities(identities: List[Dict[str, Any]]) -> List[MemberInput]:
    from datetime import date as _date

    from app.agents.intake.id_extractor import identity_is_useful, names_match

    people: List[Dict[str, Any]] = []
    for identity in identities:
        if not identity_is_useful(identity) or identity.get("confidence", 0) < 0.5:
            continue
        for person in people:
            if names_match(person["full_name"], identity["full_name"]):
                for key in ("dob", "gender", "nationality"):
                    person[key] = person.get(key) or identity.get(key)
                break
        else:
            people.append({k: identity.get(k) for k in ("full_name", "dob", "gender", "nationality")})
    out: List[MemberInput] = []
    for person in people:
        if not person.get("dob"):
            continue
        out.append(
            MemberInput(
                full_name=person["full_name"],
                dob=_date.fromisoformat(person["dob"]),
                gender=person.get("gender"),
                nationality=person.get("nationality"),
                confidence=0.7,
            )
        )
    return out


def _members_from_kyc(kyc_extractions: List[Dict[str, Any]]) -> List[MemberInput]:
    from app.services.document_intelligence.census_extractor import normalize_gender, parse_dob

    out: List[MemberInput] = []
    for item in kyc_extractions:
        fields = item.get("fields") or {}
        name = (fields.get("full_name") or "").strip()
        dob = parse_dob(fields.get("date_of_birth"))
        if not name:
            continue
        # DOB is often blank on KYC — still useful for name/gender/nationality when creating a case seed
        if not dob:
            continue
        out.append(
            MemberInput(
                full_name=name,
                dob=dob,
                gender=normalize_gender(fields.get("gender")),
                nationality=fields.get("nationality"),
                confidence=float(item.get("overall_confidence") or 0.7),
            )
        )
    return out


def _apply_kyc(db: Session, case: IntakeCase, docs: "_DocResults") -> None:
    """Persist KYC form fields on the case and fill blank member attributes from checkboxes/text widgets."""
    from app.agents.intake.id_extractor import names_match
    from app.services.document_intelligence.census_extractor import normalize_gender, parse_dob

    details = dict(case.details or {})
    stored = [s for s in details.get("kyc_forms") or [] if isinstance(s, dict)]
    done = {s.get("attachment_id") for s in stored}

    for item in docs.kyc_extractions:
        attachment_id = item.get("attachment_id")
        if attachment_id in done:
            continue
        fields = item.get("fields") or {}
        sources = item.get("sources") or {}
        stored.append(
            {
                "attachment_id": attachment_id,
                "filename": item.get("filename"),
                "fields": fields,
                "sources": sources,
                "checked_labels": item.get("checked_labels") or [],
                "overall_confidence": item.get("overall_confidence"),
                "method": item.get("method"),
            }
        )
        for key, value in fields.items():
            if value is None or value == "":
                continue
            db.add(
                ExtractionResult(
                    case_id=case.id,
                    attachment_id=attachment_id,
                    doc_type=DocType.KYC,
                    field_path=f"kyc.{key}",
                    value=value,
                    confidence=item.get("overall_confidence"),
                    needs_review=sources.get(key) == "llm",
                )
            )
        # Fill blank member gender/nationality when names match
        name = (fields.get("full_name") or "").strip()
        if name and not case.client_name:
            # The KYC applicant is the policyholder, stated explicitly on the form.
            case.client_name = name
        if name:
            member = next((m for m in case.members if names_match(m.full_name, name)), None)
            if member is None and len(case.members) == 1:
                member = case.members[0]
            if member is not None:
                if not member.gender and fields.get("gender"):
                    member.gender = normalize_gender(fields.get("gender"))
                if not member.nationality and fields.get("nationality"):
                    member.nationality = fields.get("nationality")
                if not member.dob and fields.get("date_of_birth"):
                    parsed = parse_dob(fields.get("date_of_birth"))
                    if parsed:
                        member.dob = parsed

    details["kyc_forms"] = stored
    case.details = details
    audit(
        db,
        "kyc_applied",
        "case",
        case.case_ref,
        case_id=case.id,
        details={"count": len(docs.kyc_extractions), "genders": [(i.get("fields") or {}).get("gender") for i in docs.kyc_extractions]},
    )


def _apply_identities(db: Session, case: IntakeCase, docs: "_DocResults") -> None:
    """Attach what passports / Emirates IDs say to the matching members. Only blanks are filled; disagreements are reported."""
    from datetime import date as _date

    from app.agents.intake.id_extractor import identity_is_useful, mask, names_match, plan_member_update

    details = dict(case.details or {})
    summaries = [s for s in details.get("identity_documents") or [] if isinstance(s, dict)]
    conflicts_all = list(details.get("identity_conflicts") or [])
    unmatched = list(details.get("unmatched_identity_documents") or [])
    done = {s.get("attachment_id") for s in summaries}

    for identity in docs.identities:
        attachment_id = identity.get("attachment_id")
        if attachment_id in done:
            continue
        member = None
        if identity_is_useful(identity):
            member = next((m for m in case.members if names_match(m.full_name, identity.get("full_name"))), None)
        summary = {
            "attachment_id": attachment_id,
            "filename": identity.get("filename"),
            "kind": identity.get("kind"),
            "name": identity.get("full_name"),
            "expiry_date": identity.get("expiry_date"),
            "expired": identity.get("expired"),
            "id_number": mask(identity.get("emirates_id_number") or identity.get("passport_number")),
            "confidence": identity.get("confidence"),
            "matched_member": member.full_name if member else None,
        }
        summaries.append(summary)
        for key in ("full_name", "dob", "gender", "nationality", "emirates_id_number", "passport_number", "expiry_date", "issue_date"):
            if identity.get(key):
                db.add(
                    ExtractionResult(
                        case_id=case.id,
                        attachment_id=attachment_id,
                        doc_type=DocType.ID_DOCUMENT,
                        field_path=f"identity.{identity.get('kind')}.{key}",
                        value=identity[key],
                        confidence=identity.get("confidence"),
                        needs_review=bool(identity.get("confidence", 0) < 0.6),
                    )
                )
        if member is None:
            if identity_is_useful(identity):
                unmatched.append(f"{identity.get('full_name')} ({str(identity.get('kind')).replace('_', ' ')}) is not on the member list")
            continue
        current = {
            "full_name": member.full_name,
            "dob": member.dob.isoformat() if member.dob else None,
            "gender": member.gender,
            "nationality": member.nationality,
        }
        updates, extra, conflicts = plan_member_update(current, identity)
        if identity.get("confidence", 0) >= 0.6:
            if updates.get("dob"):
                member.dob = _date.fromisoformat(updates["dob"])
            if updates.get("gender"):
                member.gender = updates["gender"]
            if updates.get("nationality"):
                member.nationality = updates["nationality"]
        if extra:
            member.extra = {**(member.extra or {}), **extra}
        conflicts_all.extend(c for c in conflicts if c not in conflicts_all)
        audit(
            db,
            "member_updated_from_id",
            "case",
            case.case_ref,
            case_id=case.id,
            details={"member": member.full_name, "filled": sorted(updates), "conflicts": conflicts, "kind": identity.get("kind")},
        )
    details["identity_documents"] = summaries
    if conflicts_all:
        details["identity_conflicts"] = conflicts_all[-20:]
    if unmatched:
        details["unmatched_identity_documents"] = list(dict.fromkeys(unmatched))[-20:]
    case.details = details


def _text_looks_like_maf(text: str) -> bool:
    lowered = (text or "").lower()
    signals = (
        "medical application form",
        "section a",
        "section b",
        "confidential health questionnaire",
        "height (cm)",
        "applicant’s details",
        "applicant's details",
        "pregnancy declarations",
    )
    hits = sum(1 for s in signals if s in lowered)
    return hits >= 2


def _create_local_case(
    db: Session, envelope: IntakeEnvelope, body: Dict[str, Any], message: InboundMessage, status: str = CaseStatus.RECEIVED
) -> IntakeCase:
    from app.integrations.portal_case_sync import source_for_message_id

    case = IntakeCase(
        channel=envelope.channel,
        status=status,
        portal_case_id=envelope.portal_case_id,
        broker_id=envelope.broker_id,
        broker_email=envelope.broker_email,
        broker_name=envelope.broker_name,
        client_name=envelope.client_name or body.get("client_name"),
        client_email=_client_email_for(envelope, body),
        plan_requested=envelope.plan_requested or body.get("plan_requested"),
        emirate=envelope.emirate or body.get("emirate"),
        source_conversation_id=envelope.conversation_id,
        details={
            "origin": "agent",
            "intake_source": (
                source_for_message_id(envelope.source_message_id) if envelope.channel == "email" else "broker_portal"
            ),
            "original_subject": envelope.subject,
            "source_message_id": envelope.source_message_id,
            **({"owner_user_id": envelope.owner_user_id.strip().lower()} if envelope.owner_user_id else {}),
            **({"broker_user_id": envelope.broker_user_id} if envelope.broker_user_id else {}),
            **_thread_case_details(envelope, body),
        },
    )
    db.add(case)
    db.flush()
    case.case_ref = format_case_ref(case.id)
    return case


def _client_email_for(envelope: IntakeEnvelope, body: Dict[str, Any]) -> Optional[str]:
    """Client address for the record. Email channel: never the broker, us or a generic mailbox (brokers forward threads)."""
    candidate = envelope.client_email or body.get("client_email")
    if envelope.channel != Channel.EMAIL:
        return candidate
    from app.agents.intake.contacts import internal_domains, pick_client_email

    mailbox = (settings.AGENT_MAILBOX or "").lower()
    return pick_client_email(
        candidate,
        exclude=[envelope.sender_email, envelope.broker_email, mailbox],
        domains_to_exclude=internal_domains(mailbox),
    )


# A later answer from the broker replaces the earlier one (e.g. a corrected start date).
_BROKER_ANSWER_KEYS = {"policy_effective_date", "quotation_for", "expiring_premium", "target_premium", "current_insurer"}


def portal_case_essentials_missing(details: Dict[str, Any]) -> List[str]:
    """Case-level answers only the broker can give that the Broker Portal requires to create the case."""
    from app.agents.intake.portal_actions.value_checks import check_value

    missing: List[str] = []
    raw_start = details.get("policy_effective_date")
    if not raw_start:
        missing.append("Policy start date")
    else:
        why = check_value("policy_effective_date", raw_start, label="policy start date", kind="date")
        # Keep the cover-sheet date on the case, but the Broker Portal rejects a start date that has already passed.
        if why:
            if details.get("policy_effective_date_source") == "cover_sheet" and "already passed" in why:
                why = (
                    why
                    + " This date is from the cover sheet and stays on the case until a start date that is today or later is given."
                )
            missing.append(why)
    # Amounts the broker typed must be numbers (the portal stores them as decimals).
    for key, label in (("target_premium", "target premium"), ("expiring_premium", "expiring premium")):
        why = check_value(key, details.get(key), label=label, kind="number")
        if why:
            missing.append(why)
    # Individual / MaxWell: the portal sets "Quotation for" to Individual itself and needs no industry.
    if str(details.get("quotation_for") or "").lower() == "renewal" and not str(details.get("expiring_premium") or "").strip():
        missing.append("Expiring premium (current policy's premium, needed for a renewal)")
    return missing


def _thread_case_details(envelope: IntakeEnvelope, body: Dict[str, Any]) -> Dict[str, Any]:
    """Facts the whole forwarded conversation gave us, kept on the case so the team (and Max) can read the story."""
    out: Dict[str, Any] = {}
    for key in ("policy_effective_date", "current_insurer", "target_premium", "industry", "quotation_for", "expiring_premium"):
        value = (envelope.industry if key == "industry" else None) or getattr(envelope, key, None) or body.get(key)
        if value:
            out[key] = value
    if body.get("client_phone"):
        out["client_phone"] = body["client_phone"]
    if envelope.is_forward and envelope.channel == Channel.EMAIL:
        out["thread_context"] = {
            "summary": body.get("thread_summary"),
            "broker_request": body.get("broker_request"),
            "documents_mentioned": body.get("documents_mentioned") or [],
            "message_count": envelope.thread_message_count,
            "participants": envelope.thread_participants[:12],
            "files_from_thread": [
                {"filename": a.filename, "from": a.origin} for a in envelope.attachments if a.origin
            ],
            "forwarded_by": envelope.sender_email,
            "forwarded_subject": envelope.subject,
            "received_at": (envelope.received_at.isoformat() if envelope.received_at else None),
        }
    return out


def _update_case_details(case: IntakeCase, envelope: IntakeEnvelope, body: Dict[str, Any]) -> None:
    extra = _thread_case_details(envelope, body)
    if extra:
        details = dict(case.details or {})
        previous = details.get("thread_context")
        for key, value in extra.items():
            if key == "thread_context":
                if previous:
                    history = list(details.get("thread_history") or [])
                    history.append(previous)
                    details["thread_history"] = history[-5:]
                details[key] = value
            elif not details.get(key) or key in _BROKER_ANSWER_KEYS:
                details[key] = value
                if key == "policy_effective_date":
                    details["policy_effective_date_source"] = "broker"
        case.details = details
    for attr, value in (
        ("client_name", envelope.client_name or body.get("client_name")),
        ("client_email", _client_email_for(envelope, body)),
        ("plan_requested", envelope.plan_requested or body.get("plan_requested")),
        ("emirate", envelope.emirate or body.get("emirate")),
        ("portal_case_id", envelope.portal_case_id),
        ("broker_id", envelope.broker_id),
    ):
        if value and not getattr(case, attr):
            setattr(case, attr, value)
    if envelope.owner_user_id:
        details = dict(case.details or {})
        details["owner_user_id"] = envelope.owner_user_id.strip().lower()
        case.details = details
    if envelope.broker_user_id and not (case.details or {}).get("broker_user_id"):
        details = dict(case.details or {})
        details["broker_user_id"] = envelope.broker_user_id
        case.details = details


def _apply_cover_sheet_details(case: IntakeCase, docs: "_DocResults") -> None:
    """Cover sheet is the first source for client, plan, emirate and policy start date."""
    cover = docs.cover_details or {}
    if not cover:
        return
    details = dict(case.details or {})
    # A later broker answer replaces the cover-sheet date. Re-reading the cover sheet must not put the old date back.
    if cover.get("policy_effective_date") and details.get("policy_effective_date_source") != "broker":
        details["policy_effective_date"] = cover["policy_effective_date"]
        details["policy_effective_date_source"] = "cover_sheet"
    if cover.get("client_phone") and not details.get("client_phone"):
        details["client_phone"] = cover["client_phone"]
    case.details = details
    if cover.get("client_name"):
        case.client_name = cover["client_name"]
    if cover.get("client_email") and not case.client_email:
        case.client_email = cover["client_email"]
    if cover.get("plan_requested") and not case.plan_requested:
        case.plan_requested = cover["plan_requested"]
    if cover.get("emirate") and not case.emirate:
        case.emirate = cover["emirate"]


def _collapse_case_members(db: Session, case: IntakeCase) -> None:
    """One row per name + date of birth. Later copies fill blanks on the kept row."""
    from app.agents.intake.member_identity import fill_blanks, find_person

    kept: List[IntakeMember] = []
    for member in list(case.members or []):
        existing = find_person(kept, member)
        if existing is None:
            kept.append(member)
            continue
        fill_blanks(existing, member)
        case.members.remove(member)
    db.flush()


def _backfill_case_from_members(case: IntakeCase) -> None:
    """Fill case-level emirate (and similar) from members when the email never stated them."""
    if not case.client_name:
        # The KYC applicant is the policyholder, stated explicitly on the form.
        for form in (case.details or {}).get("kyc_forms") or []:
            name = ((form or {}).get("fields") or {}).get("full_name") if isinstance(form, dict) else None
            if name and str(name).strip():
                case.client_name = str(name).strip()
                break
    if case.emirate:
        return
    for member in case.members or []:
        if getattr(member, "emirate", None):
            case.emirate = member.emirate
            return


def _replace_members(db: Session, case: IntakeCase, members: List[MemberInput], source: str) -> int:
    """A newer member list replaces the previous one (brokers resend the full corrected census)."""
    from app.agents.intake.member_identity import dedupe_members

    members = dedupe_members(list(members))
    replaced = len(case.members)
    case.members.clear()
    db.flush()
    for member in members:
        case.members.append(
            IntakeMember(
                full_name=member.full_name,
                dob=member.dob,
                gender=member.gender,
                relation=member.relation,
                nationality=member.nationality,
                emirate=member.emirate,
                category=member.category,
                extra=member.extra or {},
                source=source,
                confidence=member.confidence,
            )
        )
    return replaced


def _name_tokens(name: Optional[str]) -> frozenset:
    text = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    return frozenset(t for t in re.split(r"[^a-z]+", text.lower()) if t)


def _match_member(members: List[IntakeMember], name: Optional[str], dob: Any = None) -> Optional[IntakeMember]:
    from app.agents.intake.member_identity import as_date, names_match, same_person

    probe = {"full_name": name, "dob": dob}
    matched = [m for m in members if same_person(m, probe)]
    if len(matched) == 1:
        return matched[0]
    if len(matched) > 1 and as_date(dob):
        dated = [m for m in matched if as_date(m.dob) == as_date(dob)]
        if dated:
            return dated[0]
    tokens = _name_tokens(name)
    if not tokens:
        return None
    exact = [m for m in members if _name_tokens(m.full_name) == tokens or names_match(m.full_name, name)]
    if len(exact) == 1:
        return exact[0]
    return None


def _separate_portal_cases(a: Optional[IntakeCase], b: Optional[IntakeCase]) -> bool:
    if a is None or b is None or a.id == b.id:
        return False
    pa, pb = (a.portal_case_id or "").strip().upper(), (b.portal_case_id or "").strip().upper()
    return bool(pa and pb and pa != pb)


def _absorb_case_into(db: Session, *, source: IntakeCase, target: IntakeCase) -> IntakeCase:
    """Fold an interim/enquiry case into the open case that already owns this census.

    Keeps the Broker Portal CS id whenever one side has it. Moves messages, attachments,
    reviews and outbound mail onto the keeper, copies any missing members, then closes the
    absorbed case so a second portal case is never created for the same family.
    """
    if source.id == target.id:
        return target
    if source.status == CaseStatus.CLOSED and (source.details or {}).get("merged_into") == target.case_ref:
        return target
    if _separate_portal_cases(source, target):
        audit(db, "case_merge_skipped", "case", source.case_ref, case_id=source.id,
              details={"other": target.case_ref, "reason": "both cases exist separately on the Broker Portal"})
        return source

    # Always keep the case that already exists in the Broker Portal.
    if source.portal_case_id and not target.portal_case_id:
        source, target = target, source

    db.query(InboundMessage).filter(InboundMessage.case_id == source.id).update(
        {InboundMessage.case_id: target.id}, synchronize_session=False
    )
    db.query(IntakeAttachment).filter(IntakeAttachment.case_id == source.id).update(
        {IntakeAttachment.case_id: target.id}, synchronize_session=False
    )
    db.query(OutboundRequest).filter(OutboundRequest.case_id == source.id).update(
        {OutboundRequest.case_id: target.id}, synchronize_session=False
    )
    db.query(ReviewItem).filter(ReviewItem.case_id == source.id).update(
        {ReviewItem.case_id: target.id}, synchronize_session=False
    )
    db.query(ExtractionResult).filter(ExtractionResult.case_id == source.id).update(
        {ExtractionResult.case_id: target.id}, synchronize_session=False
    )
    db.query(AuditLog).filter(AuditLog.case_id == source.id).update(
        {AuditLog.case_id: target.id}, synchronize_session=False
    )
    try:
        from app.agents.models import AiMaf

        db.query(AiMaf).filter(AiMaf.case_id == source.id).update(
            {AiMaf.case_id: target.id, AiMaf.case_ref: target.case_ref}, synchronize_session=False
        )
    except Exception:
        pass

    # Copy members the keeper does not already have (do not move ORM rows — delete-orphan).
    existing_keys = {dedupe.member_key(_member_input(m)) for m in target.members}
    existing_keys.discard(None)
    for member in list(source.members):
        key = dedupe.member_key(_member_input(member))
        if key and key in existing_keys:
            continue
        if key is None and _match_member(target.members, member.full_name):
            continue
        target.members.append(
            IntakeMember(
                full_name=member.full_name,
                dob=member.dob,
                gender=member.gender,
                relation=member.relation,
                nationality=member.nationality,
                emirate=member.emirate,
                category=member.category,
                extra=dict(member.extra or {}),
                source=member.source,
                confidence=member.confidence,
            )
        )
        if key:
            existing_keys.add(key)

    src_details = dict(source.details or {})
    tgt_details = dict(target.details or {})
    for key in ("maf_prefill", "maf_attachment_id", "maf_source", "tob", "tob_files", "plan_recommendation", "offer_letter"):
        if src_details.get(key) is not None and not tgt_details.get(key):
            tgt_details[key] = src_details[key]
    absorbed = list(tgt_details.get("absorbed_case_refs") or [])
    if source.case_ref and source.case_ref not in absorbed:
        absorbed.append(source.case_ref)
    tgt_details["absorbed_case_refs"] = absorbed
    target.details = tgt_details

    for attr in ("client_name", "client_email", "broker_email", "broker_name", "broker_id", "plan_requested", "emirate"):
        if not getattr(target, attr) and getattr(source, attr):
            setattr(target, attr, getattr(source, attr))

    db.query(CensusFingerprint).filter(CensusFingerprint.case_id == source.id).delete(synchronize_session=False)
    closed_details = dict(source.details or {})
    closed_details["merged_into"] = target.case_ref
    closed_details["merged_at"] = _now().isoformat()
    source.details = closed_details
    source.status = CaseStatus.CLOSED
    source.last_activity_at = _now()
    target.last_activity_at = _now()

    if target.members:
        dedupe.save_fingerprint(
            db,
            target.id,
            [_member_input(m) for m in target.members],
            target.broker_email or target.client_email,
        )

    audit(
        db,
        "case_merged",
        "case",
        source.case_ref,
        case_id=target.id,
        details={
            "absorbed": source.case_ref,
            "keeper": target.case_ref,
            "portal_case_id": target.portal_case_id,
        },
    )
    db.flush()
    return target


def _merge_members(case: IntakeCase, updates: List[MemberInput], source: str) -> Dict[str, Any]:
    """Details typed in a reply ("Lina's DOB is 15/02/2018") fill in the matching members instead of replacing the list.
    A person who matches nobody is added only with a name and DOB, so a stray name in the email cannot create a member."""
    updated, added, unmatched = [], [], []
    for update in updates:
        target = _match_member(case.members, update.full_name, update.dob)
        if target is None:
            if update.full_name and update.dob and _match_member(case.members, update.full_name, update.dob) is None:
                case.members.append(
                    IntakeMember(
                        full_name=update.full_name,
                        dob=update.dob,
                        gender=update.gender,
                        relation=update.relation,
                        nationality=update.nationality,
                        emirate=update.emirate,
                        source=source,
                        confidence=update.confidence,
                    )
                )
                added.append(update.full_name)
            else:
                unmatched.append(update.full_name or "unnamed")
            continue
        changed = [
            attr
            for attr in ("dob", "gender", "relation", "nationality", "emirate")
            if getattr(update, attr) and getattr(update, attr) != getattr(target, attr)
        ]
        for attr in changed:
            setattr(target, attr, getattr(update, attr))
        if changed:
            target.confidence = min(target.confidence or 1.0, update.confidence or 1.0)
            updated.append({"member": target.full_name, "fields": changed})
    return {"updated": updated, "added": added, "unmatched": unmatched}


def _member_input(member: IntakeMember) -> MemberInput:
    return MemberInput(
        full_name=member.full_name,
        dob=member.dob,
        gender=member.gender,
        relation=member.relation,
        nationality=member.nationality,
        emirate=member.emirate,
        category=member.category,
        confidence=member.confidence,
    )


def _store_maf_prefill(
    db: Session,
    case: IntakeCase,
    docs: _DocResults,
    cfg: IntakeConfig,
    *,
    source: str = "attachment",
    message_id: Optional[int] = None,
    raw_text: Optional[str] = None,
    context: Optional[Dict[str, Any]] = None,
) -> None:
    from app.agents.models import AiMaf

    prefill = docs.maf_prefill or {}
    details = dict(case.details or {})
    details["maf_prefill"] = prefill
    details["maf_attachment_id"] = docs.maf_attachment_id
    details["maf_source"] = source
    case.details = details
    for m_idx, member in enumerate(prefill.get("members") or []):
        for path, field_value in (member.get("fields") or {}).items():
            db.add(
                ExtractionResult(
                    case_id=case.id,
                    attachment_id=docs.maf_attachment_id,
                    doc_type=DocType.MAF,
                    field_path=f"members[{m_idx}].{path}",
                    value=field_value.get("value"),
                    confidence=field_value.get("confidence"),
                    needs_review=bool(field_value.get("needs_review")),
                )
            )
        for declaration in member.get("declarations") or []:
            db.add(
                ExtractionResult(
                    case_id=case.id,
                    attachment_id=docs.maf_attachment_id,
                    doc_type=DocType.MAF,
                    field_path=f"members[{m_idx}].declarations.{declaration.get('code')}",
                    value={"answer": declaration.get("answer"), "details": declaration.get("details")},
                    confidence=declaration.get("confidence"),
                    needs_review=bool(declaration.get("needs_review")),
                )
            )
    row = AiMaf(
        case_id=case.id,
        case_ref=case.case_ref,
        message_id=message_id,
        attachment_id=docs.maf_attachment_id,
        source=source,
        status="received",
        overall_confidence=prefill.get("overall_confidence"),
        data=prefill,
        raw_text=(raw_text or "")[:20000] or None,
        context={
            **(context or {}),
            "member_count": len(prefill.get("members") or []),
            "low_confidence_fields": prefill.get("low_confidence_fields"),
            "channel": case.channel,
            "client_email": case.client_email,
            "broker_email": case.broker_email,
            "case_status": case.status,
        },
    )
    db.add(row)
    audit(
        db,
        "maf_saved_to_ai_maf",
        "case",
        case.case_ref,
        case_id=case.id,
        details={"source": source, "overall_confidence": prefill.get("overall_confidence"), "members": len(prefill.get("members") or [])},
    )


def _looks_like_maf_response(text: str) -> bool:
    if not text or len(text.strip()) < 40:
        return False
    lowered = text.lower()
    signals = (
        "medical application",
        "height",
        "weight",
        "bmi",
        "declaration",
        "marital status",
        "section b",
        "section a",
        "pre-existing",
        "pregnant",
        "last menstrual",
        "yes/no",
        "applicant",
    )
    return sum(1 for s in signals if s in lowered) >= 2


def _try_maf_from_email_text(
    db: Session, case: IntakeCase, envelope: IntakeEnvelope, message: InboundMessage, docs: "_DocResults", cfg: IntakeConfig
) -> None:
    """When the client pastes MAF answers in the email instead of attaching the form."""
    if docs.maf_prefill is not None:
        return
    if not case.portal_case_id:
        # Before the Draft exists an email lists the members for the quote (name, DOB, nationality, marital status…),
        # which reads like MAF answers but is not the client's form.
        return
    if case.status not in (CaseStatus.MAF_SENT, CaseStatus.READY_FOR_MAF, CaseStatus.AWAITING_INFO) and not _looks_like_maf_response(
        envelope.latest_text or envelope.body_text or ""
    ):
        return
    text = (envelope.latest_text or envelope.body_text or "").strip()
    if not _looks_like_maf_response(text):
        return
    try:
        from app.services.document_intelligence.maf_extractor import extract_maf_from_text

        prefill = extract_maf_from_text(text, cfg.extraction_threshold, max_chars=cfg.max_llm_input_chars)
        if not prefill.members:
            return
        docs.maf_prefill = prefill.model_dump(mode="json")
        _store_maf_prefill(
            db,
            case,
            docs,
            cfg,
            source="email_text",
            message_id=message.id,
            raw_text=text,
            context={"subject": envelope.subject, "from": envelope.sender_email},
        )
        audit(
            db,
            "maf_extracted_from_email_text",
            "message",
            message.id,
            case_id=case.id,
            details={"members": len(prefill.members), "overall_confidence": prefill.overall_confidence},
        )
    except Exception as exc:
        audit(db, "maf_email_text_failed", "message", message.id, case_id=case.id, details={"error": str(exc)[:1000]})


def _maf_missing_items(maf: Dict[str, Any]) -> List[str]:
    from app.services.document_intelligence.maf_schema import MAF_FIELDS

    labels = {f["path"]: f["label"] for f in MAF_FIELDS}
    items = []
    for idx, member in enumerate(maf.get("members") or []):
        name = ((member.get("fields") or {}).get("personal.full_name") or {}).get("value") or f"member {idx + 1}"
        missing = [labels.get(p, p) for p in member.get("missing_required") or [] if not p.startswith("signature.")]
        if missing:
            items.append(f"In the Medical Application Form for {name}: {', '.join(missing)}")
        if any(p.startswith("signature.") for p in member.get("missing_required") or []):
            items.append(f"Signature of the applicant on the Medical Application Form for {name} (Section F)")
    return items


def _items_changed(db: Session, case: IntakeCase, items: List[str]) -> bool:
    from app.agents.models import OutboundRequest, RequestStatus

    last = (
        db.query(OutboundRequest)
        .filter(
            OutboundRequest.case_id == case.id,
            OutboundRequest.request_type == RequestType.MISSING_INFO,
            OutboundRequest.status.in_([RequestStatus.PENDING_REVIEW, RequestStatus.QUEUED, RequestStatus.SENT]),
        )
        .order_by(OutboundRequest.id.desc())
        .first()
    )
    return last is None or sorted(last.items or []) != sorted(items)


def _portal_numeric_id(case: IntakeCase) -> Optional[str]:
    details = case.details or {}
    numeric = details.get("portal_numeric_id")
    if numeric:
        return str(numeric)
    portal = str(case.portal_case_id or "").strip()
    if portal.isdigit():
        return portal
    return None


def _send_green_offer_letter(db: Session, case: IntakeCase, cfg: IntakeConfig) -> None:
    """Generate the broker-portal offer letter and email the PDF to the client."""
    from app.integrations.broker_offer_letter import generate_and_store_offer_letter
    from app.services import broker_comms

    details = dict(case.details or {})
    if details.get("offer_letter_sent_at"):
        return
    numeric = _portal_numeric_id(case)
    if not numeric:
        raise RuntimeError("No portal numeric case id for offer letter generation")

    result = generate_and_store_offer_letter(numeric)
    details["offer_letter_file_url"] = result.get("file_url")
    details["offer_letter_path"] = result.get("local_path")
    details["offer_letter_filename"] = result.get("filename")
    details["offer_letter_generated_at"] = _now().isoformat()
    case.details = details
    from app.agents.case_documents import attach_offer_letter

    attach_offer_letter(
        db,
        case,
        filename=str(result.get("filename") or "OfferLetter.pdf"),
        local_path=result.get("local_path"),
        file_url=result.get("file_url"),
        source="portal" if result.get("source") == "existing" else "generated",
    )
    audit(
        db,
        "offer_letter_generated",
        "case",
        case.case_ref,
        case_id=case.id,
        details={
            "file_url": result.get("file_url"),
            "filename": result.get("filename"),
            "bytes": result.get("bytes_len"),
            "send_ok": result.get("send_ok"),
        },
    )
    broker_comms.send_offer_letter_email(
        db,
        case,
        cfg,
        local_path=str(result["local_path"]),
        filename=str(result.get("filename") or "OfferLetter.pdf"),
        file_url=str(result.get("file_url") or "") or None,
    )
    # The case is Emailed on the portal (or send_ok succeeded on UAT where failed SMTP reverts status to Draft):
    # ask for / analyse everything needed to confirm it, straight away.
    if result.get("emailed") or result.get("send_ok"):
        try:
            from app.agents.intake import confirmation

            confirmation.maybe_start_after_offer(db, case, cfg)
        except Exception as exc:
            print(f"DEBUG: confirmation request failed for {case.case_ref}: {exc}")
            audit(db, "confirmation_start_failed", "case", case.case_ref, case_id=case.id, details={"error": str(exc)[:1000]})


def _apply_owner_portal_session(db: Session, case: IntakeCase, payload: Dict[str, Any]) -> None:
    """Create the portal case as the Max user who owns it: their portal token, their broker profile.

    The portal makes the token's user the case's broker, so service credentials would show the
    wrong broker. Cases without an owner (shared agent mailbox) keep the service account.
    """
    from app.integrations.portal_session import get_session

    details = case.details or {}
    owner = (details.get("broker_user_id") or details.get("owner_user_id") or "").strip().lower()
    if not owner:
        return
    session = get_session(db, owner)
    if not session:
        raise RuntimeError(
            f"Broker Portal session for {owner} has expired. Sign in to Max again, then retry creating the case."
        )
    profile = session.get("profile") or {}
    payload["_portal_token"] = session["token"]
    payload["broker"] = {
        "id": profile.get("user_id"),
        "name": profile.get("name"),
        "email": profile.get("email"),
        "company": profile.get("company_name"),
    }
    if profile.get("mobile"):
        payload["broker_mobile"] = profile["mobile"]
    if case.channel == Channel.EMAIL and case.broker_email:
        # Replies go to whoever emailed us; the portal account that owns the case is kept alongside.
        case.details = {**(case.details or {}), "portal_broker_email": profile.get("email"),
                        "portal_broker_name": profile.get("name")}
    else:
        case.broker_name = profile.get("name") or case.broker_name
        case.broker_email = profile.get("email") or case.broker_email
    if profile.get("user_id"):
        case.broker_id = str(profile["user_id"])


def _push_case_to_portal(db: Session, case: IntakeCase, approved_by: Optional[str]) -> None:
    from app.integrations.portal_session import acting_as

    details = case.details or {}
    broker = details.get("broker_user_id") or details.get("owner_user_id")
    chosen = (details.get("assigned_broker_email") or "").strip().lower()
    if chosen:
        # A reviewer named the broker this case belongs to.
        from app.integrations import broker_directory
        from app.integrations.portal_session import known_user

        agent = None if known_user(db, chosen) else broker_directory.find(db, chosen)
        if agent is None:
            if not known_user(db, chosen):
                raise RuntimeError(f"{chosen} is not a broker on the portal or a Max user.")
            broker = chosen
    else:
        agent = _portal_agent_for_sender(db, case)
    if agent:
        # The service account creates the case, then hands it to the broker who emailed us.
        broker = None
    with acting_as(broker):
        _push_case_to_portal_as_broker(db, case, approved_by, agent)


def _sender_is_broker(db: Session, envelope: IntakeEnvelope) -> bool:
    """A Max user, a portal broker agent, or a mailbox that already opened an intake case."""
    from app.integrations import broker_directory
    from app.integrations.portal_session import known_user

    sender = (envelope.sender_email or "").strip().lower()
    if not sender:
        return False
    if known_user(db, sender):
        return True
    try:
        if broker_directory.find(db, sender) is not None:
            return True
    except Exception as exc:
        print(f"DEBUG: broker lookup for {sender} failed: {exc}")
    # A mailbox that already opened a case is a known sender, even when it is not a
    # Max login and is missing from the portal broker directory.
    if db.query(IntakeCase.id).filter(IntakeCase.broker_email.ilike(sender)).first():
        return True
    return (
        db.query(InboundMessage.id)
        .filter(InboundMessage.sender_email.ilike(sender), InboundMessage.case_id.isnot(None))
        .first()
        is not None
    )


def _portal_agent_for_sender(db: Session, case: IntakeCase) -> Optional[Dict[str, Any]]:
    """Portal broker + agent for an emailing broker who has not signed in to Max (no portal session of their own)."""
    from app.integrations import broker_directory
    from app.integrations.portal_session import known_user

    if case.channel != Channel.EMAIL:
        return None
    sender = (case.broker_email or "").strip().lower()
    if not sender or known_user(db, sender):
        return None
    try:
        return broker_directory.find(db, sender)
    except Exception as exc:
        print(f"DEBUG: broker lookup for {sender} failed: {exc}")
        return None


def _assign_case_to_agent(db: Session, case: IntakeCase, numeric_id: Any, agent: Dict[str, Any]) -> None:
    from app.agents.intake.portal_actions.handlers_ext import _post

    details = dict(case.details or {})
    try:
        _post(
            "/api/case/assign-broker-agent",
            "assign-broker-agent",
            {
                "CaseID": int(numeric_id),
                "BrokerID": int(agent["broker_id"]),
                "AgentID": int(agent["agent_id"]),
                "BrokerName": agent["broker_name"],
                "AgentName": agent["agent_name"],
                "Email": agent["email"],
                "Mobile": agent.get("phone") or "",
            },
        )
    except Exception as exc:
        details["portal_assign_error"] = str(exc)[:500]
        case.details = details
        audit(db, "case_broker_assign_failed", "case", case.case_ref, case_id=case.id,
              details={"error": str(exc)[:500], **agent})
        return
    details.pop("portal_assign_error", None)
    details["portal_assigned_broker"] = agent
    case.details = details
    case.broker_name = agent["agent_name"] or case.broker_name
    audit(db, "case_assigned_to_broker", "case", case.case_ref, case_id=case.id, details=agent)


def _push_case_to_portal_as_broker(
    db: Session, case: IntakeCase, approved_by: Optional[str], agent: Optional[Dict[str, Any]] = None
) -> None:
    from app.integrations.broker_portal_client import get_broker_portal_client

    client = get_broker_portal_client()
    details = dict(case.details or {})
    payload = {
        "case_ref": case.case_ref,
        "channel": case.channel,
        "broker": {"id": case.broker_id, "name": case.broker_name, "email": case.broker_email},
        "client": {"name": case.client_name, "email": case.client_email},
        "plan_requested": case.plan_requested,
        "emirate": case.emirate,
        "policy_effective_date": details.get("policy_effective_date"),
        "broker_mobile": details.get("broker_mobile"),
        "current_insurer": details.get("current_insurer"),
        "target_premium": details.get("target_premium"),
        "expiring_premium": details.get("expiring_premium"),
        "quotation_for": details.get("quotation_for"),
        "industry": details.get("industry"),
        "members": [
            {
                "full_name": m.full_name,
                "dob": m.dob.isoformat() if m.dob else None,
                "gender": m.gender,
                "relation": m.relation,
                "nationality": m.nationality,
                "emirate": m.emirate,
                "category": m.category,
            }
            for m in case.members
        ],
        "attachments": [
            {
                "filename": a.filename,
                "storage_path": a.storage_path,
                "content_type": a.content_type,
                "doc_type": a.doc_type,
            }
            for a in (case.attachments or [])
            if a.storage_path and a.doc_type != DocType.OFFER_LETTER
        ],
    }
    try:
        if agent:
            from app.integrations.broker_directory import mobile_digits

            payload["broker"] = {"id": None, "name": agent["agent_name"], "email": agent["email"], "company": agent["broker_name"]}
            if len(mobile_digits(agent.get("phone"))) >= 9:
                payload["broker_mobile"] = mobile_digits(agent.get("phone"))
        else:
            _apply_owner_portal_session(db, case, payload)
        case.portal_case_id = client.create_case(payload)
    except Exception as exc:
        details["portal_push_error"] = str(exc)
        case.details = details
        audit(
            db,
            "case_portal_push_failed",
            "case",
            case.case_ref,
            case_id=case.id,
            actor=f"user:{approved_by}" if approved_by else "agent",
            details={"error": str(exc), "mode": client.mode},
        )
        raise
    # Align agent case_ref with broker DisplayID when live create returns CS-…
    portal_id = str(case.portal_case_id or "")
    if portal_id.upper().startswith("CS-"):
        # Active Cases sync can import that DisplayID before this create commits.
        _free_imported_portal_ref(db, case, portal_id)
        if case.case_ref and case.case_ref.upper() != portal_id.upper():
            # Emails already sent carry the old reference; keep it pointing at this case.
            details["previous_case_refs"] = sorted({*(details.get("previous_case_refs") or []), case.case_ref.upper()})
        case.case_ref = portal_id.upper()
    details["portal_mode"] = client.mode
    meta = payload.get("_portal_meta") or {}
    if meta.get("numeric_id"):
        details["portal_numeric_id"] = str(meta["numeric_id"])
    details.pop("portal_push_error", None)
    case.details = details
    if agent and meta.get("numeric_id"):
        _assign_case_to_agent(db, case, meta["numeric_id"], agent)
    for review in db.query(ReviewItem).filter(
        ReviewItem.case_id == case.id, ReviewItem.reason == ReviewReason.CASE_CREATION, ReviewItem.status == ReviewStatus.OPEN
    ):
        review.status = ReviewStatus.APPROVED
        review.resolved_by = approved_by or "agent"
        review.resolved_at = _now()
    audit(
        db,
        "case_pushed_to_portal",
        "case",
        case.case_ref,
        case_id=case.id,
        actor=f"user:{approved_by}" if approved_by else "agent",
        details={"portal_case_id": case.portal_case_id, "mode": client.mode},
    )
    _sync_documents_to_portal(case, None)
    # TOB was often processed before portal create (upload skipped). Re-attach now that we have a case id.
    try:
        from app.integrations.tob_processing import process_tob_for_case, tob_paths_for_case

        if tob_paths_for_case(case):
            process_tob_for_case(db, case)
    except Exception as exc:
        print(f"DEBUG: post-create TOB portal sync failed for {case.case_ref}: {exc}")


def _free_imported_portal_ref(db: Session, case: IntakeCase, portal_id: str) -> None:
    """Close a portal-sync stub that took this DisplayID before the agent case could claim it."""
    portal_id = (portal_id or "").strip().upper()
    if not portal_id:
        return
    others = (
        db.query(IntakeCase)
        .filter(IntakeCase.id != case.id)
        .filter((IntakeCase.case_ref == portal_id) | (func.upper(IntakeCase.portal_case_id) == portal_id))
        .all()
    )
    for other in others:
        details = dict(other.details or {})
        imported = bool(details.get("synced_from_portal")) or str(details.get("origin") or "") == "broker_portal"
        has_mail = db.query(InboundMessage.id).filter(InboundMessage.case_id == other.id).first() is not None
        if not imported or has_mail or other.status == CaseStatus.CLOSED:
            raise RuntimeError(f"Portal case {portal_id} is already linked to {other.case_ref}")
        details["merged_into"] = case.case_ref
        details["merged_at"] = _now().isoformat()
        details.pop("portal_numeric_id", None)
        other.details = details
        other.portal_case_id = None
        other.case_ref = f"MERGED-{other.id}"
        other.status = CaseStatus.CLOSED
        audit(
            db,
            "portal_import_merged",
            "case",
            case.case_ref,
            case_id=case.id,
            actor="agent",
            details={"portal_case_id": portal_id, "stub_case_id": other.id},
        )
    if others:
        db.flush()


def _sync_documents_to_portal(case: IntakeCase, docs: Optional[_DocResults]) -> None:
    if not case.portal_case_id:
        return
    from app.integrations.broker_portal_client import get_broker_portal_client

    from app.agents.intake.thread_context import is_container_file

    # Raw email files only carry the conversation; the documents inside them are uploaded individually.
    attachments = [
        a
        for a in case.attachments
        if (docs is None or a.id in docs.attachment_ids)
        and not is_container_file(a.filename)
        and a.doc_type != DocType.OFFER_LETTER  # the portal's own letter — never re-upload it
        and a.doc_type not in DocType.CONFIRMATION_TYPES  # uploaded with the Confirm step (confirmation.py)
    ]
    if not attachments:
        return
    try:
        get_broker_portal_client().add_documents(
            case.portal_case_id,
            [{"filename": a.filename, "storage_path": a.storage_path, "content_type": a.content_type, "doc_type": a.doc_type} for a in attachments],
        )
    except Exception as exc:
        print(f"DEBUG: could not sync documents to portal for {case.case_ref}: {exc}")


def _ensure_case_creation_review(db: Session, case: IntakeCase) -> None:
    error = str((case.details or {}).get("portal_push_error") or "").strip()
    summary = (
        f"Create case {case.case_ref} for {case.client_name or case.broker_email} "
        f"({len(case.members)} members) in the Broker Portal"
    )
    if error:
        summary += f". Last attempt failed: {error}"
    payload = {"case_ref": case.case_ref, "members": len(case.members), "channel": case.channel}
    if error:
        payload["portal_push_error"] = error
    review = (
        db.query(ReviewItem)
        .filter(ReviewItem.case_id == case.id, ReviewItem.reason == ReviewReason.CASE_CREATION, ReviewItem.status == ReviewStatus.OPEN)
        .first()
    )
    if review is not None:
        review.summary = summary[:2000]
        review.payload = {**(review.payload or {}), **payload}
        return
    db.add(
        ReviewItem(
            case_id=case.id,
            reason=ReviewReason.CASE_CREATION,
            summary=summary[:2000],
            payload=payload,
            status=ReviewStatus.OPEN,
        )
    )


def _to_review(
    db: Session,
    message: InboundMessage,
    envelope: IntakeEnvelope,
    reason: str,
    summary: str,
    case: Optional[IntakeCase] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> IntakeOutcome:
    message.status = MessageStatus.IN_REVIEW
    payload = {"envelope": envelope.model_dump(mode="json"), **(extra or {})}
    review = ReviewItem(
        case_id=case.id if case else None,
        message_id=message.id,
        reason=reason,
        summary=summary[:2000],
        payload=payload,
        status=ReviewStatus.OPEN,
    )
    db.add(review)
    db.flush()
    audit(db, "sent_to_review", "message", message.id, case_id=case.id if case else None, details={"reason": reason, "summary": summary[:500]})
    return IntakeOutcome("in_review", message.id, case.case_ref if case else None, review.id, {"reason": reason})
