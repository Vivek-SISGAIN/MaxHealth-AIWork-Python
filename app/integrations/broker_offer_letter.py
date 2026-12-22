"""
Generate and download a MaxHealth offer letter the same way the broker portal wizard does.

Frontend path (ClientApp):
  GET  /api/case/get-quotation-summary/{caseID}
  POST /api/case/get-offer-letter      → { fileUrl }
  POST /api/case/send-offer-letter     → persist on the case
  GET  /api/case/get-offer-letter/{id} → existing file

Flags mirror QuotationOption for a new (non-renewal) individual case:
  isSendToBroker=false, isFromWizard=true, breakdowns off.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urljoin, urlparse

import httpx

from app.integrations.broker_case_create import BrokerCaseCreator


def _safe_filename(name: str, fallback: str = "OfferLetter.pdf") -> str:
    cleaned = re.sub(r"[^\w.\-]+", "_", (name or "").strip())[:120]
    return cleaned or fallback


def _resolve_file_url(creator: BrokerCaseCreator, file_url: str) -> str:
    raw = (file_url or "").strip()
    if not raw:
        return ""
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    return urljoin(creator.broker_base.rstrip("/") + "/", raw.lstrip("/"))


def _candidate_urls(url: str) -> list:
    """The portal reports /api/offerletter/<file> but serves the static PDF at /offerletter/<file>."""
    urls = [url]
    parsed = urlparse(url)
    if "/api/" in parsed.path:
        urls.append(parsed._replace(path=parsed.path.replace("/api/", "/", 1)).geturl())
    return urls


def _download_bytes(creator: BrokerCaseCreator, file_url: str) -> tuple:
    """Download the PDF; returns (bytes, working_url)."""
    url = _resolve_file_url(creator, file_url)
    if not url:
        raise RuntimeError("Offer letter response had no fileUrl")
    last_status = 0
    for candidate in _candidate_urls(url):
        resp = creator.http.get(candidate, headers=creator._headers(), follow_redirects=True, timeout=120.0)
        if resp.status_code >= 400:
            # Some portals serve static files without the API bearer.
            resp = creator.http.get(candidate, follow_redirects=True, timeout=120.0)
        last_status = resp.status_code
        if resp.status_code >= 400:
            continue
        data = resp.content or b""
        if len(data) < 100:
            raise RuntimeError("Offer letter download was empty")
        return data, candidate
    raise RuntimeError(f"Could not download offer letter ({last_status}): {url[:180]}")


def _extract_file_payload(body: Any) -> Dict[str, str]:
    """Pull fileUrl / fileName from portal offer-letter responses."""
    if not isinstance(body, dict):
        return {}
    data = body.get("data")
    if isinstance(data, str) and data.strip():
        return {"file_url": data.strip(), "filename": ""}
    if not isinstance(data, dict):
        data = body
    file_url = (
        data.get("fileUrl")
        or data.get("FileUrl")
        or data.get("url")
        or data.get("path")
        or ""
    )
    filename = data.get("fileName") or data.get("FileName") or ""
    return {"file_url": str(file_url or ""), "filename": str(filename or "")}


def download_offer_letter_pdf(file_url: str) -> tuple:
    """Download an offer-letter PDF the portal reported; returns (bytes, working_url)."""
    creator = BrokerCaseCreator()
    creator.ensure_auth()
    return _download_bytes(creator, str(file_url))


# Broker Portal CASE_STATUS_CATEGORY — keep in sync with the portal frontend.
CASE_STATUS_DRAFT = 1
CASE_STATUS_CONFIRMED = 3  # the portal frontend calls this SOLD
CASE_STATUS_LOST = 4
CASE_STATUS_EMAILED = 5


def case_status_id(portal_case_id: str | int, creator: Optional[BrokerCaseCreator] = None) -> Optional[int]:
    """The portal's current caseStatusID for a case (None when it cannot be read)."""
    try:
        if creator is None:
            creator = BrokerCaseCreator()
            creator.ensure_auth()
        resp = creator.http.get(
            f"{creator.broker_base}/api/case/overview/{str(portal_case_id).strip()}/0/0",
            headers=creator._headers(),
            timeout=60.0,
        )
        ov = ((resp.json() if resp.content else {}) or {}).get("data") or {}
        raw = ov.get("caseStatusID")
        return int(raw) if raw is not None else None
    except Exception:
        return None
# Broker Portal PRODUCT_LINE.MAXWELL
MAXWELL_PRODUCT_ID = 18


