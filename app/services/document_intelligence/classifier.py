"""
Attachment classification: census / MAF / medical report / other.

Order: the type declared by the channel (portal upload slot), then cheap filename/header checks,
then the existing DocumentVerificationService detector, then a short LLM call on the first pages.
"""
import re
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from app.agents.models import DocType
from app.services.document_intelligence.text import SPREADSHEET_EXTS

_FILENAME_HINTS = [
    (DocType.COVER_SHEET, re.compile(r"\b(cover[\s_-]*sheet|coverage[\s_-]*details|client[\s_-]*coverage)\b", re.I)),
    # Confirmation documents first: "signed_tob.pdf" must not be read as a plain TOB.
    (
        DocType.SIGNED_TOB,
        re.compile(r"\b(?:(?:signed|stamped|accepted)[\s_-]*(?:and[\s_-]*|&[\s_-]*)?(?:stamped[\s_-]*)?(?:tob|table[\s_-]*of[\s_-]*benefits)"
                   r"|(?:tob|table[\s_-]*of[\s_-]*benefits)[\s_-]*(?:signed|stamped|accepted))\b", re.I),
    ),
    (
        DocType.SIGNED_QUOTE,
        re.compile(r"\b(?:(?:signed|stamped|accepted)[\s_-]*(?:and[\s_-]*|&[\s_-]*)?(?:stamped[\s_-]*)?(?:quote|quotation|offer(?:[\s_-]*letter)?)"
                   r"|(?:quote|quotation|offer(?:[\s_-]*letter)?)[\s_-]*(?:signed|stamped|accepted))\b", re.I),
    ),
    (DocType.TRADE_LICENSE, re.compile(r"\b(trade[\s_-]*licen[cs]e|commercial[\s_-]*licen[cs]e|business[\s_-]*licen[cs]e)\b", re.I)),
    (DocType.ESTABLISHMENT_CARD, re.compile(r"\b(establishment[\s_-]*card|est[\s_-]*card|e[\s_-]*card)\b", re.I)),
    (DocType.VAT_CERTIFICATE, re.compile(r"\b(vat(?:[\s_-]*(?:registration|certificate|reg))?|tax[\s_-]*registration)\b", re.I)),
    (DocType.KYC, re.compile(r"\b(kyc|know[\s_-]*your[\s_-]*customer)\b", re.I)),
    (DocType.MAF, re.compile(r"\b(maf|medical[\s_-]*application|application[\s_-]*form|health[\s_-]*declaration)\b", re.I)),
    (DocType.CENSUS, re.compile(r"\b(census|member[\s_-]*list|employee[\s_-]*list|members|mol[\s_-]*list)\b", re.I)),
    (
        DocType.TOB,
        re.compile(r"\b(tob|table[\s_-]*of[\s_-]*benefits|benefit[\s_-]*schedule|benefits[\s_-]*schedule)\b", re.I),
    ),
    (
        DocType.MEDICAL_REPORT,
        re.compile(r"\b(report|lab|laborator|blood|test[\s_-]*result|discharge|prescription|ecg|x-?ray|mri|scan)\b", re.I),
    ),
]

_KYC_TEXT_RE = re.compile(r"know\s*your\s*customer|\bkyc\b\s*form|applicant\s*details", re.I)

# Company documents the Confirm form asks for (Group cases); matched on their own wording.
_TRADE_TEXT_RE = re.compile(
    r"trade\s*licen[cs]e|commercial\s*licen[cs]e|department\s*of\s*(?:economic\s*development|commerce)|"
    r"licen[cs]e\s*(?:no|number)\b.*(?:legal\s*form|activit)",
    re.I | re.S,
)
_ESTABLISHMENT_TEXT_RE = re.compile(r"establishment\s*card|ministry\s*of\s*(?:human\s*resources|labou?r)[\s\S]{0,200}establishment", re.I)
_VAT_TEXT_RE = re.compile(r"tax\s*registration\s*(?:number|certificate)|federal\s*tax\s*authority|\bTRN\b|vat\s*registration", re.I)
_OFFER_TEXT_RE = re.compile(r"(?:quotation|offer\s*letter|proposal)[\s\S]{0,600}(?:premium|plan|member)", re.I)

