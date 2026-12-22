"""
MaxHealth business rules, read from the .NET backend (CBC), for Max to check a case and explain it.

Sources:
  - CaseHelper.ValidateAddCase                    -> what a new case needs
  - AppCommonHelper.GetTargetGroupCategory        -> policy holder type from the census
  - QuotationService.ValidateCase / ValidateCaseMembers -> group-size limits, "Missing variations"
  - HealthInsuranceQuotationCaseRepository.GetHIPlans / CaseService.AddPackages -> plans a case may use
  - AssignAddOnsToMembers / FilterAddOnsByGroupRemovalRules / HanldeMaternityVariations -> variation rules
  - QuotationService / PaymentService (MaxWell)   -> installment fee, payment link

Everything here is read-only. It never writes to the portal.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional

# CBC.Helper.Constants / Enums
MAX_WELL_ID = 18
MAX_TAILOR_ID = 23
MAXGLOBAL_NEURON_ID = 28
ABU_DHABI_STATE_ID = 52
RELATION_PRINCIPAL = 1
RELATION_SPOUSE_WITHOUT_PRINCIPAL = 6

TARGET_GROUP_NAMES = {
    -1: "Undefined",
    0: "SME Group (3+ employees and 10+ members, up to 300)",
    1: "Individual",
    2: "All",
    3: "Medium Group",
    4: "Micro Group (3+ employees, under 10 members)",
    5: "Corporate",
    6: "SME Group – MaxGlobal Neuron (10+ employees or 30+ members, up to 300)",
    7: "Micro Group – MaxGlobal Neuron (3–9 employees, under 30 members)",
}

# Injected into Max's system prompt. Kept short: the tools enforce the details.
RULES_FOR_PROMPT = """MAXHEALTH BUSINESS RULES (from the .NET backend; follow them, explain them when they block something):
- Products: MAXMED, MAXFLEX (+ NAS / NEURON variants), MAXWELL (18), MAXTAILOR (23), MAXGLOBAL-NEURON (28). Networks: MEDNET, NAS, Neuron.
- Policy holder type comes from the census (principals = Principal + Spouse without principal): under 3 principals = Individual
  (individual premium allows at most 2 principals); 3+ principals and under 10 members = Micro Group; 3+ principals and
  10+ members = SME Group (up to 300). MaxGlobal Neuron: SME = 10+ employees or 30+ members (max 300); Micro = 3–9 employees, under 30 members.
- A case only uses plans of its own network, product, policy holder type and regulator, active on the policy start date.
  Members in Abu Dhabi need DOH plans; every other emirate uses DHA plans. Standard brokers only get Public plans;
  premium brokers also get Premium-broker plans. Use check_case_business_rules to see the exact plans a case may use.
- New case needs: current insurer, industry (not for Individual), claim handling network, product line, reference
  (Direct/Broker/Renewal), account handling person's name and mobile, broker secondary email, policy start date
  (today or later), policy holder type, quotation for (Individual / New client / New client virgin group / Existing / Renewal),
  target premium above 0, expiring premium when it is a Renewal, the current TOB (not needed for MaxWell or a virgin group),
  and a census with members for each plan.
- Variations: only on a Draft case, only after every member has a plan. One option per variation category; the plan
  default is the baseline. Assigning replaces the category's whole list, so Max always sends existing + new.
  Every member of a plan category must have the SAME variations; only Special and Maternity may differ per member
  (otherwise the offer fails with "Missing variations"). A "REMOVE …" / "Not covered" option drops the other options of
  its group. Maternity is priced only for married women aged 18–45 at the policy start, and never for Abu Dhabi members.
  Percentage variations cost % x each member's base premium; fixed ones cost the amount / (1 - loading%) per member.
  Custom variations need a category, a name and a premium above 0. Hospital Accommodation is not offered.
