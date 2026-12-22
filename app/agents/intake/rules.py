"""
Minimum-data rules: a case is only created when every member has the configured fields
(default: full name, DOB, gender, nationality, emirate, relation). The missing-items list
built here is what the broker is asked for; the LLM only words the message.

Individual / MaxWell (.NET AppCommonHelper): principal_count 1 or 2
(Principal + Spouse w/o Principal). 3+ principals → Micro/SME, not MaxWell.
"""
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Optional

from app.agents.intake.envelope import MemberInput
from app.integrations.family_units import (
    normalize_individual_relations,
    validate_individual_family,
)

FIELD_LABELS = {
    "full_name": "full name",
    "dob": "date of birth",
    "gender": "gender",
    "relation": "relationship to the principal",
    "nationality": "nationality",
    "emirate": "emirate of visa",
    "category": "category",
}

# LLM / OCR sometimes invents placeholders — treat these as missing full name.
_PLACEHOLDER_NAMES = {
    "",
    "-",
    "n/a",
    "na",
    "none",
    "null",
    "tbd",
    "unknown",
    "member",
    "applicant",
    "principal",
    "self",
    "employee",
    "client",
    "insured",
    "main applicant",
}


@dataclass
class MinimumDataResult:
    complete: bool
    missing_items: List[str] = field(default_factory=list)
    invalid_items: List[str] = field(default_factory=list)


def _has_real_full_name(value: Optional[str]) -> bool:
    name = (value or "").strip()
    if not name:
        return False
    if name.lower() in _PLACEHOLDER_NAMES:
        return False
    # Single generic tokens like "Mr" / "Person"
    if len(name.split()) == 1 and name.lower() in {"mr", "mrs", "ms", "miss", "person", "member"}:
        return False
    return True


def _member_label(member: MemberInput, index: int) -> str:
    return member.full_name.strip() if _has_real_full_name(member.full_name) else f"member {index + 1}"


def _field_missing(member: MemberInput, field_name: str) -> bool:
    if field_name == "full_name":
        return not _has_real_full_name(getattr(member, "full_name", None))
    value = getattr(member, field_name, None)
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    return False


def _member_as_dict(member: MemberInput) -> Dict[str, Any]:
    return {
        "full_name": member.full_name,
        "relation": member.relation,
        "dob": member.dob,
        "gender": member.gender,
        "nationality": member.nationality,
        "emirate": member.emirate,
        "category": member.category,
    }


def check_individual_family(members: List[MemberInput]) -> Dict[str, Any]:
    """
    Individual / MaxWell family shape for this agent.

    Mutates member.relation in place when a blank first row can be treated as principal.
    """
    as_dicts = [_member_as_dict(m) for m in members]
    notes = normalize_individual_relations(as_dicts)
    # Mirror normalisation back onto MemberInput so portal push sees the label.
    for src, dst in zip(as_dicts, members):
        if src.get("relation") and not (dst.relation or "").strip():
            dst.relation = str(src["relation"])
    result = validate_individual_family(as_dicts)
    if notes:
        result = {**result, "normalize_notes": notes}
    return result


def check_minimum_data(members: List[MemberInput], required_fields: List[str], today: Optional[date] = None) -> MinimumDataResult:
    today = today or date.today()
    if not members:
        return MinimumDataResult(
            complete=False,
            missing_items=[
                "The member list (census) for an Individual / MaxWell quote — 1 or 2 principals "
                "(families), with optional spouse/children, each with full name, date of birth, "
                "gender, nationality, emirate of visa, and relationship"
            ],
        )

    missing: List[str] = []
    invalid: List[str] = []
    for index, member in enumerate(members):
        label = _member_label(member, index)
        absent = [FIELD_LABELS.get(f, f) for f in required_fields if _field_missing(member, f)]
        if absent:
            missing.append(f"{', '.join(absent).capitalize()} for {label}")
        if member.dob and (member.dob > today or member.dob.year < today.year - 100):
            invalid.append(f"Date of birth for {label} looks incorrect ({member.dob.strftime('%d/%m/%Y')}); please confirm")

    # Individual / MaxWell: same as .NET — 1 or 2 principals (family heads).
    # When "relation" is unticked in Agent settings, skip "relationship missing" asks.
    require_relation = "relation" in {f.strip().lower() for f in required_fields}
    family = check_individual_family(members)
    if not family.get("ok"):
        for issue in family.get("issues") or []:
            if not require_relation and "Relationship is missing" in issue:
                continue
            if issue not in missing and issue not in invalid:
                invalid.append(issue)

    return MinimumDataResult(
        complete=not missing and not invalid,
        missing_items=missing + invalid,
        invalid_items=invalid,
    )
