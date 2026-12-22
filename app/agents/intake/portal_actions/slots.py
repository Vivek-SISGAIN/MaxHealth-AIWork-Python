"""Slot schemas and missing-slot detection for portal actions."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from app.agents.intake.portal_actions.catalog import ACTIONS, PortalAction

# CS-080926-R109750-V3, CS-AI-00001, CS-111465, …
_CS = re.compile(r"\b(CS[-A-Z0-9]+)\b", re.IGNORECASE)
_MH = re.compile(r"\b(MH[-\s]?\d{4,})\b", re.IGNORECASE)


SLOT_LABELS = {
    "case_ref_or_portal_id": "the Broker Portal case number (for example CS-111465)",
    "variation_names": "which plan variation (for example Maternity, Dental)",
    "member_names": "which member(s) (or say all members)",
    "plan_category_id": "which plan category (A/B/C)",
    "status": "the new deal/case status value",
    "lost_reason": "why the case is lost",
    "currency_id": "the currency (AED, USD, or SAR)",
    "bor_enabled": "whether BOR should be enabled (yes/no)",
    "loading": "the MaxHealth / Broker / TPA / DIC loading percentages (for example: set broker to 20% and TPA to 5%)",
    "product_id": "the new product id",
    "case_fields": "which case fields to change and their new values",
    "case_first_version_id": "the first case version id to compare",
    "case_second_version_id": "the second case version id to compare",
    "custom_variation": (
        "the custom variation details (name, description/TOB value, additional premium, "
        "whether it is a percentage, and whether it is a reduction — access is always Private)"
    ),
    "members": "the updated member list",
    "member": "the member details (name, DOB, …)",
    "discount": "the discount amount or percentage",
    "raise": "the raise amount or percentage",
    "note_text": "the note text to add on the case",
    "remarks": "underwriting remarks",
    "claim_info": "the claim info fields to update",
    "policy_start_date": "the policy start / effective date",
    "issuance_date": "the issuance date",
    "percentage": "the renewal premium change in % (e.g. 5 for +5%, 0 for no change)",
    "plan_id": "the plan id to assign",
    "note_id": "which note (its number from the notes list)",
    "broker_name": "the broker company to assign",
    "agent_name": "the agent at that broker",
    "matching_premium": "the target premium to match",
    "activity_topic": "which kind of activity (variations, compliance, loadings, members, notes, premium, …)",
    "activity_query": "free-text filter for activity lines (for example dental, MaxHealth Admin)",
    "limit": "how many activity rows to return",
    "uw_reference": "the medical underwriting reference number",
    "document_id": "the portal document id (from the documents list)",
    "tob_payload": "the TOB save payload (HTML content and optional plan/name fields)",
    "file_path": "the file to upload (attach it to the email or use a case document path)",
    "file_paths": "one or more files to upload",
    "view_type": "member view type: detail, ratesheet, or simple list",
    "compliance_preview_members": "member rows to run a compliance preview on",
    "document_title": "the document title in the portal library",
    "document_category_id": "the portal document category id",
    "member_responses": "per-member underwriting comments [{memberId, comment}]",
    "matching_plans": "matching-premium plan discount rows for calculate-matching-premium",
    "include_resolved": "whether to include resolved compliance issues (yes/no)",
    "benefits_json": "TOB benefits JSON to cache",
    "date_of_birth": "member date of birth",
    "gender_id": "gender id used by the portal",
    "task_title": "the task title",
    "task_description": "the task description",
    "task_items": "checklist items for the task",
    "due_date": "the task due date",
    "find_text": "the TOB text to find",
    "replace_text": "the replacement TOB text",
    "tob_instruction": "how to edit the TOB (for example: set Dental outpatient to AED 3,000)",
    "instruction": "how to edit the TOB",
    "case_refs": "the list of case numbers (CS-…)",
    "bulk_action_id": "which portal action to run on each case",
    "corrections": "MAF field corrections (path → value)",
    "confirmed_by": "who is confirming the MAF",
}


def extract_case_mentions(text: str) -> List[str]:
    found: List[str] = []
    for rx in (_CS, _MH):
        for m in rx.finditer(text or ""):
            token = re.sub(r"\s+", "", m.group(1).upper().replace(" ", ""))
            if token.startswith("CS") and not token.startswith("CS-"):
                token = "CS-" + token[2:]
            if token.startswith("MH") and not token.startswith("MH-"):
                token = "MH-" + token[2:]
            if token not in found:
                found.append(token)
    return found


def merge_slots(base: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base or {})
    for key, value in (incoming or {}).items():
        if value is None or value == "" or value == []:
            continue
        out[key] = value
    return out


def missing_required(action: PortalAction, slots: Dict[str, Any]) -> List[str]:
    missing: List[str] = []
    for key in action.required_slots:
        val = slots.get(key)
        if val is None or val == "" or val == []:
            missing.append(key)
        elif isinstance(val, dict) and not val:
            missing.append(key)
    return missing


def clarifying_prompt(action: PortalAction, missing: List[str], slots: Dict[str, Any]) -> str:
    """Ask for the first missing input only; the next one is asked once this is answered."""
    first = SLOT_LABELS.get(missing[0], missing[0].replace("_", " "))
    return f"To {action.label.lower()}, please tell me {first}."


_CURRENCY_WORD = re.compile(
    r"(?i)\b(AED|USD|SAR|EUR|GBP|dirhams?|dollars?|us\s*dollars?|uae\s*dirhams?|saudi\s*riyals?)\b"
)
_CURRENCY_ALIASES = {
    "aed": "AED",
    "dirham": "AED",
    "dirhams": "AED",
    "uae dirham": "AED",
    "uae dirhams": "AED",
    "usd": "USD",
    "dollar": "USD",
    "dollars": "USD",
    "us dollar": "USD",
    "us dollars": "USD",
    "sar": "SAR",
    "saudi riyal": "SAR",
    "saudi riyals": "SAR",
    "eur": "EUR",
    "gbp": "GBP",
}


def extract_currency_code(text: str) -> Optional[str]:
    """Pull AED/USD/… from wording like 'change currency to USD' or 'update it to USD'."""
    blob = text or ""
    cur = r"(AED|USD|SAR|EUR|GBP|dirhams?|dollars?|us\s*dollars?|uae\s*dirhams?|saudi\s*riyals?)"

    def _code(raw: str) -> str:
        key = re.sub(r"\s+", " ", (raw or "").strip().lower())
        return _CURRENCY_ALIASES.get(key) or key.upper()

    # Prefer explicit target: "to USD" / "into dollars" (not "currently in AED").
    m = re.search(rf"(?i)\b(?:to|into|as)\s+{cur}\b", blob)
    if m:
        return _code(m.group(1))
    m = re.search(
        rf"(?i)\b(?:chang\w*|switch\w*|updat\w*|convert\w*|set)\b.{{0,48}}\b(?:to|into|as)\s+{cur}\b",
        blob,
    )
    if m:
        return _code(m.group(1))
    # Several codes in one sentence (AED … USD) → take the last as the target.
    hits = list(_CURRENCY_WORD.finditer(blob))
    if len(hits) >= 2:
        return _code(hits[-1].group(1))
    if len(hits) == 1:
        return _code(hits[0].group(1))
    return None


def extract_deal_status(text: str) -> Optional[str]:
    m = re.search(r"(?i)\b(?:deal\s+status|status)\s+(?:to\s+|as\s+)?(hot|warm|low|cold)\b", text or "")
    if m:
        return m.group(1).lower()
    m = re.search(r"(?i)\b(?:make|set|mark)\s+(?:the\s+)?(?:deal\s+)?(hot|warm|low|cold)\b", text or "")
    if m:
        return m.group(1).lower()
    m = re.search(r"(?i)\b(hot|warm|low|cold)\b", text or "")
    return m.group(1).lower() if m else None


def extract_bor_enabled(text: str) -> Optional[bool]:
    blob = text or ""
    if re.search(
        r"(?i)\b((enable|turn\s+on|switch\s+on)\b.{0,24}\bbor\b|\bbor\b.{0,24}\b(on|enable[d]?)\b)",
        blob,
    ):
        return True
    if re.search(
        r"(?i)\b((disable|turn\s+off|switch\s+off)\b.{0,24}\bbor\b|\bbor\b.{0,24}\b(off|disable[d]?)\b)",
        blob,
    ):
        return False
    return None


def extract_percent_for(text: str, kind: str) -> Optional[float]:
    """kind = discount | raise — e.g. 'apply a 10% discount' / '7% raise'."""
    blob = text or ""
    m = re.search(rf"(?i)(\d+(?:\.\d+)?)\s*%?\s*{kind}\b", blob)
    if not m:
        m = re.search(rf"(?i)\b{kind}\b.{{0,24}}(\d+(?:\.\d+)?)\s*%?", blob)
    if not m:
        return None
    try:
        return float(m.group(1))
    except (TypeError, ValueError):
        return None


def extract_matching_premium(text: str) -> Optional[str]:
    m = re.search(
        r"(?i)\bmatching\s+premium\b(?:\s+of|\s+to|\s*[:=])?\s*([\d,]+(?:\.\d+)?)",
        text or "",
    )
    if not m:
        m = re.search(r"(?i)\btarget\s+premium\b(?:\s+of|\s+to|\s*[:=])?\s*([\d,]+(?:\.\d+)?)", text or "")
    return m.group(1).replace(",", "") if m else None


def extract_note_text(text: str) -> Optional[str]:
    m = re.search(
        r"(?i)\b(?:add\s+a?\s*note|leave\s+a?\s*note|note)\s*[:\-]\s*(.+)$",
        (text or "").strip(),
    )
    if m:
        return m.group(1).strip()[:2000] or None
    m = re.search(r"(?i)\b(?:add|leave)\s+a?\s*note\s+(?:saying\s+|that\s+)?(.+)$", (text or "").strip())
    return m.group(1).strip()[:2000] if m else None


def extract_lost_reason(text: str) -> Optional[str]:
    m = re.search(
        r"(?i)\b(?:lost|mark(?:ed)?\s+as\s+lost)\b[,:\s]+(?:because\s+|reason\s+)?(.+)$",
        (text or "").strip(),
    )
    if not m:
        return None
    reason = m.group(1).strip()
    # Drop leading filler
    reason = re.sub(r"(?i)^(the\s+)?(client\s+)?", "", reason).strip()
    return reason[:500] or None


def coerce_plan_category_id(value: Any) -> Optional[int]:
    """Normalize plan category slot to portal id (A→1, B→2, C→3)."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    letter = text.upper()
    # "Category A" / "cat B" / bare "A"
    m = re.match(r"(?i)^(?:category|cat|plan\s*cat(?:egory)?)?\s*([A-Za-z])$", letter)
    if m:
        letter = m.group(1).upper()
    elif len(letter) == 1:
        pass
    else:
        # Anything else ("a standard plan", "Category Alpha") is not a category: never guess a lone letter.
        letter = ""
    if len(letter) == 1 and "A" <= letter <= "Z":
        return ord(letter) - ord("A") + 1
    return None


