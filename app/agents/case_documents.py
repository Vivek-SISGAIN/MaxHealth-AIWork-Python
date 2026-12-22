"""Keep a case's Documents section in step with the offer letters on the Broker Portal.

The portal shows one offer letter per case. The agent mirrors it as an ``IntakeAttachment``
(``doc_type="offer_letter"``) so it appears under the case's Documents tab and can be downloaded
from there — whether it was generated in the past on the portal, or just now by Max AI.
Never raises: a document hiccup must not break a case open or a portal action.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.models import DocType, IntakeAttachment, IntakeCase

log = logging.getLogger(__name__)

# How often an open case may re-check the portal for a letter that appeared / changed (seconds).
CHECK_INTERVAL_SECONDS = 600
NO_LETTER_INTERVAL_SECONDS = 90


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _pdf_name(name: str, fallback: str) -> str:
    cleaned = re.sub(r"[^\w.\-]+", "_", (name or "").strip())[:150] or fallback
    return cleaned if cleaned.lower().endswith(".pdf") else f"{cleaned}.pdf"


def _offer_rows(db: Session, case: IntakeCase) -> list:
    return (
        db.query(IntakeAttachment)
        .filter(IntakeAttachment.case_id == case.id, IntakeAttachment.doc_type == DocType.OFFER_LETTER)
        .order_by(IntakeAttachment.id)
        .all()
    )


def attach_offer_letter(
    db: Session,
    case: IntakeCase,
    *,
    filename: str,
    pdf_bytes: Optional[bytes] = None,
    local_path: Optional[str] = None,
    file_url: Optional[str] = None,
    source: str = "generated",
    actor: str = "agent",
) -> Optional[IntakeAttachment]:
    """Idempotently register an offer-letter PDF under the case's Documents. Returns the row (or None)."""
    from app.agents.storage import save_bytes

    try:
        if pdf_bytes is None:
            if not local_path or not Path(local_path).is_file():
                return None
            pdf_bytes = Path(local_path).read_bytes()
        if len(pdf_bytes) < 100:
            return None

        name = _pdf_name(filename, f"OfferLetter-{case.case_ref}.pdf")
        meta = save_bytes(pdf_bytes, name)
        rows = _offer_rows(db, case)

        for row in rows:
            if row.sha256 == meta["sha256"]:
                return row  # exactly this letter is already in Documents

        same_name = next((r for r in rows if r.filename == name), None)
        if same_name is not None:  # the portal regenerated the letter under the same file name
            same_name.sha256 = meta["sha256"]
            same_name.size_bytes = meta["size_bytes"]
            same_name.storage_path = meta["storage_path"]
            same_name.extraction_status = source[:30]
            row = same_name
            action = "offer_letter_document_updated"
        else:
            row = IntakeAttachment(
                case_id=case.id,
                message_id=None,
                filename=name,
                content_type="application/pdf",
                size_bytes=meta["size_bytes"],
                sha256=meta["sha256"],
                storage_path=meta["storage_path"],
                doc_type=DocType.OFFER_LETTER,
                doc_type_confidence=1.0,
                extraction_status=source[:30],
            )
            db.add(row)
            action = "offer_letter_document_added"
        db.flush()

        details = dict(case.details or {})
        details["offer_letter_document_id"] = row.id
        if file_url:
            details["offer_letter_file_url"] = file_url
        details["offer_letter_filename"] = name
        case.details = details
        audit(
            db,
            action,
            "attachment",
            row.id,
            case_id=case.id,
            actor=actor,
            details={"filename": name, "bytes": meta["size_bytes"], "source": source, "file_url": file_url},
        )
        return row
    except Exception as exc:  # never break the caller
        log.warning("could not register offer letter for %s: %s", getattr(case, "case_ref", "?"), exc)
        return None


def attach_portal_file(
    db: Session,
    case: IntakeCase,
    file: Dict[str, Any],
    *,
    doc_type: str = DocType.OTHER,
    actor: str = "agent",
) -> Optional[IntakeAttachment]:
    """Register a file the portal produced (census list, rate sheet, renewal offer …) under Documents."""
    try:
        sha = file.get("sha256")
        for row in db.query(IntakeAttachment).filter(IntakeAttachment.case_id == case.id).all():
            if sha and row.sha256 == sha:
                return row
        row = IntakeAttachment(
            case_id=case.id,
            message_id=None,
            filename=file.get("filename"),
            content_type=file.get("content_type") or "application/octet-stream",
            size_bytes=file.get("size_bytes"),
            sha256=sha,
            storage_path=file.get("storage_path"),
            doc_type=doc_type,
            doc_type_confidence=1.0,
            extraction_status="portal",
        )
        db.add(row)
        db.flush()
        audit(
            db,
            "portal_file_added",
            "attachment",
            row.id,
            case_id=case.id,
            actor=actor,
            details={"filename": file.get("filename"), "bytes": file.get("size_bytes"), "doc_type": doc_type},
        )
        return row
    except Exception as exc:
        log.warning("could not register portal file for %s: %s", getattr(case, "case_ref", "?"), exc)
        return None


