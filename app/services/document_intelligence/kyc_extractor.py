"""
KYC (Know Your Customer) form extraction.

Fillable MaxHealth KYC PDFs store selections as AcroForm checkboxes. OCR/text alone
sees empty ballot boxes (☐) for both Male and Female — the real selection is the
widget appearance state ``/AS``. This extractor reads checkboxes + text fields first,
then fills remaining blanks from OCR/LLM.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from app.services.document_intelligence.census_extractor import normalize_gender
from app.services.document_intelligence.pdf_form import checked_option, read_pdf_form

_KYC_FIELD_KEYS = (
    "application_type",
    "full_name",
    "date_of_birth",
    "nationality",
    "gender",
    "mobile",
    "email",
    "residential_status",
    "uae_address",
    "occupation_visa_type",
    "employer_name_address",
    "job_title",
    "monthly_income_band",
    "id_type",
    "id_number",
    "id_expiry",
    "id_place_of_issue",
    "payer_name",
    "payer_relationship",
    "pep_declaration",
)

_TEXT_LABEL_MAP = {
    "full name": "full_name",
    "date of birth": "date_of_birth",
    "nationality": "nationality",
    "mobile": "mobile",
    "email": "email",
    "address in uae": "uae_address",
    "employer": "employer_name_address",
    "job title": "job_title",
    "occupation": "occupation_visa_type",
}


def _applicant_checkboxes(checkboxes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Page-0 option boxes with short labels (skip long declaration sentences)."""
    out = []
    for c in checkboxes:
        if c.get("page", 0) != 0:
            continue
        label = (c.get("label") or "").strip()
        if not label or len(label) > 55:
            continue
        out.append(c)
    return out


def _from_form(path: str) -> Dict[str, Any]:
    form = read_pdf_form(path)
    fields: Dict[str, Any] = {}
    sources: Dict[str, str] = {}
    checkboxes = form.get("checkboxes") or []
    applicant = _applicant_checkboxes(checkboxes)

    gender = checked_option(applicant, ["Female", "Male"])
    if gender:
        fields["gender"] = normalize_gender(gender)
        sources["gender"] = "acroform_checkbox"

    app_type = checked_option(applicant, ["New", "Renew", "Renewal"])
    if app_type:
        fields["application_type"] = "renewal" if app_type.lower().startswith("renew") else "new"
        sources["application_type"] = "acroform_checkbox"

    residential = checked_option(
        applicant,
        ["UAE National", "UAE Resident", "UAE Non-resident"],
    )
    if residential:
        fields["residential_status"] = residential
        sources["residential_status"] = "acroform_checkbox"

    occupation = checked_option(
        applicant,
        [
            "Salaried [Private Sector]",
            "Salaried",
            "Freelancer",
            "Business Partner/Owner",
            "Business Partner",
            "Other",
        ],
    )
    if occupation:
        fields["occupation_visa_type"] = occupation
        sources["occupation_visa_type"] = "acroform_checkbox"

    income = checked_option(applicant, ["Below AED 15,000", "Above AED 15,000"])
    if income:
        fields["monthly_income_band"] = (
            "above_15000" if "above" in income.lower() else "below_15000"
        )
        sources["monthly_income_band"] = "acroform_checkbox"

    id_type = checked_option(applicant, ["Emirates ID", "Passport", "GCC ID"])
    if id_type:
        low = id_type.lower()
        if "emirates" in low:
            fields["id_type"] = "emirates_id"
        elif "gcc" in low:
            fields["id_type"] = "gcc_id"
        else:
            fields["id_type"] = "passport"
        sources["id_type"] = "acroform_checkbox"

    # PEP Yes/No on page 1 typically; keep short Yes/No labels only
    pep_boxes = [
        c
        for c in checkboxes
        if c.get("checked") and (c.get("label") or "").strip().lower() in ("yes", "no")
    ]
    if len(pep_boxes) == 1:
        fields["pep_declaration"] = pep_boxes[0]["label"].strip().lower()
        sources["pep_declaration"] = "acroform_checkbox"

    for tf in form.get("text_fields") or []:
        value = (tf.get("value") or "").strip()
        if not value:
            continue
        label = (tf.get("label") or "").lower()
        mapped = None
        for needle, key in _TEXT_LABEL_MAP.items():
            if needle in label:
                mapped = key
                break
        if not mapped:
            # Heuristic by position/name for MaxHealth KYC widgets
            name = (tf.get("name") or "").lower()
            if name == "text2":
                mapped = "full_name"
            elif name == "text8":
                mapped = "employer_name_address"
            elif name == "text9":
                mapped = "job_title"
        if mapped and mapped not in fields:
            fields[mapped] = value
            sources[mapped] = "acroform_text"

    return {
        "fields": fields,
        "sources": sources,
        "form": form,
        "checked_labels": form.get("checked_labels") or [],
    }


