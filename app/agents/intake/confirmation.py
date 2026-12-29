"""
Confirm-case automation: Emailed -> documents collected and verified -> Confirmed on the Broker Portal.

What the Broker Portal's Confirm drawer asks for (live ``confirm-case-lookups`` list: census, signed & stamped quote,
signed & stamped TOB, plus trade licence / establishment card / VAT certificate / KYC on group cases), plus a signed
MAF and an Emirates ID or passport for each member of an individual family, is turned into a checklist kept on
``case.details["confirmation"]``. Every document that arrives (reply on the thread or a brand new email) is read,
checked (signature / stamp, case or company name, expiry, MAF completeness and BMI triage) and the broker is told what
is still missing. When everything is verified the case is confirmed on the portal with the documents uploaded, following
the ``confirm_case`` Agent Setting (off / require approval / auto).

Block shape::

    {"stage": "collecting" | "pending_approval" | "manual" | "confirmed" | "closed",
     "started_at", "portal_status", "portal_case_number", "ref_tokens": [...], "individual": bool,
     "items": [{"key", "label", "ask", "portal_document_id", "doc_type", "member", "required", "multiple",
                "status": "missing" | "received" | "verified" | "rejected" | "review", "reason", "attachment_ids": []}],
     "checked": [attachment ids already read], "events": [...], "reminder_count": n}
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.models import (
    Channel,
    CaseStatus,
    DocType,
    IntakeAttachment,
    IntakeCase,
    OutboundRequest,
    RequestStatus,
    RequestType,
    ReviewItem,
    ReviewReason,
    ReviewStatus,
)
from app.agents.settings_store import get_setting

STAGE_ANALYSED = "analysed"  # checklist worked out, nothing sent: a person sends the request from the Confirmations page
STAGE_COLLECTING = "collecting"
STAGE_PENDING = "pending_approval"
STAGE_MANUAL = "manual"
STAGE_CONFIRMED = "confirmed"
STAGE_CLOSED = "closed"
ACTIVE_STAGES = (STAGE_COLLECTING, STAGE_PENDING, STAGE_MANUAL)

ST_MISSING, ST_RECEIVED, ST_VERIFIED, ST_REJECTED, ST_REVIEW = "missing", "received", "verified", "rejected", "review"

# Portal document type ids (Broker Portal document types).
DOC_CENSUS, DOC_SIGNED_QUOTE, DOC_SIGNED_TOB, DOC_SIGNED_MAF = 200, 201, 202, 203
DOC_TRADE, DOC_ESTABLISHMENT, DOC_VAT, DOC_KYC, DOC_OTHER = 215, 216, 217, 250, 1000
_TYPE_BY_PORTAL_ID = {
    DOC_CENSUS: DocType.CENSUS,
    DOC_SIGNED_QUOTE: DocType.SIGNED_QUOTE,
    DOC_SIGNED_TOB: DocType.SIGNED_TOB,
    DOC_TRADE: DocType.TRADE_LICENSE,
    DOC_ESTABLISHMENT: DocType.ESTABLISHMENT_CARD,
    DOC_VAT: DocType.VAT_CERTIFICATE,
    DOC_KYC: DocType.KYC,
}
_ASK_TEXT = {
    DOC_CENSUS: "Inception census list (Excel)",
    DOC_SIGNED_QUOTE: "Signed & stamped quote: our offer letter, signed and stamped by the client (PDF)",
    DOC_SIGNED_TOB: "Signed & stamped Table of Benefits (PDF)",
    DOC_TRADE: "Trade licence of the company (PDF or clear scan)",
    DOC_ESTABLISHMENT: "Establishment card of the company (PDF or clear scan)",
    DOC_VAT: "VAT / tax registration certificate of the company (PDF or clear scan)",
    DOC_KYC: "Completed and signed KYC form",
}
_COMPANY_DOC_IDS = (DOC_TRADE, DOC_ESTABLISHMENT, DOC_VAT)
MAX_ID_MEMBERS = 8  # individual families only; a group census is never chased member by member

_ACCEPT_RE = re.compile(
    r"\b(accept(ed|s)?|proceed|go\s+ahead|confirm(ed)?|approved?|agree[sd]?|signed|happy\s+to\s+(go|move)|move\s+forward|take\s+it)\b",
    re.I,
)

_INSPECT_SYSTEM = (
    "You check documents a UAE health insurance broker sends to confirm a case. Look at the pages and return JSON: "
    "{\"kind\": \"quotation\"|\"table_of_benefits\"|\"trade_license\"|\"establishment_card\"|\"vat_certificate\"|\"identity\"|\"other\", "
    "\"signed_or_stamped\": true|false, \"signature_evidence\": short text, \"case_reference\": str|null, "
    "\"entity_name\": str|null, \"expiry_date\": \"YYYY-MM-DD\"|null, \"legible\": true|false, \"notes\": short text|null}. "
    "quotation = a MaxHealth quotation / offer letter (premium per member or plan, usually with a CS-... case number). "
    "table_of_benefits = a schedule of benefits / TOB. trade_license = a UAE trade licence. establishment_card = a "
    "ministry establishment / labour card. vat_certificate = a VAT or tax registration certificate. identity = passport, "
    "Emirates ID or residence visa. signed_or_stamped is true only when a handwritten signature, an electronic signature "
    "or a company stamp / seal is actually visible ON the document (an empty signature line or a 'signature' label does "
    "NOT count). case_reference = the case / quotation number printed on it (e.g. CS-221226-B111524-V1), else null. "
    "entity_name = the client, company or licensee named on it. Dates on UAE documents are day/month/year. "
    "Never guess: use null / false when you cannot see it."
)
_KIND_TO_TYPE = {
    "quotation": DocType.SIGNED_QUOTE,
    "table_of_benefits": DocType.SIGNED_TOB,
    "trade_license": DocType.TRADE_LICENSE,
    "establishment_card": DocType.ESTABLISHMENT_CARD,
    "vat_certificate": DocType.VAT_CERTIFICATE,
}
_KIND_LABEL = {
    "quotation": "a quotation",
    "table_of_benefits": "a Table of Benefits",
    "trade_license": "a trade licence",
    "establishment_card": "an establishment card",
    "vat_certificate": "a VAT certificate",
    "identity": "an identity document",
    "other": "a document we could not recognise",
}
_NAME_STOP = {
    "llc", "l", "c", "fze", "fzco", "fz", "ltd", "limited", "co", "company", "the", "and", "trading", "group", "est",
    "establishment", "uae", "dubai", "of", "for", "inc", "pjsc", "family", "branch", "general",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- block helpers


def block_of(case: IntakeCase) -> Dict[str, Any]:
    return dict((case.details or {}).get("confirmation") or {})


def save_block(case: IntakeCase, block: Dict[str, Any]) -> None:
    import copy

    details = dict(case.details or {})
    # A deep copy: the caller keeps editing ``block``, and SQLAlchemy only notices a changed JSON value when the new
    # one differs from what it last saw (the same object mutated in place looks unchanged and is never written).
    details["confirmation"] = copy.deepcopy(block)
    case.details = details


def stage_of(case: IntakeCase) -> Optional[str]:
    return block_of(case).get("stage")


def is_collecting(case: Optional[IntakeCase]) -> bool:
    return bool(case) and stage_of(case) == STAGE_COLLECTING


def is_active(case: Optional[IntakeCase]) -> bool:
    return bool(case) and stage_of(case) in ACTIVE_STAGES


def enabled(db: Session) -> bool:
    return bool(get_setting(db, "request_confirmation_documents"))


def _required_doc_types(db: Session) -> set:
    value = get_setting(db, "confirm_required_docs")
    if not isinstance(value, (list, tuple)) or not value:
        value = ["maf"]
    return {str(v).strip().lower() for v in value if str(v).strip()}


def auto_send(db: Session) -> bool:
    """Off (default): Max never emails a broker about confirmation documents until a person sends the request for that case."""
    return bool(get_setting(db, "confirm_docs_auto_send"))


def _items(block: Dict[str, Any]) -> List[Dict[str, Any]]:
    return block.setdefault("items", [])


def _item(block: Dict[str, Any], key: str) -> Optional[Dict[str, Any]]:
    return next((i for i in _items(block) if i.get("key") == key), None)


def _event(block: Dict[str, Any], text: str) -> None:
    events = list(block.get("events") or [])
    events.append({"at": _now().isoformat(), "text": text[:300]})
    block["events"] = events[-30:]


def expected_types(case: Optional[IntakeCase]) -> List[str]:
    """Document types still outstanding: lets the classifier read an ambiguous file as what was asked for."""
    if case is None:
        return []
    block = block_of(case)
    if block.get("stage") != STAGE_COLLECTING:
        return []
    out: List[str] = []
    for item in _items(block):
        if item.get("required") and item.get("status") != ST_VERIFIED and item.get("doc_type") in DocType.CONFIRMATION_TYPES:
            out.append(item["doc_type"])
    return out


def has_confirmation_docs(db: Session, docs: Any) -> bool:
    """True when the message carried anything that belongs to the confirmation checklist."""
    if docs is None or not getattr(docs, "attachment_ids", None):
        return False
    wanted = set(DocType.CONFIRMATION_TYPES) | {DocType.ID_DOCUMENT, DocType.MAF, DocType.KYC, DocType.OTHER, DocType.CENSUS}
    for aid in docs.attachment_ids:
        att = db.get(IntakeAttachment, aid)
        if att is not None and att.doc_type in wanted:
            return True
    return False


# --------------------------------------------------------------------------- portal access


def numeric_id(case: IntakeCase) -> Optional[str]:
    from app.agents.intake.pipeline import _portal_numeric_id

    return _portal_numeric_id(case)


def portal_overview(nid: str) -> Optional[Dict[str, Any]]:
    from app.agents.intake.portal_actions.handlers import get_case_overview

    try:
        ov = get_case_overview(str(nid))
    except Exception as exc:
        print(f"DEBUG: confirmation could not read case {nid}: {exc}")
        return None
    return ov if isinstance(ov, dict) else None


import threading
import time as _time

_OFFER_SENT_LOCK = threading.Lock()
# portal numeric id -> (expires_monotonic, has_offer_pdf)
_OFFER_SENT_CACHE: Dict[str, Tuple[float, bool]] = {}
# get-offer-letter rebuilds the PDF on every call (~5s on UAT) and the portal serves those calls one at a time,
# so parallel checks time out: check sequentially, with a generous timeout, and remember a found letter.
_OFFER_CHECK_TIMEOUT_SECONDS = 25.0
_OFFER_FOUND_TTL_SECONDS = 24 * 3600.0
_OFFER_MISSING_TTL_SECONDS = 4 * 60.0


def offer_check_expiry(nid: Optional[str]) -> Optional[float]:
    """Monotonic time the cached offer-letter answer for this case expires; None when never checked."""
    with _OFFER_SENT_LOCK:
        hit = _OFFER_SENT_CACHE.get(str(nid or "").strip())
    return hit[0] if hit else None


def _status_id(ov: Optional[Dict[str, Any]]) -> Optional[int]:
    try:
        return int((ov or {}).get("caseStatusID"))
    except (TypeError, ValueError):
        return None


def portal_offer_sent(nid: Optional[str]) -> bool:
    """True when an offer-letter PDF has been generated on the portal case.

    On UAT the .NET Broker Portal fails to send quotation emails in the background (~30s after Send Offer)
    and moves Emailed cases back to Draft (caseStatusID=1) while keeping the generated offer-letter PDF on
    the case. Checking get-offer-letter lets Max still surface and confirm those cases.
    """
    key = str(nid or "").strip()
    if not key or not key.isdigit():
        return False
    now_m = _time.monotonic()
    with _OFFER_SENT_LOCK:
        hit = _OFFER_SENT_CACHE.get(key)
        if hit and hit[0] > now_m:
            return hit[1]
    found = False
    try:
        from app.integrations.broker_case_create import BrokerCaseCreator
        from app.integrations.broker_offer_letter import _extract_file_payload

        creator = BrokerCaseCreator()
        creator.ensure_auth()
        resp = creator.http.get(
            f"{creator.broker_base}/api/case/get-offer-letter/{key}",
            headers=creator._headers(),
            timeout=_OFFER_CHECK_TIMEOUT_SECONDS,
        )
        body = resp.json() if resp.content else {}
        if resp.status_code < 400 and isinstance(body, dict) and body.get("isSuccess") is not False:
            found = bool(_extract_file_payload(body).get("file_url"))
    except Exception as exc:
        print(f"WARNING: offer-letter check failed for portal case {key}: {type(exc).__name__}: {exc}")
        return False  # transient auth/network failure: don't cache False
    ttl = _OFFER_FOUND_TTL_SECONDS if found else _OFFER_MISSING_TTL_SECONDS
    with _OFFER_SENT_LOCK:
        _OFFER_SENT_CACHE[key] = (now_m + ttl, found)
    return found


def is_emailed_status(nid: Optional[str], ov: Optional[Dict[str, Any]] = None) -> bool:
    """True when the case is Offered/Emailed, or Draft on UAT after an offer letter was generated."""
    status_id = _status_id(ov)
    if status_id in (2, 5):
        return True
    if status_id in (3, 4):
        return False
    if status_id == 1 and nid:
        return portal_offer_sent(nid)
    return False


def fetch_lookup(nid: str) -> Dict[str, Any]:
    from app.agents.intake.portal_actions.handlers_ext import _data, _get

    data = _data(_get("/api/crm/communication/confirm-case-lookups", "confirm-case-lookups", params={"caseID": int(nid)}))
    return data if isinstance(data, dict) else {}


def acting_user(db: Session, case: IntakeCase) -> Optional[str]:
    from app.integrations.portal_session import acting_user as current_actor, get_session

    details = case.details or {}
    for candidate in (
        details.get("broker_user_id"),
        details.get("owner_user_id"),
        case.broker_id,
        case.broker_email,
        details.get("portal_broker_email"),
        current_actor(),
    ):
        email = str(candidate or "").strip().lower()
        if email and "@" in email and get_session(db, email) is not None:
            return email
    return None


# --------------------------------------------------------------------------- checklist


def _ref_tokens(case: IntakeCase, ov: Optional[Dict[str, Any]], nid: Optional[str]) -> List[str]:
    sources = [case.case_ref, case.portal_case_id, (ov or {}).get("caseNumber"), (case.details or {}).get("portal_case_ref")]
    tokens = set()
    for text in sources:
        for hit in re.findall(r"[A-Z]\d{5,}", str(text or "").upper()):
            tokens.add(hit)
    if nid:
        tokens.add(str(nid))
    return sorted(tokens)


def member_names(case: IntakeCase, ov: Optional[Dict[str, Any]] = None) -> List[str]:
    names = [str(m.full_name).strip() for m in (case.members or []) if (m.full_name or "").strip()]
    if not names and ov:
        try:
            from app.agents.intake.portal_actions.handlers import _overview_members

            names = [str(m.get("name")).strip() for m in _overview_members(ov) if m.get("name")]
        except Exception:
            names = []
    return names


def build_checklist(db: Session, case: IntakeCase, *, trigger: str = "offer_emailed") -> Dict[str, Any]:
    """Read the portal's Confirm list (live) and add the signed MAF and per-member IDs. Keeps earlier item statuses."""
    nid = numeric_id(case)
    if not nid:
        raise RuntimeError("This case has no Broker Portal id yet, so the confirmation documents cannot be listed.")
    ov = portal_overview(nid)
    if not ov:
        raise RuntimeError(f"Could not read case {nid} from the Broker Portal.")
    look = fetch_lookup(nid)
    previous = block_of(case)
    old = {i["key"]: i for i in _items(previous)} if previous else {}

    items: List[Dict[str, Any]] = []
    for doc in look.get("documents") or []:
        try:
            portal_id = int(doc.get("documentTypeID") or doc.get("id"))
        except (TypeError, ValueError):
            continue
        name = str(doc.get("documentTypeName") or doc.get("documentName") or f"Document {portal_id}").strip()
        doc_type = _TYPE_BY_PORTAL_ID.get(portal_id)
        items.append(
            {
                "key": f"doc:{portal_id}",
                "label": name,
                "ask": _ASK_TEXT.get(portal_id) or name,
                "portal_document_id": portal_id,
                "doc_type": doc_type,
                "member": None,
                "required": doc_type is not None,
                "multiple": bool(doc.get("isMultipleFiles")),
                "status": ST_MISSING,
                "reason": None,
                "attachment_ids": [],
            }
        )
    company_docs = any(i["portal_document_id"] in _COMPANY_DOC_IDS for i in items)
    items.append(
        {
            "key": "maf",
            "label": "Medical Application Form (MAF)",
            "ask": "Medical Application Form (MAF) for each person to be insured, fully completed and signed",
            "portal_document_id": DOC_SIGNED_MAF,
            "doc_type": DocType.MAF,
            "member": None,
            "required": True,
            "multiple": True,
            "status": ST_MISSING,
            "reason": None,
            "attachment_ids": [],
        }
    )
    names = member_names(case, ov)
    individual = not company_docs
    if individual and 0 < len(names) <= MAX_ID_MEMBERS:
        for idx, name in enumerate(names):
            items.append(
                {
                    "key": f"id:{idx}",
                    "label": f"Emirates ID or passport - {name}",
                    "ask": f"Emirates ID (front and back) or passport copy for {name}",
                    "portal_document_id": DOC_OTHER,
                    "doc_type": DocType.ID_DOCUMENT,
                    "member": name,
                    "required": True,
                    "multiple": True,
                    "status": ST_MISSING,
                    "reason": None,
                    "attachment_ids": [],
                }
            )
    for item in items:
        prior = old.get(item["key"])
        if prior:
            for field in ("status", "reason", "attachment_ids"):
                item[field] = prior.get(field, item[field])
    required = _required_doc_types(db)
    for item in items:
        item["required"] = bool(item.get("doc_type")) and (item["key"] in required or item["doc_type"] in required)

    ov_email = str((ov or {}).get("brokerEmail") or "").strip().lower()
    if ov_email and "@" in ov_email and not (case.broker_email or "").strip():
        case.broker_email = ov_email
    ov_bname = str((ov or {}).get("brokerName") or (ov or {}).get("brokerCompanyName") or "").strip()
    if ov_bname and not (case.broker_name or "").strip():
        case.broker_name = ov_bname
    raw_pstatus = (ov or {}).get("caseStatusName")
    effective_pstatus = (
        "Emailed (offer generated)"
        if _status_id(ov) == 1 and portal_offer_sent(nid)
        else raw_pstatus
    )
    block = {
        "stage": previous.get("stage") or STAGE_COLLECTING,
        "trigger": previous.get("trigger") or trigger,
        "started_at": previous.get("started_at") or _now().isoformat(),
        "portal_status": effective_pstatus,
        "portal_case_number": (ov or {}).get("caseNumber"),
        "broker_email": str((ov or {}).get("brokerEmail") or previous.get("broker_email") or "").strip() or None,
        "client_email": next(
            (str((ov or {}).get(k)).strip() for k in ("clientEmail", "clientEmailAddress", "contactPersonEmail", "contactEmail")
             if "@" in str((ov or {}).get(k) or "")),
            previous.get("client_email") or case.client_email or None,
        ),
        "broker_name": (ov or {}).get("brokerName") or previous.get("broker_name"),
        "broker_company": (ov or {}).get("brokerCompanyName") or previous.get("broker_company"),
        "client_name": (ov or {}).get("clientName") or (ov or {}).get("companyName") or previous.get("client_name"),
        "analysed_at": previous.get("analysed_at"),
        "first_analysed_at": previous.get("first_analysed_at"),
        "sent_at": previous.get("sent_at"),
        "sent_by": previous.get("sent_by"),
        "broker_asked_at": previous.get("broker_asked_at"),
        "ref_tokens": _ref_tokens(case, ov, nid),
        "individual": individual,
        "category_id": look.get("categoryID"),
        "items": items,
        "checked": list(previous.get("checked") or []),
        "events": list(previous.get("events") or []),
        "reminder_count": int(previous.get("reminder_count") or 0),
    }
    if not previous:
        _event(block, f"Checklist created ({len(items)} documents) after the case was {block['portal_status'] or 'emailed'}")
    save_block(case, block)
    return block


