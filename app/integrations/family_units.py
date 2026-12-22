"""
Family / principal counting aligned with Broker Portal .NET
(AppCommonHelper.GetTargetGroupCategory + RelationshipCategory).

Family heads (principals) = Principal | Spouse w/o Principal.
Spouse / Child / Parents / Others are dependents and do not increase family count.

Individual / MaxWell when principal_count < 3 (i.e. 1 or 2 families).
Micro when principal_count >= 3 and member_count < 10.
SME / Large Group when principal_count >= 3 and member_count >= 10.

analyze-tob total_members (frontend censusCountHelpers.getAiMemberCount):
  principal_count < 3  → send family/principal count (1 or 2)
  principal_count >= 3 → send headcount
"""
from __future__ import annotations

from typing import Any, Dict, List, Sequence, Union

MemberLike = Union[dict, Any]

# Matches frontend MIN_EMPLOYEES_FOR_MICRO_SME / .NET principalCount < 3 → Individual
MIN_PRINCIPALS_FOR_MICRO_SME = 3
MAX_INDIVIDUAL_PRINCIPALS = 2  # Individual eligible when 1..2


# Broker Portal rows carry RelationshipCategory as a number (overview memberList.relation).
_RELATION_CODES = {"1": "principal", "2": "spouse", "3": "child", "4": "parents", "6": "spouse without principal"}


def _rel(member: MemberLike) -> str:
    if isinstance(member, dict):
        raw = member.get("relation") or member.get("relationName") or member.get("relationship") or ""
    else:
        raw = getattr(member, "relation", None) or getattr(member, "relationName", None) or ""
    text = str(raw or "").strip().lower()
    return _RELATION_CODES.get(text, text)


def _is_spouse_without_principal(rel: str) -> bool:
    """RelationshipCategory.SpouseWithoutPrincipal (6) — counts as a family head in .NET."""
    if not rel:
        return False
    compact = rel.replace("/", " ").replace("-", " ")
    if "spouse" not in compact:
        return False
    return any(
        t in compact
        for t in (
            "w/o",
            "w o",
            "without principal",
            "without a principal",
            "wo principal",
            "no principal",
        )
    )


def _is_principal(rel: str) -> bool:
    """RelationshipCategory.Principal (1) — Employee / Self / P."""
    if not rel or _is_spouse_without_principal(rel):
        return False
    return any(
        t in rel
        for t in (
            "principal",
            "employee",
            "self",
            "main",
            "applicant",
            "primary",
            "policy holder",
            "policyholder",
            "insured",
        )
    )


def _is_family_head(rel: str) -> bool:
    """Same as .NET: Principal || SpouseWithoutPrincipal."""
    return _is_principal(rel) or _is_spouse_without_principal(rel)


def _is_spouse(rel: str) -> bool:
    """RelationshipCategory.Spouse (2) — dependent spouse (not a family head)."""
    if not rel or _is_spouse_without_principal(rel):
        return False
    return any(t in rel for t in ("spouse", "wife", "husband", "partner"))


def _is_child(rel: str) -> bool:
    return any(t in rel for t in ("child", "kid", "son", "daughter", "dependent", "children"))


def _is_parents(rel: str) -> bool:
    return "parent" in rel


def count_family_units(members: Sequence[MemberLike]) -> int:
    """
    Count family heads = Principal + Spouse w/o Principal (.NET noOfPricipalMember).

    Does not invent a second family from a second wife/spouse row — those stay Spouse (2)
    unless labelled Spouse w/o Principal.
    """
    people = list(members or [])
    if not people:
        return 0
    heads = sum(1 for m in people if _is_family_head(_rel(m)))
    if heads:
        return heads
    # No labelled heads yet (pre-normalise): blank first row convention → 1 unit.
    return 1


def count_principals(members: Sequence[MemberLike]) -> int:
    """Alias of count_family_units for clarity vs .NET principalCount."""
    return count_family_units(members)


def ai_member_count(principal_count: int, member_count: int) -> int:
    """
    Mirror frontend getAiMemberCount / analyze-tob total_members.
    Individual (< 3 principals): family count; Micro/SME: headcount.
    """
    if principal_count < MIN_PRINCIPALS_FOR_MICRO_SME:
        return max(1, principal_count) if member_count else 1
    return max(1, member_count)


def family_unit_summary(members: Sequence[MemberLike]) -> Dict[str, int]:
    """Person headcount + family units for portal / analyze-tob payloads."""
    people = list(members or [])
    persons = len(people)
    families = count_family_units(people) if persons else 0
    return {
        "person_count": persons,
        "family_count": families,
        "principal_count": families,
        "total_members_for_recommendation": ai_member_count(families, persons) if persons else 1,
    }