- MaxWell: semi-annual or quarterly payment adds a processing fee (+VAT) to the first instalment; payment links only exist for MaxWell.
"""


def _as_int(v: Any) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _members(overview: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = overview.get("memberList") or overview.get("membersForDetailListView") or []
    return [m for m in rows if isinstance(m, dict) and not m.get("isArchived")]


def target_group_for(principals: int, members: int, product_id: Optional[int]) -> int:
    """AppCommonHelper.GetTargetGroupCategory."""
    if product_id == MAXGLOBAL_NEURON_ID:
        if (principals >= 10 or members >= 30) and members <= 300:
            return 6
        if 3 <= principals <= 10 and members <= 30:
            return 7
        return -1
    if principals >= 3 and members >= 10:
        return 0
    if principals < 3:
        return 1
    if members < 10:
        return 4
    return 0


def group_size_problem(target_group: Optional[int], principals: int, members: int) -> Optional[str]:
    """QuotationService.ValidateCase (non-admin brokers)."""
    if target_group == 4 and (principals < 3 or members >= 10):
        return "Micro group premium is for at least 3 employees and at most 9 members."
    if target_group == 7 and (members >= 30 or principals < 3 or principals >= 9):
        return "MaxGlobal Neuron micro group is for 3 to 9 employees and under 30 members."
    if target_group == 0 and (members < 10 or principals < 3):
        return "SME group premium needs at least 10 members and 3 employees."
    if target_group == 6 and ((members < 30 and principals < 10) or members > 300):
        return "MaxGlobal Neuron SME group needs 10+ employees or 30+ members, up to 300."
    if target_group == 1 and principals > 2:
        return "Individual premium allows one principal (at most 2 principals with a spouse without principal)."
    return None


def _policy_date(overview: Dict[str, Any]) -> Optional[date]:
    raw = str(overview.get("policyEffectiveDate") or "")[:10]
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None


def _packages(overview: Dict[str, Any], key: str, regulator: str) -> List[Dict[str, Any]]:
    out = []
    for p in overview.get(key) or []:
        if not isinstance(p, dict):
            continue
        flags = str(p.get("optional") or "").lower()
        out.append({
            "plan_id": _as_int(p.get("id") or p.get("value")),
            "name": str(p.get("name") or p.get("title") or "").strip(),
            "regulator": regulator,
            "active_on_policy_date": flags.startswith("active"),
            "access": flags.split("|")[1] if "|" in flags else "",
            "valid": str(p.get("other") or p.get("duration") or "").strip(),
            "members_on_it": _as_int(p.get("count")) or 0,
        })
    return out


def case_business_check(overview: Dict[str, Any]) -> Dict[str, Any]:
    """Everything the .NET rules say about one case: holder type, plans it may use, what blocks the offer."""
    members = _members(overview)
    principals = sum(1 for m in members if _as_int(m.get("relation")) in (RELATION_PRINCIPAL, RELATION_SPOUSE_WITHOUT_PRINCIPAL))
    product_id = _as_int(overview.get("healthInsuranceProductID"))
    portal_tg = _as_int(overview.get("targetGroupCategory"))
    census_tg = target_group_for(principals, len(members), product_id)
    issues: List[str] = []
    notes: List[str] = []

    status = str(overview.get("caseStatusName") or "")
    if status and status.lower() != "draft":
        issues.append(f"The case is {status}: plans and variations can only change on a Draft (Max would make a new version).")

    if product_id != MAX_TAILOR_ID and portal_tg is not None and census_tg != portal_tg:
        notes.append(
            f"The census now fits {TARGET_GROUP_NAMES.get(census_tg, census_tg)}, but the case is "
            f"{TARGET_GROUP_NAMES.get(portal_tg, portal_tg)}."
        )
    problem = group_size_problem(portal_tg, principals, len(members))
    if problem:
        issues.append(problem)

    no_plan = [m.get("name") for m in members if not _as_int(m.get("planID"))]
    if no_plan:
        issues.append(f"{len(no_plan)} member(s) have no plan yet (e.g. {', '.join(map(str, no_plan[:3]))}); variations and the offer need a plan for everyone.")
    flagged = [f"{m.get('name')}: {m.get('message')}" for m in members if str(m.get("message") or "").strip()]
    if flagged:
        issues.append("Members flagged by the portal: " + "; ".join(flagged[:5]))

    pd = _policy_date(overview)
    if pd and pd < date.today():
        issues.append(f"The policy start date {pd.isoformat()} has passed; the offer needs a start date today or later.")

    abu_dhabi = [m for m in members if _as_int(m.get("stateID")) == ABU_DHABI_STATE_ID]
    other_emirates = len(members) - len(abu_dhabi)
    doh = _packages(overview, "moveToDOHPackages", "DOH (Abu Dhabi)")
    dha = _packages(overview, "moveToDHAPackages", "DHA (other emirates)")
    allowed: List[Dict[str, Any]] = []
    if abu_dhabi:
        allowed += doh
    if other_emirates or not members:
        allowed += dha
    allowed.sort(key=lambda p: (not p["active_on_policy_date"], p["regulator"], p["name"]))

    if product_id == MAX_WELL_ID:
        notes.append("MaxWell: payment links are available; semi-annual or quarterly payment adds a processing fee (+VAT) to the first instalment.")

    categories = [
        {"category": c.get("name"), "members": _as_int(c.get("count"))}
        for c in overview.get("moveToPlanLevels") or [] if isinstance(c, dict)
    ]
    current_plans: Dict[str, str] = {}
    for m in members:
        letter = str(m.get("planLevel") or "").strip()
        lvl = _as_int(m.get("planLevelCategory"))
        label = f"Category {letter}" if letter else (f"Category {chr(64 + lvl)}" if lvl and 0 < lvl < 27 else "Category ?")
        if m.get("planName"):
            current_plans[label] = m.get("planName")

    return {
        "case": overview.get("caseNumber"),
        "status": status,
        "product": overview.get("healthInsuranceProductName"),
        "network": overview.get("healthInsurancePlanNetworkName"),
        "policy_holder_type": TARGET_GROUP_NAMES.get(portal_tg, portal_tg),
        "census": {"members": len(members), "principals": principals,
                   "abu_dhabi_members": len(abu_dhabi), "other_emirate_members": other_emirates,
                   "fits": TARGET_GROUP_NAMES.get(census_tg, census_tg)},
        "plan_categories": categories,
        "current_plans": current_plans,
        "plans_this_case_may_use": allowed[:40],
        "ai_recommendations": overview.get("aiRecommendations") or [],
        "blocking_issues": issues,
        "notes": notes,
        "approved_to_generate_offer": overview.get("isApprovedToGenerateOffer"),
    }