def _case_attachments(db: Session, case: IntakeCase) -> List[IntakeAttachment]:
    return db.query(IntakeAttachment).filter(IntakeAttachment.case_id == case.id).order_by(IntakeAttachment.id).all()


def _file_ok(att: IntakeAttachment) -> bool:
    return bool(att.storage_path) and Path(att.storage_path).is_file()


def _set(item: Dict[str, Any], status: str, reason: Optional[str] = None, attachment_id: Optional[int] = None, *, force: bool = False) -> None:
    """Update one item. A verified item is never downgraded by a later bad file (unless forced); only verified files are kept
    for upload, so a rejected scan is dropped as soon as a good one arrives."""
    previous = item.get("status")
    if previous == ST_VERIFIED and status != ST_VERIFIED and not force:
        return
    ids = list(item.get("attachment_ids") or [])
    if status == ST_VERIFIED:
        if previous != ST_VERIFIED:
            ids = []
        if attachment_id is not None and attachment_id not in ids:
            ids.append(attachment_id)
    elif attachment_id is not None:
        ids = [attachment_id]
    item["status"] = status
    item["reason"] = reason
    item["attachment_ids"] = ids


def refresh_from_case(db: Session, case: IntakeCase, block: Dict[str, Any]) -> None:
    """Re-derive the items that mirror case state (census, MAF, KYC) without reading any new file."""
    required = _required_doc_types(db)
    for item in _items(block):
        item["required"] = bool(item.get("doc_type")) and (item.get("key") in required or item.get("doc_type") in required)
    nid = numeric_id(case)
    atts = _case_attachments(db, case)

    census_item = _item(block, f"doc:{DOC_CENSUS}")
    if census_item and census_item.get("status") != ST_VERIFIED:
        census = next((a for a in reversed(atts) if a.doc_type == DocType.CENSUS and _file_ok(a)), None)
        if census is None:
            try:
                from app.integrations.census_xlsx import ensure_census_attachment_from_members

                ensure_census_attachment_from_members(db, case)
                census = next((a for a in reversed(_case_attachments(db, case)) if a.doc_type == DocType.CENSUS and _file_ok(a)), None)
            except Exception as exc:
                print(f"DEBUG: census for confirmation failed on {case.case_ref}: {exc}")
        if census is None and nid:
            census = _census_from_portal(db, case, nid)
        if census is not None:
            _set(census_item, ST_VERIFIED, "census on the case", census.id)

    kyc_item = _item(block, f"doc:{DOC_KYC}")
    if kyc_item and kyc_item.get("status") != ST_VERIFIED:
        kyc = next((a for a in reversed(atts) if a.doc_type == DocType.KYC and _file_ok(a)), None)
        if kyc is not None:
            _set(kyc_item, ST_VERIFIED, "KYC form on the case", kyc.id)

    maf_item = _item(block, "maf")
    if maf_item:
        _refresh_maf(db, case, maf_item, atts)


