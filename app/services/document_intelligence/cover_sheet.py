"""
Cover sheet / client coverage details.

Brokers (and Pacific Prime) send a one-page cover sheet that already names the
people to insure, the policy start date, the plan and the emirate. That sheet is
the first source of truth for Draft creation.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from app.agents.intake.envelope import MemberInput
from app.services.document_intelligence.census_extractor import parse_dob, resolve_gender

_COVER_NAME_RE = re.compile(r"cover[\s_-]*sheet|coverage[\s_-]*details|client[\s_-]*coverage", re.I)
_COVER_TEXT_RE = re.compile(
    r"client\s+coverage\s+details|medical\s+insurance\s+client\s+coverage|"
    r"cover\s*sheet|indicative\s+premium",
    re.I,
)
_START_RE = re.compile(
    r"(?:start\s*date|policy\s*start(?:\s*date)?|inception(?:\s*date)?|effective\s*date)\s*[:\-]?\s*"
    r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})",
    re.I,
)
_DOB_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})\b")
_TITLE_RE = re.compile(r"\b(Mr|Mrs|Ms|Miss|Dr)\b\.?", re.I)
_RELATION_RE = re.compile(
    r"\b(Self|Applicant|Principal|Spouse|Child|Son|Daughter|Employee|Dependent)\b",
    re.I,
)
_EMAIL_RE = re.compile(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", re.I)
_PHONE_RE = re.compile(r"\+?\d[\d\s\-]{7,}\d")
_EMIRATE_RE = re.compile(
    r"\b(Dubai|Abu Dhabi|Sharjah|Ajman|Ras Al Khaimah|Fujairah|Umm Al Quwain)\b",
    re.I,
)
_NATIONALITY_RE = re.compile(
    r"\b(Italian|Italy|Indian|India|British|United Kingdom|Filipino|Philippines|"
    r"Pakistani|Pakistan|Egyptian|Egypt|American|Canadian|Australian|French|German|"
    r"[A-Z][a-z]{2,20})\b"
)


_BOR_NAME_RE = re.compile(r"\b(?:broker[\s_-]*of[\s_-]*record|bor)\b", re.I)
_BOR_TEXT_RE = re.compile(r"broker\s+of\s+record", re.I)
_NOT_A_NAME_RE = re.compile(
    r"\b(signature|signed|payment|premium|coverage|affected|details|hereby|confirm|"
    r"policy|holder|broker|record|address|email|phone|date)\b",
    re.I,
)


def looks_like_broker_of_record(filename: str = "", text: str = "") -> bool:
    """A Broker of Record letter is not a cover sheet, even when it mentions coverage."""
    name = (filename or "").replace("_", " ")
    if _BOR_NAME_RE.search(name) and not _COVER_NAME_RE.search(name):
        return True
    return bool(_BOR_TEXT_RE.search((text or "")[:2000]))


def looks_like_cover_sheet(filename: str = "", text: str = "") -> bool:
    if looks_like_broker_of_record(filename, text):
        return False
    if _COVER_NAME_RE.search((filename or "").replace("_", " ")):
        return True
    head = (text or "")[:2500]
    return bool(_COVER_TEXT_RE.search(head) and (_START_RE.search(head) or re.search(r"\bDOB\b", head)))


def plausible_person_name(name: str) -> bool:
    text = re.sub(r"\s+", " ", name or "").strip()
    if not text or len(text) > 60 or _NOT_A_NAME_RE.search(text) or re.search(r"[,:;]", text):
        return False
    tokens = [t for t in text.split(" ") if t]
    if not 2 <= len(tokens) <= 5:
        return False
    return all(re.fullmatch(r"[A-Za-z][A-Za-z'\-]*", token) for token in tokens)


def _clean_name(raw: str) -> str:
    text = re.sub(r"[/|]+", " ", raw or "")
    text = _TITLE_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" -,:")
    return text


_HEADER_WORDS = {
    "title", "first", "middle", "last", "name", "dob", "nationality", "relationship",
    "height", "weight", "bmi", "comment", "indicative", "premium", "kg",
}


def _member_from_window(window: str, dob_text: str) -> Optional[MemberInput]:
    dob = parse_dob(dob_text)
    if not dob:
        return None
    before, _, after_dob = window.partition(dob_text)
    title_matches = list(_TITLE_RE.finditer(before))
    title = title_matches[-1].group(1).title() if title_matches else None
    name_src = before[title_matches[-1].end() :] if title_matches else before
    # Drop the table header and the row number that sit above the member line.
    name_src = re.sub(r"^.*\b(?:premium|relationship|nationality)\b", " ", name_src, flags=re.I)
    name_src = re.sub(r"^\s*\d+\s*", "", name_src.strip())
    name = _clean_name(name_src)
    tokens = [t for t in re.split(r"\s+", name) if t and t.lower() not in _HEADER_WORDS and not t.isdigit()]
    name = " ".join(tokens)
    if not plausible_person_name(name):
        return None
    relation_match = _RELATION_RE.search(after_dob)
    relation = relation_match.group(1).title() if relation_match else None
    # A signature date on a letter is not a member row. Cover-sheet people have a title or a relation.
    if not title and not relation:
        return None
    nationality = None
    nat_match = _NATIONALITY_RE.search(after_dob)
    if nat_match and nat_match.group(1).lower() not in {"self", "applicant", "principal", "spouse", "child"}:
        nationality = nat_match.group(1)
    gender = resolve_gender(title=title)
    return MemberInput(
        full_name=name,
        dob=dob,
        gender=gender,
        relation=relation,
        nationality=nationality,
        confidence=0.95,
        extra={"title": title} if title else {},
    )


def members_from_cover_text(text: str) -> List[MemberInput]:
    flat = re.sub(r"\s+", " ", text or " ")
    members: List[MemberInput] = []
    for match in _DOB_RE.finditer(flat):
        start = max(0, match.start() - 120)
        end = min(len(flat), match.end() + 40)
        window = flat[start:end]
        # Skip the policy start date itself.
        prefix = flat[max(0, match.start() - 24) : match.start()].lower()
        if re.search(r"start\s*date|inception|effective", prefix):
            continue
        member = _member_from_window(window, match.group(1))
        if member and member.full_name:
            members.append(member)
    # Same person can be found twice if the sheet repeats the date; keep name + DOB once.
    from app.agents.intake.member_identity import dedupe_members

    return dedupe_members(members)


def _first(pattern: re.Pattern, text: str) -> Optional[str]:
    match = pattern.search(text or "")
    return match.group(1).strip() if match else None


def extract_cover_sheet(path: str = "", text: Optional[str] = None, filename: str = "") -> Dict[str, Any]:
    """Return cover-sheet facts. Never raises."""
    try:
        if text is None and path:
            from app.services.document_intelligence.text import extract_text

            text = extract_text(path) or ""
        text = text or ""
        if looks_like_broker_of_record(filename, text):
            return {"members": [], "method": "broker_of_record"}
        members = members_from_cover_text(text)
        if not members and text.strip():
            members = _members_with_llm(text)
        start_raw = _first(_START_RE, text)
        start = parse_dob(start_raw) if start_raw else None
        email_match = None
        email_line = re.search(r"e-?mail(?:\s*address)?\s*[:\-]?\s*(" + _EMAIL_RE.pattern + ")", text, re.I)
        if email_line:
            email_match = email_line.group(1)
        elif _EMAIL_RE.search(text or ""):
            # Prefer the client address, not the broker office footer.
            for found in _EMAIL_RE.findall(text):
                if not re.search(r"pacificprime|kwiksure|maxhealth", found, re.I):
                    email_match = found
                    break
        phone = None
        phone_line = re.search(r"(?:tel(?:\s*no)?|phone|mobile)\s*[:\-]?\s*(" + _PHONE_RE.pattern + ")", text, re.I)
        if phone_line:
            phone = re.sub(r"\s+", "", phone_line.group(1))
        emirate_match = _EMIRATE_RE.search(text or "")
        plan = None
        plan_match = re.search(r"plan\s*name\s*[:\-]?\s*(.+)", text or "", re.I)
        plan_detail = re.search(r"(?:^|\n)\s*plan\s*[:\-]\s*(.+)", text or "", re.I)
        if plan_match or plan_detail:
            plan = " / ".join(
                p.strip()
                for p in (
                    plan_match.group(1).splitlines()[0] if plan_match else "",
                    plan_detail.group(1).splitlines()[0] if plan_detail else "",
                )
                if p.strip()
            ) or None
        client_name = None
        for member in members:
            if plausible_person_name(member.full_name or "") and (member.relation or "").lower() in {"self", "applicant", "principal", ""}:
                client_name = member.full_name
                break
        if not client_name:
            for member in members:
                if plausible_person_name(member.full_name or ""):
                    client_name = member.full_name
                    break
        emirate = emirate_match.group(1).title() if emirate_match else None
        if emirate:
            for member in members:
                if not member.emirate:
                    member.emirate = emirate
        return {
            "members": members,
            "policy_effective_date": start.isoformat() if start else None,
            "client_name": client_name,
            "client_email": email_match,
            "client_phone": phone,
            "emirate": emirate,
            "plan_requested": plan,
            "method": "cover_sheet",
        }
    except Exception as exc:
        print(f"DEBUG: cover sheet extract failed for {filename or path}: {exc}")
        return {"members": [], "method": f"error:{type(exc).__name__}"}


def _members_with_llm(text: str) -> List[MemberInput]:
    from app.services.document_intelligence.census_extractor import extract_members_with_llm

    return extract_members_with_llm(text, "cover sheet / client coverage details")