def overview_is_maxwell(ov: Dict[str, Any]) -> bool:
    """True when the case product is MaxWell (Individual product line)."""
    if not isinstance(ov, dict):
        return False
    for key in ("healthInsuranceProductID", "productID", "ProductID"):
        raw = ov.get(key)
        try:
            if raw is not None and int(raw) == MAXWELL_PRODUCT_ID:
                return True
        except (TypeError, ValueError):
            pass
    name = str(
        ov.get("healthInsuranceProductName")
        or ov.get("productName")
        or ov.get("ProductName")
        or ""
    ).lower().replace(" ", "")
    return "maxwell" in name


def overview_is_individual(ov: Dict[str, Any]) -> bool:
    """True when target group is Individual (1)."""
    if not isinstance(ov, dict):
        return False
    for key in ("targetGroupCategory", "targetGroupID", "targetGroupCategoryID"):
        try:
            if ov.get(key) is not None and int(ov.get(key)) == 1:
                return True
        except (TypeError, ValueError):
            pass
    name = str(ov.get("targetGroupCategoryName") or ov.get("targetGroup") or "").lower()
    return "individual" in name


def assert_can_generate_offer_letter(portal_case_id: str | int, creator: Optional[BrokerCaseCreator] = None) -> Dict[str, Any]:
    """
    Same rules as the portal's GENERATE OFFER button (case-overview.tsx):
      * the case must be in Draft (not Emailed / Confirmed / Lost ...),
      * no pending wanted variation,
      * no compliance error — except MaxWell, where the agent does not pre-block on
        DHA/DOH minimum-premium compliance (business rule for Individual MaxWell),
      * the quotation summary must load (the portal stops and shows its message otherwise).
    Returns the quotation summary data. Raises RuntimeError with the portal's reason otherwise.
    Viewing an offer letter that already exists never goes through this check.
    """
    numeric = str(portal_case_id).strip()
    if creator is None:
        creator = BrokerCaseCreator()
        creator.ensure_auth()

    ov_resp = creator.http.get(
        f"{creator.broker_base}/api/case/overview/{numeric}/0/0", headers=creator._headers(), timeout=60.0
    )
    ov_body = ov_resp.json() if ov_resp.content else {}
    ov = (ov_body.get("data") if isinstance(ov_body, dict) else None) or {}
    if ov_resp.status_code >= 400 or not isinstance(ov, dict):
        raise RuntimeError(f"could not read the case from the portal ({ov_resp.status_code})")

    display = ov.get("caseNumber") or numeric
    status_id = ov.get("caseStatusID")
    status_name = ov.get("caseStatusName") or "not Draft"
    if status_id is not None and int(status_id) != CASE_STATUS_DRAFT:
        raise RuntimeError(
            f"{display} is {status_name}. The portal only generates an offer letter while a case is in Draft "
            "(an Emailed case needs a new version first)"
        )
    if ov.get("hasWantedVariation"):
        raise RuntimeError(
            f"{display} has a wanted variation awaiting approval, so the portal does not allow generating an offer yet"
        )
    # MaxWell: agent does not treat DHA/DOH min-premium compliance as a hard pre-block.
    # (Portal API may still enforce it until portal ops adjusts that separately.)
    if ov.get("hasComplianceError") and not overview_is_maxwell(ov):
        issues = ov.get("complianceIssues") or []
        detail = ""
        if isinstance(issues, list) and issues:
            texts = [str(i.get("message") or i.get("description") or i) if isinstance(i, dict) else str(i) for i in issues]
            detail = ": " + "; ".join(texts[:3])
        raise RuntimeError(f"{display} has compliance issues to resolve first{detail}")

    summary_resp = creator.http.get(
        f"{creator.broker_base}/api/case/get-quotation-summary/{numeric}", headers=creator._headers(), timeout=60.0
    )
    summary_body = summary_resp.json() if summary_resp.content else {}
    if not (isinstance(summary_body, dict) and summary_body.get("isSuccess")):
        msg = (summary_body.get("message") if isinstance(summary_body, dict) else None) or "quotation summary unavailable"
        raise RuntimeError(f"the portal's quotation summary check failed — {msg}")
    return summary_body.get("data") or {}