def extract_plan_category(text: str) -> Optional[int]:
    m = re.search(r"(?i)\bcategor(?:y|ies)\s*([abc]|\d+)\b", text or "")
    if not m:
        m = re.search(r"(?i)\b(?:cat|plan\s*cat(?:egory)?)\s*([abc]|\d+)\b", text or "")
    if not m:
        return None
    return coerce_plan_category_id(m.group(1))


def enrich_action_slots(action_id: Optional[str], text: str, slots: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Fill required slots from plain English before Ask Max asks clarifying questions.

    This is the main guard against “user already said USD / hot / 10% discount” then getting
    “please confirm the currency id” loops.
    """
    out = dict(slots or {})
    blob = text or ""
    aid = (action_id or "").strip()

    mentions = extract_case_mentions(blob)
    if mentions and not out.get("case_ref_or_portal_id"):
        out["case_ref_or_portal_id"] = mentions[0]

    if not out.get("currency_id"):
        code = extract_currency_code(blob)
        if code:
            out["currency_id"] = code

    coerced = coerce_plan_category_id(out.get("plan_category_id"))
    if coerced is not None:
        out["plan_category_id"] = coerced
    elif not out.get("plan_category_id"):
        cat = extract_plan_category(blob)
        if cat is not None:
            out["plan_category_id"] = cat

    if aid == "change_currency" and not out.get("currency_id"):
        code = extract_currency_code(blob)
        if code:
            out["currency_id"] = code

    if aid == "set_case_status" and not out.get("status"):
        st = extract_deal_status(blob)
        if st:
            out["status"] = st

    if aid == "change_bor" and out.get("bor_enabled") in (None, ""):
        bor = extract_bor_enabled(blob)
        if bor is not None:
            out["bor_enabled"] = bor

    if aid == "apply_discount" and out.get("discount") in (None, ""):
        pct = extract_percent_for(blob, "discount")
        if pct is not None:
            out["discount"] = pct

    if aid == "apply_raise" and out.get("raise") in (None, ""):
        pct = extract_percent_for(blob, "raise")
        if pct is not None:
            out["raise"] = pct

    if aid in ("apply_matching_premium", "calculate_matching_premium") and out.get("matching_premium") in (None, ""):
        prem = extract_matching_premium(blob)
        if prem:
            out["matching_premium"] = prem

    if aid == "add_case_note" and not out.get("note_text"):
        note = extract_note_text(blob)
        if note:
            out["note_text"] = note

    if aid == "mark_as_lost" and not out.get("lost_reason"):
        reason = extract_lost_reason(blob)
        if reason:
            out["lost_reason"] = reason

    if aid == "assign_broker_agent":
        if not out.get("broker_name"):
            m = re.search(
                r"(?i)\b(?:broker|assign(?:\s+to)?)\s+(?:broker\s+|company\s+)?([A-Za-z][A-Za-z0-9 &.'-]{1,60})",
                blob,
            )
            if m:
                name = m.group(1).strip().rstrip(".,")
                if name.lower() not in {"this", "the", "case", "agent", "to"}:
                    out["broker_name"] = name
        if not out.get("agent_name"):
            m = re.search(r"(?i)\bagent\s+(?:to\s+)?([A-Za-z][A-Za-z0-9 .'-]{1,40})", blob)
            if m:
                out["agent_name"] = m.group(1).strip().rstrip(".,")

    return out


def slots_from_text_hints(text: str, prior: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return enrich_action_slots(None, text, prior)


# Plain-language names for slot fields, shown to people in the review queue and in summaries.
# Keep in sync with SLOT_FIELD_LABELS in src/modules/intake-agent/portalActionDetails.ts.
FIELD_LABELS = {
    "discount": "Discount",
    "raise": "Raise",
    "loading": "Loadings",
    "variation_names": "Plan variations",
    "member": "Member",
    "members": "Members",
    "member_names": "Members",
    "note_text": "Note",
    "note_id": "Note number",
    "remarks": "Underwriting remarks",
    "claim_info": "Claim details",
    "policy_start_date": "Policy start date",
    "issuance_date": "Issuance date",
    "percentage": "Renewal % change",
    "plan_id": "Plan",
    "plan_category_id": "Plan category",
    "broker_name": "Broker",
    "agent_name": "Agent",
    "matching_premium": "Target premium",
    "status": "New status",
    "lost_reason": "Reason lost",
    "currency_id": "Currency",
    "bor_enabled": "BOR enabled",
    "product_id": "Product",
    "case_fields": "Fields to change",
    "detail_fields": "Fields",
    "custom_variation": "Custom variation",
    "case_first_version_id": "First version",
    "case_second_version_id": "Second version",
    "attach_to_case_ref": "Attach to case",
    "uw_reference": "UW reference",
    "document_id": "Document id",
    "tob_payload": "TOB content",
    "file_path": "Upload file",
    "file_paths": "Upload files",
    "view_type": "Member view",
    "compliance_preview_members": "Members to preview",
    "document_title": "Document title",
    "document_category_id": "Document category",
    "member_responses": "UW member responses",
    "matching_plans": "Matching plans",
}
LOADING_LABELS = {"maxMedical": "MaxHealth", "broker": "Broker", "tpa": "TPA", "dic": "DIC"}
MEMBER_LABELS = {"dob": "Date of birth", "relation": "Relation", "gender": "Gender"}


def humanize_key(key: str) -> str:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(key)).replace("_", " ").strip()
    return text[:1].upper() + text[1:] if text else str(key)


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def format_slot_value(key: str, value: Any) -> Optional[str]:
    """Render a slot value for people: 'Yes' not True, 'Broker 20%' not {'broker': 20}, no Python reprs."""
    if _is_empty(value):
        return None
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        return f"{value:g}"
    if isinstance(value, (int, str)):
        text = str(value).strip()
        return text or None
    if isinstance(value, list):
        parts = [format_slot_value(key, item) for item in value]
        return ", ".join(p for p in parts if p) or None
    if isinstance(value, dict):
        if key == "loading":
            parts = [f"{LOADING_LABELS.get(k, humanize_key(k))} {format_slot_value(k, v)}%" for k, v in value.items() if not _is_empty(v)]
            return " · ".join(parts) or None
        if "name" in value or "full_name" in value:
            name = str(value.get("name") or value.get("full_name") or "").strip()
            extras = [f"{label}: {format_slot_value(k, value[k])}" for k, label in MEMBER_LABELS.items() if not _is_empty(value.get(k))]
            return " · ".join(p for p in [name, *extras] if p) or None
        parts = [f"{humanize_key(k)}: {format_slot_value(k, v)}" for k, v in value.items() if format_slot_value(k, v)]
        return "; ".join(parts) or None
    return str(value)


def describe_slots(slots: Dict[str, Any]) -> List[Tuple[str, str]]:
    """(label, value) rows for the slots a person should see. The case reference is shown separately."""
    rows: List[Tuple[str, str]] = []
    for key, value in (slots or {}).items():
        if key == "case_ref_or_portal_id":
            continue
        text = format_slot_value(key, value)
        if text:
            rows.append((FIELD_LABELS.get(key) or humanize_key(key), text))
    return rows


def summarize_planned_call(action_id: str, slots: Dict[str, Any], resolved: Dict[str, Any]) -> str:
    case_label = resolved.get("display_id") or slots.get("case_ref_or_portal_id") or "the case"
    action = ACTIONS.get(action_id)
    label = action.label if action else humanize_key(action_id)
    detail = "; ".join(f"{label_text}: {value}" for label_text, value in describe_slots(slots))
    head = f"Will run “{label}” on {case_label}"
    return f"{head} ({detail})." if detail else f"{head}."