def target_group_for_counts(principal_count: int, member_count: int) -> str:
    """
    Mirror AppCommonHelper.GetTargetGroupCategory (non-MGN path).
    Returns: individual | micro_group | large_group | corporate | undefined
    """
    if principal_count >= 3 and member_count >= 10:
        return "large_group"
    if principal_count < 3:
        return "individual"
    if principal_count >= 3 and member_count < 10:
        return "micro_group"
    if member_count >= 300:
        return "corporate"
    if member_count >= 10:
        return "large_group"
    return "undefined"


def _set_rel(member: MemberLike, relation: str) -> None:
    if isinstance(member, dict):
        member["relation"] = relation
    else:
        try:
            setattr(member, "relation", relation)
        except Exception:
            pass


def classify_relation(member: MemberLike) -> str:
    """Normalize to principal | spouse_without_principal | spouse | child | parents | other | unknown."""
    rel = _rel(member)
    if _is_spouse_without_principal(rel):
        return "spouse_without_principal"
    if _is_principal(rel):
        return "principal"
    if _is_spouse(rel):
        return "spouse"
    if _is_child(rel):
        return "child"
    if _is_parents(rel):
        return "parents"
    if not rel:
        return "unknown"
    return "other"


def normalize_individual_relations(members: Sequence[MemberLike]) -> List[str]:
    """
    Best-effort: if no family head is labelled, treat the first blank/other row as principal
    (typical census order). Matches intake needs before .NET principal counting.
    """
    people = list(members or [])
    notes: List[str] = []
    if not people:
        return notes

    kinds = [classify_relation(m) for m in people]
    heads = sum(1 for k in kinds if k in ("principal", "spouse_without_principal"))

    if heads == 0:
        for i, kind in enumerate(kinds):
            if kind in ("unknown", "other"):
                _set_rel(people[i], "principal")
                name = ""
                if isinstance(people[i], dict):
                    name = str(people[i].get("full_name") or people[i].get("name") or "")
                else:
                    name = str(getattr(people[i], "full_name", None) or "")
                notes.append(
                    f"Treated {name or f'member {i + 1}'} as principal (no principal was labelled)."
                )
                break

    return notes


def validate_individual_family(members: Sequence[MemberLike]) -> Dict[str, Any]:
    """
    Individual / MaxWell rules — same bands as .NET AppCommonHelper:

      - principal_count (Principal + Spouse w/o Principal) must be 1 or 2
      - principal_count >= 3 → Micro / SME (not MaxWell) → reject for this agent
      - Dependents (spouse, child, parents, others) allowed; any count
      - At least one labelled family head after normalisation

    Returns broker-facing issues when not Individual-eligible.
    """
    people = list(members or [])
    stats = family_unit_summary(people)
    family_count = int(stats["family_count"] or 0)
    person_count = int(stats["person_count"] or 0)
    kinds = [classify_relation(m) for m in people]
    principals = sum(1 for k in kinds if k == "principal")
    spouses_wo = sum(1 for k in kinds if k == "spouse_without_principal")
    heads = principals + spouses_wo
    # Prefer explicit head count; fall back to family_count when blank rows normalised elsewhere
    principal_count = heads if heads else family_count
    spouses = sum(1 for k in kinds if k == "spouse")
    children = sum(1 for k in kinds if k == "child")
    parents = sum(1 for k in kinds if k == "parents")
    other = sum(1 for k in kinds if k == "other")
    unknown = sum(1 for k in kinds if k == "unknown")
    segment = target_group_for_counts(principal_count if people else 0, person_count)

    issues: List[str] = []
    if not people:
        issues.append(
            "The member list (census) for an Individual / MaxWell quote — "
            "1 or 2 principals (families), with optional spouse/children"
        )
    else:
        if principal_count == 0:
            issues.append(
                "Label at least one member as principal (or Spouse w/o Principal). "
                "Individual / MaxWell needs 1 or 2 family heads."
            )
        elif principal_count > MAX_INDIVIDUAL_PRINCIPALS:
            issues.append(
                f"Found {principal_count} principals/families. Individual / MaxWell is only for "
                f"1–2 principals (same as the Broker Portal). "
                f"With {principal_count} principals this is Micro-group / SME — not MaxWell. "
                "Split into separate Individual cases, or use a Micro/SME product on the portal."
            )
        if unknown:
            issues.append(
                f"Relationship is missing for {unknown} member(s). "
                "Use principal, spouse, child, parents, or others "
                "(Spouse w/o Principal counts as a second family head)."
            )

    ok = (
        bool(people)
        and not issues
        and 1 <= principal_count <= MAX_INDIVIDUAL_PRINCIPALS
        and segment == "individual"
    )
    return {
        "ok": ok,
        "family_count": principal_count if people else 0,
        "principal_count": principal_count if people else 0,
        "principals": principals,
        "spouses_without_principal": spouses_wo,
        "spouses": spouses,
        "children": children,
        "parents": parents,
        "other": other,
        "unknown": unknown,
        "person_count": person_count,
        "target_group": segment,
        "total_members_for_recommendation": ai_member_count(principal_count, person_count)
        if people
        else 1,
        "issues": issues,
        "segment": "individual",
    }
