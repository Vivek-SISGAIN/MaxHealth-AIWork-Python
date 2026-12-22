"""
General case search over the synced Broker Portal list.

Ask Max answers "how many / which / list / show all cases" questions by asking the model for FILTERS only.
Every number and every case shown comes from this query, never from model text, and the answer states the
filters it applied, so a misread filter is visible to the person asking.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.agents.models import Channel, IntakeCase

# Display statuses on the Broker Portal Active Cases list (as stored in details.portal_sync.display_status).
PORTAL_STATUSES = ("Emailed", "Draft", "Confirmed", "Lost")
DEFAULT_LIMIT = 10
MAX_LIMIT = 25
_DUBAI = timezone(timedelta(hours=4))  # UAE is a fixed UTC+4
_SYNC_STATUS = IntakeCase.details[("portal_sync", "display_status")].as_string()
_SYNC_STAMP = IntakeCase.details[("portal_sync", "synced_at")].as_string()


class SearchError(ValueError):
    """The filters the model asked for are not valid. The message is shown to the person as-is."""


@dataclass
class SearchFilters:
    metric: str = "count"
    statuses: List[str] = field(default_factory=list)
    broker_contains: Optional[str] = None
    client_contains: Optional[str] = None
    limit: int = DEFAULT_LIMIT


@dataclass
class SearchResult:
    total: int
    rows: List[IntakeCase]
    synced_at: Optional[datetime]
    filters: SearchFilters


def _clean(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    return text or None


def parse_filters(slots: Dict[str, Any]) -> SearchFilters:
    metric = str(slots.get("metric") or "count").strip().lower()
    metric = metric if metric in ("count", "list") else "count"

    raw = slots.get("statuses") or []
    if isinstance(raw, str):
        raw = [raw]
    canonical = {status.lower(): status for status in PORTAL_STATUSES}
    statuses: List[str] = []
    unknown: List[str] = []
    for item in raw:
        key = str(item or "").strip().lower()
        if not key:
            continue
        if key in canonical:
            if canonical[key] not in statuses:
                statuses.append(canonical[key])
        else:
            unknown.append(str(item).strip())
    if unknown:
        raise SearchError(
            f"I don't recognise the status “{', '.join(unknown)}”. "
            f"The portal statuses are: {', '.join(PORTAL_STATUSES)}."
        )

    try:
        limit = int(slots.get("limit") or DEFAULT_LIMIT)
    except (TypeError, ValueError):
        limit = DEFAULT_LIMIT
    limit = max(1, min(limit, MAX_LIMIT))

    return SearchFilters(
        metric=metric,
        statuses=statuses,
        broker_contains=_clean(slots.get("broker_contains")),
        client_contains=_clean(slots.get("client_contains")),
        limit=limit,
    )


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def refresh_from_live_portal(db: Session, *, max_pages: int = 3) -> Optional[datetime]:
    """Optional live pull of the first pages of Active Cases before answering portfolio questions."""
    try:
        from app.integrations.portal_case_sync import sync_portal_cases

        sync_portal_cases(db, max_pages=max_pages)
        return datetime.now(timezone.utc)
    except Exception as exc:
        print(f"DEBUG: live portfolio sync skipped: {exc}")
        return None


def _query(db: Session, f: SearchFilters):
    q = db.query(IntakeCase).filter(IntakeCase.channel == Channel.PORTAL)
    if f.statuses:
        q = q.filter(func.lower(_SYNC_STATUS).in_([s.lower() for s in f.statuses]))
    if f.broker_contains:
        q = q.filter(IntakeCase.broker_name.ilike(f"%{_escape_like(f.broker_contains)}%", escape="\\"))
    if f.client_contains:
        q = q.filter(IntakeCase.client_name.ilike(f"%{_escape_like(f.client_contains)}%", escape="\\"))
    return q


def run_search(db: Session, f: SearchFilters) -> SearchResult:
    total = _query(db, f).count()
    rows: List[IntakeCase] = []
    if f.metric == "list" and total:
        rows = _query(db, f).order_by(IntakeCase.id.desc()).limit(f.limit).all()
    from app.agents.settings_store import get_state
    from app.integrations.portal_case_sync import LAST_SYNC_STATE

    newest = db.query(func.max(_SYNC_STAMP)).filter(IntakeCase.channel == Channel.PORTAL).scalar()
    # Unchanged cases are not rewritten on every sync, so the run's own stamp is the newer one.
    stamps = [s for s in (_parse_stamp(newest), _parse_stamp(get_state(db, LAST_SYNC_STATE))) if s]
    return SearchResult(total=total, rows=rows, synced_at=max(stamps) if stamps else None, filters=f)


def _parse_stamp(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def describe_filters(f: SearchFilters) -> str:
    parts = [f"status {' or '.join(f.statuses)}" if f.statuses else "any status"]
    if f.broker_contains:
        parts.append(f"broker contains “{f.broker_contains}”")
    if f.client_contains:
        parts.append(f"client contains “{f.client_contains}”")
    return ", ".join(parts)


def _status_of(case: IntakeCase) -> str:
    return str(((case.details or {}).get("portal_sync") or {}).get("display_status") or "no status")


def to_payload(result: SearchResult) -> Dict[str, Any]:
    """Structured form of the search for the chat UI: the numbers and rows are the query's own, nothing is parsed from text."""
    f = result.filters
    return {
        "metric": f.metric,
        "total": result.total,
        "shown": len(result.rows),
        "filter_label": describe_filters(f),
        "statuses": list(f.statuses),
        "broker_contains": f.broker_contains,
        "client_contains": f.client_contains,
        "as_of": result.synced_at.isoformat() if result.synced_at else None,
        "rows": [
            {
                "ref": case.case_ref,
                "client": case.client_name,
                "broker": case.broker_name,
                "status": _status_of(case),
            }
            for case in result.rows
        ],
    }


def format_answer(result: SearchResult) -> str:
    f = result.filters
    when = f" as of the last sync, {result.synced_at.astimezone(_DUBAI).strftime('%d %b %Y, %H:%M')} GST" if result.synced_at else ""
    if result.total == 0:
        return f"No cases match ({describe_filters(f)}){when}."
    if f.metric == "count":
        return (
            f"{result.total:,} cases match ({describe_filters(f)}){when}.\n"
            "Figures come from the Broker Portal list at the last sync, so they can lag the live portal slightly."
        )
    lines = [f"{len(result.rows)} of {result.total:,} cases match ({describe_filters(f)}), most recently added first{when}:"]
    for case in result.rows:
        lines.append(
            f"• {case.case_ref} — {case.client_name or 'no client name'} · {case.broker_name or 'no broker'} · {_status_of(case)}"
        )
    return "\n".join(lines)
