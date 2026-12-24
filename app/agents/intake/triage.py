"""
Case triage: once a case has its minimum data, configurable rules decide whether it is GREEN
(the agent creates it) or CRITICAL (held for manual intervention by a broker / underwriter).

Rules live in the `triage_rules` agent setting so the business can change them from the Control
Center without a deploy. With no enabled rules every case is green.

Rule shape:
    {"id": "age-60", "label": "Member older than 60", "enabled": true,
     "metric": "member_age", "op": "gt", "value": 60, "codes": ["D01", ...]}   # codes: declaration_yes only

Member metrics match when ANY member satisfies the rule; case metrics are evaluated once.
"""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from app.agents.models import IntakeCase

GREEN = "green"
CRITICAL = "critical"

OPS: Dict[str, Callable[[Any, Any], bool]] = {
    "gt": lambda a, b: a is not None and a > b,
    "gte": lambda a, b: a is not None and a >= b,
    "lt": lambda a, b: a is not None and a < b,
    "lte": lambda a, b: a is not None and a <= b,
    "eq": lambda a, b: a is not None and str(a).strip().lower() == str(b).strip().lower(),
    "neq": lambda a, b: a is not None and str(a).strip().lower() != str(b).strip().lower(),
    "contains": lambda a, b: a is not None and str(b).strip().lower() in str(a).lower(),
    "in": lambda a, b: a is not None and str(a).strip().lower() in {str(x).strip().lower() for x in (b or [])},
    "not_in": lambda a, b: a is not None and str(a).strip().lower() not in {str(x).strip().lower() for x in (b or [])},
    "is_true": lambda a, _b: a is True,
}

NUMERIC_OPS = ("gt", "gte", "lt", "lte")


@dataclass(frozen=True)
class Metric:
    label: str
    scope: str  # "member" or "case"
    kind: str  # "number" / "text" / "boolean"
    ops: tuple
    hint: str


METRICS: Dict[str, Metric] = {
    "member_age": Metric("Member age (years)", "member", "number", NUMERIC_OPS, "From date of birth."),
    "member_bmi": Metric("Member BMI", "member", "number", NUMERIC_OPS, "From the MAF height and weight; skipped until a MAF is read."),
    "adult_bmi": Metric(
        "Adult BMI (18+)", "member", "number", NUMERIC_OPS,
        "BMI for members aged 18+. Adult underwriting bands; skipped for children / until MAF height+weight exist.",
    ),
    "adult_bmi_band": Metric(
        "Adult BMI underwriting band", "member", "text", ("eq", "neq", "in", "not_in"),
        "underweight_medical_report | standard | loading_10 | loading_20 | loading_30 | overweight_medical_report.",
    ),
    "child_bmi_status": Metric(
        "Child BMI status (2–17)", "member", "text", ("eq", "neq", "in", "not_in"),
        "Percentiles: underweight | normal | overweight | obese. Skipped for adults / until MAF.",
    ),
    "declaration_yes": Metric(
        "Medical declarations answered 'yes'", "member", "number", NUMERIC_OPS,
        "Count of Section B 'yes' answers on the MAF (PEC). Optionally limit to declaration codes (D01-D12).",
    ),
    "pregnant": Metric("Currently pregnant", "member", "boolean", ("is_true",), "From the MAF maternity section — requires underwriting."),
    "member_nationality": Metric("Member nationality", "member", "text", ("eq", "neq", "in", "not_in", "contains"), "As written on the census / MAF."),
    "member_relation": Metric("Member relation", "member", "text", ("eq", "neq", "in", "not_in"), "Principal, Spouse, Child..."),
    "member_count": Metric("Number of members", "case", "number", NUMERIC_OPS, "Members on the case."),
    "has_maf": Metric("MAF received", "case", "boolean", ("is_true",), "True once MAF data is on the case."),
    "min_member_confidence": Metric("Lowest member extraction confidence", "case", "number", NUMERIC_OPS, "0-1; low values mean the AI was unsure."),
    "maf_confidence": Metric("MAF overall confidence", "case", "number", NUMERIC_OPS, "0-1; skipped until a MAF is read."),
    "sender_email": Metric("Sender / broker email", "case", "text", ("eq", "in", "not_in", "contains"), "Use for watchlists or trusted domains."),
    "client_email": Metric("Client email", "case", "text", ("eq", "in", "not_in", "contains"), "Use for watchlists."),
    "emirate": Metric("Emirate", "case", "text", ("eq", "neq", "in", "not_in"), "Emirate of visa on the case."),
    "plan_requested": Metric("Plan requested", "case", "text", ("eq", "contains", "in", "not_in"), "As written by the broker."),
}