def case_is_renewal(portal_case_id: str | int, creator: Optional[BrokerCaseCreator] = None) -> bool:
    """Portal rule (redux case.ts): isRenewal || renewalFromCaseID > 0 || quotationFrom === 2."""
    try:
        if creator is None:
            creator = BrokerCaseCreator()
            creator.ensure_auth()
        resp = creator.http.get(
            f"{creator.broker_base}/api/case/overview/{str(portal_case_id).strip()}/0/0",
            headers=creator._headers(),
            timeout=60.0,
        )
        ov = ((resp.json() if resp.content else {}) or {}).get("data") or {}
        return bool(ov.get("isRenewal")) or int(ov.get("renewalFromCaseID") or 0) > 0 or ov.get("quotationFrom") == 2
    except Exception:
        return False


def fetch_existing_offer_letter(portal_case_id: str | int) -> Dict[str, Any]:
    """GET existing offer letter on the case (no regenerate / no date checks)."""
    numeric = str(portal_case_id).strip()
    creator = BrokerCaseCreator()
    creator.ensure_auth()
    resp = creator.http.get(
        f"{creator.broker_base}/api/case/get-offer-letter/{numeric}",
        headers=creator._headers(),
        timeout=60.0,
    )
    body = resp.json() if resp.content else {}
    if resp.status_code >= 400 or (isinstance(body, dict) and body.get("isSuccess") is False):
        raise RuntimeError(body.get("message") if isinstance(body, dict) else f"HTTP {resp.status_code}")
    extracted = _extract_file_payload(body)
    if not extracted.get("file_url"):
        raise RuntimeError(body.get("message") if isinstance(body, dict) else "No offer letter file on case")
    return {
        "file_url": extracted["file_url"],
        "filename": extracted.get("filename") or f"OfferLetter-{numeric}.pdf",
        "source": "existing",
        "message": body.get("message") if isinstance(body, dict) else None,
    }


