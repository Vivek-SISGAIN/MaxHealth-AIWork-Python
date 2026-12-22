"""
Broker Portal eligibility rules mirrored from the .NET backend.

Source of truth (CBC):
  - HealthInsuranceQuotationCaseRepository.HanldeMaternityVariations / CalculateBenefitPrice
  - AppValidator.Validate (spouse marital)
  - CaseMemberService.Delete (principal with dependents)
  - AssignAddOnsToMembers (plan required before variations)

Max AI must refuse before calling the portal when these would silently no-op or
return a misleading success (especially maternity on male-only cases).
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.agents.intake.portal_actions.handlers import PortalActionError, _overview_members

# CBC.Helper.Enums
_GENDER_FEMALE = 2
_GENDER_MALE = 1
_MARITAL_MARRIED = 2
_MARITAL_SINGLE = 1
_RELATION_PRINCIPAL = 1
_RELATION_SPOUSE = 2
_RELATION_SPOUSE_WITHOUT_PRINCIPAL = 6  # RelationshipCategory.SpouseWithoutPrincipal
_ABU_DHABI_STATE_ID = 52
_STATUS_DRAFT = 1

_MATERNITY_RE = re.compile(r"\bmaternity\b", re.I)
_DHA_RE = re.compile(r"\bdha\b", re.I)
_DOH_RE = re.compile(r"\bdoh\b", re.I)
_BRONZE_RE = re.compile(r"\bbronze\b", re.I)


def _as_int(value: Any) -> Optional[int]:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _norm(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _parse_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    # ISO / portal "1992-11-25T00:00:00"
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")[:19]).date()
    except ValueError:
        pass
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d-%b-%Y", "%d %b %Y"):
        try:
            return datetime.strptime(text[:20], fmt).date()
        except ValueError:
            continue
    return None


def _member_name(row: Dict[str, Any]) -> str:
    return str(row.get("name") or row.get("fullName") or row.get("memberName") or "member").strip()


def _member_gender_id(row: Dict[str, Any]) -> Optional[int]:
    gid = _as_int(row.get("gender") or row.get("genderID") or row.get("genderId"))
    if gid in (_GENDER_MALE, _GENDER_FEMALE):
        return gid
    label = _norm(row.get("genderName") or row.get("genderCode") or row.get("gender"))
    if label in ("female", "f", "woman", "girl"):
        return _GENDER_FEMALE
    if label in ("male", "m", "man", "boy"):
        return _GENDER_MALE
    return gid


def _member_marital_id(row: Dict[str, Any]) -> Optional[int]:
    mid = _as_int(row.get("maritalStatus") or row.get("maritalStatusID") or row.get("maritalStatusId"))
    if mid is not None:
        return mid
    label = _norm(row.get("maritalStatusName") or row.get("marital_status"))
    if "married" in label:
        return _MARITAL_MARRIED
    if "single" in label or "unmarried" in label:
        return _MARITAL_SINGLE
    return None


def _member_relation_id(row: Dict[str, Any]) -> Optional[int]:
    rid = _as_int(row.get("relation") or row.get("relationID") or row.get("relationId"))
    if rid is not None:
        return rid
    label = _norm(row.get("relationName") or row.get("relationship"))
    if "principal" in label or label in ("self", "employee"):
        return _RELATION_PRINCIPAL
    if "spouse" in label:
        return _RELATION_SPOUSE
    return None


def _member_age_years(row: Dict[str, Any], as_of: Optional[date] = None) -> Optional[int]:
    raw = row.get("ageInYears")
    age = _as_int(raw)
    if age is not None:
        return age
    # "34 Years"
    m = re.search(r"(\d+)", str(row.get("age") or ""))
    if m:
        return int(m.group(1))
    dob = _parse_date(row.get("dateofBirth") or row.get("dateOfBirth") or row.get("dob"))
    if not dob:
        return None
    ref = as_of or date.today()
    years = ref.year - dob.year - ((ref.month, ref.day) < (dob.month, dob.day))
    return max(0, years)


def _policy_effective_date(overview: Dict[str, Any]) -> Optional[date]:
    return _parse_date(
        overview.get("policyEffectiveOn")
        or overview.get("policyEffectiveDate")
        or overview.get("PolicyEffectiveOn")
    )


def _case_status_id(overview: Dict[str, Any]) -> Optional[int]:
    return _as_int(overview.get("caseStatusID") or overview.get("statusID") or overview.get("StatusID"))


def _case_is_draft(overview: Dict[str, Any]) -> bool:
    sid = _case_status_id(overview)
    if sid == _STATUS_DRAFT:
        return True
    name = _norm(overview.get("caseStatusName") or overview.get("status") or overview.get("caseStatus"))
    return name == "draft" or sid in (0, None) and not name


def is_maternity_request(variation_names: Sequence[str], matched_rows: Optional[Sequence[Dict[str, Any]]] = None) -> bool:
    if matched_rows:
        # Decide from the portal rows themselves (category ids), not from the words the user typed.
        for row in matched_rows:
            if _as_int(row.get("categoryID") or row.get("categoryId")) in (8, 28, 29):
                return True
            if _as_int(row.get("variationGroupCategory") or row.get("groupCategoryID")) == 9:
                return True
        return False
    for name in variation_names or []:
        if _MATERNITY_RE.search(str(name or "")):
            return True
    for row in matched_rows or []:
        blob = " ".join(
            str(row.get(k) or "")
            for k in ("description", "name", "title", "variationName", "category", "variationCategory", "groupName")
        )
        if _MATERNITY_RE.search(blob):
            return True
        # Maternity group category id = 9 in CBC enums
        if _as_int(row.get("variationGroupCategory") or row.get("groupCategoryID")) == 9:
            return True
    return False


def _selected_member_rows(
    overview: Dict[str, Any],
    member_ids: Sequence[int],
) -> List[Dict[str, Any]]:
    want = {int(i) for i in member_ids}
    out: List[Dict[str, Any]] = []
    for row in _overview_members(overview):
        mid = _as_int(row.get("id") or row.get("memberID") or row.get("memberId") or row.get("caseMemberID"))
        if mid is not None and mid in want:
            out.append(row)
    return out


def assert_members_have_plans(rows: Sequence[Dict[str, Any]]) -> None:
    missing = [_member_name(r) for r in rows if not _as_int(r.get("planID") or r.get("planId") or r.get("healthInsurancePlanID"))]
    if missing:
        raise PortalActionError(
            "Please assign plan to all members before adding variations"
            + (f" (missing plan: {', '.join(missing)})." if missing else ".")
        )


def maternity_eligible_female(row: Dict[str, Any], *, as_of: Optional[date] = None) -> bool:
    """Female + Married + age 18–45 — same filter CalculateBenefitPrice uses for maternity pricing."""
    if _member_gender_id(row) != _GENDER_FEMALE:
        return False
    if _member_marital_id(row) != _MARITAL_MARRIED:
        return False
    # AssignAddOnsToMembers skips maternity for Abu Dhabi members (StateID 52): DOH plans carry it already.
    if _as_int(row.get("stateID") or row.get("stateId")) == _ABU_DHABI_STATE_ID:
        return False
    age = _member_age_years(row, as_of=as_of)
    if age is None:
        return False
    return 18 <= age <= 45


def assert_maternity_assign_allowed(
    overview: Dict[str, Any],
    member_ids: Sequence[int],
    *,
    variation_names: Sequence[str],
    matched_rows: Optional[Sequence[Dict[str, Any]]] = None,
) -> None:
    """Mirror HanldeMaternityVariations female-only gate + pricing eligibility."""
    if not is_maternity_request(variation_names, matched_rows):
        return
    rows = _selected_member_rows(overview, member_ids)
    if not rows:
        # Fall back to all overview members when ids could not be remapped
        rows = list(_overview_members(overview))
    females = [r for r in rows if _member_gender_id(r) == _GENDER_FEMALE]
    if not females:
        raise PortalActionError(
            "Selected member(s) are not suitable for this Maternity variation. "
            "Maternity can only be applied when there is at least one female member on the case."
        )
    as_of = _policy_effective_date(overview) or date.today()
    priced = [r for r in females if maternity_eligible_female(r, as_of=as_of)]
    if not priced:
        names = ", ".join(_member_name(r) for r in females)
        raise PortalActionError(
            "Maternity will not apply on Broker Portal for the female member(s) on this case "
            f"({names}). .NET only prices Maternity for female members who are Married and aged 18–45 "
            "at the policy effective date, and never for members in Abu Dhabi — I haven't changed anything."
        )


def assert_variation_assign_rules(
    overview: Dict[str, Any],
    member_ids: Sequence[int],
    *,
    variation_names: Sequence[str],
    matched_rows: Optional[Sequence[Dict[str, Any]]] = None,
) -> None:
    rows = _selected_member_rows(overview, member_ids) or list(_overview_members(overview))
    if not rows:
        raise PortalActionError("No member found under this category")
    assert_members_have_plans(rows)
    assert_maternity_assign_allowed(
        overview,
        [ _as_int(r.get("id") or r.get("memberID") or r.get("memberId")) or 0 for r in rows ],
        variation_names=variation_names,
        matched_rows=matched_rows,
    )


def assert_member_write_rules(member: Dict[str, Any], *, updating: bool = False) -> None:
    """Mirror AppValidator.Validate for fields Max collects before calling case-member APIs."""
    if not isinstance(member, dict):
        raise PortalActionError("Give me the member details to save.")

    name = member.get("name") or member.get("full_name") or member.get("fullName") or member.get("new_name")
    if not updating and not (name and str(name).strip()):
        raise PortalActionError("Name is required.")

    gender = member.get("gender") or member.get("gender_id") or member.get("genderID")
    if not updating and (gender is None or gender == "" or _norm(gender) in ("undefined", "unspecified")):
        # Add path often defaults; only hard-require when caller omitted entirely and we can't invent.
        pass
    if gender is not None and _norm(gender) in ("undefined",):
        raise PortalActionError("Gender is required.")

    relation = member.get("relation") or member.get("relation_id") or member.get("relationID")
    marital = member.get("marital_status") or member.get("maritalStatus") or member.get("marital_status_id")

    rel_norm = _norm(relation)
    mar_norm = _norm(marital)
    is_spouse = "spouse" in rel_norm or _as_int(relation) in (_RELATION_SPOUSE, _RELATION_SPOUSE_WITHOUT_PRINCIPAL)
    is_single = "single" in mar_norm or _as_int(marital) == _MARITAL_SINGLE
    if is_spouse and is_single:
        raise PortalActionError("Spouse should have marital status 'Married'.")

    dob = member.get("dob") or member.get("date_of_birth") or member.get("dateOfBirth")
    if dob and _parse_date(dob) is None:
        raise PortalActionError("Date of Birth is invalid.")


def assert_delete_members_rules(overview: Dict[str, Any], member_ids: Sequence[int]) -> None:
    """Mirror CaseMemberService.Delete — cannot delete principal while dependents remain."""
    all_rows = _overview_members(overview)
    if not all_rows:
        return
    deleting = set(int(i) for i in member_ids)
    remaining = []
    deleting_rows = []
    for row in all_rows:
        mid = _as_int(row.get("id") or row.get("memberID") or row.get("memberId"))
        if mid is None:
            continue
        if mid in deleting:
            deleting_rows.append(row)
        else:
            remaining.append(row)
    if not deleting_rows:
        return
    deleting_principal = any(_member_relation_id(r) == _RELATION_PRINCIPAL for r in deleting_rows)
    if not deleting_principal:
        return
    dependents_left = [
        r
        for r in remaining
        if _member_relation_id(r) not in (None, _RELATION_PRINCIPAL)
    ]
    if dependents_left:
        raise PortalActionError(
            "You can't delete principal policy holder with dependents. "
            "Please delete the dependent policy holders first."
        )


def assert_plan_emirate_rules(member_emirate_or_state: Any, plan_name: Any) -> None:
    """Mirror ValidatePlanForMemberState — DHA vs DOH by Abu Dhabi."""
    state_id = _as_int(member_emirate_or_state)
    label = _norm(member_emirate_or_state)
    is_abu_dhabi = state_id == _ABU_DHABI_STATE_ID or "abu dhabi" in label or label in ("ad", "abudhabi")
    plan = str(plan_name or "")
    if not plan:
        return
    if is_abu_dhabi and _DHA_RE.search(plan) and not _DOH_RE.search(plan):
        raise PortalActionError(
            "Selected plan is not valid for Abu Dhabi members. Please select a DOH plan."
        )
    if (not is_abu_dhabi) and _DOH_RE.search(plan) and state_id not in (None, 0):
        raise PortalActionError(
            "Selected plan is not valid for this emirate. Please select a DHA plan."
        )


def assert_bronze_child_principal(overview: Dict[str, Any], plan_name: Any) -> None:
    """Mirror bronze-plan rule for a solo child principal."""
    if not _BRONZE_RE.search(str(plan_name or "")):
        return
    rows = _overview_members(overview)
    if len(rows) != 1:
        return
    row = rows[0]
    age = _member_age_years(row, as_of=_policy_effective_date(overview))
    if age is not None and age <= 18:
        raise PortalActionError(
            "Bronze plan is not valid for principal policy holder who is a child."
        )


def loading_values_ok(loading: Dict[str, Any]) -> None:
    """Mirror CaseHelper.ValidateUpdateLoading (non-negative components)."""
    labels = {
        "maxMedical": "MaxMedical percentage is required.",
        "broker": "Broker percentage is required.",
        "tpa": "TPA percentage is required.",
        "dic": "DIC percentage is required.",
    }
    for key, msg in labels.items():
        raw = loading.get(key)
        if raw is None or raw == "":
            raise PortalActionError(msg)
        try:
            val = float(raw)
        except (TypeError, ValueError) as exc:
            raise PortalActionError(msg) from exc
        if val < 0:
            raise PortalActionError(msg)


def summarize_maternity_block_reason(overview: Dict[str, Any]) -> Optional[str]:
    """Helper for clarify replies without raising."""
    try:
        rows = list(_overview_members(overview))
        assert_maternity_assign_allowed(
            overview,
            [
                _as_int(r.get("id") or r.get("memberID") or r.get("memberId")) or 0
                for r in rows
            ],
            variation_names=["Maternity"],
        )
    except PortalActionError as exc:
        return str(exc)
    return None


# --- Variation consistency (QuotationService.ValidateCaseMembers) -------------------------------
# Inside one plan category every member must carry the same variations, except Maternity
# (priced per eligible woman) and Special (the member-level category). Anything else on only
# some members makes the offer letter fail with "Missing variations".
MEMBER_LEVEL_CATEGORY_IDS = frozenset({0, 8, 17, 28, 29})  # UnDefined, Maternity, Special, Maternity co-pays
SPECIAL_CATEGORY_ID = 17


def _row_category_id(row: Dict[str, Any]) -> Optional[int]:
    return _as_int(row.get("categoryID") or row.get("categoryId") or row.get("variationCategory"))


def _category_member_ids(overview: Dict[str, Any], category_id: Optional[int]) -> List[int]:
    out: List[int] = []
    for m in _overview_members(overview):
        if m.get("isArchived"):
            continue
        level = _as_int(m.get("planLevelCategory"))
        if level is None:  # planLevel is the letter ("A") on the overview rows
            letter = str(m.get("planLevel") or "").strip().upper()
            level = ord(letter) - 64 if len(letter) == 1 and letter.isalpha() else _as_int(letter)
        if category_id and level != int(category_id):
            continue
        mid = _as_int(m.get("id") or m.get("memberID") or m.get("memberId"))
        if mid:
            out.append(mid)
    return out


def assert_category_wide_variations(
    overview: Dict[str, Any],
    member_ids: Sequence[int],
    category_id: Optional[int],
    matched_rows: Sequence[Dict[str, Any]],
    *,
    removing: bool = False,
) -> None:
    """Refuse a regular variation on part of a plan category: the offer would fail with 'Missing variations'."""
    everyone = set(_category_member_ids(overview, category_id))
    chosen = {int(m) for m in member_ids if m}
    if not everyone or not chosen or everyone <= chosen:
        return
    regular = [r for r in matched_rows if (_row_category_id(r) or 0) not in MEMBER_LEVEL_CATEGORY_IDS]
    if not regular:
        return
    names = ", ".join(str(r.get("variationName") or r.get("description") or r.get("name") or "") for r in regular)
    verb = "Removing" if removing else "Adding"
    letter = chr(64 + int(category_id)) if category_id and 0 < int(category_id) < 27 else "this category"
    raise PortalActionError(
        f"{verb} {names} for only {len(chosen)} of the {len(everyone)} members in Category {letter} breaks a "
        "Broker Portal rule: every member of a plan category must have the same variations, otherwise the "
        "offer letter fails with \u201cMissing variations\u201d. Only Special and Maternity variations can differ "
        "per member. I haven't changed anything. Apply it to the whole category, move those members to their "
        "own category, or use a Special variation for them."
    )


def _is_removal_row(row: Dict[str, Any]) -> bool:
    """VariationMappingHelper.IsRemoveGroupVariation (custom variations never count)."""
    if row.get("isCustom"):
        return False
    name = str(row.get("variationName") or row.get("name") or "")
    desc = str(row.get("description") or "")
    return name.strip().upper().startswith("REMOVE") or "not covered" in name.lower() or "not covered" in desc.lower()


def assert_no_removal_group_conflict(matched_rows: Sequence[Dict[str, Any]]) -> None:
    """FilterAddOnsByGroupRemovalRules: a REMOVE / Not covered pick drops every other pick of its group."""
    def group(r: Dict[str, Any]) -> Optional[int]:
        return _as_int(r.get("groupCategoryID") or r.get("variationGroupCategory"))

    def same_group(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
        ga, gb = group(a), group(b)
        if ga and gb:
            return ga == gb
        return bool(_row_category_id(a)) and _row_category_id(a) == _row_category_id(b)

    removals = [r for r in matched_rows if _is_removal_row(r)]
    for rem in removals:
        clash = [r for r in matched_rows if r is not rem and not _is_removal_row(r) and same_group(rem, r)]
        if clash:
            raise PortalActionError(
                f"\u201c{rem.get('variationName') or rem.get('description')}\u201d removes that cover, so the portal "
                "would silently drop " + ", ".join(str(r.get("variationName") or r.get("description")) for r in clash)
                + " picked with it. Which one do you want? I haven't changed anything."
            )