def metric_catalog() -> Dict[str, Any]:
    return {
        "metrics": [
            {"key": key, "label": m.label, "scope": m.scope, "kind": m.kind, "ops": list(m.ops), "hint": m.hint}
            for key, m in METRICS.items()
        ],
        "ops": list(OPS),
    }


def validate_rules(rules: Any) -> List[Dict[str, Any]]:
    """Raise ValueError when a rule cannot be evaluated; return the cleaned list."""
    if not isinstance(rules, list):
        raise ValueError("triage_rules must be a list")
    cleaned, seen = [], set()
    for index, rule in enumerate(rules):
        where = f"rule {index + 1}"
        if not isinstance(rule, dict):
            raise ValueError(f"{where} must be an object")
        rule_id = str(rule.get("id") or "").strip()
        if not rule_id or rule_id in seen:
            raise ValueError(f"{where} needs a unique id")
        seen.add(rule_id)
        metric = METRICS.get(str(rule.get("metric")))
        if metric is None:
            raise ValueError(f"{where}: unknown metric '{rule.get('metric')}'")
        op = str(rule.get("op"))
        if op not in metric.ops:
            raise ValueError(f"{where}: '{op}' is not allowed for {rule.get('metric')} (use {', '.join(metric.ops)})")
        value = rule.get("value")
        if op in NUMERIC_OPS:
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise ValueError(f"{where}: value must be a number")
        elif op in ("in", "not_in"):
            value = [str(v).strip() for v in (value if isinstance(value, list) else str(value or "").split(",")) if str(v).strip()]
            if not value:
                raise ValueError(f"{where}: give at least one value")
        elif op != "is_true" and not str(value or "").strip():
            raise ValueError(f"{where}: value is required")
        codes = [str(c).strip().upper() for c in rule.get("codes") or [] if str(c).strip()]
        cleaned.append(
            {
                "id": rule_id,
                "label": str(rule.get("label") or rule_id).strip(),
                "enabled": bool(rule.get("enabled", True)),
                "metric": rule["metric"],
                "op": op,
                "value": value,
                **({"codes": codes} if codes else {}),
            }
        )
    return cleaned


# ---------------------------------------------------------------------------
# Facts
# ---------------------------------------------------------------------------


def _age(dob: Optional[date], today: date) -> Optional[int]:
    if not dob:
        return None
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def _maf_value(member: Dict[str, Any], path: str) -> Any:
    field = (member.get("fields") or {}).get(path) or {}
    return field.get("value")


