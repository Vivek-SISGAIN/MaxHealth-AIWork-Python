"""
MAF extraction: OCR/text -> LLM mapped onto the MAF template -> typed pre-fill with per-field
confidence. Derived values (BMI, age, which conditional sections apply) are computed in code,
never by the LLM, because the loading rules depend on them.
"""
import json
import re
from datetime import date
from typing import Any, Dict, List, Optional

from app.services.document_intelligence.census_extractor import normalize_gender, parse_dob
from app.services.document_intelligence.maf_schema import (
    DECLARATIONS,
    MAF_FIELDS,
    DeclarationAnswer,
    FieldValue,
    MafMemberPrefill,
    MafPrefill,
)

_FIELD_BY_PATH = {f["path"]: f for f in MAF_FIELDS}
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _to_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in ("yes", "y", "true", "1", "checked", "ticked", "x"):
        return True
    if text in ("no", "n", "false", "0", "unchecked", "none", "nil"):
        return False
    return None


def _to_number(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if value is None:
        return None
    match = _NUMBER_RE.search(str(value).replace(",", ""))
    return float(match.group()) if match else None


def _normalize_height_cm(value: Any) -> Optional[float]:
    number = _to_number(value)
    if number is None:
        return None
    raw = str(value).lower()
    if "ft" in raw or "'" in raw:
        feet_inches = _NUMBER_RE.findall(raw)
        feet = float(feet_inches[0]) if feet_inches else 0
        inches = float(feet_inches[1]) if len(feet_inches) > 1 else 0
        return round(feet * 30.48 + inches * 2.54, 1)
    if number < 3:  # metres
        return round(number * 100, 1)
    return number


def _normalize_weight_kg(value: Any) -> Optional[float]:
    number = _to_number(value)
    if number is None:
        return None
    if "lb" in str(value).lower():
        return round(number * 0.4536, 1)
    return number


def _coerce(path: str, value: Any) -> Any:
    if value is None or (isinstance(value, str) and value.strip() in ("", "-", "n/a", "N/A")):
        return None
    definition = _FIELD_BY_PATH.get(path, {})
    kind = definition.get("type")
    if path == "physical.height_cm":
        return _normalize_height_cm(value)
    if path == "physical.weight_kg":
        return _normalize_weight_kg(value)
    if path == "personal.gender":
        return normalize_gender(value)
    if kind == "date":
        parsed = parse_dob(value)
        return parsed.isoformat() if parsed else None
    if kind == "number":
        return _to_number(value)
    if kind == "boolean":
        return _to_bool(value)
    return str(value).strip()


def compute_bmi(height_cm: Optional[float], weight_kg: Optional[float]) -> Optional[float]:
    if not height_cm or not weight_kg:
        return None
    if not (50 <= height_cm <= 250 and 2 <= weight_kg <= 350):
        return None
    return round(weight_kg / ((height_cm / 100) ** 2), 1)


def _age(dob_iso: Optional[str], today: date) -> Optional[int]:
    if not dob_iso:
        return None
    dob = date.fromisoformat(dob_iso)
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def section_visibility(
    fields: Dict[str, FieldValue], today: date, any_declaration_yes: bool = False
) -> Dict[str, bool]:
    # Section D is application-level on the paper MAF and always shown.
    return {"maternity": True, "section_c": bool(any_declaration_yes)}


def build_prefill(raw: Dict[str, Any], threshold: float, today: Optional[date] = None) -> MafPrefill:
    """Turn the LLM's raw JSON into the typed pre-fill. Pure function (unit-tested)."""
    today = today or date.today()
    prefill = MafPrefill()
    confidences: List[float] = []

    for m_idx, raw_member in enumerate(raw.get("members") or []):
        if not isinstance(raw_member, dict):
            continue
        raw_fields = raw_member.get("fields") or {}
        member = MafMemberPrefill()

        for definition in MAF_FIELDS:
            path = definition["path"]
            item = raw_fields.get(path)
            if isinstance(item, dict):
                value, confidence = item.get("value"), item.get("confidence")
            else:
                value, confidence = item, None
            value = _coerce(path, value)
            confidence = float(confidence) if confidence is not None else (0.0 if value is None else 0.5)
            member.fields[path] = FieldValue(value=value, confidence=confidence)

        # Prefer composed full name when first/family were captured from the real form.
        first = (member.fields.get("personal.first_name") or FieldValue()).value
        family = (member.fields.get("personal.family_name") or FieldValue()).value
        full = (member.fields.get("personal.full_name") or FieldValue()).value
        if not full and (first or family):
            composed = " ".join(str(p).strip() for p in (first, family) if p).strip()
            if composed:
                member.fields["personal.full_name"] = FieldValue(value=composed, confidence=0.9)

        raw_declarations = {str(d.get("code") or "").upper(): d for d in raw_member.get("declarations") or [] if isinstance(d, dict)}
        # Accept legacy D01.. codes mapped onto B01.. when older extractions are re-processed.
        legacy = {f"D{str(i).zfill(2)}": f"B{str(i).zfill(2)}" for i in range(1, 18)}
        for old, new in legacy.items():
            if old in raw_declarations and new not in raw_declarations:
                raw_declarations[new] = raw_declarations[old]

        any_yes = False
        for question in DECLARATIONS:
            raw_answer = raw_declarations.get(question["code"], {})
            answer = _to_bool(raw_answer.get("answer"))
            confidence = float(raw_answer.get("confidence") or (0.0 if answer is None else 0.5))
            declaration = DeclarationAnswer(
                code=question["code"],
                question=question["question"],
                answer=answer,
                details=(raw_answer.get("details") or None),
                confidence=confidence,
            )
            if answer is None or confidence < threshold:
                declaration.needs_review = True
                prefill.low_confidence_fields.append(f"members[{m_idx}].declarations.{question['code']}")
            if answer is not None:
                confidences.append(confidence)
            if answer:
                any_yes = True
                prefill.any_declaration_yes = True
            member.declarations.append(declaration)

        member.sections = section_visibility(member.fields, today, any_declaration_yes=any_yes)

        for path, field in member.fields.items():
            definition = _FIELD_BY_PATH[path]
            applies = not definition.get("condition") or member.sections.get(definition["condition"], False)
            if not applies:
                continue
            if field.value is None:
                if definition.get("required"):
                    member.missing_required.append(path)
                    field.needs_review = True
                continue
            confidences.append(field.confidence)
            if field.confidence < threshold:
                field.needs_review = True
                prefill.low_confidence_fields.append(f"members[{m_idx}].{path}")

        height = (member.fields.get("physical.height_cm") or FieldValue()).value
        weight = (member.fields.get("physical.weight_kg") or FieldValue()).value
        member.bmi = compute_bmi(height, weight)

        prefill.members.append(member)

    prefill.overall_confidence = round(sum(confidences) / len(confidences), 3) if confidences else 0.0
    return prefill


def _prompt() -> str:
    fields = [{"path": f["path"], "label": f["label"], "type": f["type"], **({"options": f["options"]} if "options" in f else {})} for f in MAF_FIELDS]
    return (
        "You read filled Medical Application Forms (MAF) for UAE individual health insurance. "
        "The text comes from OCR and may contain tick boxes rendered as X, [X], (Yes) etc. "
        "Map the form onto this template. There may be one section per family member; return one entry per person.\n"
        f"FIELDS: {json.dumps(fields)}\n"
        f"DECLARATIONS: {json.dumps(DECLARATIONS)}\n"
        "Return JSON: {\"members\": [{\"fields\": {\"<path>\": {\"value\": ..., \"confidence\": 0-1}}, "
        "\"declarations\": [{\"code\": \"B01\", \"answer\": \"yes\"|\"no\"|null, \"details\": str|null, \"confidence\": 0-1}]}]}. "
        "Use declaration codes B01–B17 matching Section B questions 1–17 on the MaxHealth Individual MAF. "
        "If Section B has any Yes, fill Section C fields. Dates as YYYY-MM-DD (the form uses day-first). "
        "Use null and a low confidence when a value is missing, unreadable or ambiguous; never guess."
    )


def extract_maf(path: Optional[str], threshold: float, text: Optional[str] = None, max_chars: int = 24000) -> MafPrefill:
    from app.agents.llm import complete_json, truncate
    from app.services.document_intelligence.text import extract_text

    if text is None:
        if not path:
            return MafPrefill()
        text = extract_text(path)
    if not text.strip():
        return MafPrefill()
    raw = complete_json(_prompt(), truncate(text, max_chars))
    prefill = build_prefill(raw, threshold)
    if path:
        try:
            _apply_visual_signature(prefill, path)
        except Exception as exc:
            print(f"DEBUG: MAF signature check failed for {path}: {exc}")
    return prefill


_SIGNATURE_SYSTEM = (
    "You look at the declaration / signature page of a UAE Medical Application Form. Return JSON: "
    "{\"signed\": true|false, \"evidence\": short text, \"signer_name\": str|null, \"date\": \"YYYY-MM-DD\"|null}. "
    "signed is true only when a handwritten or drawn / electronic signature is actually visible in the applicant "
    "signature box (an empty box, a dotted line or the printed word 'Signature' does NOT count). signer_name = a "
    "readable name written or typed next to the signature, else null. date = the date written in the date box "
    "(day/month/year on UAE forms), else null. Never guess."
)


def _signature_pages(path: str) -> List[bytes]:
    """The page(s) carrying the applicant signature box (the last page when no text layer names it)."""
    import io

    from PIL import Image

    pages: List[Any] = []
    if path.lower().endswith(".pdf"):
        import fitz

        with fitz.open(path) as doc:
            hits = [i for i, page in enumerate(doc) if "signature" in (page.get_text() or "").lower()]
            for index in (hits[-2:] if hits else [len(doc) - 1]):
                pix = doc[index].get_pixmap(dpi=150)
                pages.append(Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB"))
    else:
        pages.append(Image.open(path).convert("RGB"))
    out: List[bytes] = []
    for image in pages:
        image.thumbnail((1700, 1700))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        out.append(buffer.getvalue())
    return out


def _apply_visual_signature(prefill: MafPrefill, path: str) -> None:
    """A drawn or scanned signature is a picture, so the text read never sees it: look at the signature page."""
    from app.agents.llm import complete_vision_json

    if not prefill.members or not any(p.startswith("signature.") for m in prefill.members for p in m.missing_required):
        return
    images = _signature_pages(path)
    if not images:
        return
    seen = complete_vision_json(_SIGNATURE_SYSTEM, "Is the applicant signature box signed?", images)
    if not _to_bool(seen.get("signed")):
        return
    signed_on = _coerce("signature.date", seen.get("date"))
    for member in prefill.members:
        name = (member.fields.get("personal.full_name") or FieldValue()).value
        found = {
            "signature.acknowledgement": True,
            "signature.applicant_name": str(seen.get("signer_name") or name or "signed").strip(),
        }
        if signed_on:
            found["signature.date"] = signed_on
        for field_path, value in found.items():
            current = member.fields.get(field_path)
            if current is None or current.value is None:
                member.fields[field_path] = FieldValue(value=value, confidence=0.85)
        member.missing_required = [p for p in member.missing_required if p not in found]


def extract_maf_from_text(text: str, threshold: float, max_chars: int = 24000) -> MafPrefill:
    """Map MAF answers typed into an email body (no PDF attachment) onto the same template."""
    return extract_maf(None, threshold, text=text, max_chars=max_chars)
