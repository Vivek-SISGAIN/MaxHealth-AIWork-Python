"""
Census duplicate detection across senders.

The same census sent from different email addresses (or by a second broker) is treated as the
same open case. Matching is on member content (name + date of birth), not sender.
"""
import hashlib
import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, List, Optional, Set

from sqlalchemy.orm import Session

from app.agents.intake.envelope import MemberInput
from app.agents.models import CaseStatus, CensusFingerprint, IntakeCase


def member_key(member: MemberInput) -> Optional[str]:
    """'Mohammed  Al-Ali' + 1985-01-12 -> 'al ali mohammed|1985-01-12' (token order independent)."""
    if not member.full_name or not member.dob:
        return None
    text = unicodedata.normalize("NFKD", member.full_name).encode("ascii", "ignore").decode()
    tokens = sorted(t for t in re.split(r"[^a-z]+", text.lower()) if t)
    if not tokens:
        return None
    return f"{' '.join(tokens)}|{member.dob.isoformat()}"


def member_keys(members: Iterable[MemberInput]) -> List[str]:
    return sorted({k for k in (member_key(m) for m in members) if k})


def fingerprint(keys: List[str]) -> str:
    return hashlib.sha256("\n".join(sorted(keys)).encode()).hexdigest()


def overlap_ratio(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


@dataclass
class DuplicateMatch:
    case: IntakeCase
    overlap: float
    exact: bool
    same_sender: bool


def find_duplicate(
    db: Session,
    members: List[MemberInput],
    sender_email: Optional[str],
    overlap_threshold: float,
    exclude_case_id: Optional[int] = None,
) -> Optional[DuplicateMatch]:
    keys = member_keys(members)
    if not keys:
        return None
    key_set = set(keys)
    fp = fingerprint(keys)

    query = (
        db.query(CensusFingerprint, IntakeCase)
        .join(IntakeCase, IntakeCase.id == CensusFingerprint.case_id)
        .filter(IntakeCase.status.in_(CaseStatus.OPEN))
    )
    if exclude_case_id:
        query = query.filter(IntakeCase.id != exclude_case_id)

    best: Optional[DuplicateMatch] = None
    for stored, case in query.all():
        exact = stored.fingerprint == fp
        ratio = 1.0 if exact else overlap_ratio(key_set, set(stored.member_keys or []))
        if ratio < overlap_threshold:
            continue
        same_sender = bool(sender_email) and (stored.sender_email or "").lower() == sender_email.lower()
        better_overlap = best is None or ratio > best.overlap
        # Same overlap: prefer the case that already has a Broker Portal CS number.
        better_portal = (
            best is not None
            and ratio == best.overlap
            and bool(case.portal_case_id)
            and not bool(best.case.portal_case_id)
        )
        if better_overlap or better_portal:
            best = DuplicateMatch(case=case, overlap=ratio, exact=exact, same_sender=same_sender)
    return best


def save_fingerprint(db: Session, case_id: int, members: List[MemberInput], sender_email: Optional[str]) -> Optional[CensusFingerprint]:
    keys = member_keys(members)
    if not keys:
        return None
    db.query(CensusFingerprint).filter(CensusFingerprint.case_id == case_id).delete()
    row = CensusFingerprint(
        case_id=case_id,
        fingerprint=fingerprint(keys),
        member_keys=keys,
        member_count=len(keys),
        sender_email=(sender_email or "").lower() or None,
    )
    db.add(row)
    return row
