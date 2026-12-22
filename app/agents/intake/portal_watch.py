"""
Proactive watch over synced Broker Portal cases.

Runs on the worker schedule (no portal calls: it reads the Active Cases sync already stored on each case).
A case that has sat in the same portal status for too long gets one review item, so a person sees it in the
review queue. Nothing is changed on the portal and nothing is sent to a broker by this job.

Rules (portal display status, days since the last recorded change):
  * Emailed  for 7+ days  → follow up with the broker (suggests send_quotation / a reminder)
  * Draft    for 14+ days → finish the quote (suggests reviewing members / variations)

Performance: the job streams every portal case once, keeps only the ones in a watched status, then loads
their last-change times and existing open watch items with one batched query each. It never runs a query
per case, and it does not stop early, so a stale case is found regardless of its id.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.models import AuditLog, Channel, IntakeCase, ReviewItem, ReviewReason, ReviewStatus

WATCH_RULES = (
    {"status": "emailed", "days": 7, "kind": "stale_emailed", "suggest": "Follow up with the broker about the quotation."},
    {"status": "draft", "days": 14, "kind": "stale_draft", "suggest": "Finish the quote: check members and variations."},
)
_CHANGE_ACTIONS = ("portal_status_changed", "portal_case_imported", "case_version_created", "portal_action_run")
_ID_CHUNK = 500


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _last_changes(db: Session, case_ids: List[int]) -> Dict[int, datetime]:
    """Latest change timestamp per case, one grouped query per chunk of case ids."""
    out: Dict[int, datetime] = {}
    for start in range(0, len(case_ids), _ID_CHUNK):
        chunk = case_ids[start:start + _ID_CHUNK]
        rows = (
            db.query(AuditLog.case_id, func.max(AuditLog.created_at))
            .filter(AuditLog.case_id.in_(chunk), AuditLog.action.in_(_CHANGE_ACTIONS))
            .group_by(AuditLog.case_id)
            .all()
        )
        for case_id, ts in rows:
            if ts is not None:
                out[case_id] = _utc(ts)
    return out


def last_change_at(db: Session, case: IntakeCase) -> Optional[datetime]:
    """Single-case helper. The job itself uses the batched `_last_changes`."""
    return _last_changes(db, [case.id]).get(case.id) or _utc(case.created_at)


def _open_watch_kinds(db: Session) -> Set[Tuple[int, str]]:
    """(case_id, kind) pairs that already have an open watch review item, loaded in one query."""
    rows = (
        db.query(ReviewItem.case_id, ReviewItem.payload)
        .filter(ReviewItem.reason == ReviewReason.NO_RESPONSE, ReviewItem.status == ReviewStatus.OPEN)
        .all()
    )
    return {(case_id, str((payload or {}).get("kind") or "")) for case_id, payload in rows}


def run_portal_watch(db: Session, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    rules_by_status = {rule["status"]: rule for rule in WATCH_RULES}

    # 1. Stream all portal cases; keep only the ones sitting in a watched status.
    candidates: List[Dict[str, Any]] = []
    checked = 0
    query = (
        db.query(IntakeCase.id, IntakeCase.case_ref, IntakeCase.client_name, IntakeCase.created_at, IntakeCase.details)
        .filter(IntakeCase.channel == Channel.PORTAL)
        .order_by(IntakeCase.id)
        .yield_per(_ID_CHUNK)
    )
    for case_id, case_ref, client_name, created_at, details in query:
        checked += 1
        sync = (details or {}).get("portal_sync") or {}
        status = str(sync.get("display_status") or "").strip().lower()
        rule = rules_by_status.get(status)
        if rule is None:
            continue
        candidates.append({
            "id": case_id,
            "case_ref": case_ref,
            "client_name": client_name,
            "created_at": created_at,
            "details": details or {},
            "display_status": sync.get("display_status"),
            "rule": rule,
        })

    # 2. Batch-load change times and existing open items for the candidates only.
    changes = _last_changes(db, [c["id"] for c in candidates])
    open_kinds = _open_watch_kinds(db)

    raised = 0
    skipped_open = 0
    for cand in candidates:
        rule = cand["rule"]
        since = changes.get(cand["id"]) or _utc(cand["created_at"])
        if since is None or now - since < timedelta(days=rule["days"]):
            continue
        if (cand["id"], rule["kind"]) in open_kinds:
            skipped_open += 1
            continue
        days = (now - since).days
        db.add(
            ReviewItem(
                case_id=cand["id"],
                message_id=None,
                reason=ReviewReason.NO_RESPONSE,
                summary=(
                    f"{cand['case_ref']} ({cand['client_name'] or 'client'}) has been {cand['display_status']} "
                    f"for {days} days with no change. {rule['suggest']}"
                )[:2000],
                payload={
                    "kind": rule["kind"],
                    "days_since_change": days,
                    "portal_status": cand["display_status"],
                    "suggested": rule["suggest"],
                    "portal_numeric_id": cand["details"].get("portal_numeric_id"),
                },
                status=ReviewStatus.OPEN,
            )
        )
        open_kinds.add((cand["id"], rule["kind"]))
        raised += 1

    if raised:
        audit(
            db,
            "portal_watch_raised",
            "system",
            "portal_watch",
            actor="portal_watch",
            details={"raised": raised, "already_open": skipped_open, "cases_checked": checked},
        )
    return {"checked": checked, "candidates": len(candidates), "raised": raised, "already_open": skipped_open}
