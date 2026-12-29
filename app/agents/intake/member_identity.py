"""
Who is the same person on a case.

A member is unique by full name and date of birth. An OCR spelling of the same
name, with the same date of birth, is the same person. Nationality, relation and
document source never create a second row. When a cover sheet is present it is
the member list: census, MAF and later documents only fill blanks.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from typing import Any, Iterable, List, Optional, Sequence

from app.agents.intake.envelope import MemberInput

# Demonym / short form -> country name used on the Broker Portal census.
_NATIONALITY_CANON = {
    "italian": "Italy",
    "italy": "Italy",
    "italia": "Italy",
    "ita": "Italy",
    "indian": "India",
    "india": "India",
    "british": "United Kingdom",
    "uk": "United Kingdom",
    "english": "United Kingdom",
    "united kingdom": "United Kingdom",
    "great britain": "United Kingdom",
    "american": "United States",
    "usa": "United States",
    "us": "United States",
    "united states": "United States",
    "united states of america": "United States",
    "emirati": "United Arab Emirates",
    "uae": "United Arab Emirates",
    "united arab emirates": "United Arab Emirates",
    "pakistani": "Pakistan",
    "pakistan": "Pakistan",
    "filipino": "Philippines",
    "philippine": "Philippines",
    "philippines": "Philippines",
    "egyptian": "Egypt",
    "egypt": "Egypt",
    "jordanian": "Jordan",
    "jordan": "Jordan",
    "lebanese": "Lebanon",
    "lebanon": "Lebanon",
    "syrian": "Syria",
    "syria": "Syria",
    "french": "France",
    "france": "France",
    "german": "Germany",
    "germany": "Germany",
    "spanish": "Spain",
    "spain": "Spain",
    "canadian": "Canada",
    "canada": "Canada",
    "australian": "Australia",
    "australia": "Australia",
    "chinese": "China",
    "china": "China",
    "russian": "Russia",
    "russia": "Russia",
    "south african": "South Africa",
    "south africa": "South Africa",
    "bangladeshi": "Bangladesh",
    "bangladesh": "Bangladesh",
    "sri lankan": "Sri Lanka",
    "sri lanka": "Sri Lanka",
    "nepalese": "Nepal",
    "nepali": "Nepal",
    "nepal": "Nepal",
    "iranian": "Iran",
    "iran": "Iran",
    "iraqi": "Iraq",
    "iraq": "Iraq",
    "saudi": "Saudi Arabia",
    "saudi arabian": "Saudi Arabia",
    "saudi arabia": "Saudi Arabia",
}

_FILL_FIELDS = ("dob", "gender", "relation", "nationality", "emirate", "category")


def name_tokens(name: Optional[str]) -> frozenset:
    text = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    return frozenset(t for t in re.split(r"[^a-z]+", text.lower()) if t)


def names_match(a: Any, b: Any) -> bool:
    ta, tb = name_tokens(str(a) if a else None), name_tokens(str(b) if b else None)
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return len(small) >= 2 and small <= big


def _edit_distance(left: str, right: str) -> int:
    if left == right:
        return 0
    if not left:
        return len(right)
    if not right:
        return len(left)
    previous = list(range(len(right) + 1))
    for i, left_ch in enumerate(left, 1):
        current = [i]
        for j, right_ch in enumerate(right, 1):
            current.append(
                min(
                    previous[j] + 1,
                    current[j - 1] + 1,
                    previous[j - 1] + (left_ch != right_ch),
                )
            )
        previous = current
    return previous[-1]


def _tokens_close(left: str, right: str) -> bool:
    if left == right:
        return True
    longest = max(len(left), len(right))
    if longest < 4:
        return False
    limit = 1 if longest <= 7 else 2
    return _edit_distance(left, right) <= limit


def names_similar(a: Any, b: Any) -> bool:
    """True when two spellings are the same person, including a one-letter OCR miss.

    Brooke Sophia Lapenna and Broone Lapenna are the same person. A shared family
    name is required, and every shorter-name token must match a token on the other name.
    """
    if names_match(a, b):
        return True
    left = list(name_tokens(str(a) if a else None))
    right = list(name_tokens(str(b) if b else None))
    if len(left) < 2 or len(right) < 2:
        return False
    small, big = (left, right) if len(left) <= len(right) else (right, left)
    used = set()
    exact_hits = 0
    for token in small:
        match_at = None
        for index, other in enumerate(big):
            if index in used or not _tokens_close(token, other):
                continue
            match_at = index
            if token == other:
                exact_hits += 1
            break
        if match_at is None:
            return False
        used.add(match_at)
    return exact_hits >= 1


def as_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def nationality_key(value: Any) -> str:
    text = re.sub(r"[^a-z]+", " ", str(value or "").lower()).strip()
    if not text:
        return ""
    return _NATIONALITY_CANON.get(text, text).lower()


def nationalities_match(a: Any, b: Any) -> bool:
    ka, kb = nationality_key(a), nationality_key(b)
    return bool(ka and kb and ka == kb)


def canonical_nationality(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    if not text:
        return None
    key = re.sub(r"[^a-z]+", " ", text.lower()).strip()
    return _NATIONALITY_CANON.get(key, text)


def same_person(a: Any, b: Any) -> bool:
    """Same member when the name matches and the dates of birth agree.

    Date of birth is required for a firm match. If one side has no date yet, a
    matching name is enough so a later document can fill the blank instead of
    creating a second row. When both dates agree, a close OCR spelling is the
    same person: Broone Lapenna and Brooke Sophia Lapenna, both born 2003-04-07.
    """
    name_a = getattr(a, "full_name", None) if not isinstance(a, dict) else a.get("full_name")
    name_b = getattr(b, "full_name", None) if not isinstance(b, dict) else b.get("full_name")
    dob_a = as_date(getattr(a, "dob", None) if not isinstance(a, dict) else a.get("dob"))
    dob_b = as_date(getattr(b, "dob", None) if not isinstance(b, dict) else b.get("dob"))
    if names_match(name_a, name_b):
        if dob_a and dob_b:
            return dob_a == dob_b
        return True
    return bool(dob_a and dob_b and dob_a == dob_b and names_similar(name_a, name_b))


def _get(member: Any, field: str) -> Any:
    if isinstance(member, dict):
        return member.get(field)
    return getattr(member, field, None)


def _set(member: Any, field: str, value: Any) -> None:
    if isinstance(member, dict):
        member[field] = value
    else:
        setattr(member, field, value)


def fill_blanks(keeper: Any, incoming: Any) -> None:
    """Copy fields the keeper is missing. Never overwrite a value already taken from a higher-priority document."""
    for field in _FILL_FIELDS:
        current = _get(keeper, field)
        found = _get(incoming, field)
        if field == "nationality":
            if current and found and nationalities_match(current, found):
                continue
            if (current is None or str(current).strip() == "") and found:
                _set(keeper, field, canonical_nationality(found) or found)
            continue
        if (current is None or (isinstance(current, str) and not current.strip())) and found not in (None, ""):
            _set(keeper, field, found)
    extra_in = _get(incoming, "extra") or {}
    if extra_in:
        extra = dict(_get(keeper, "extra") or {})
        for key, value in extra_in.items():
            extra.setdefault(key, value)
        _set(keeper, "extra", extra)
    if not _get(keeper, "full_name") and _get(incoming, "full_name"):
        _set(keeper, "full_name", _get(incoming, "full_name"))


def find_person(members: Sequence[Any], candidate: Any) -> Optional[Any]:
    matches = [m for m in members if same_person(m, candidate)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        dob = as_date(_get(candidate, "dob"))
        dated = [m for m in matches if as_date(_get(m, "dob")) == dob] if dob else []
        return (dated or matches)[0]
    return None


def dedupe_members(members: Iterable[Any]) -> List[Any]:
    """Keep the first row for each name + date of birth and fold later copies into it."""
    kept: List[Any] = []
    for member in members:
        if not _get(member, "full_name") and not _get(member, "dob"):
            continue
        existing = find_person(kept, member)
        if existing is None:
            if _get(member, "nationality"):
                _set(member, "nationality", canonical_nationality(_get(member, "nationality")) or _get(member, "nationality"))
            kept.append(member)
            continue
        fill_blanks(existing, member)
    return kept


def merge_member_sources(*groups: Sequence[MemberInput]) -> List[MemberInput]:
    """Cover sheet first, then census, MAF and the rest. One row per person."""
    merged: List[MemberInput] = []
    for group in groups:
        for member in group or []:
            incoming = member.model_copy(deep=True) if hasattr(member, "model_copy") else member
            existing = find_person(merged, incoming)
            if existing is None:
                if incoming.nationality:
                    incoming.nationality = canonical_nationality(incoming.nationality) or incoming.nationality
                merged.append(incoming)
            else:
                fill_blanks(existing, incoming)
    return merged


def enrich_members(keepers: Sequence[MemberInput], *groups: Sequence[MemberInput]) -> List[MemberInput]:
    """Cover-sheet members stay the member list. Later documents only fill blanks."""
    kept = merge_member_sources(keepers)
    for group in groups:
        for member in group or []:
            incoming = member.model_copy(deep=True) if hasattr(member, "model_copy") else member
            existing = find_person(kept, incoming)
            if existing is not None:
                fill_blanks(existing, incoming)
    return kept
