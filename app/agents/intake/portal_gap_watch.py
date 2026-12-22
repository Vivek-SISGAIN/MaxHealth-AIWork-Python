"""
Gap watch for synced Broker Portal cases.

After Active Cases are pulled into intake, this job checks what is still missing
(MAF, members) and either sends/drafts a MAF link once or opens one review item.
It does not invent data and does not change the Broker Portal.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.models import (
    AiMaf,
    CaseStatus,
    Channel,
    IntakeCase,
    OutboundRequest,
    RequestStatus,
    RequestType,
    ReviewItem,
    ReviewReason,
    ReviewStatus,
)
from app.agents.settings_store import get_setting
from app.config import settings

_ID_CHUNK = 500
_WATCH_DAYS = 7
_GAP_KIND_MAF = "missing_maf"
_GAP_KIND_MEMBERS = "missing_members"
_OPEN_OUTBOUND = (RequestStatus.PENDING_REVIEW, RequestStatus.QUEUED, RequestStatus.SENT)


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _has_maf(case: IntakeCase, db: Session) -> bool:
    details = case.details or {}
    if details.get("maf_prefill") or details.get("maf_confirmed_by"):
        return True
    if case.status in (CaseStatus.MAF_RECEIVED, CaseStatus.READY_FOR_UNDERWRITING):
        return True
    row = db.query(AiMaf.id).filter(AiMaf.case_id == case.id).order_by(AiMaf.id.desc()).first()
    return row is not None


def _open_maf_link(db: Session, case_id: int) -> bool:
    return (
        db.query(OutboundRequest.id)
        .filter(
            OutboundRequest.case_id == case_id,
            OutboundRequest.request_type == RequestType.MAF_LINK,
            OutboundRequest.status.in_(_OPEN_OUTBOUND),
        )
        .first()
        is not None
    )


def _open_gap_kinds(db: Session) -> Set[Tuple[int, str]]:
    """Gaps already raised, open or closed: a gap someone dismissed is not raised again."""
    rows = (
        db.query(ReviewItem.case_id, ReviewItem.payload)
        .filter(ReviewItem.reason == ReviewReason.NO_RESPONSE)
        .all()
    )
    out: Set[Tuple[int, str]] = set()
    for case_id, payload in rows:
        kind = str((payload or {}).get("kind") or "")
        if case_id is not None and kind.startswith("missing_"):
            out.add((case_id, kind))
    return out


def _member_count(case: IntakeCase) -> int:
    try:
        return len(case.members or [])
    except Exception:
        return 0


def run_portal_gap_watch(db: Session, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Chase missing MAF / members on synced portal cases (one action per gap, deduped)."""
    now = now or datetime.now(timezone.utc)
    send_maf = bool(get_setting(db, "send_maf_link_on_case_creation"))
    open_gaps = _open_gap_kinds(db)

    checked = 0
    maf_sent = 0
    maf_skipped = 0
    raised = 0

    query = (
        db.query(IntakeCase)
        .filter(
            IntakeCase.channel == Channel.PORTAL,
            # Only portal cases first seen recently; the historical backlog is never chased (or emailed).
            IntakeCase.created_at >= now - timedelta(days=_WATCH_DAYS),
            IntakeCase.status.in_(
                [
                    CaseStatus.RECEIVED,
                    CaseStatus.AWAITING_INFO,
                    CaseStatus.READY_FOR_MAF,
                    CaseStatus.MAF_SENT,
                    CaseStatus.ENQUIRY,
                    CaseStatus.ON_HOLD,
                ]
            ),
        )
        .order_by(IntakeCase.id)
        .yield_per(_ID_CHUNK)
    )

    from app.agents.intake.pipeline import IntakeConfig
    from app.services import broker_comms

    cfg = IntakeConfig.load(db)

    for case in query:
        checked += 1
        details = dict(case.details or {})

        members = _member_count(case)
        if members == 0 and (case.id, _GAP_KIND_MEMBERS) not in open_gaps:
            db.add(
                ReviewItem(
                    case_id=case.id,
                    message_id=None,
                    reason=ReviewReason.NO_RESPONSE,
                    summary=(
                        f"{case.case_ref} ({case.client_name or 'client'}) has no members/census on the agent case. "
                        "Ask the broker for a census or confirm members on the Broker Portal."
                    )[:2000],
                    payload={
                        "kind": _GAP_KIND_MEMBERS,
                        "portal_numeric_id": details.get("portal_numeric_id"),
                        "suggested": "Request census / members from the broker.",
                    },
                    status=ReviewStatus.OPEN,
                )
            )
            open_gaps.add((case.id, _GAP_KIND_MEMBERS))
            raised += 1

        if _has_maf(case, db):
            continue
        if case.status == CaseStatus.READY_FOR_UNDERWRITING:
            continue

        if send_maf and settings.MAF_LINK_SECRET:
            if case.status == CaseStatus.MAF_SENT or _open_maf_link(db, case.id):
                maf_skipped += 1
                continue
            if not (case.broker_email or case.client_email):
                if (case.id, _GAP_KIND_MAF) not in open_gaps:
                    db.add(
                        ReviewItem(
                            case_id=case.id,
                            message_id=None,
                            reason=ReviewReason.NO_RESPONSE,
                            summary=(
                                f"{case.case_ref} is missing a MAF and has no broker/client email to send the link to."
                            )[:2000],
                            payload={
                                "kind": _GAP_KIND_MAF,
                                "portal_numeric_id": details.get("portal_numeric_id"),
                                "suggested": "Add a broker email, then send the MAF link.",
                            },
                            status=ReviewStatus.OPEN,
                        )
                    )
                    open_gaps.add((case.id, _GAP_KIND_MAF))
                    raised += 1
                continue
            try:
                broker_comms.send_maf_link(db, case, cfg)
                if case.status in (CaseStatus.RECEIVED, CaseStatus.AWAITING_INFO, CaseStatus.READY_FOR_MAF, CaseStatus.ENQUIRY):
                    case.status = CaseStatus.MAF_SENT
                maf_sent += 1
                audit(
                    db,
                    "portal_gap_maf_link",
                    "case",
                    case.case_ref,
                    case_id=case.id,
                    actor="portal_gap_watch",
                    details={"via": "gap_watch"},
                )
            except Exception as exc:
                if (case.id, _GAP_KIND_MAF) not in open_gaps:
                    db.add(
                        ReviewItem(
                            case_id=case.id,
                            message_id=None,
                            reason=ReviewReason.NO_RESPONSE,
                            summary=(
                                f"{case.case_ref} is missing a MAF; automatic MAF link failed: {str(exc)[:240]}"
                            )[:2000],
                            payload={
                                "kind": _GAP_KIND_MAF,
                                "error": str(exc)[:500],
                                "portal_numeric_id": details.get("portal_numeric_id"),
                            },
                            status=ReviewStatus.OPEN,
                        )
                    )
                    open_gaps.add((case.id, _GAP_KIND_MAF))
                    raised += 1
            continue

        # Setting off or secret missing → one review item, not a silent skip forever.
        if (case.id, _GAP_KIND_MAF) not in open_gaps:
            hint = (
                "Enable send_maf_link_on_case_creation and MAF_LINK_SECRET, or send the MAF link from case detail."
                if not send_maf or not settings.MAF_LINK_SECRET
                else "Send the MAF link from case detail."
            )
            db.add(
                ReviewItem(
                    case_id=case.id,
                    message_id=None,
                    reason=ReviewReason.NO_RESPONSE,
                    summary=(
                        f"{case.case_ref} ({case.client_name or 'client'}) has no MAF on file. {hint}"
                    )[:2000],
                    payload={
                        "kind": _GAP_KIND_MAF,
                        "portal_numeric_id": details.get("portal_numeric_id"),
                        "suggested": hint,
                    },
                    status=ReviewStatus.OPEN,
                )
            )
            open_gaps.add((case.id, _GAP_KIND_MAF))
            raised += 1

    if maf_sent or raised:
        audit(
            db,
            "portal_gap_watch_ran",
            "system",
            "portal_gap_watch",
            actor="portal_gap_watch",
            details={
                "checked": checked,
                "maf_links": maf_sent,
                "maf_skipped": maf_skipped,
                "reviews_raised": raised,
                "at": now.isoformat(),
            },
        )
    return {
        "checked": checked,
        "maf_links": maf_sent,
        "maf_skipped": maf_skipped,
        "reviews_raised": raised,
    }