def _census_from_portal(db: Session, case: IntakeCase, nid: str) -> Optional[IntakeAttachment]:
    """Portal-created cases have no local census: take the one the portal holds."""
    try:
        from app.agents.case_documents import attach_portal_file
        from app.agents.intake.portal_actions.handlers_parity import download_portal_census
        from app.agents.storage import save_bytes

        path = download_portal_census(nid)
        if not path or not Path(path).is_file():
            return None
        stored = save_bytes(Path(path).read_bytes(), Path(path).name)
        stored["content_type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return attach_portal_file(db, case, stored, doc_type=DocType.CENSUS)
    except Exception as exc:
        print(f"DEBUG: portal census download failed for {case.case_ref}: {exc}")
        return None


def _refresh_maf(db: Session, case: IntakeCase, item: Dict[str, Any], atts: List[IntakeAttachment]) -> None:
    mafs = [a for a in atts if a.doc_type == DocType.MAF and _file_ok(a)]
    _derive_maf(case, item, mafs[-1].id if mafs else None)


def _derive_maf(case: IntakeCase, item: Dict[str, Any], attach_id: Optional[int]) -> None:
    from app.agents.intake.pipeline import _maf_missing_items
    from app.agents.intake import triage

    details = case.details or {}
    maf = details.get("maf_prefill")
    if not maf:
        if item.get("status") not in (ST_MISSING,):
            _set(item, ST_MISSING, None, force=True)
        return
    missing = _maf_missing_items(maf)
    level = (details.get("triage") or {}).get("level")
    # The item mirrors the case (MAF data, triage, who confirmed it), so it may move in either direction.
    if missing:
        _set(item, ST_RECEIVED, "the form is incomplete: " + "; ".join(missing[:4]), attach_id, force=True)
    elif level == triage.CRITICAL:
        _set(item, ST_REVIEW, "our underwriting team is reviewing the medical declaration", attach_id, force=True)
    elif details.get("maf_confirmed_by"):
        _set(item, ST_VERIFIED, "completed and checked", attach_id, force=True)
    else:
        _set(item, ST_REVIEW, "being checked by our team", attach_id, force=True)


def _open_maf_checklist(case: IntakeCase) -> Optional[Dict[str, Any]]:
    """A private copy of the checklist while it is still open and has a MAF item."""
    import copy

    block = (case.details or {}).get("confirmation")
    if not isinstance(block, dict) or block.get("stage") not in (STAGE_ANALYSED,) + ACTIVE_STAGES:
        return None
    if not any(i.get("key") == "maf" for i in block.get("items") or []):
        return None
    return copy.deepcopy(block)


def sync_maf_item(db: Session, case: IntakeCase) -> None:
    """Bring the checklist's MAF item in line with the case.

    The checklist is built when the offer letter goes out, which is before the same run confirms the MAF.
    Only the MAF item is touched, so this never generates a census or calls the portal.
    """
    block = _open_maf_checklist(case)
    if block is None:
        return
    item = _item(block, "maf")
    before = dict(item)
    _refresh_maf(db, case, item, _case_attachments(db, case))
    if item != before:
        save_block(case, block)


def current_block(case: IntakeCase) -> Any:
    """The checklist as it stands now, for display. Covers checklists saved before the MAF was confirmed."""
    details = case.details or {}
    stored = details.get("confirmation")
    if not isinstance(stored, dict) or not details.get("maf_prefill"):
        return stored
    block = _open_maf_checklist(case)
    if block is None:
        return stored
    item = _item(block, "maf")
    ids = list(item.get("attachment_ids") or [])
    try:
        _derive_maf(case, item, ids[-1] if ids else None)
    except (AttributeError, TypeError):
        return stored  # an oddly shaped older MAF must not break the case list
    return block


# --------------------------------------------------------------------------- reading documents


def _render_pages(path: str, max_side: int = 1700) -> List[bytes]:
    """First, second and last page of a PDF (signatures are usually last) or the image itself."""
    import io

    from PIL import Image

    images: List[Any] = []
    if path.lower().endswith(".pdf"):
        import fitz

        with fitz.open(path) as doc:
            n = len(doc)
            for index in sorted({0, min(1, n - 1), n - 1})[:3]:
                pix = doc[index].get_pixmap(dpi=150)
                images.append(Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB"))
    else:
        images.append(Image.open(path).convert("RGB"))
    out: List[bytes] = []
    for image in images:
        image.thumbnail((max_side, max_side))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        out.append(buffer.getvalue())
    return out


def inspect_document(path: str, filename: str, asked_for: Optional[str] = None) -> Dict[str, Any]:
    """One vision read of a confirmation document. Raises when the model is unavailable."""
    from app.agents.llm import complete_vision_json, truncate
    from app.services.document_intelligence.text import extract_text

    images = _render_pages(path)
    if not images:
        raise ValueError("no readable pages")
    try:
        text = truncate(extract_text(path) or "", 2500)
    except Exception:
        text = ""
    user = (
        f"Filename: {filename}\n"
        f"The broker was asked for: {asked_for or 'a document for this case'}\n"
        f"Text layer (may be empty for scans):\n{text or '(none)'}"
    )
    raw = complete_vision_json(_INSPECT_SYSTEM, user, images)
    return _normalise_inspection(raw)


def _normalise_inspection(raw: Dict[str, Any]) -> Dict[str, Any]:
    from app.agents.intake.id_extractor import parse_date

    kind = str(raw.get("kind") or "other").strip().lower().replace(" ", "_")
    if kind not in _KIND_LABEL:
        kind = "other"
    expiry = parse_date(raw.get("expiry_date"))
    return {
        "kind": kind,
        "signed": bool(raw.get("signed_or_stamped")),
        "signature_evidence": str(raw.get("signature_evidence") or "")[:200] or None,
        "case_reference": (str(raw.get("case_reference") or "").strip() or None),
        "entity_name": (str(raw.get("entity_name") or "").strip() or None),
        "expiry_date": expiry.isoformat() if expiry else None,
        "expired": bool(expiry and expiry < date.today()),
        "legible": bool(raw.get("legible", True)),
        "notes": (str(raw.get("notes") or "")[:200] or None),
    }


def _tokens(name: Any) -> set:
    import unicodedata

    text = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode().lower()
    words = {w for w in re.split(r"[^a-z0-9]+", text) if len(w) > 1}
    return {w for w in words if w not in _NAME_STOP} or words


def entity_matches(client_name: Optional[str], found: Optional[str]) -> bool:
    a, b = _tokens(client_name), _tokens(found)
    if not a or not b:
        return False
    return len(a & b) / min(len(a), len(b)) >= 0.6


def _judge(doc_type: str, insp: Dict[str, Any], case: IntakeCase, block: Dict[str, Any]) -> Tuple[str, str]:
    """(status, reason) for one document read by the model; rules decide, the model only reports what it sees."""
    label = {
        DocType.SIGNED_QUOTE: "signed quote",
        DocType.SIGNED_TOB: "signed Table of Benefits",
        DocType.TRADE_LICENSE: "trade licence",
        DocType.ESTABLISHMENT_CARD: "establishment card",
        DocType.VAT_CERTIFICATE: "VAT certificate",
    }.get(doc_type, "document")
    if not insp.get("legible"):
        return ST_REJECTED, "the scan is not readable, please send a clearer copy"
    expected_kind = next((k for k, t in _KIND_TO_TYPE.items() if t == doc_type), None)
    if expected_kind and insp.get("kind") != expected_kind:
        return ST_REJECTED, f"this looks like {_KIND_LABEL.get(insp.get('kind'), 'another document')}, not the {label}"
    if doc_type in (DocType.SIGNED_QUOTE, DocType.SIGNED_TOB):
        if not insp.get("signed"):
            return ST_REJECTED, "it is not signed or stamped by the client yet"
        if doc_type == DocType.SIGNED_QUOTE:
            found = (insp.get("case_reference") or "").upper()
            mine = set(block.get("ref_tokens") or [])
            hits = set(re.findall(r"[A-Z]\d{5,}", found))
            if hits and mine and not (hits & mine):
                return ST_REJECTED, f"it belongs to a different case ({insp['case_reference']})"
            if not hits and insp.get("entity_name") and case.client_name and not entity_matches(case.client_name, insp["entity_name"]):
                return ST_REJECTED, f"it is made out to {insp['entity_name']}, not {case.client_name}"
        return ST_VERIFIED, insp.get("signature_evidence") or "signed / stamped"
    # Company documents.
    if insp.get("expired"):
        return ST_REJECTED, f"it expired on {insp.get('expiry_date')}, please send the current one"
    if insp.get("entity_name") and case.client_name and not entity_matches(case.client_name, insp["entity_name"]):
        return ST_REJECTED, f"it is issued to {insp['entity_name']}, not {case.client_name}"
    return ST_VERIFIED, "valid" + (f" until {insp['expiry_date']}" if insp.get("expiry_date") else "")


def _verify_id(att: IntakeAttachment, block: Dict[str, Any], identity: Dict[str, Any]) -> Optional[str]:
    """Match an identity read to a member item. Returns the item key it counted for (or None when it matched nobody)."""
    from app.agents.intake.id_extractor import identity_is_useful, names_match

    id_items = [i for i in _items(block) if i.get("doc_type") == DocType.ID_DOCUMENT]
    if not id_items:
        return None
    if identity.get("kind") not in ("passport", "emirates_id", "residence_visa") or not identity.get("legible", True):
        return None
    if not identity_is_useful(identity):
        # e.g. the back of an Emirates ID (no name): it is only a companion to a front already received.
        if identity.get("kind") == "emirates_id" and identity.get("emirates_id_number"):
            for item in id_items:
                if item.get("status") == ST_VERIFIED:
                    _set(item, ST_VERIFIED, item.get("reason"), att.id)
                    return item["key"]
        return None
    for item in id_items:
        if names_match(item.get("member"), identity.get("full_name")):
            if identity.get("expired"):
                _set(item, ST_REJECTED, f"it expired on {identity.get('expiry_date')}, please send the current one", att.id)
            else:
                _set(item, ST_VERIFIED, f"{identity['kind'].replace('_', ' ')} read for {identity.get('full_name')}", att.id)
            return item["key"]
    return "unmatched"


def _is_body_image(att: IntakeAttachment) -> bool:
    from app.integrations.graph_mail import is_signature_image

    return is_signature_image({"contentType": att.content_type, "name": att.filename})


def verify_pending(db: Session, case: IntakeCase, block: Dict[str, Any], docs: Any = None) -> List[str]:
    """Read every file on the case that has not been checked yet and update the checklist. Returns plain-English notes."""
    from app.agents.intake.id_extractor import extract_identity

    notes: List[str] = []
    checked = set(block.get("checked") or [])
    fresh = {i["attachment_id"]: i for i in (getattr(docs, "identities", None) or []) if i.get("attachment_id")}
    for att in _case_attachments(db, case):
        if att.id in checked or not _file_ok(att):
            continue
        dtype = att.doc_type
        if dtype in (DocType.CENSUS, DocType.MAF, DocType.KYC, DocType.TOB, DocType.OFFER_LETTER, DocType.MEDICAL_REPORT):
            checked.add(att.id)
            continue
        if dtype == DocType.OTHER and (att.extraction_status or "") not in ("stored", "failed", ""):
            checked.add(att.id)
            continue
        if dtype == DocType.OTHER and att.message_id is None:
            checked.add(att.id)
            continue
        if dtype == DocType.OTHER and _is_body_image(att):
            checked.add(att.id)
            continue
        name = att.filename or "file"
        try:
            if dtype == DocType.ID_DOCUMENT:
                identity = fresh.get(att.id) or extract_identity(att.storage_path, name)
                outcome = _verify_id(att, block, identity)
                if outcome == "unmatched":
                    notes.append(f"{name}: the name on it ({identity.get('full_name') or 'unreadable'}) does not match anyone on the case")
                elif outcome is None:
                    notes.append(f"{name}: could not read an identity document from it")
                else:
                    item = _item(block, outcome)
                    notes.append(f"{name}: {item['label']} " + ("verified" if item["status"] == ST_VERIFIED else f"rejected ({item['reason']})"))
            else:
                asked = ", ".join(i["label"] for i in _items(block) if i.get("status") != ST_VERIFIED and i.get("required")) or None
                insp = inspect_document(att.storage_path, name, asked)
                if insp["kind"] == "identity":
                    att.doc_type = DocType.ID_DOCUMENT
                    identity = extract_identity(att.storage_path, name)
                    outcome = _verify_id(att, block, identity)
                    notes.append(f"{name}: identity document" + (" matched" if outcome not in (None, "unmatched") else " not matched to a member"))
                else:
                    final = _KIND_TO_TYPE.get(insp["kind"]) or (dtype if dtype in DocType.CONFIRMATION_TYPES else None)
                    if final is None:
                        notes.append(f"{name}: not one of the documents we need")
                    else:
                        att.doc_type = final
                        item = next((i for i in _items(block) if i.get("doc_type") == final), None)
                        if item is None:
                            notes.append(f"{name}: stored ({final.replace('_', ' ')})")
                        else:
                            status, reason = _judge(final, insp, case, block)
                            _set(item, status, reason, att.id)
                            notes.append(f"{name}: {item['label']} " + ("verified" if status == ST_VERIFIED else f"rejected ({reason})"))
            checked.add(att.id)
        except Exception as exc:
            # Never lose a document because the reader failed: keep it for a person and say so.
            checked.add(att.id)
            notes.append(f"{name}: could not be read automatically ({str(exc)[:80]})")
            key = {DocType.SIGNED_QUOTE: f"doc:{DOC_SIGNED_QUOTE}", DocType.SIGNED_TOB: f"doc:{DOC_SIGNED_TOB}",
                   DocType.TRADE_LICENSE: f"doc:{DOC_TRADE}", DocType.ESTABLISHMENT_CARD: f"doc:{DOC_ESTABLISHMENT}",
                   DocType.VAT_CERTIFICATE: f"doc:{DOC_VAT}"}.get(dtype)
            item = _item(block, key) if key else None
            if item and item.get("status") != ST_VERIFIED:
                _set(item, ST_REVIEW, "received, waiting for our team to check it", att.id)
            audit(db, "confirmation_read_failed", "attachment", att.id, case_id=case.id, details={"error": str(exc)[:500]})
    block["checked"] = sorted(checked)
    return notes


# --------------------------------------------------------------------------- state summaries


def _blocking(block: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [i for i in _items(block) if i.get("required") and i.get("status") != ST_VERIFIED]


def ready(case: IntakeCase) -> bool:
    block = block_of(case)
    return bool(block.get("items")) and not _blocking(block)


def waiting_on_team(block: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [i for i in _items(block) if i.get("required") and i.get("status") == ST_REVIEW]


def _maf_link_line(db: Session, case: IntakeCase) -> Optional[str]:
    try:
        from app.agents.intake.contacts import outbound_contact
        from app.agents.maf_link import build_link
        from app.config import settings

        if not settings.MAF_LINK_SECRET:
            return None
        link, expires_at = build_link(case.case_ref, outbound_contact(case.broker_email, case.client_email) or "")
        details = dict(case.details or {})
        details["maf_link_expires_at"] = expires_at
        case.details = details
        return f"Online Medical Application Form (alternative to attaching it): {link}"
    except Exception as exc:
        print(f"DEBUG: MAF link for confirmation failed on {case.case_ref}: {exc}")
        return None


def pending_lines(db: Session, case: IntakeCase, block: Optional[Dict[str, Any]] = None, *, with_link: bool = False) -> List[str]:
    """What the broker still has to send, in email-list form. Items waiting on our team are not the broker's job."""
    block = block if block is not None else block_of(case)
    lines: List[str] = []
    for item in _items(block):
        if not item.get("required") or item.get("status") in (ST_VERIFIED, ST_REVIEW):
            continue
        text = item.get("ask") or item["label"]
        if item.get("status") == ST_REJECTED and item.get("reason"):
            text = f"{item['label']} - please resend: {item['reason']}"
        elif item.get("status") == ST_RECEIVED and item.get("reason"):
            text = f"{item['label']} - {item['reason']}"
        lines.append(text)
    if with_link and any(i.get("key") == "maf" and i.get("status") == ST_MISSING for i in _items(block)):
        link = _maf_link_line(db, case)
        if link:
            lines.append(link)
    optional = [
        i["label"] for i in _items(block)
        if not i.get("required") and i.get("doc_type") and i.get("status") not in (ST_VERIFIED, ST_REVIEW)
        and i.get("doc_type") != DocType.CENSUS
    ]
    if lines and optional:
        lines.append("Optional for now, send when available: " + ", ".join(optional))
    return lines


def reminder_items(db: Session, case: IntakeCase, reminder_number: int) -> Optional[List[str]]:
    """Fresh list for a reminder, or None when there is nothing to chase (confirmed, lost, complete, or only our team is pending)."""
    block = block_of(case)
    if block.get("stage") != STAGE_COLLECTING:
        return None
    refresh_from_case(db, case, block)
    lines = pending_lines(db, case, block, with_link=True)
    if not lines:
        save_block(case, block)
        return None
    block["reminder_count"] = reminder_number
    _event(block, f"Reminder {reminder_number} sent for: {len(lines)} outstanding document(s)")
    save_block(case, block)
    return lines


def status_lines(block: Dict[str, Any]) -> Dict[str, List[str]]:
    out = {"verified": [], "rejected": [], "team": [], "missing": []}
    for item in _items(block):
        if not item.get("required"):
            continue
        status = item.get("status")
        if status == ST_VERIFIED:
            out["verified"].append(item["label"])
        elif status == ST_REJECTED:
            out["rejected"].append(f"{item['label']} - {item.get('reason')}")
        elif status == ST_REVIEW:
            out["team"].append(f"{item['label']} - {item.get('reason')}")
        else:
            out["missing"].append(item["label"] + (f" - {item['reason']}" if status == ST_RECEIVED and item.get("reason") else ""))
    return out


# --------------------------------------------------------------------------- starting


def _reply_message(db: Session, case: IntakeCase):
    from app.services import broker_comms

    return broker_comms._latest_broker_message(db, case) if case.channel == Channel.EMAIL else None


def start_collecting(
    db: Session,
    case: IntakeCase,
    cfg: Any,
    *,
    trigger: str,
    reply_to: Any = None,
    send: bool = True,
) -> Optional[Dict[str, Any]]:
    """Create the checklist for an Emailed case and (by default) email the broker everything that is needed."""
    from app.services import broker_comms

    if not enabled(db):
        return None
    block = build_checklist(db, case, trigger=trigger)
    block["stage"] = STAGE_COLLECTING
    refresh_from_case(db, case, block)
    notes = verify_pending(db, case, block)  # documents the broker already sent earlier
    if not send:
        block["pending_notes"] = notes  # reported in the acknowledgement of the message being processed
    save_block(case, block)
    audit(db, "confirmation_started", "case", case.case_ref, case_id=case.id,
          details={"trigger": trigger, "items": [i["key"] for i in _items(block)], "pre_read": notes})
    if send:
        lines = pending_lines(db, case, block, with_link=True)
        if lines:
            sent_req = broker_comms.request_confirmation_documents(
                db, case, cfg, lines, reply_to=reply_to, verified=status_lines(block)["verified"]
            )
            block = block_of(case)
            if sent_req is not None and sent_req.status == "sent":
                block["sent_at"] = _now().isoformat()
            elif sent_req is not None and trigger == "manual":
                block["stage"] = STAGE_ANALYSED
            save_block(case, block)
        elif ready(case):
            return block
    return block


def analyse(db: Session, case: IntakeCase, *, trigger: str, note: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Work out which confirmation documents the case still needs, without writing to anyone.

    A case that is already being collected or confirmed keeps its stage; everything else is left at "analysed" for a person
    to send the request from the Confirmations page.
    """
    from app.integrations.portal_session import acting_as

    if not enabled(db) or not numeric_id(case):
        return None
    stage = stage_of(case)
    with acting_as(acting_user(db, case)):
        block = build_checklist(db, case, trigger=trigger)
        if stage not in ACTIVE_STAGES + (STAGE_CONFIRMED,):
            block["stage"] = STAGE_ANALYSED
        refresh_from_case(db, case, block)
        notes = verify_pending(db, case, block)
    block["analysed_at"] = _now().isoformat()
    block["first_analysed_at"] = block.get("first_analysed_at") or block["analysed_at"]
    if note:
        _event(block, note)
    for n in notes:
        _event(block, n)
    save_block(case, block)
    audit(db, "confirmation_analysed", "case", case.case_ref, case_id=case.id,
          details={"trigger": trigger, "stage": block.get("stage"), "missing": [i["key"] for i in _blocking(block)]})
    return block


def _sender_owner(db: Session, case: IntakeCase, sender_email: Optional[str]) -> None:
    """Send as the person who pressed the button: their Outlook (connected under Integrations) is the mailbox the email leaves
    from. Portal-created cases have no owner of their own, so without this the email would stay queued."""
    from app.integrations import outlook_user as ol

    me = (sender_email or "").strip().lower()
    details = dict(case.details or {})
    current = str(details.get("owner_user_id") or case.broker_id or "").strip().lower()
    for candidate in (me, current):
        if not candidate or "@" not in candidate:
            continue
        if not any(ol.get_token(db, candidate, slot) for slot in ("outbound", "inbox")):
            continue  # this person has not connected Outlook: try the next
        if details.get("owner_user_id") != candidate:
            details["owner_user_id"] = candidate
            case.details = details
        return
    from app.integrations.graph_mail import shared_mailbox_configured

    if shared_mailbox_configured():
        return
    raise ValueError(
        "Your Outlook is not connected, so Max cannot send as you. Open Integrations, connect Outlook (send replies as me), then press Send again."
    )


def send_request(
    db: Session, case: IntakeCase, *, to_email: Optional[str] = None, by: Optional[str] = None, sender_email: Optional[str] = None
) -> Dict[str, Any]:
    """A person asked Max to email this broker the confirmation documents (Confirmations page / case page)."""
    from dataclasses import replace

    from app.agents.intake.pipeline import IntakeConfig
    from app.integrations.portal_session import acting_as
    from app.services import broker_comms

    if not enabled(db):
        raise ValueError("Confirmation documents are switched off in Agent Settings.")
    nid = numeric_id(case)
    if not nid:
        raise ValueError("This case has no Broker Portal id.")
    if stage_of(case) == STAGE_CONFIRMED:
        raise ValueError("This case is already confirmed.")
    with acting_as(acting_user(db, case)):
        ov = portal_overview(nid)
        status_id = _status_id(ov)
        emailed_ok = is_emailed_status(nid, ov)
    if not emailed_ok:
        name = {1: "Draft (no offer letter generated yet)", 3: "Confirmed", 4: "Lost"}.get(status_id or 0, "not Emailed")
        raise ValueError(f"The case is {name} on the Broker Portal; the request can only be sent once the offer letter is generated/emailed.")
    me = (sender_email or "").strip().lower()
    if to_email:
        email = to_email.strip().lower()
    else:
        # The person pressing Send is often the case's own broker: then the request goes to the client instead.
        current = block_of(case)
        candidates = (case.broker_email, current.get("broker_email"), case.client_email, current.get("client_email"))
        email = next((c.strip().lower() for c in (str(x or "") for x in candidates) if "@" in c and c.strip().lower() != me), "")
    if email and me and email == me:
        raise ValueError(
            "You are the broker on this case, so Max will not email the document request to you. "
            "Enter the client's email address to ask them for the documents."
        )
    if not email or "@" not in email:
        raise ValueError("No email address for this case other than yours. Enter the client's email address to send to.")
    if to_email and email != (case.client_email or "").strip().lower() and not (case.broker_email or "").strip():
        case.broker_email = email
    case.details = {**(case.details or {}), "confirmation_send_to": email}
    _sender_owner(db, case, sender_email)
    # The person chose to send: deliver it now even when other agent emails wait for approval.
    cfg = replace(IntakeConfig.load(db), auto_send=True)
    reply_to = _reply_message(db, case)
    if reply_to is not None and (reply_to.sender_email or "").strip().lower() != email:
        reply_to = None  # a different recipient than the last mail on the thread: start a new email
    was_active = is_active(case)
    sent_req = None
    with acting_as(acting_user(db, case)):
        if was_active:
            block = block_of(case)
            refresh_from_case(db, case, block)
            save_block(case, block)
            lines = pending_lines(db, case, block, with_link=True)
            if not lines:
                raise ValueError("Nothing is missing for this case; it is waiting for our team or for approval.")
            sent_req = broker_comms.request_confirmation_documents(
                db, case, cfg, lines, reply_to=reply_to, verified=status_lines(block)["verified"]
            )
        else:
            start_collecting(db, case, cfg, trigger="manual", reply_to=reply_to, send=True)
            from app.agents.models import OutboundRequest

            sent_req = (
                db.query(OutboundRequest)
                .filter(OutboundRequest.case_id == case.id, OutboundRequest.request_type == "confirmation_docs")
                .order_by(OutboundRequest.id.desc())
                .first()
            )
    block = block_of(case)
    if sent_req is None or sent_req.status == "sent":
        block["sent_at"] = _now().isoformat()
        block["sent_by"] = by
        _event(block, f"Document request emailed to {email}" + (f" by {by}" if by else ""))
        save_block(case, block)
        audit(db, "confirmation_request_sent", "case", case.case_ref, case_id=case.id, actor=f"user:{by}" if by else "agent",
              details={"to": email, "missing": [i["key"] for i in _blocking(block)]})
    else:
        if not was_active:
            block["stage"] = STAGE_ANALYSED
            block.pop("sent_at", None)
        _event(block, f"Document request could not be emailed to {email}: {str(sent_req.error or sent_req.status)[:160]}")
        save_block(case, block)
    return block


def maybe_start_after_offer(db: Session, case: IntakeCase, cfg: Any = None) -> Optional[str]:
    """Called when an offer letter has just been generated for the case (portal status Emailed)."""
    if not enabled(db) or is_active(case) or stage_of(case) in (STAGE_CONFIRMED, STAGE_CLOSED):
        return None
    nid = numeric_id(case)
    if not nid:
        return None
    ov = portal_overview(nid)
    if not is_emailed_status(nid, ov):  # Offered / Emailed, or UAT Draft with generated offer letter
        return None
    if not auto_send(db):
        analyse(db, case, trigger="offer_emailed", note="Offer letter emailed; documents analysed, request not sent")
        return STAGE_ANALYSED
    if cfg is None:
        from app.agents.intake.pipeline import IntakeConfig

        cfg = IntakeConfig.load(db)
    start_collecting(db, case, cfg, trigger="offer_emailed", reply_to=_reply_message(db, case))
    return STAGE_COLLECTING


def start_from_request(db: Session, case: Optional[IntakeCase], *, message: Any = None) -> Optional[str]:
    """A person asked to "confirm this case" (Ask Max chat, or an email the router read as a plain confirm).

    Confirming needs the documents, so this starts the document flow instead of a bare confirm. Returns the reply text, or
    None when the normal confirm should run (feature off, case unknown, Lost, ...).
    """
    if case is None or not enabled(db):
        return None
    if stage_of(case) == STAGE_CONFIRMED:
        return "This case is already confirmed, nothing more is needed."
    nid = numeric_id(case)
    if not nid:
        return None
    ov = portal_overview(nid)
    status_id = _status_id(ov)
    if status_id == 3:
        return "This case is already confirmed on the Broker Portal."
    emailed_ok = is_emailed_status(nid, ov)
    if status_id == 1 and not emailed_ok:
        return (
            "This case is still a Draft, so it can't be confirmed yet. The quotation has to be generated and emailed first "
            "(ask me to send the offer letter); once it is Emailed I will ask for the confirmation documents."
        )
    if not emailed_ok:
        return None
    from app.agents.intake.pipeline import IntakeConfig

    cfg = IntakeConfig.load(db)
    if stage_of(case) in ACTIVE_STAGES:
        outcome = _resend(db, case, cfg, message)
    else:
        block = start_collecting(db, case, cfg, trigger="confirm_request", reply_to=message)
        outcome = "confirmation_started" if block else None
    block = block_of(case)
    lines = pending_lines(db, case, block)
    recipient = case.broker_email or "the broker"
    if outcome in ("case_confirmed",):
        return "Every document was already on file and verified, so the case is confirmed."
    if outcome in ("confirmation_pending_approval",):
        return "All documents are verified. The confirmation is waiting in the review queue for approval."
    if lines:
        return (
            f"Confirming needs documents first. I have emailed {recipient} the list and will read what comes back "
            "(thread reply or a new email), chase anything missing and confirm the case once it is all verified. Needed: "
            + "; ".join(lines)
        )
    return "All the confirmation documents are on file; our team is finishing the checks and I will confirm the case shortly."


# --------------------------------------------------------------------------- inbound email


def match_collecting_case(db: Session, envelope: Any) -> Tuple[Optional[IntakeCase], List[str]]:
    """A reply that is not on the thread and quotes no CS number: find the broker's collecting case.

    One active case for that sender is enough when the mail carries documents or reads like an acceptance; with
    several, the client / member names in the subject, body and file names decide. Otherwise the caller asks which case.
    """
    sender = (getattr(envelope, "sender_email", "") or "").strip().lower()
    if not sender:
        return None, []
    rows = (
        db.query(IntakeCase)
        .filter(IntakeCase.broker_email.ilike(sender), IntakeCase.status != CaseStatus.CLOSED)
        .order_by(IntakeCase.id.desc())
        .limit(60)
        .all()
    )
    active = [c for c in rows if is_active(c)]
    if not active:
        return None, []
    text = " ".join(
        [str(getattr(envelope, "subject", "") or ""), str(getattr(envelope, "latest_text", "") or getattr(envelope, "body_text", "") or "")]
        + [str(getattr(a, "filename", "") or "") for a in (getattr(envelope, "attachments", None) or [])]
    )
    has_files = bool(getattr(envelope, "attachments", None))
    if not has_files and not _ACCEPT_RE.search(text):
        return None, []
    if len(active) == 1:
        return active[0], []
    haystack = _tokens(text)
    scored = []
    for case in active:
        names = [case.client_name or ""] + member_names(case)
        score = max((len(_tokens(n) & haystack) / max(len(_tokens(n)), 1) for n in names if _tokens(n)), default=0.0)
        scored.append((score, case))
    scored.sort(key=lambda s: s[0], reverse=True)
    if scored[0][0] >= 0.6 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1], []
    return None, [c.case_ref for c in active][:8]


def begin(db: Session, case: IntakeCase, message: Any, envelope: Any, docs: Any, body_details: Dict[str, Any], cfg: Any) -> Optional[str]:
    """Run before the portal-intent router. Returns an outcome when the message was fully dealt with here.

    - "client accepted / proceed" on an Emailed case starts the document request (or re-sends what is outstanding);
    - confirmation documents on an Emailed case with no checklist yet start it quietly, then fall through to reading them.
    """
    if not enabled(db) or case is None or not case.portal_case_id:
        return None
    sender = (getattr(envelope, "sender_email", "") or "").strip().lower()
    if sender and not (case.broker_email or "").strip():
        case.broker_email = sender  # portal-created cases carry only the broker company until someone writes in
    stage = stage_of(case)
    accepts = bool(body_details.get("accepts_offer"))
    has_docs = has_confirmation_docs(db, docs) if docs is not None else False
    if not accepts and not (has_docs and (stage in ACTIVE_STAGES or _doc_types_in(db, docs) & set(DocType.CONFIRMATION_TYPES))):
        return None
    if stage == STAGE_CONFIRMED:
        if accepts and not has_docs:
            _say(db, case, cfg, message, "Good news: this case is already confirmed on our system, so nothing more is needed from you.")
            return "confirmation_already_confirmed"
        return None
    if stage == STAGE_CLOSED:
        return None
    nid = numeric_id(case)
    ov = portal_overview(nid) if nid else None
    status_id = _status_id(ov)
    if status_id == 3:
        return _mark_confirmed_on_portal(db, case, cfg, message, say=accepts)
    if status_id == 4:
        _handoff(db, case, message, "The broker wrote about confirming, but the case is Lost on the portal.")
        _say(db, case, cfg, message, "I can see this case is marked as Lost on our system, so I have passed your message to our team to look at it with you.")
        return "confirmation_case_lost"
    if stage in ACTIVE_STAGES:
        if accepts and not has_docs:
            return _resend(db, case, cfg, message)
        return None
    emailed_ok = is_emailed_status(nid, ov) if nid else (status_id in (2, 5))
    if not auto_send(db):
        # Nobody has sent this case's request yet: read what came in and flag it, but write to no one.
        what = "sent confirmation documents" if has_docs else "wants to proceed with the case"
        sender_note = f"Broker {sender or ''} {what}".replace("  ", " ")
        if emailed_ok:
            block = analyse(db, case, trigger="broker_wrote", note=sender_note)
        else:
            block = block_of(case)
            if block:
                _event(block, sender_note)
        if block:
            block["broker_asked_at"] = _now().isoformat()
            save_block(case, block)
        if status_id == 1 and not emailed_ok:
            _handoff(db, case, message, f"The broker {what}, but the case is still Draft on the Broker Portal: issue the offer letter first.")
        audit(db, "confirmation_broker_waiting", "case", case.case_ref, case_id=case.id,
              details={"has_docs": has_docs, "accepts": accepts, "portal_status": status_id})
        return "confirmation_awaiting_send"
    if status_id == 1 and not emailed_ok:
        if has_docs and not accepts:
            return None  # documents for a draft: normal flow
        return _offer_first(db, case, cfg, message)
    # Emailed / Offered
    block = start_collecting(db, case, cfg, trigger="broker_accept" if accepts else "documents_received", reply_to=message, send=accepts and not has_docs)
    if block is None:
        return None
    return "confirmation_started" if (accepts and not has_docs) else None


def hold_for_person(db: Session, case: IntakeCase, message: Any) -> bool:
    """Manual mode: an emailed "please confirm" on a case whose request nobody has sent. Analyse and flag it, send nothing.
    False when the case is already being collected (then the normal flow answers the broker)."""
    if is_active(case) or stage_of(case) == STAGE_CONFIRMED:
        return False
    sender = (getattr(message, "sender_email", "") or "").strip().lower()
    note = f"Broker {sender} asked to confirm the case".replace("  ", " ")
    nid = numeric_id(case)
    ov = portal_overview(nid) if nid else None
    status_id = _status_id(ov)
    emailed_ok = is_emailed_status(nid, ov) if nid else False
    block = analyse(db, case, trigger="broker_wrote", note=note) if emailed_ok else None
    block = block or block_of(case)
    if block:
        block["broker_asked_at"] = _now().isoformat()
        save_block(case, block)
    else:
        _handoff(db, case, message, f"The broker asked to confirm the case, but it is not Emailed on the Broker Portal (status {status_id}).")
    audit(db, "confirmation_broker_waiting", "case", case.case_ref, case_id=case.id, details={"portal_status": status_id})
    return True


def _doc_types_in(db: Session, docs: Any) -> set:
    out = set()
    for aid in getattr(docs, "attachment_ids", None) or []:
        att = db.get(IntakeAttachment, aid)
        if att is not None and att.doc_type:
            out.add(att.doc_type)
    return out


def _offer_first(db: Session, case: IntakeCase, cfg: Any, message: Any) -> str:
    """The case is still Draft: the offer must be generated (which Emails it) before documents can be collected."""
    from app.agents.intake.pipeline import _send_green_offer_letter

    try:
        if (case.details or {}).get("offer_letter_sent_at"):
            # The broker already has the letter, but the portal never moved the case to Emailed (the letter was only
            # viewed): issue it properly on the portal so the case is Emailed, without emailing the broker again.
            from app.integrations.broker_offer_letter import generate_and_store_offer_letter

            nid = numeric_id(case)
            if not nid:
                raise RuntimeError("no portal case id")
            result = generate_and_store_offer_letter(nid)
            if not result.get("emailed"):
                raise RuntimeError("the portal still shows the case as Draft after issuing the offer letter")
            audit(db, "offer_letter_issued_on_portal", "case", case.case_ref, case_id=case.id,
                  details={"status_after": result.get("status_after")})
            start_collecting(db, case, cfg, trigger="accepted_offer", reply_to=message)
            return "confirmation_started"
        _send_green_offer_letter(db, case, cfg)
        return "confirmation_offer_generated"
    except Exception as exc:
        _handoff(db, case, message, f"The broker wants to proceed, but the offer letter could not be generated: {exc}")
        _say(db, case, cfg, message,
             "Thank you for letting me know. The quotation for this case has not been issued yet, so I have asked our team to "
             "finish it first. I will come back to you with the documents we need as soon as it is ready.")
        return "confirmation_offer_pending"


def _resend(db: Session, case: IntakeCase, cfg: Any, message: Any) -> str:
    from app.services import broker_comms

    block = block_of(case)
    refresh_from_case(db, case, block)
    save_block(case, block)
    if ready(case):
        return finalize(db, case, cfg, message)
    lines = pending_lines(db, case, block, with_link=True)
    if not lines:
        _say(db, case, cfg, message, "Everything we need is with us. Our team is finishing the checks and I will confirm the case shortly.")
        return "confirmation_waiting_team"
    broker_comms.request_confirmation_documents(db, case, cfg, lines, reply_to=message, update=True, verified=status_lines(block)["verified"])
    return "confirmation_list_resent"


def after_inbound(db: Session, case: IntakeCase, message: Any, envelope: Any, docs: Any, cfg: Any) -> Optional[str]:
    """Run after the normal pipeline stored the files / MAF: read the documents and answer the broker once."""
    from app.services import broker_comms

    if not enabled(db) or case is None or not is_collecting(case):
        return None
    if not (getattr(docs, "attachment_ids", None) or docs.maf_prefill):
        return None
    block = block_of(case)
    notes = list(block.pop("pending_notes", None) or []) + verify_pending(db, case, block, docs)
    refresh_from_case(db, case, block)
    _event(block, "Message from " + (getattr(envelope, "sender_email", "") or "broker") + ": " + ("; ".join(notes)[:200] or "documents received"))
    save_block(case, block)
    audit(db, "confirmation_documents_read", "case", case.case_ref, case_id=case.id,
          details={"notes": notes, "pending": [i["key"] for i in _blocking(block)]})
    if ready(case):
        return finalize(db, case, cfg, message, notes=notes)
    lines = pending_lines(db, case, block, with_link=False)
    summary = status_lines(block)
    if not lines and summary["team"]:
        broker_comms.send_confirmation_update(db, case, cfg, reply_to=message, notes=notes, summary=summary, lines=[])
        _ensure_team_review(db, case, summary["team"])
        return "confirmation_waiting_team"
    broker_comms.request_confirmation_documents(
        db, case, cfg, lines, reply_to=message, update=True, notes=notes, verified=summary["verified"], team=summary["team"]
    )
    return "confirmation_documents_pending"


def _ensure_team_review(db: Session, case: IntakeCase, team_lines: List[str]) -> None:
    exists = (
        db.query(ReviewItem.id)
        .filter(
            ReviewItem.case_id == case.id,
            ReviewItem.status == ReviewStatus.OPEN,
            ReviewItem.reason.in_((ReviewReason.CRITICAL_CASE, ReviewReason.HUMAN_HANDOFF)),
        )
        .first()
    )
    if exists:
        return
    db.add(
        ReviewItem(
            case_id=case.id,
            reason=ReviewReason.HUMAN_HANDOFF,
            summary=f"{case.case_ref}: confirmation documents are in, waiting on a person - " + "; ".join(team_lines)[:300],
            payload={"case_ref": case.case_ref, "kind": "confirmation_review", "items": team_lines},
            status=ReviewStatus.OPEN,
        )
    )


def _handoff(db: Session, case: IntakeCase, message: Any, summary: str) -> None:
    db.add(
        ReviewItem(
            case_id=case.id,
            message_id=getattr(message, "id", None),
            reason=ReviewReason.HUMAN_HANDOFF,
            summary=f"{case.case_ref}: {summary}"[:2000],
            payload={"case_ref": case.case_ref, "kind": "confirmation_handoff"},
            status=ReviewStatus.OPEN,
        )
    )


def _say(db: Session, case: IntakeCase, cfg: Any, message: Any, text: str) -> None:
    from app.agents.intake.conversation import signature_html, text_to_html
    from app.services import broker_comms
    import html as html_mod

    body = f"{text_to_html(text)}<p>{signature_html(cfg.assistant_name)}<br/><small>Reference: {html_mod.escape(case.case_ref)}</small></p>"
    broker_comms.store_request(
        db,
        case,
        RequestType.CONVERSATION,
        [],
        to_email=getattr(message, "sender_email", None) or case.broker_email,
        reply_to_graph_id=broker_comms._graph_id_from_message(message),
        subject=broker_comms.reply_subject(db, case, message),
        body=body,
        reminder_count=0,
        auto_send=bool(cfg.auto_send and cfg.auto_send_conversation),
    )


# --------------------------------------------------------------------------- confirming


def confirm_documents(db: Session, case: IntakeCase, block: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """The files that go up with the Confirm step: [{portal_document_id, path, filename, label}]."""
    block = block if block is not None else block_of(case)
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in _items(block):
        if item.get("status") != ST_VERIFIED:
            continue
        atts = [a for a in (db.get(IntakeAttachment, aid) for aid in item.get("attachment_ids") or []) if a is not None and _file_ok(a)]
        if not atts and item.get("doc_type"):
            # A census Max builds from typed members is regenerated under a new id, leaving the checklist's id stale.
            latest = (
                db.query(IntakeAttachment)
                .filter(IntakeAttachment.case_id == case.id, IntakeAttachment.doc_type == item["doc_type"])
                .order_by(IntakeAttachment.id.desc())
                .first()
            )
            atts = [latest] if latest is not None and _file_ok(latest) else []
        for att in atts:
            if (item["portal_document_id"], att.id) in seen:
                continue
            seen.add((item["portal_document_id"], att.id))
            out.append(
                {
                    "portal_document_id": item["portal_document_id"],
                    "path": att.storage_path,
                    "filename": att.filename or Path(att.storage_path).name,
                    "label": item["label"],
                }
            )
    return out


def _confirm_note(case: IntakeCase, block: Dict[str, Any], docs: List[Dict[str, Any]]) -> str:
    labels = []
    for d in docs:
        if d["label"] not in labels:
            labels.append(d["label"])
    return (
        f"The broker accepted the offer for {case.client_name or case.case_ref}. Max AI received and verified: "
        + ", ".join(labels)
        + ". Confirmed automatically on the broker's behalf."
    )


def finalize(db: Session, case: IntakeCase, cfg: Any, message: Any = None, *, notes: Optional[List[str]] = None) -> str:
    """Everything is verified: confirm on the portal (or queue it) according to the confirm_case Agent Setting."""
    from app.integrations.portal_session import acting_as

    # An inbound email runs as its mailbox's owner, who may not be signed in to the portal; confirm as the case's user.
    with acting_as(acting_user(db, case)):
        return _finalize(db, case, cfg, message, notes=notes)


def _finalize(db: Session, case: IntakeCase, cfg: Any, message: Any = None, *, notes: Optional[List[str]] = None) -> str:
    from app.agents.intake.portal_actions.executor import _action_config
    from app.agents.intake.portal_actions.handlers import PortalActionError
    from app.agents.intake.portal_actions.ledger import run_write
    from app.services import broker_comms

    block = block_of(case)
    nid = numeric_id(case)
    display = block.get("portal_case_number") or case.portal_case_id or case.case_ref
    docs = confirm_documents(db, case, block)
    note = _confirm_note(case, block, docs)
    slots = {"case_ref_or_portal_id": str(display), "note_text": note, "documents": docs}
    cfg_action = _action_config(db, "confirm_case")
    mode = str(cfg_action.get("mode") or "require_approval")
    allowed = cfg_action.get("allow_email", True)
    broker_comms.close_requests(db, case.id, RequestType.CONFIRMATION_DOCS)
    summary = f"Confirm {display} with {len(docs)} verified document(s)"

    if mode == "off" or not allowed:
        block["stage"] = STAGE_MANUAL
        _event(block, "All documents verified; confirm_case is Off, waiting for a person to confirm")
        save_block(case, block)
        _handoff(db, case, message, f"All confirmation documents are verified. Confirm the case on the Broker Portal yourself (the confirm_case action is Off). Files are on the case.")
        broker_comms.send_confirmation_update(db, case, cfg, reply_to=message, notes=notes or [], summary=status_lines(block), lines=[], final="manual")
        return "confirmation_manual"

    if mode == "require_approval":
        open_item = next(
            (
                r
                for r in db.query(ReviewItem).filter(ReviewItem.case_id == case.id, ReviewItem.reason == ReviewReason.PORTAL_ACTION, ReviewItem.status == ReviewStatus.OPEN)
                if (r.payload or {}).get("action_id") == "confirm_case"
            ),
            None,
        )
        payload = {
            "action_id": "confirm_case",
            "slots": slots,
            "portal_numeric_id": str(nid),
            "portal_display_id": display,
            "intake_case_id": case.id,
            "plan_summary": summary,
            "preview": [f"{d['label']}: {d['filename']}" for d in docs],
            "dry_run": True,
            "kind": "confirm_with_documents",
        }
        if open_item is None:
            db.add(
                ReviewItem(
                    case_id=case.id,
                    message_id=getattr(message, "id", None),
                    reason=ReviewReason.PORTAL_ACTION,
                    summary=summary[:2000],
                    payload=payload,
                    status=ReviewStatus.OPEN,
                )
            )
        else:
            open_item.payload = payload
        block["stage"] = STAGE_PENDING
        _event(block, "All documents verified; confirmation sent for approval")
        save_block(case, block)
        audit(db, "confirmation_pending_approval", "case", case.case_ref, case_id=case.id, details={"documents": len(docs)})
        broker_comms.send_confirmation_update(db, case, cfg, reply_to=message, notes=notes or [], summary=status_lines(block), lines=[], final="pending")
        return "confirmation_pending_approval"

    # auto
    try:
        result, run = run_write(
            db,
            action_id="confirm_case",
            numeric_id=str(nid),
            display=str(display),
            slots=slots,
            case=case,
            actor="agent:confirmation",
            channel="email",
            summary=summary,
        )
    except PortalActionError as exc:
        block["stage"] = STAGE_MANUAL
        _event(block, f"Confirm on the portal failed: {exc}")
        save_block(case, block)
        _handoff(db, case, message, f"All documents are verified but the portal refused the confirmation: {exc}")
        audit(db, "confirmation_failed", "case", case.case_ref, case_id=case.id, details={"error": str(exc)[:1000]})
        broker_comms.send_confirmation_update(db, case, cfg, reply_to=message, notes=notes or [], summary=status_lines(block), lines=[], final="manual")
        return "confirmation_failed"
    on_case_confirmed(db, case, result, cfg=cfg, message=message, verification=getattr(run, "verification", None))
    return "case_confirmed"


def on_case_confirmed(
    db: Session, case: Optional[IntakeCase], result: Any = None, *, cfg: Any = None, message: Any = None, verification: Any = None
) -> None:
    """The case is Confirmed on the portal (by Max, an approver, or anyone): close the loop. Idempotent."""
    from app.services import broker_comms

    if case is None:
        return
    block = block_of(case)
    if not block or block.get("stage") in (STAGE_CONFIRMED,):
        return
    if block.get("stage") not in ACTIVE_STAGES:
        return  # a plain confirm outside the document flow: the executor already replied
    block["stage"] = STAGE_CONFIRMED
    block["confirmed_at"] = _now().isoformat()
    uploaded = (result or {}).get("documents_uploaded") if isinstance(result, dict) else None
    _event(block, "Confirmed on the Broker Portal" + (f" with {len(uploaded)} document(s)" if uploaded else ""))
    save_block(case, block)
    case.status = CaseStatus.CONFIRMED
    broker_comms.close_requests(db, case.id, RequestType.CONFIRMATION_DOCS)
    for review in db.query(ReviewItem).filter(ReviewItem.case_id == case.id, ReviewItem.status == ReviewStatus.OPEN):
        if (review.payload or {}).get("kind") in ("confirmation_review", "confirmation_handoff", "confirm_with_documents"):
            review.status = ReviewStatus.APPROVED
            review.resolved_by = "agent"
            review.resolved_at = _now()
            review.resolution = {"action": "confirmed"}
    audit(db, "case_confirmed", "case", case.case_ref, case_id=case.id, details={"documents": uploaded, "verification": (verification or {}).get("text") if isinstance(verification, dict) else None})
    if cfg is None:
        from app.agents.intake.pipeline import IntakeConfig

        cfg = IntakeConfig.load(db)
    try:
        broker_comms.send_case_confirmed_email(db, case, cfg, reply_to=message or _reply_message(db, case), documents=uploaded or [], verification=verification)
    except Exception as exc:
        print(f"DEBUG: confirmed email failed for {case.case_ref}: {exc}")


def _mark_confirmed_on_portal(db: Session, case: IntakeCase, cfg: Any, message: Any, *, say: bool) -> str:
    """Someone already confirmed the case on the portal."""
    from app.services import broker_comms

    block = block_of(case)
    block["stage"] = STAGE_CONFIRMED
    block["confirmed_at"] = _now().isoformat()
    _event(block, "The case is Confirmed on the Broker Portal")
    save_block(case, block)
    case.status = CaseStatus.CONFIRMED
    broker_comms.close_requests(db, case.id, RequestType.CONFIRMATION_DOCS)
    if say:
        _say(db, case, cfg, message, "Good news: this case is already confirmed on our system, so nothing more is needed from you.")
    return "confirmation_already_confirmed"


# --------------------------------------------------------------------------- background sweep


def sweep(db: Session) -> int:
    """Worker tick: stop chasing confirmed / lost cases, pick up MAF decisions made by a person, finalize ready cases,
    and (when enabled) start the request for portal-created cases that just turned Emailed."""
    from app.agents.intake.pipeline import IntakeConfig
    from app.integrations.portal_session import acting_as

    if not enabled(db):
        return 0
    from sqlalchemy.exc import DBAPIError

    cfg = IntakeConfig.load(db)
    touched = 0
    db.commit()
    case_ids = [cid for (cid,) in db.query(IntakeCase.id).filter(_stage_col().in_(ACTIVE_STAGES)).limit(400).all()]
    # Each case is read under a row lock and saved on its own: the portal checks take seconds, and a copy read before
    # someone else saved the case (a review decision, an email) must not be written back over their work.
    for case_id in case_ids:
        try:
            case = (
                db.query(IntakeCase).filter(IntakeCase.id == case_id)
                .populate_existing().with_for_update(nowait=True).one_or_none()
            )
        except DBAPIError:
            db.rollback()
            continue
        if case is None or stage_of(case) not in ACTIVE_STAGES:
            db.commit()
            continue
        try:
            touched += _sweep_case(db, case, cfg)
            db.commit()
        except Exception as exc:
            db.rollback()
            print(f"DEBUG: confirmation sweep failed for case {case_id}: {exc}")
    if auto_send(db):
        for case in _unstarted_emailed(db, limit=200):
            try:
                if not _proactive_candidate(db, case):
                    continue
                if not (case.broker_email or "").strip():
                    continue  # stays on the Confirmations page for a person
                with acting_as(acting_user(db, case)):
                    start_collecting(db, case, cfg, trigger="portal_emailed", reply_to=None)
                touched += 1
            except Exception as exc:
                print(f"DEBUG: confirmation auto-start failed for {case.case_ref}: {exc}")
    touched += recheck_analysed(db)
    touched += watch(db)
    return touched


ANALYSE_PER_TICK = 15
RECHECK_HOURS = 12


def _stage_col():
    from sqlalchemy import cast
    from sqlalchemy.dialects.postgresql import JSONB

    return cast(IntakeCase.details, JSONB)["confirmation"]["stage"].astext


def _portal_status_col():
    from sqlalchemy import cast
    from sqlalchemy.dialects.postgresql import JSONB

    return cast(IntakeCase.details, JSONB)["portal_sync"]["display_status"].astext


def _newest_first():
    from sqlalchemy import text

    return text(
        "nullif(regexp_replace(coalesce(intake_cases.details::jsonb->>'portal_numeric_id', ''), '[^0-9]', '', 'g'), '')::bigint "
        "desc nulls last, intake_cases.id desc"
    )


def _unstarted_emailed(db: Session, limit: int) -> List[IntakeCase]:
    """Emailed / Offered cases (agent or Broker Portal) that have no confirmation checklist yet, newest first."""
    from sqlalchemy import or_

    from app.integrations.portal_case_sync import individual_case_clause

    status = _portal_status_col()
    return (
        db.query(IntakeCase)
        .filter(
            _stage_col().is_(None),
            IntakeCase.status != CaseStatus.CLOSED,
            or_(status.ilike("%emailed%"), status.ilike("%offered%")),
            individual_case_clause(),
        )
        .order_by(_newest_first())
        .limit(limit)
        .all()
    )


def _issued_on(case: IntakeCase) -> Optional[datetime]:
    sync = (case.details or {}).get("portal_sync") or {}
    raw = str(sync.get("display_issuance_date") or "").strip()
    for fmt in ("%d-%b-%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return case.created_at if case.created_at and case.created_at.tzinfo else (
        case.created_at.replace(tzinfo=timezone.utc) if case.created_at else None
    )


def watch_recent_draft_offers(
    db: Session,
    *,
    cases: Optional[List[IntakeCase]] = None,
    days: int = 3,
    max_checks: int = 3,
) -> int:
    """Catch UAT cases where an offer letter was generated/emailed and UAT's failed mailer reverted status to Draft.

    Checks run one at a time (the portal queues get-offer-letter calls): cases never checked come first, then the
    ones whose last "no offer letter yet" answer is oldest; cases with a fresh answer are skipped."""
    if not enabled(db):
        return 0
    since = _now() - timedelta(days=max(days, 1))
    if cases is None:
        from app.integrations.portal_case_sync import individual_case_clause

        status = _portal_status_col()
        pool = (
            db.query(IntakeCase)
            .filter(
                _stage_col().is_(None),
                IntakeCase.status != CaseStatus.CLOSED,
                status.ilike("%draft%"),
                individual_case_clause(),
            )
            .order_by(_newest_first())
            .limit(60)
            .all()
        )
    else:
        pool = [
            c for c in cases
            if c is not None
            and stage_of(c) is None
            and c.status != CaseStatus.CLOSED
            and "draft" in str(((c.details or {}).get("portal_sync") or {}).get("display_status") or "").lower()
        ]
    now_m = _time.monotonic()
    due: List[Tuple[float, int, IntakeCase, str]] = []
    for rank, c in enumerate(pool):
        nid = numeric_id(c)
        if not nid or not nid.isdigit():
            continue
        issued = _issued_on(c)
        if issued is not None and issued < since and cases is None:
            continue
        expiry = offer_check_expiry(nid)
        if expiry is not None and expiry > now_m:
            continue
        due.append((expiry if expiry is not None else float("-inf"), rank, c, nid))
    due.sort(key=lambda d: (d[0], d[1]))
    candidates = [(c, nid) for _exp, _rank, c, nid in due[: max(max_checks, 0)]]
    if not candidates:
        return 0

    done = 0
    for case, nid in candidates:
        if not portal_offer_sent(nid):
            continue
        try:
            analyse(
                db,
                case,
                trigger="portal_watch",
                note="Analysed: offer letter generated on the Broker Portal (UAT reverted status to Draft)",
            )
            done += 1
        except Exception as exc:
            save_block(
                case,
                {
                    "stage": STAGE_ANALYSED,
                    "items": [],
                    "error": str(exc)[:300],
                    "analysed_at": _now().isoformat(),
                    "trigger": "portal_watch",
                },
            )
            print(f"DEBUG: confirmation UAT-draft analysis failed for {case.case_ref}: {exc}")
            done += 1
        db.commit()
    return done


def watch(db: Session, limit: int = ANALYSE_PER_TICK) -> int:
    """Analyse Emailed cases that have no checklist yet (Broker Portal and agent cases), newest first, within the watch
    window. Writes to no one: the result shows on the Confirmations page."""
    if not enabled(db):
        return 0
    try:
        days = int(get_setting(db, "confirm_watch_days") or 60)
    except (TypeError, ValueError):
        days = 60
    since = _now() - timedelta(days=max(days, 1))
    done = 0
    for case in _unstarted_emailed(db, limit=limit * 4):
        if done >= limit:
            break
        issued = _issued_on(case)
        if issued is not None and issued < since:
            continue
        try:
            analyse(db, case, trigger="portal_watch", note=f"Analysed: the case is {(case.details or {}).get('portal_sync', {}).get('display_status') or 'Emailed'} on the Broker Portal")
        except Exception as exc:
            # Keep a marker so a case the portal refuses is not retried every tick (re-checked with the analysed ones).
            save_block(case, {"stage": STAGE_ANALYSED, "items": [], "error": str(exc)[:300], "analysed_at": _now().isoformat(),
                              "trigger": "portal_watch"})
            print(f"DEBUG: confirmation analysis failed for {case.case_ref}: {exc}")
        done += 1
    if done:
        db.commit()
    return done


def recheck_analysed(db: Session, limit: int = ANALYSE_PER_TICK) -> int:
    """Re-read analysed (not yet sent) cases every few hours: follow the portal status, refresh what is missing."""
    from app.integrations.portal_session import acting_as

    cutoff = (_now() - timedelta(hours=RECHECK_HOURS)).isoformat()
    from sqlalchemy import cast
    from sqlalchemy.dialects.postgresql import JSONB

    analysed_at = cast(IntakeCase.details, JSONB)["confirmation"]["analysed_at"].astext
    rows = (
        db.query(IntakeCase)
        .filter(_stage_col() == STAGE_ANALYSED, (analysed_at.is_(None)) | (analysed_at < cutoff))
        .order_by(_newest_first())
        .limit(limit)
        .all()
    )
    done = 0
    for case in rows:
        try:
            nid = numeric_id(case)
            with acting_as(acting_user(db, case)):
                ov = portal_overview(nid) if nid else None
                status_id = _status_id(ov)
                emailed_ok = is_emailed_status(nid, ov) if nid else False
            block = block_of(case)
            if status_id == 3:
                block["stage"] = STAGE_CONFIRMED
                block["confirmed_at"] = _now().isoformat()
                _event(block, "Confirmed on the Broker Portal")
                save_block(case, block)
            elif status_id == 4:
                block["stage"] = STAGE_CLOSED
                _event(block, "The case is Lost on the Broker Portal")
                save_block(case, block)
            elif status_id == 1 and not emailed_ok:
                details = dict(case.details or {})
                details.pop("confirmation", None)
                case.details = details
            elif emailed_ok:
                analyse(db, case, trigger="recheck")
            else:
                block["analysed_at"] = _now().isoformat()
                save_block(case, block)
            done += 1
        except Exception as exc:
            print(f"DEBUG: confirmation recheck failed for {case.case_ref}: {exc}")
    if done:
        db.commit()
    return done


def _proactive_candidate(db: Session, case: IntakeCase) -> bool:
    details = case.details or {}
    stamp = details.get("portal_emailed_at")
    if not stamp:
        return False
    try:
        at = datetime.fromisoformat(str(stamp))
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return _now() - at <= timedelta(days=7) and bool(numeric_id(case))


def _sweep_case(db: Session, case: IntakeCase, cfg: Any) -> int:
    from app.integrations.portal_session import acting_as
    from app.services import broker_comms

    nid = numeric_id(case)
    if not nid:
        return 0
    with acting_as(acting_user(db, case)):
        ov = portal_overview(nid)
        status_id = _status_id(ov)
        block = block_of(case)
        if status_id == 3 and block.get("stage") != STAGE_CONFIRMED:
            # Confirmed on the portal (by an approver or the team).
            if block.get("stage") == STAGE_PENDING:
                on_case_confirmed(db, case, {}, cfg=cfg)
            else:
                _mark_confirmed_on_portal(db, case, cfg, None, say=False)
            return 1
        if status_id == 1 and not is_emailed_status(nid, ov) and block.get("stage") in (STAGE_COLLECTING, STAGE_PENDING, STAGE_MANUAL):
            # The portal moved the case back to Draft (its own quotation email failed, or someone edited it): the case
            # cannot be confirmed from Draft, so stop chasing, keep the record, and let a person look at it.
            details = dict(case.details or {})
            history = list(details.get("confirmation_history") or [])
            _event(block, "The case went back to Draft on the Broker Portal; document request paused")
            history.append(block)
            details["confirmation_history"] = history[-3:]
            details.pop("confirmation", None)
            case.details = details
            broker_comms.close_requests(db, case.id, RequestType.CONFIRMATION_DOCS)
            _handoff(db, case, None, "The case went back to Draft on the Broker Portal after it was Emailed (the portal's quotation email may have failed), so the confirmation documents are no longer being chased. Re-issue the offer letter; Max will ask for the documents again when the broker replies.")
            return 1
        if status_id == 4:
            block["stage"] = STAGE_CLOSED
            _event(block, "The case is Lost on the Broker Portal; stopped chasing documents")
            save_block(case, block)
            broker_comms.close_requests(db, case.id, RequestType.CONFIRMATION_DOCS)
            return 1
        if block.get("stage") in (STAGE_COLLECTING, STAGE_MANUAL):
            before = [(i["key"], i["status"]) for i in _items(block)]
            refresh_from_case(db, case, block)
            save_block(case, block)
            after = [(i["key"], i["status"]) for i in _items(block)]
            if block.get("stage") == STAGE_COLLECTING and ready(case):
                finalize(db, case, cfg, None)
                return 1
            return 1 if before != after else 0
    return 0