def generate_and_store_offer_letter(
    portal_case_id: str | int,
    *,
    dest_dir: Optional[str] = None,
    is_rate_sheet_view: bool = False,
    prefer_existing: bool = True,
    persist_on_case: bool = True,
) -> Dict[str, Any]:
    """
    Fetch or create the offer letter PDF on the broker portal and save a local copy.

    Prefer an already-generated letter when present — quotation-summary can fail on
    past policy start dates even when a PDF already exists on the case.
    """
    numeric = str(portal_case_id).strip()
    if not numeric:
        raise ValueError("portal_case_id is required")

    creator = BrokerCaseCreator()
    creator.ensure_auth()

    summary: Dict[str, Any] = {}
    file_url = ""
    filename_hint = ""
    source = "generated"
    send_body: Dict[str, Any] = {}

    # A Draft case only becomes Emailed when send-offer-letter runs. Viewing a letter that already exists
    # (GET get-offer-letter) never changes the status, so a Draft case always goes through generate + send.
    status_before = case_status_id(numeric, creator)
    if status_before == CASE_STATUS_DRAFT:
        prefer_existing = False

    if prefer_existing:
        try:
            existing = fetch_existing_offer_letter(numeric)
            file_url = existing["file_url"]
            filename_hint = existing.get("filename") or ""
            source = "existing"
        except Exception:
            file_url = ""

    if not file_url and status_before == CASE_STATUS_DRAFT:
        try:
            summary = assert_can_generate_offer_letter(numeric, creator)
        except RuntimeError as gate_exc:
            # The portal will not let this Draft case become Emailed right now (past start date, wanted variation,
            # compliance). A letter that already exists can still be shared, but the status stays Draft.
            try:
                existing = fetch_existing_offer_letter(numeric)
            except Exception:
                raise gate_exc from None
            file_url = existing["file_url"]
            filename_hint = existing.get("filename") or ""
            source = "existing"
            print(f"WARNING: case {numeric} stays Draft: {gate_exc}")

    if not file_url:
        # No letter on the case yet → generating one must follow the portal's rules exactly
        # (Draft only, no wanted variation / compliance error, quotation summary must load).
        summary = assert_can_generate_offer_letter(numeric, creator)
        summary_error = None

        payload = {
            "caseID": int(numeric) if numeric.isdigit() else numeric,
            "isSendToBroker": False,
            "isRateSheetView": bool(is_rate_sheet_view),
            "isPremiumBreakdown": False,
            "isVariationBreakdown": False,
            "isShowVariation": False,
            "isFromWizard": True,
            "isRenewal": case_is_renewal(numeric, creator),
        }
        gen = creator.http.post(
            f"{creator.broker_base}/api/case/get-offer-letter",
            json=payload,
            headers=creator._headers(),
            timeout=120.0,
        )
        gen_body = gen.json() if gen.content else {}
        if not gen_body.get("isSuccess"):
            # Last chance: existing letter (in case POST failed but GET works)
            try:
                existing = fetch_existing_offer_letter(numeric)
                file_url = existing["file_url"]
                filename_hint = existing.get("filename") or ""
                source = "existing"
            except Exception:
                hint = f" ({summary_error})" if summary_error else ""
                portal_msg = str((gen_body.get("message") if isinstance(gen_body, dict) else None) or gen.text[:240] or "")
                low = portal_msg.lower()
                if "compliance" in low or "minimum premium" in low or "below" in low:
                    ov_now = {}
                    try:
                        ov_r = creator.http.get(
                            f"{creator.broker_base}/api/case/overview/{numeric}/0/0",
                            headers=creator._headers(),
                            timeout=60.0,
                        )
                        ov_now = ((ov_r.json() if ov_r.content else {}) or {}).get("data") or {}
                    except Exception:
                        ov_now = {}
                    if overview_is_maxwell(ov_now):
                        raise RuntimeError(
                            f"{portal_msg} — This is a MaxWell case; Max AI does not treat DHA/DOH "
                            "minimum-premium compliance as a hard stop, but the Broker Portal API still "
                            "rejected generate-offer. Raise the member premium (apply raise / loading) "
                            "or ask portal ops to clear the flag. I did not change any .NET code."
                            f"{hint}"
                        ) from None
                raise RuntimeError(
                    f"get-offer-letter failed: {portal_msg}{hint}"
                ) from None
        else:
            extracted = _extract_file_payload(gen_body)
            file_url = extracted.get("file_url") or ""
            filename_hint = extracted.get("filename") or ""

        if persist_on_case and file_url and source == "generated":
            send = creator.http.post(
                f"{creator.broker_base}/api/case/send-offer-letter",
                json=payload,
                headers=creator._headers(),
                timeout=120.0,
            )
            send_body = send.json() if send.content else {}
            send_data = send_body.get("data") if isinstance(send_body, dict) else None
            if isinstance(send_data, dict):
                file_url = (
                    send_data.get("fileUrl")
                    or send_data.get("FileUrl")
                    or file_url
                )

    if not file_url:
        raise RuntimeError("Offer letter response had no fileUrl")

    pdf_bytes, file_url = _download_bytes(creator, str(file_url))  # keep the URL that actually serves the PDF
    parsed_name = Path(urlparse(str(file_url)).path).name
    filename = _safe_filename(
        filename_hint
        or (parsed_name if parsed_name.lower().endswith(".pdf") else f"OfferLetter-{numeric}.pdf")
    )

    out_dir = Path(dest_dir or os.environ.get("INTAKE_STORAGE_DIR") or "/tmp/maxhealth-intake")
    out_dir.mkdir(parents=True, exist_ok=True)
    local_path = out_dir / f"offer-letter-{numeric}-{filename}"
    local_path.write_bytes(pdf_bytes)

    # Read back: the portal must now show the case as Emailed (the offer is on the case, not just previewed).
    status_after = case_status_id(numeric, creator)
    if status_before == CASE_STATUS_DRAFT and source == "generated" and status_after == CASE_STATUS_EMAILED:
        # The portal emails the quotation in the background and moves the case back to Draft when that fails (it
        # retries for about 30-40 seconds first). Only call the case Emailed once it has stayed Emailed.
        import time

        for _ in range(5):
            time.sleep(10)
            later = case_status_id(numeric, creator)
            if later is not None and later != CASE_STATUS_EMAILED:
                status_after = later
                print(f"WARNING: case {numeric} went back to status {later} after the offer letter was sent (portal email failed?)")
                break
    if status_before == CASE_STATUS_DRAFT and status_after is not None and status_after != CASE_STATUS_EMAILED:
        print(f"WARNING: offer letter generated for {numeric} but the portal status is {status_after}, not Emailed")

    return {
        "file_url": str(file_url),
        "local_path": str(local_path),
        "filename": filename,
        "quotation_summary": summary,
        "source": source,
        "send_ok": bool(send_body.get("isSuccess")) if isinstance(send_body, dict) else (source == "existing"),
        "send_message": (send_body.get("message") if isinstance(send_body, dict) else None),
        "bytes_len": len(pdf_bytes),
        "status_before": status_before,
        "status_after": status_after,
        "emailed": status_after == CASE_STATUS_EMAILED,
    }