_TOB_TEXT_RE = re.compile(
    r"table\s*of\s*benefits|\btob\b|benefit\s*schedule|annual\s*limit|co-?insurance|network\s*(list|access)",
    re.I,
)

_DETECTOR_MAP = {
    "Medical Application Form": DocType.MAF,
    "Census List": DocType.CENSUS,
    "MOL list / Employee list": DocType.CENSUS,
}

_DECLARED_MAP = {
    "maf": DocType.MAF,
    "medical application form": DocType.MAF,
    "cover_sheet": DocType.COVER_SHEET,
    "cover sheet": DocType.COVER_SHEET,
    "census": DocType.CENSUS,
    "census list": DocType.CENSUS,
    "tob": DocType.TOB,
    "table of benefits": DocType.TOB,
    "table_of_benefits": DocType.TOB,
    "medical_report": DocType.MEDICAL_REPORT,
    "medical report": DocType.MEDICAL_REPORT,
    "kyc": DocType.KYC,
    "kyc form": DocType.KYC,
    "know your customer": DocType.KYC,
}

_CENSUS_HEADER_RE = re.compile(r"(date\s*of\s*birth|\bdob\b|d\.o\.b|birth\s*date)", re.I)
_NAME_HEADER_RE = re.compile(r"\bname\b", re.I)


def _from_filename(filename: str) -> Optional[str]:
    stem = Path(filename).stem.replace("_", " ")
    for doc_type, pattern in _FILENAME_HINTS:
        if pattern.search(stem):
            return doc_type
    return None


def _spreadsheet_looks_like_census(path: str) -> bool:
    try:
        import pandas as pd

        if path.lower().endswith(".csv"):
            frames = {"csv": pd.read_csv(path, header=None, dtype=str, nrows=20)}
        else:
            frames = pd.read_excel(path, sheet_name=None, header=None, dtype=str, nrows=20)
        for frame in frames.values():
            for _, row in frame.fillna("").iterrows():
                joined = " ".join(row.astype(str))
                if _CENSUS_HEADER_RE.search(joined) and _NAME_HEADER_RE.search(joined):
                    return True
    except Exception as exc:
        print(f"DEBUG: census header check failed for {path}: {exc}")
    return False