def sync_portal_offer_letter(
    db: Session,
    case: IntakeCase,
    numeric_id: str,
    *,
    force: bool = False,
    ignore_throttle: bool = False,
    actor: str = "agent",
) -> Optional[IntakeAttachment]:
    """
    If the portal already has an offer letter on this case, make sure it is in Documents.
    Throttled (CHECK_INTERVAL_SECONDS) unless ``force`` / ``ignore_throttle``; a case with no letter
    costs one cheap GET. ``force`` also re-downloads a letter whose file name is already stored.
    """
    from app.integrations.broker_offer_letter import download_offer_letter_pdf, fetch_existing_offer_letter

    try:
        details = dict(case.details or {})
        if not force and not ignore_throttle and details.get("offer_letter_checked_at"):
            try:
                age = (_now() - datetime.fromisoformat(str(details["offer_letter_checked_at"]))).total_seconds()
                interval = CHECK_INTERVAL_SECONDS if details.get("offer_letter_document_id") else NO_LETTER_INTERVAL_SECONDS
                if age < interval:
                    return None
            except ValueError:
                pass
        details["offer_letter_checked_at"] = _now().isoformat()
        case.details = details

        try:
            existing = fetch_existing_offer_letter(numeric_id)
        except Exception:
            return None  # the portal has no letter for this case (yet)

        file_url = str(existing.get("file_url") or "")
        url_name = Path(urlparse(file_url).path).name
        wanted_name = _pdf_name(url_name or existing.get("filename") or "", f"OfferLetter-{numeric_id}.pdf")
        if not force and any(r.filename == wanted_name for r in _offer_rows(db, case)):
            return None  # already in Documents; skip the download

        pdf_bytes, working_url = download_offer_letter_pdf(file_url)
        return attach_offer_letter(
            db,
            case,
            filename=wanted_name,
            pdf_bytes=pdf_bytes,
            file_url=working_url,
            source="portal",
            actor=actor,
        )
    except Exception as exc:
        log.warning("offer letter sync failed for %s: %s", getattr(case, "case_ref", "?"), exc)
        return None


def needs_offer_letter_check(case: IntakeCase) -> bool:
    """Cheap, no-I/O test: would opening this case trigger a portal offer-letter check?"""
    details = case.details or {}
    last = details.get("offer_letter_checked_at")
    if not last:
        return True
    # Have the letter already → re-check rarely. No letter yet → look again soon (someone may generate one).
    interval = CHECK_INTERVAL_SECONDS if details.get("offer_letter_document_id") else NO_LETTER_INTERVAL_SECONDS
    try:
        return (_now() - datetime.fromisoformat(str(last))).total_seconds() >= interval
    except ValueError:
        return True


SYNC_FLAG_TTL_SECONDS = 120


def is_syncing(case: IntakeCase) -> bool:
    started = (case.details or {}).get("offer_letter_sync_started_at")
    if not started:
        return False
    try:
        return (_now() - datetime.fromisoformat(str(started))).total_seconds() < SYNC_FLAG_TTL_SECONDS
    except ValueError:
        return False


def mark_sync_started(db: Session, case: IntakeCase) -> None:
    """Claim the check up front so concurrent page polls don't start duplicate downloads."""
    details = dict(case.details or {})
    now = _now().isoformat()
    details["offer_letter_sync_started_at"] = now
    details["offer_letter_checked_at"] = now
    case.details = details
    db.commit()


def sync_in_background(case_ref: str) -> None:
    """Background-task entry: own DB session, never raises."""
    from app.agents.db import agent_session
    from app.integrations.portal_case_context import resolve_numeric_id

    try:
        with agent_session() as db:
            case = db.query(IntakeCase).filter(IntakeCase.case_ref == case_ref).first()
            if case is None:
                return
            try:
                numeric = resolve_numeric_id(case)
                if numeric:
                    sync_portal_offer_letter(db, case, str(numeric), ignore_throttle=True, actor="portal_sync")
            finally:
                details = dict(case.details or {})
                details.pop("offer_letter_sync_started_at", None)
                case.details = details
    except Exception as exc:
        log.warning("background offer letter sync failed for %s: %s", case_ref, exc)