def _number(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _name_key(name: Optional[str]) -> str:
    return " ".join((name or "").lower().split())


def _declaration_yes(declarations: List[Dict[str, Any]]) -> List[str]:
    codes = []
    for d in declarations or []:
        answer = d.get("answer")
        yes = answer is True or str(answer or "").strip().lower() in ("yes", "true", "y", "1")
        if yes:
            codes.append(str(d.get("code") or "").upper())
    return codes


def _bmi_from_maf(maf: Dict[str, Any]) -> Optional[float]:
    stored = _number(maf.get("bmi"))
    if stored:
        return round(stored, 1)
    height = _number(_maf_value(maf, "physical.height_cm"))
    weight = _number(_maf_value(maf, "physical.weight_kg"))
    if height and weight and height > 0:
        return round(weight / ((height / 100) ** 2), 1)
    return None


def _member_facts(case: IntakeCase, today: date) -> List[Dict[str, Any]]:
    from app.agents.intake.maf_triage_defaults import adult_bmi_band, child_bmi_status

    maf_members = ((case.details or {}).get("maf_prefill") or {}).get("members") or []
    maf_by_name = {_name_key(_maf_value(m, "personal.full_name")): m for m in maf_members}
    facts = []
    for index, member in enumerate(case.members):
        maf = maf_by_name.get(_name_key(member.full_name)) or (maf_members[index] if index < len(maf_members) else {})
        age = _age(member.dob, today)
        age_years = None
        if member.dob:
            age_years = (today - member.dob).days / 365.25
        bmi = _bmi_from_maf(maf)
        gender = member.gender or _maf_value(maf, "personal.gender")
        adult = age is not None and age >= 18
        facts.append(
            {
                "name": member.full_name or f"member {index + 1}",
                "member_age": age,
                "member_bmi": bmi,
                "adult_bmi": bmi if adult else None,
                "adult_bmi_band": adult_bmi_band(bmi) if adult else None,
                "child_bmi_status": child_bmi_status(bmi, age_years, gender) if not adult else None,
                "declarations": _declaration_yes(maf.get("declarations") or []),
                "pregnant": _maf_value(maf, "maternity.currently_pregnant") in (True, "yes", "Yes", "true"),
                "member_nationality": member.nationality or _maf_value(maf, "personal.nationality"),
                "member_relation": member.relation or _maf_value(maf, "personal.relation"),
            }
        )
    return facts


def _case_facts(case: IntakeCase) -> Dict[str, Any]:
    confidences = [m.confidence for m in case.members if m.confidence is not None]
    maf = (case.details or {}).get("maf_prefill") or {}
    return {
        "member_count": len(case.members),
        "has_maf": bool(maf.get("members")),
        "min_member_confidence": min(confidences) if confidences else None,
        "maf_confidence": maf.get("overall_confidence"),
        "sender_email": case.broker_email,
        "client_email": case.client_email,
        "emirate": case.emirate,
        "plan_requested": case.plan_requested,
    }


def _describe(rule: Dict[str, Any]) -> str:
    value = rule["value"]
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, list):
        value = ", ".join(value)
    words = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "eq": "is", "neq": "is not", "contains": "contains", "in": "is one of", "not_in": "is not one of", "is_true": ""}
    return f"{METRICS[rule['metric']].label} {words[rule['op']]} {value if rule['op'] != 'is_true' else ''}".strip()


def explain(case: IntakeCase, result: Dict[str, Any]) -> List[str]:
    """Why the case is critical, in plain sentences: each matched check with who it applies to, then every
    medical question answered Yes on the MAF with the details the applicant wrote."""
    lines = []
    for reason in result.get("reasons") or []:
        detail = str(reason.get("detail") or "")
        who = detail.split(": ", 1)[1] if ": " in detail else detail
        lines.append(f"{reason.get('label')}: {who}" if who else str(reason.get("label")))
    maf_members = ((case.details or {}).get("maf_prefill") or {}).get("members") or []
    for index, member in enumerate(maf_members):
        name = _maf_value(member, "personal.full_name") or " ".join(
            str(_maf_value(member, p) or "") for p in ("personal.first_name", "personal.family_name")
        ).strip() or f"Member {index + 1}"
        for d in member.get("declarations") or []:
            if str(d.get("code") or "").upper() in _declaration_yes([d]):
                question = str(d.get("question") or "").strip()
                lines.append(
                    f"{name} answered Yes to {d.get('code')}" + (f" ({question})" if question else "")
                    + f". Details given: {d.get('details') or 'none'}"
                )
    return lines


def evaluate(case: IntakeCase, rules: List[Dict[str, Any]], today: Optional[date] = None) -> Dict[str, Any]:
    today = today or date.today()
    active = [r for r in rules or [] if r.get("enabled", True) and r.get("metric") in METRICS and r.get("op") in OPS]
    members = _member_facts(case, today)
    case_facts = _case_facts(case)
    reasons: List[Dict[str, Any]] = []

    for rule in active:
        metric = METRICS[rule["metric"]]
        test = OPS[rule["op"]]
        if metric.scope == "case":
            actual = case_facts.get(rule["metric"])
            if test(actual, rule["value"]):
                reasons.append({"rule_id": rule["id"], "label": rule["label"], "detail": f"{_describe(rule)} (actual: {actual})"})
            continue
        hits = []
        for member in members:
            if rule["metric"] == "declaration_yes":
                codes = set(rule.get("codes") or [])
                matched = [c for c in member["declarations"] if not codes or c in codes]
                if test(len(matched), rule["value"]):
                    hits.append(f"{member['name']} ({', '.join(matched) or 'none'})")
            elif test(member.get(rule["metric"]), rule["value"]):
                hits.append(f"{member['name']} ({member.get(rule['metric'])})")
        if hits:
            reasons.append({"rule_id": rule["id"], "label": rule["label"], "detail": f"{_describe(rule)}: {'; '.join(hits)}"})

    return {
        "level": CRITICAL if reasons else GREEN,
        "reasons": reasons,
        "rules_checked": len(active),
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
    }