def _llm_classify(text: str, expect: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    from app.agents.llm import complete_json, truncate

    system = (
        "You classify documents received by a UAE health insurance broker for individual medical underwriting. "
        "Answer with JSON: {\"doc_type\": one of [\"cover_sheet\", \"census\", \"maf\", \"tob\", \"medical_report\", \"id_document\", \"kyc\", \"other\"], "
        "\"confidence\": number 0-1, \"reason\": short text}. "
        "(doc_type may also be one of \"signed_quote\", \"signed_tob\", \"trade_license\", \"establishment_card\", \"vat_certificate\".) "
        "cover_sheet = broker cover sheet or client coverage details (policy start date, plan, members to insure). "
        "census = list of members to insure (names, dates of birth). "
        "maf = Medical Application Form / health declaration questionnaire filled by the applicant. "
        "tob = Table of Benefits / benefit schedule / policy benefits summary (annual limits, co-insurance, networks). "
        "medical_report = lab results, doctor reports, discharge summaries, prescriptions, test results. "
        "kyc = Know Your Customer form (applicant details, gender checkboxes, residential status, PEP declaration). "
        "id_document = passport, Emirates ID card, residence visa / permit of a person (not a KYC form). "
        "signed_quote = a MaxHealth quotation / offer letter (premiums, plan, members) that the client signed or stamped. "
        "signed_tob = a Table of Benefits signed or stamped by the client. "
        "trade_license = company trade / commercial licence. establishment_card = labour establishment card. "
        "vat_certificate = VAT / tax registration certificate. "
        "other = anything else, including a Broker of Record letter (bank letters, unrelated documents)."
    )
    if expect:
        system += (
            " The broker was asked for these document types for this case, so prefer them when the content fits: "
            + ", ".join(expect) + "."
        )
    data = complete_json(system, truncate(text, 6000))
    doc_type = data.get("doc_type")
    if doc_type not in (
        DocType.COVER_SHEET,
        DocType.CENSUS,
        DocType.MAF,
        DocType.TOB,
        DocType.MEDICAL_REPORT,
        DocType.ID_DOCUMENT,
        DocType.KYC,
        *DocType.CONFIRMATION_TYPES,
        DocType.OTHER,
    ):
        doc_type = DocType.OTHER
    return {"doc_type": doc_type, "confidence": float(data.get("confidence") or 0.5), "method": "llm", "reason": data.get("reason")}


def classify_attachment(
    path: str,
    filename: str,
    declared_type: Optional[str] = None,
    text: Optional[str] = None,
    expect: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Return {"doc_type", "confidence" (0-1), "method", "reason"}.

    expect: document types the broker was asked for on this case right now (confirmation documents); used to
    steer the model and to read a PDF with the expected wording as that type.
    """
    if declared_type:
        mapped = _DECLARED_MAP.get(declared_type.strip().lower())
        if mapped:
            return {"doc_type": mapped, "confidence": 1.0, "method": "declared", "reason": f"declared as {declared_type}"}

    ext = Path(filename or path).suffix.lower()
    hint = _from_filename(filename or path)

    from app.agents.intake.id_extractor import filename_suggests_id, identity_is_useful, text_suggests_id

    if ext not in SPREADSHEET_EXTS and filename_suggests_id(filename or path):
        return {"doc_type": DocType.ID_DOCUMENT, "confidence": 0.85, "method": "filename", "reason": "filename suggests passport / ID"}

    if hint == DocType.COVER_SHEET:
        return {"doc_type": DocType.COVER_SHEET, "confidence": 0.95, "method": "filename", "reason": "filename names a cover sheet"}

    from app.services.document_intelligence.cover_sheet import looks_like_broker_of_record

    if looks_like_broker_of_record(filename or path, text or ""):
        return {"doc_type": DocType.OTHER, "confidence": 0.95, "method": "filename" if looks_like_broker_of_record(filename or path) else "text", "reason": "broker of record letter"}

    if hint == DocType.MEDICAL_REPORT:
        return {"doc_type": DocType.MEDICAL_REPORT, "confidence": 0.9, "method": "filename", "reason": "filename names a medical report"}

    if ext not in SPREADSHEET_EXTS and hint in DocType.CONFIRMATION_TYPES:
        return {"doc_type": hint, "confidence": 0.85, "method": "filename", "reason": f"filename names a {hint.replace('_', ' ')}"}

    if ext in SPREADSHEET_EXTS:
        if _spreadsheet_looks_like_census(path):
            return {"doc_type": DocType.CENSUS, "confidence": 0.95, "method": "header", "reason": "name + date of birth columns"}
        if hint == DocType.CENSUS:
            return {"doc_type": DocType.CENSUS, "confidence": 0.7, "method": "filename", "reason": "filename"}
        return {"doc_type": DocType.OTHER, "confidence": 0.6, "method": "header", "reason": "spreadsheet without member columns"}

    # For documents a filename hint alone is not trusted (brokers name files loosely); it only
    # raises confidence when the content agrees, or is the last resort when nothing is readable.
    if ext == ".pdf":
        try:
            from app.services.document_verification_service import DocumentVerificationService

            detected = DocumentVerificationService().detect_document_type(path, "Document verification", filename)
            sub_category = detected.get("detected_sub_category") or ""
            confidence = float(detected.get("confidence") or 0) / 100.0
            mapped = _DETECTOR_MAP.get(sub_category)
            if mapped and confidence >= 0.6:
                return {"doc_type": mapped, "confidence": confidence, "method": "document_verification", "reason": detected.get("reasoning")}
        except Exception as exc:
            print(f"DEBUG: document verification detector failed for {filename}: {exc}")

    if text is None:
        try:
            from app.services.document_intelligence.text import extract_text

            text = extract_text(path, max_chars=8000)
        except Exception as exc:
            print(f"DEBUG: text extraction failed for {filename}: {exc}")
            text = ""

    if text and _KYC_TEXT_RE.search(text[:5000]) and (
        hint == DocType.KYC
        or re.search(r"know\s*your\s*customer|\bgender\b.*\bmale\b|\bapplicant\s*details\b", text[:4000], re.I)
    ):
        return {"doc_type": DocType.KYC, "confidence": 0.92, "method": "text", "reason": "KYC / Know Your Customer wording"}

    if hint == DocType.KYC:
        return {"doc_type": DocType.KYC, "confidence": 0.85, "method": "filename", "reason": "filename suggests KYC"}

    from app.services.document_intelligence.cover_sheet import looks_like_cover_sheet

    if text and looks_like_cover_sheet(filename or path, text):
        return {"doc_type": DocType.COVER_SHEET, "confidence": 0.93, "method": "text", "reason": "cover sheet / client coverage details"}

    if text and text.strip():
        head = text[:5000]
        for pattern, doc_type, why in (
            (_ESTABLISHMENT_TEXT_RE, DocType.ESTABLISHMENT_CARD, "establishment card wording"),
            (_VAT_TEXT_RE, DocType.VAT_CERTIFICATE, "VAT / tax registration wording"),
            (_TRADE_TEXT_RE, DocType.TRADE_LICENSE, "trade licence wording"),
        ):
            if pattern.search(head) and not _TOB_TEXT_RE.search(head):
                return {"doc_type": doc_type, "confidence": 0.88, "method": "text", "reason": why}
        # A MaxHealth quotation coming back while we wait for the signed copy.
        if expect and DocType.SIGNED_QUOTE in expect and _OFFER_TEXT_RE.search(head) and not _TOB_TEXT_RE.search(head[:1500]):
            return {"doc_type": DocType.SIGNED_QUOTE, "confidence": 0.8, "method": "text+expected", "reason": "quotation wording while the signed quote is expected"}

    if text and text_suggests_id(text) and hint not in (DocType.MAF, DocType.CENSUS, DocType.TOB, DocType.KYC):
        return {"doc_type": DocType.ID_DOCUMENT, "confidence": 0.85, "method": "text", "reason": "passport / Emirates ID wording"}

    if ext in (".png", ".jpg", ".jpeg", ".tif", ".tiff") and not (text and text.strip()) and not hint:
        # A photo with no readable text (phone picture of an ID): let the vision model decide.
        try:
            from app.agents.intake.id_extractor import extract_identity

            if identity_is_useful(extract_identity(path, filename)):
                return {"doc_type": DocType.ID_DOCUMENT, "confidence": 0.8, "method": "vision", "reason": "photo of an identity document"}
        except Exception as exc:
            print(f"DEBUG: vision ID check failed for {filename}: {exc}")

    if text and text.strip() and _TOB_TEXT_RE.search(text[:4000]) and (hint == DocType.TOB or not hint):
        return {"doc_type": DocType.TOB, "confidence": 0.85, "method": "text", "reason": "TOB benefit wording in document"}

    if hint == DocType.TOB:
        return {"doc_type": DocType.TOB, "confidence": 0.8, "method": "filename", "reason": "filename suggests TOB"}

    if text and text.strip():
        try:
            result = _llm_classify(f"Filename: {filename}\n\n{text}", expect)
            if result.get("doc_type") == DocType.COVER_SHEET and looks_like_broker_of_record(filename or path, text):
                return {"doc_type": DocType.OTHER, "confidence": 0.95, "method": "text", "reason": "broker of record letter"}
            if hint and hint == result["doc_type"]:
                result["confidence"] = max(result["confidence"], 0.9)
            return result
        except Exception as exc:
            print(f"DEBUG: LLM classification failed for {filename}: {exc}")

    if hint:
        return {"doc_type": hint, "confidence": 0.6, "method": "filename", "reason": "filename only"}
    return {"doc_type": DocType.OTHER, "confidence": 0.3, "method": "fallback", "reason": "no readable content"}
