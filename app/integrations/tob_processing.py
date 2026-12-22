"""
TOB helpers for intake: detect attached Table of Benefits, ask for it in mail when missing,
and run extract-benefits + plan-variations when a TOB is present.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.models import DocType, IntakeCase

TOB_ASK_ITEM = (
    "Optional but recommended: attach your current Table of Benefits (TOB) PDF "
    "(benefit schedule) so we can match benefits and plan variations accurately"
)
TOB_ASK_ON_MAF = (
    "Optional: on the Medical Application Form you can upload your current Table of Benefits (TOB) PDF before submitting, "
    "or reply to this email with the TOB attached"
)


def case_has_tob(case: IntakeCase) -> bool:
    details = case.details or {}
    if details.get("tob_received") or details.get("tob_analysis"):
        return True
    for a in case.attachments or []:
        if _attachment_is_tob(a):
            return True
    return False


def _attachment_is_tob(a: Any) -> bool:
    dtype = str(getattr(a, "doc_type", None) or (a.get("doc_type") if isinstance(a, dict) else "") or "").lower()
    name = str(getattr(a, "filename", None) or (a.get("filename") if isinstance(a, dict) else "") or "").lower()
    path = str(getattr(a, "storage_path", None) or (a.get("storage_path") if isinstance(a, dict) else "") or "")
    if dtype in DocType.CONFIRMATION_TYPES:
        return False  # the client's signed copy is a confirmation document, not the current TOB
    if dtype in (DocType.TOB, "tob", "table_of_benefits", "benefits", "benefit"):
        return True
    if "tob" in name or "table of benefit" in name or "table_of_benefit" in name or "benefit schedule" in name:
        return True
    return bool(path) and Path(path).is_file() and dtype == DocType.TOB


def tob_paths_for_case(case: IntakeCase, extra: Optional[Sequence[Dict[str, Any]]] = None) -> List[str]:
    paths: List[str] = []
    seen = set()
    for source in (list(case.attachments or []), list(extra or [])):
        for a in source:
            if not _attachment_is_tob(a):
                continue
            path = getattr(a, "storage_path", None) if not isinstance(a, dict) else a.get("storage_path")
            if path and path not in seen and Path(path).is_file():
                seen.add(path)
                paths.append(path)
    return paths


def with_tob_ask(items: List[str], case: IntakeCase, *, for_maf_link: bool = False) -> List[str]:
    """Append the optional TOB ask once when the case has no TOB yet."""
    out = list(items or [])
    if case_has_tob(case):
        return out
    if any("table of benefits" in (i or "").lower() or "(tob)" in (i or "").lower() for i in out):
        return out
    out.append(TOB_ASK_ON_MAF if for_maf_link else TOB_ASK_ITEM)
    return out


def attach_client_tob(
    db: Session,
    case: IntakeCase,
    content: bytes,
    filename: str,
    content_type: Optional[str] = None,
) -> Dict[str, Any]:
    """Store a client-uploaded TOB on the case and run benefit extraction when possible."""
    from app.agents.models import IntakeAttachment
    from app.agents.storage import save_bytes

    if not content:
        raise ValueError("TOB file is empty")
    name = (filename or "table-of-benefits.pdf").strip() or "table-of-benefits.pdf"
    meta = save_bytes(content, name)
    row = IntakeAttachment(
        case_id=case.id,
        filename=name,
        content_type=content_type or "application/pdf",
        size_bytes=meta["size_bytes"],
        sha256=meta["sha256"],
        storage_path=meta["storage_path"],
        doc_type=DocType.TOB,
        doc_type_confidence=1.0,
        extraction_status="pending",
    )
    db.add(row)
    db.flush()
    details = dict(case.details or {})
    details["tob_received"] = True
    details["tob_source"] = "client_maf_form"
    case.details = details
    audit(
        db,
        "tob_uploaded_by_client",
        "case",
        case.case_ref,
        case_id=case.id,
        details={"filename": name, "attachment_id": row.id, "size_bytes": meta["size_bytes"]},
    )
    analysis = process_tob_for_case(db, case, [meta["storage_path"]])
    row.extraction_status = "done" if analysis else "stored"
    return {"attachment_id": row.id, "filename": name, "analysis": bool(analysis)}


def process_tob_for_case(
    db: Session,
    case: IntakeCase,
    tob_paths: Optional[List[str]] = None,
    *,
    female: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    """
    Run extract-benefits + plan-variations for attached TOB files.
    Stores results on case.details['tob_analysis']. Best-effort portal TOB upload when live.
    """
    paths = tob_paths or tob_paths_for_case(case)
    if not paths:
        return None

    from app.integrations.broker_case_create import BrokerCaseCreator

    emirate = case.emirate or "Dubai"
    if female is None:
        female = any(str(m.gender or "").lower() in ("f", "female", "2") for m in (case.members or []))

    creator = BrokerCaseCreator()
    analysis: Dict[str, Any] = {"tob_files": [Path(p).name for p in paths]}
    try:
        # Resolve plan_id first — plan-variations API requires it on each TOB.
        plan_id = None
        try:
            from app.integrations.family_units import family_unit_summary

            fam = family_unit_summary(case.members or [])
            analyze = creator.analyze_tob(
                total_members=max(1, int(fam["family_count"] or 1)),
                tob_paths=paths,
                category="A",
                location=str(emirate),
                manual=False,
            )
            analysis["analyze_tob"] = {
                "plan_id": analyze.get("plan_id"),
                "product_id": analyze.get("product_id"),
                "recommendations": analyze.get("recommendations"),
            }
            plan_id = analyze.get("plan_id")
        except Exception as analyze_exc:
            analysis["analyze_tob_error"] = str(analyze_exc)[:500]
            print(f"DEBUG: analyze-tob during TOB process failed for {case.case_ref}: {analyze_exc}")

        extract = creator.extract_benefits(paths, category="A", location=str(emirate))
        analysis["extract_benefits"] = extract
        if extract and plan_id:
            variations = creator.plan_variations(extract, female=bool(female), plan_id=int(plan_id))
            analysis["plan_variations"] = variations
        elif extract and not plan_id:
            analysis["plan_variations_skipped"] = "no plan_id from analyze-tob"
    except Exception as exc:
        analysis["error"] = str(exc)[:1000]
        print(f"DEBUG: TOB benefit extraction failed for {case.case_ref}: {exc}")

    # Best-effort: upload TOB binaries to broker portal when the case already exists there.
    # .NET upload-tobs associates reliably with the numeric case id (not only DisplayID).
    if case.portal_case_id and not str(case.portal_case_id).startswith("STUB-"):
        try:
            details_now = case.details or {}
            numeric = str(details_now.get("portal_numeric_id") or "").strip()
            upload_id = numeric or str(case.portal_case_id)
            analysis["portal_tob_upload"] = _upload_tobs_to_portal(
                creator, paths, portal_case_id=upload_id
            )
        except Exception as exc:
            analysis["portal_tob_upload_error"] = str(exc)[:500]
            print(f"DEBUG: portal TOB upload failed for {case.case_ref}: {exc}")

    details = dict(case.details or {})
    details["tob_received"] = True
    details["tob_analysis"] = analysis
    case.details = details
    audit(
        db,
        "tob_processed",
        "case",
        case.case_ref,
        case_id=case.id,
        details={
            "files": analysis.get("tob_files"),
            "has_extract": bool(analysis.get("extract_benefits")),
            "has_variations": bool(analysis.get("plan_variations")),
            "error": analysis.get("error"),
        },
    )
    return analysis


def _upload_tobs_to_portal(
    creator: Any, paths: List[str], *, portal_case_id: Optional[str] = None
) -> Dict[str, Any]:
    files = []
    handles = []
    try:
        from app.integrations.portal_files import ensure_pdf

        for i, path in enumerate(paths):
            path = ensure_pdf(str(path))  # upload-tobs accepts PDF only
            fh = open(path, "rb")
            handles.append(fh)
            files.append(("files", (Path(path).name or f"tob_{i}.pdf", fh, "application/pdf")))
        headers = {"Authorization": f"bearer {creator.ensure_auth()}"}
        data: Dict[str, str] = {}
        # .NET upload-tobs associates files when case id / display id is provided.
        if portal_case_id:
            data["caseID"] = str(portal_case_id)
            data["caseId"] = str(portal_case_id)
            data["displayID"] = str(portal_case_id)
        resp = creator.http.post(
            f"{creator.broker_base}/api/case/upload-tobs",
            data=data or None,
            files=files,
            headers=headers,
        )
        body = resp.json() if resp.content else {}
        payload = body.get("data") if isinstance(body, dict) else body
        file_names: Any = payload
        if isinstance(payload, dict):
            file_names = payload.get("tobFileNames") or payload.get("fileNames") or payload.get("data") or ""
        msg = (body.get("message") if isinstance(body, dict) else None) or ""
        ok = resp.status_code < 400
        if isinstance(body, dict) and "isSuccess" in body:
            ok = bool(body.get("isSuccess"))
        return {
            "status": resp.status_code,
            "case_id": portal_case_id,
            "data": payload,
            "message": msg,
            "is_success": ok,
            "file_names": file_names,
        }
    finally:
        for fh in handles:
            try:
                fh.close()
            except Exception:
                pass
