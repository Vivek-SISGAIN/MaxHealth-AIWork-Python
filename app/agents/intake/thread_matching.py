"""
Match an incoming message to an existing case for threading context.

Order (strongest signal first):
  1. Case tag / DisplayID in subject or body — broker portal DisplayID style [CS-ddMMyy-Xnnnn-Vn]
     (legacy [MH-xxxxxx] still recognised for older threads). Multiple distinct matching refs → ambiguous.
  2. Graph conversationId of a message already linked to a case
  3. In-Reply-To / References headers pointing at a message already linked to a case
  4. Same sender + same normalised subject within the configured window

Note: pipeline applies member-first override after this. Same sender alone never forces a case when
census/MAF members (name + DOB) belong to a different open case or to no open case.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional, Sequence

from sqlalchemy.orm import Session

from app.agents.intake.envelope import IntakeEnvelope
from app.agents.models import CaseStatus, InboundMessage, IntakeCase

# Portal DisplayID examples: CS-031125-B91101-V1, CS-270426-D101431-V1
# Agent interim refs use letter A: CS-190426-A12-V1 until live portal DisplayID is known.
_CS_ID = r"CS-\d{6}-[A-Za-z]\d+-V\d+"
_MH_ID = r"MH-\d{4,}"
CASE_TAG_RE = re.compile(rf"\[\s*(({_CS_ID})|({_MH_ID}))\s*\]", re.I)
DISPLAY_ID_RE = re.compile(rf"\b({_CS_ID})\b", re.I)
# Broader CS tokens (Ask Max / free-form body mentions): CS-111465, CS-AI-00001, …
_LOOSE_CS_RE = re.compile(r"\b(CS[-A-Z0-9]+)\b", re.IGNORECASE)
_PREFIX_RE = re.compile(r"^\s*((re|fw|fwd|aw|wg|tr|rv|sv|antw)\s*(\[\d+\])?\s*:\s*)+", re.I)
_EXTERNAL_TAG_RE = re.compile(r"^\s*\[?\s*(external|ext|caution)\s*\]?\s*:?\s*", re.I)


def format_case_ref(case_id: int, when: Optional[date] = None) -> str:
    """
    Match broker portal DisplayID pattern: CS-ddMMyy-{Letter}{n}-V{version}.

    Letter A = agent-issued interim id (before / instead of CRM DisplayID).
    Live portal create should replace case_ref with the official CS-… from .NET.
    """
    d = when or date.today()
    return f"CS-{d.strftime('%d%m%y')}-A{int(case_id)}-V1"


def extract_case_ref(subject: Optional[str]) -> Optional[str]:
    """Pull CS-… or legacy MH-… from a subject line (first hit)."""
    refs = extract_case_refs(subject or "")
    return refs[0] if refs else None


def extract_case_refs(*texts: Optional[str]) -> List[str]:
    """All unique case references from subject and/or body, strongest forms first."""
    found: List[str] = []

    def add(token: str) -> None:
        t = re.sub(r"\s+", "", (token or "").upper().replace(" ", ""))
        if t.startswith("CS") and not t.startswith("CS-"):
            t = "CS-" + t[2:]
        if t.startswith("MH") and not t.startswith("MH-"):
            t = "MH-" + t[2:]
        if t and t not in found:
            found.append(t)

    blob = "\n".join(t for t in texts if t)
    for m in CASE_TAG_RE.finditer(blob):
        add(m.group(1))
    for m in DISPLAY_ID_RE.finditer(blob):
        add(m.group(1))
    for m in _LOOSE_CS_RE.finditer(blob):
        add(m.group(1))
    return found


def tag_subject(subject: Optional[str], case_ref: str) -> str:
    subject = subject or ""
    if re.fullmatch(_CS_ID, case_ref or "", re.I):
        # The agent's interim reference is replaced by the Broker Portal's once the Draft exists: a reply to an older
        # email must show the current reference, not one the case no longer has.
        stale = [m for m in CASE_TAG_RE.finditer(subject) if re.fullmatch(_CS_ID, m.group(1), re.I) and m.group(1).upper() != case_ref.upper()]
        if stale and not any(m.group(1).upper() == case_ref.upper() for m in CASE_TAG_RE.finditer(subject)):
            subject = CASE_TAG_RE.sub(lambda m: f"[{case_ref}]" if re.fullmatch(_CS_ID, m.group(1), re.I) else m.group(0), subject)
    if CASE_TAG_RE.search(subject) or DISPLAY_ID_RE.search(subject):
        return subject
    return f"{subject} [{case_ref}]".strip()


def normalize_subject(subject: Optional[str]) -> str:
    """'RE: FW: [EXTERNAL] Quote for Mr Ali [CS-190426-A12-V1]' -> 'quote for mr ali'."""
    text = subject or ""
    previous = None
    while previous != text:
        previous = text
        text = _EXTERNAL_TAG_RE.sub("", text)
        text = _PREFIX_RE.sub("", text)
    text = CASE_TAG_RE.sub("", text)
    text = DISPLAY_ID_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text[:500]


@dataclass
class ThreadMatch:
    case: IntakeCase
    method: str


@dataclass
class CaseLinkResult:
    """Outcome of linking an inbound email to an intake case."""

    case: Optional[IntakeCase] = None
    method: Optional[str] = None
    ambiguous_refs: List[str] = field(default_factory=list)


def _open_case(db: Session, case_id: Optional[int]) -> Optional[IntakeCase]:
    if not case_id:
        return None
    case = db.get(IntakeCase, case_id)
    if case is None or case.status == CaseStatus.CLOSED:
        return None
    return case


def _lookup_case_by_ref(db: Session, ref: str) -> Optional[IntakeCase]:
    case = (
        db.query(IntakeCase)
        .filter(
            (IntakeCase.case_ref == ref)
            | (IntakeCase.portal_case_id == ref)
            | (IntakeCase.portal_case_id == f"STUB-{ref}")
        )
        .first()
    )
    if case is None:
        # The reference the case had before the Broker Portal gave it its own (old emails still carry it).
        from sqlalchemy import cast
        from sqlalchemy.dialects.postgresql import JSONB

        case = (
            db.query(IntakeCase)
            .filter(cast(IntakeCase.details, JSONB)["previous_case_refs"].contains([ref.upper()]))
            .first()
        )
    if case and case.status != CaseStatus.CLOSED:
        return case
    return None


def _cases_for_refs(db: Session, refs: Sequence[str]) -> CaseLinkResult:
    matched: List[tuple[str, IntakeCase]] = []
    for ref in refs:
        case = _lookup_case_by_ref(db, ref)
        if case:
            matched.append((ref, case))
    if not matched:
        return CaseLinkResult()
    unique_ids = {c.id for _, c in matched}
    if len(unique_ids) > 1:
        return CaseLinkResult(ambiguous_refs=[r for r, _ in matched])
    ref, case = matched[0]
    method = "case_tag" if CASE_TAG_RE.search(f"[{ref}]") or DISPLAY_ID_RE.fullmatch(ref) else "body_case_ref"
    # Prefer case_tag when the subject carried a display id.
    return CaseLinkResult(case=case, method=method)


def find_case_for_message(db: Session, envelope: IntakeEnvelope, subject_window_days: int = 30) -> Optional[ThreadMatch]:
    """Back-compat helper: returns a single confident match or None (ambiguous → None)."""
    result = resolve_case_link(db, envelope, subject_window_days)
    if result.case and not result.ambiguous_refs:
        return ThreadMatch(result.case, result.method or "unknown")
    return None


def resolve_case_link(db: Session, envelope: IntakeEnvelope, subject_window_days: int = 30) -> CaseLinkResult:
    """Resolve the intake case for an inbound message; never pick randomly among several refs."""
    # 1. Case tag / DisplayID in subject and body
    refs = extract_case_refs(envelope.subject, envelope.body_text)
    if refs:
        by_ref = _cases_for_refs(db, refs)
        if by_ref.ambiguous_refs:
            return by_ref
        if by_ref.case:
            # Prefer subject hits for method naming.
            subject_refs = extract_case_refs(envelope.subject)
            method = "case_tag" if subject_refs else "body_case_ref"
            return CaseLinkResult(case=by_ref.case, method=method)

    # 2. Conversation id
    if envelope.conversation_id:
        linked = (
            db.query(InboundMessage)
            .filter(InboundMessage.conversation_id == envelope.conversation_id, InboundMessage.case_id.isnot(None))
            .order_by(InboundMessage.id.desc())
            .first()
        )
        case = _open_case(db, linked.case_id if linked else None)
        if case:
            return CaseLinkResult(case=case, method="conversation_id")

    # 3. In-Reply-To / References
    for header in (envelope.in_reply_to, *(envelope.references or [])):
        if not header:
            continue
        linked = (
            db.query(InboundMessage)
            .filter(InboundMessage.message_id == header, InboundMessage.case_id.isnot(None))
            .order_by(InboundMessage.id.desc())
            .first()
        )
        case = _open_case(db, linked.case_id if linked else None)
        if case:
            return CaseLinkResult(case=case, method="in_reply_to")

    # 4. Same sender + normalised subject within window
    if envelope.sender_email and envelope.subject:
        since = datetime.now(timezone.utc) - timedelta(days=subject_window_days)
        norm = normalize_subject(envelope.subject)
        if norm:
            candidates = (
                db.query(InboundMessage)
                .filter(
                    InboundMessage.sender_email == envelope.sender_email.lower(),
                    InboundMessage.case_id.isnot(None),
                    InboundMessage.received_at >= since,
                )
                .order_by(InboundMessage.id.desc())
                .limit(50)
                .all()
            )
            hits: List[IntakeCase] = []
            for msg in candidates:
                if normalize_subject(msg.subject) == norm:
                    case = _open_case(db, msg.case_id)
                    if case and case.id not in {h.id for h in hits}:
                        hits.append(case)
            if len(hits) == 1:
                return CaseLinkResult(case=hits[0], method="subject_sender")
            if len(hits) > 1:
                return CaseLinkResult(
                    ambiguous_refs=[h.case_ref for h in hits if h.case_ref],
                )

    return CaseLinkResult()