def _llm_fill(text: str, known: Dict[str, Any], checked_labels: List[str]) -> Dict[str, Any]:
    from app.agents.llm import complete_json, truncate

    known_lines = "\n".join(f"- {k}: {v}" for k, v in known.items() if v is not None)
    checked = ", ".join(checked_labels) if checked_labels else "(none detected from form widgets)"
    system = (
        "You extract filled fields from a UAE MaxHealth / Dubai Insurance Know Your Customer (KYC) "
        "form for an individual. Return JSON only with these keys (use null when blank/unknown):\n"
        "{"
        '"application_type": "new|renewal|null",'
        '"full_name": string|null,'
        '"date_of_birth": string|null,'
        '"nationality": string|null,'
        '"gender": "Male|Female|null",'
        '"mobile": string|null,'
        '"email": string|null,'
        '"residential_status": string|null,'
        '"uae_address": string|null,'
        '"occupation_visa_type": string|null,'
        '"employer_name_address": string|null,'
        '"job_title": string|null,'
        '"monthly_income_band": "below_15000|above_15000|null",'
        '"id_type": "emirates_id|passport|gcc_id|null",'
        '"id_number": string|null,'
        '"id_expiry": string|null,'
        '"id_place_of_issue": string|null,'
        '"payer_name": string|null,'
        '"payer_relationship": string|null,'
        '"pep_declaration": "yes|no|null",'
        '"confidence": number'
        "}\n"
        "IMPORTANT: Checkbox selections already resolved from the PDF form widgets are listed below. "
        "Treat those as ground truth — do not override them. "
        "OCR text often shows empty ☐ for both options even when one is checked; ignore empty ballot boxes.\n"
        f"Already known from form widgets:\n{known_lines or '(none)'}\n"
        f"Checked option labels from form: {checked}\n"
        "Only fill keys that are still null. Do not invent values."
    )
    return complete_json(system, truncate(text or "", 24000), temperature=0.0) or {}


def extract_kyc(path: str, text: Optional[str] = None, max_chars: int = 60000) -> Dict[str, Any]:
    """
    Extract KYC fields from a PDF (or other) path.

    Returns:
      {
        "fields": {key: value|null},
        "sources": {key: "acroform_checkbox"|"acroform_text"|"llm"},
        "checked_labels": [...],
        "overall_confidence": float,
        "method": str,
      }
    """
    form_part = _from_form(path)
    fields: Dict[str, Any] = {k: None for k in _KYC_FIELD_KEYS}
    sources: Dict[str, str] = {}
    fields.update(form_part["fields"])
    sources.update(form_part["sources"])

    if text is None:
        try:
            from app.services.document_intelligence.text import extract_text

            text = extract_text(path, max_chars=max_chars)
        except Exception:
            text = ""

    missing = [k for k in _KYC_FIELD_KEYS if fields.get(k) is None]
    method = "acroform"
    if missing and (text or "").strip():
        try:
            llm = _llm_fill(text, {k: fields[k] for k in _KYC_FIELD_KEYS if fields.get(k) is not None}, form_part["checked_labels"])
            method = "acroform+llm" if form_part["fields"] else "llm"
            for key in _KYC_FIELD_KEYS:
                if fields.get(key) is not None:
                    continue
                val = llm.get(key)
                if val is None or val == "":
                    continue
                if key == "gender":
                    val = normalize_gender(val)
                fields[key] = val
                sources[key] = "llm"
            if isinstance(llm.get("confidence"), (int, float)):
                llm_conf = float(llm["confidence"])
            else:
                llm_conf = 0.6
        except Exception as exc:
            print(f"DEBUG: KYC LLM fill failed for {path}: {exc}")
            llm_conf = 0.0
            method = "acroform" if form_part["fields"] else "empty"
    else:
        llm_conf = 0.0
        if not form_part["fields"]:
            method = "empty"

    # Confidence: form-backed fields are high; blend with LLM for the rest
    form_keys = [k for k, s in sources.items() if s.startswith("acroform")]
    filled = [k for k, v in fields.items() if v is not None]
    if not filled:
        overall = 0.2
    else:
        form_weight = len(form_keys) / max(len(filled), 1)
        overall = min(0.98, 0.55 * form_weight + 0.35 + 0.25 * llm_conf)

    return {
        "fields": fields,
        "sources": sources,
        "checked_labels": form_part["checked_labels"],
        "overall_confidence": round(overall, 3),
        "method": method,
    }


def text_suggests_kyc(text: str) -> bool:
    if not text:
        return False
    return bool(
        re.search(r"know\s*your\s*customer|\bkyc\b|applicant\s*details.*gender", text[:8000], re.I)
    )
