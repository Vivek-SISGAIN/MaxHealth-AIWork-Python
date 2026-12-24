"""
Sync Broker Portal cases into the intake DB so Ask Max and the Cases UI
can see broker-created cases alongside agent-created ones.

Source of truth for the list: POST /api/case/gets on the Broker Portal API.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.models import CaseStatus, Channel, IntakeCase
from app.integrations.broker_case_create import BrokerCaseCreateError, BrokerCaseCreator

log = logging.getLogger(__name__)

ORIGIN_AGENT = "agent"
ORIGIN_BROKER_PORTAL = "broker_portal"

# Portal displayStatus / status → intake CaseStatus
_STATUS_MAP = {
    "enquiry": CaseStatus.ENQUIRY,
    "received": CaseStatus.RECEIVED,
    "awaiting info": CaseStatus.AWAITING_INFO,
    "awaiting_info": CaseStatus.AWAITING_INFO,
    "ready for maf": CaseStatus.READY_FOR_MAF,
    "ready_for_maf": CaseStatus.READY_FOR_MAF,
    "maf sent": CaseStatus.MAF_SENT,
    "maf_sent": CaseStatus.MAF_SENT,
    "maf received": CaseStatus.MAF_RECEIVED,
    "maf_received": CaseStatus.MAF_RECEIVED,
    "ready for underwriting": CaseStatus.READY_FOR_UNDERWRITING,
    "ready_for_underwriting": CaseStatus.READY_FOR_UNDERWRITING,
    "underwriting": CaseStatus.READY_FOR_UNDERWRITING,
    "on hold": CaseStatus.ON_HOLD,
    "on_hold": CaseStatus.ON_HOLD,
    "confirmed": CaseStatus.CONFIRMED,
    "sold": CaseStatus.CONFIRMED,
    "closed": CaseStatus.CLOSED,
    "lost": CaseStatus.CLOSED,
    "won": CaseStatus.CLOSED,
    "issued": CaseStatus.CLOSED,
    "active": CaseStatus.RECEIVED,
    "draft": CaseStatus.ENQUIRY,
    "in progress": CaseStatus.RECEIVED,
    "quotation": CaseStatus.RECEIVED,
}


def case_origin(case: IntakeCase) -> str:
    """Infer whether a case was created by the agent or synced from Broker Portal."""
    details = case.details or {}
    explicit = (details.get("origin") or "").strip().lower()
    if explicit in (ORIGIN_AGENT, ORIGIN_BROKER_PORTAL):
        return explicit
    if details.get("synced_from_portal"):
        return ORIGIN_BROKER_PORTAL
    # Agent email / portal intake submissions leave messages or interim CS-…-A… refs
    if case.channel == Channel.EMAIL:
        return ORIGIN_AGENT
    if case.case_ref and re.search(r"-A\d+-V\d+$", case.case_ref.upper()):
        return ORIGIN_AGENT
    if details.get("source_message_id") or details.get("original_subject"):
        return ORIGIN_AGENT
    if case.portal_case_id and case.channel == Channel.PORTAL and not details.get("source_message_id"):
        # Likely a synced or pure portal row with no agent trail
        return ORIGIN_BROKER_PORTAL
    return ORIGIN_AGENT


SOURCE_MAX_CHAT = "max_chat"
SOURCE_EMAIL = "email"
SOURCE_BROKER_PORTAL = "broker_portal"
SOURCE_LABELS = {SOURCE_MAX_CHAT: "Max AI chat", SOURCE_EMAIL: "Email", SOURCE_BROKER_PORTAL: "Broker Portal"}


def source_for_message_id(message_id: Optional[str]) -> str:
    """Ask Max's Create Case form submits through the email import with a 'maxai-' message id."""
    return SOURCE_MAX_CHAT if "maxai-" in str(message_id or "").lower() else SOURCE_EMAIL


def case_source(case: IntakeCase) -> str:
    """Where the case came in: Max AI chat, email, or synced from Broker Portal."""
    details = case.details or {}
    explicit = str(details.get("intake_source") or "").strip().lower()
    if explicit in SOURCE_LABELS:
        return explicit
    if case_origin(case) == ORIGIN_BROKER_PORTAL:
        return SOURCE_BROKER_PORTAL
    if case.channel == Channel.EMAIL:
        return source_for_message_id(details.get("source_message_id"))
    return SOURCE_BROKER_PORTAL


def _agent_created_version(db: Session, case_ref: Optional[str]) -> Optional[IntakeCase]:
    """Another version of the same portal case that Max created (CS-…-B111520-V1 for CS-…-B111520-V3)."""
    base = re.sub(r"-V\d+$", "", str(case_ref or ""), flags=re.I)
    if not base or base == case_ref:
        return None
    siblings = (
        db.query(IntakeCase)
        .filter(IntakeCase.case_ref.ilike(f"{base}-V%"), IntakeCase.case_ref != case_ref)
        .order_by(IntakeCase.id)
        .all()
    )
    return next((s for s in siblings if case_origin(s) == ORIGIN_AGENT), None)


# Local progress Max made after the offer (MAF, triage, hold, confirmation). The portal list only says Draft /
# Active for these (UAT even reverts Emailed cases to Draft), which must not wind the case back to Enquiry.
_LOCAL_PROGRESS = {
    CaseStatus.READY_FOR_MAF,
    CaseStatus.MAF_SENT,
    CaseStatus.MAF_RECEIVED,
    CaseStatus.READY_FOR_UNDERWRITING,
    CaseStatus.ON_HOLD,
    CaseStatus.CONFIRMED,
}
_EARLY_PORTAL = {CaseStatus.ENQUIRY, CaseStatus.RECEIVED, CaseStatus.AWAITING_INFO}


def _status_to_apply(case: IntakeCase, portal_status: str) -> str:
    if portal_status in _EARLY_PORTAL and case.status in _LOCAL_PROGRESS:
        return case.status
    return portal_status


def _map_status(raw: Any) -> str:
    if raw is None:
        return CaseStatus.RECEIVED
    text = str(raw).strip().lower()
    if text in _STATUS_MAP:
        return _STATUS_MAP[text]
    # Numeric portal status codes — keep as received unless known closed-ish
    if text.isdigit():
        return CaseStatus.RECEIVED
    for key, value in _STATUS_MAP.items():
        if key in text:
            return value
    return CaseStatus.RECEIVED


def _parse_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    def _ok(dt: datetime) -> Optional[datetime]:
        if dt.year < 2000:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    try:
        return _ok(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except Exception:
        pass
    cleaned = text.split("+")[0].replace("Z", "")
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            raw = cleaned[:26] if "%f" in fmt else cleaned[:19] if "T" in fmt else cleaned
            return _ok(datetime.strptime(raw, fmt))
        except Exception:
            continue
    return None


def _display_id(row: Dict[str, Any]) -> str:
    for key in ("caseNumber", "CaseNumber", "displayID", "DisplayID", "displayId"):
        val = row.get(key)
        if val:
            text = str(val).strip().upper()
            if text:
                if text.startswith("CS") and not text.startswith("CS-"):
                    text = "CS-" + text[2:]
                return text
    nid = row.get("id") or row.get("caseID") or row.get("caseId")
    if nid is not None:
        return f"CS-{nid}"
    return ""


def _case_ref_for(display: str, numeric_id: str) -> str:
    """Prefer full portal display id; fall back to CS-{numeric} (DB allows ≥22 in practice)."""
    if display:
        return display[:64]
    if numeric_id:
        return f"CS-{numeric_id}"[:64]
    return "CS-UNKNOWN"


INDIVIDUAL_POLICY_HOLDER_TYPE = 1  # .NET PolicyHolderType.Individual; list rows carry no type, only the filter knows


def individual_case_clause():
    """SQL filter: cases MaxAI works on. Broker Portal cases count only once a sync tagged them Individual."""
    from sqlalchemy import text

    return text(
        "(coalesce((details->>'synced_from_portal')::boolean, false) IS NOT TRUE "
        "OR (details->'portal_sync'->>'individual')::boolean IS TRUE)"
    )


def _filter_payload(
    page_no: int, page_size: int, include_archived: bool = False, *, individual_only: bool = False
) -> Dict[str, Any]:
    """
    Exact Active Cases filter from BrokerPortal-Frontend `filterParam` + getCases().
    Frontend stores pageNo 0-based and posts pageNo+1 to /api/case/gets.
    """
    return {
        "isAscending": True,
        "orderBy": "",
        "keyword": "",
        "caseNumber": "",
        "brokerCompanyName": "",
        "brokerName": "",
        "clientName": "",
        "clientStateName": "",
        "status": 0,
        "clientStatus": 0,
        "censusVolume": 0,
        "networkName": "",
        "censusVolumeStart": 0,
        "censusVolumeEnd": 0,
        "premiumStart": 0,
        "premiumEnd": 0,
        "pageSize": page_size,
        "pageNo": page_no,  # 1-based (Active list sends filter.pageNo + 1)
        "searchForArchived": include_archived,
        "policyHolderType": INDIVIDUAL_POLICY_HOLDER_TYPE if individual_only else -1,
        "productID": 0,
        "isExpired": False,
        "assignedBrokerID": 0,
        "includeAllVersions": False,
    }


def fetch_portal_cases_page(
    creator: BrokerCaseCreator,
    *,
    page_no: int,
    page_size: int,
    include_archived: bool = False,
    individual_only: bool = True,
) -> Tuple[List[Dict[str, Any]], int]:
    """One Active Cases page → (items, totalRecordCount). Individual cases only unless asked otherwise."""
    payload = _filter_payload(page_no, page_size, include_archived=include_archived, individual_only=individual_only)
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/gets",
        headers=creator._headers(),
        json=payload,
    )
    body = creator._unwrap(resp, expect_success=True)
    data = body.get("data") if isinstance(body, dict) else body
    if not isinstance(data, dict):
        return [], 0
    items = data.get("items") or data.get("Items") or []
    if not isinstance(items, list):
        items = []
    total = int(data.get("totalRecordCount") or data.get("TotalRecordCount") or 0)
    rows = [i for i in items if isinstance(i, dict)]
    if individual_only:
        tag_individual(rows)
    return rows, total


def tag_individual(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Mark rows fetched with the Individual filter, so the sync records the policy type on the case."""
    for row in rows:
        if isinstance(row, dict):
            row["_individual"] = True
    return rows


def fetch_portal_cases(
    creator: Optional[BrokerCaseCreator] = None,
    *,
    page_size: int = 200,
    max_pages: int = 500,
    include_archived: bool = False,
    individual_only: bool = True,
) -> List[Dict[str, Any]]:
    """Fetch all Active Cases pages (follows totalRecordCount; no silent 5k cap)."""
    creator = creator or BrokerCaseCreator()
    creator.ensure_auth()
    if not creator.broker_base:
        raise BrokerCaseCreateError("BROKER_PORTAL_API_URL is not set")

    all_items: List[Dict[str, Any]] = []
    total = 0
    for page in range(1, max_pages + 1):
        items, total = fetch_portal_cases_page(
            creator, page_no=page, page_size=page_size, include_archived=include_archived, individual_only=individual_only
        )
        if not items:
            break
        all_items.extend(items)
        if total and len(all_items) >= total:
            break
        if len(items) < page_size:
            break
    return all_items


LAST_SYNC_STATE = "portal_sync_last_run"


def _build_lookup(db: Session) -> Dict[str, IntakeCase]:
    """Index existing intake cases for O(1) match during sync."""
    index: Dict[str, IntakeCase] = {}
    for row in db.query(IntakeCase).all():
        if row.case_ref:
            index[f"ref:{row.case_ref.upper()}"] = row
        if row.portal_case_id:
            pid = str(row.portal_case_id).strip().upper()
            index[f"portal:{pid}"] = row
            if pid.isdigit():
                index[f"num:{pid}"] = row
        numeric = str((row.details or {}).get("portal_numeric_id") or "").strip()
        if numeric:
            index[f"num:{numeric}"] = row
    return index


def lookup_for_rows(db: Session, rows: List[Dict[str, Any]]) -> Dict[str, IntakeCase]:
    """Same index as _build_lookup, limited to the cases matching a small batch of portal rows."""
    from sqlalchemy import cast, or_
    from sqlalchemy.dialects.postgresql import JSONB

    displays = {d for r in rows if isinstance(r, dict) for d in [_display_id(r)] if d}
    num_ids = {str(r.get("id")).strip() for r in rows if isinstance(r, dict) and r.get("id") is not None}
    clauses = []
    if displays:
        clauses.extend([IntakeCase.case_ref.in_(displays), IntakeCase.portal_case_id.in_(displays)])
    if num_ids:
        clauses.append(cast(IntakeCase.details, JSONB)["portal_numeric_id"].astext.in_(num_ids))
    if not clauses:
        return {}
    index: Dict[str, IntakeCase] = {}
    for row in db.query(IntakeCase).filter(or_(*clauses)).all():
        if row.case_ref:
            index[f"ref:{row.case_ref.upper()}"] = row
        if row.portal_case_id:
            pid = str(row.portal_case_id).strip().upper()
            index[f"portal:{pid}"] = row
            if pid.isdigit():
                index[f"num:{pid}"] = row
        numeric = str((row.details or {}).get("portal_numeric_id") or "").strip()
        if numeric:
            index[f"num:{numeric}"] = row
    return index


def _find_existing(index: Dict[str, IntakeCase], display: str, numeric_id: str) -> Optional[IntakeCase]:
    if display:
        hit = index.get(f"portal:{display}") or index.get(f"ref:{display}")
        if hit:
            return hit
    if numeric_id:
        return index.get(f"num:{numeric_id}")
    return None


def _sync_meta(row: Dict[str, Any], census: Any, network: Any, version: Any, policy_start: Any) -> Dict[str, Any]:
    # Fields shown on Broker Portal Active Cases table
    return {
        "display_status": row.get("displayStatus"),
        "status_code": row.get("status"),
        "census_volume": census,
        "network_name": network,
        "version_number": version,
        "total_premium": row.get("totalPremium"),
        "display_total_premium": row.get("displayTotalPremium"),
        "display_issuance_date": row.get("displayIssuanceDate"),
        "issuance_date": row.get("issuanceDate"),
        "policy_start": policy_start,
        "broker_company": row.get("brokerCompanyName"),
        "broker_name": row.get("brokerName"),
        "client_state": row.get("clientStateName"),
        "assigned_to": row.get("assignedTo"),
        "assigned_to_agent": row.get("assignedToAgent"),
        "brm_deal_status": row.get("brmDealStatus"),
        **({"individual": True} if row.get("_individual") else {}),
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }


def _apply_portal_fields(
    case: IntakeCase,
    *,
    row: Dict[str, Any],
    display: str,
    numeric_id: str,
    status: str,
    broker_name: Optional[str],
    client_name: Optional[str],
    census: Any,
    network: Any,
    version: Any,
    issued: Optional[datetime],
    policy_start: Any,
) -> None:
    details = dict(case.details or {})
    origin = case_origin(case)
    if origin == ORIGIN_AGENT:
        details.setdefault("origin", ORIGIN_AGENT)
    else:
        details["origin"] = ORIGIN_BROKER_PORTAL
        details["synced_from_portal"] = True
    if numeric_id:
        details["portal_numeric_id"] = numeric_id
    previous_sync = details.get("portal_sync") or {}
    previous_display = str(previous_sync.get("display_status") or "").strip().lower()
    details["portal_sync"] = _sync_meta(row, census, network, version, policy_start)
    if previous_sync.get("individual"):
        details["portal_sync"]["individual"] = True
    # The sync saw the case turn Emailed (it was something else a moment ago): the confirmation-document
    # request can start from this when "confirm_docs_on_portal_emailed" is on (see intake/confirmation.py).
    if previous_display and "emailed" not in previous_display and "emailed" in str(row.get("displayStatus") or "").lower():
        details["portal_emailed_at"] = datetime.now(timezone.utc).isoformat()
    case.details = details
    if display:
        case.portal_case_id = display
        ref = (case.case_ref or "").upper()
        if ref.startswith("CS-") and "-A" in ref and len(display) <= 20:
            if ref != display.upper():
                case.details = {**(case.details or {}), "previous_case_refs": sorted({*((case.details or {}).get("previous_case_refs") or []), ref})}
            case.case_ref = display
    if client_name and not case.client_name:
        case.client_name = client_name
    if broker_name and not case.broker_name:
        case.broker_name = broker_name
    if issued:
        case.last_activity_at = issued
    if origin != ORIGIN_AGENT:
        case.status = _status_to_apply(case, status)
        case.channel = Channel.PORTAL


def _portal_unchanged(case: IntakeCase, fields: Dict[str, Any]) -> bool:
    """True when the Active Cases row says nothing new about this case (no write needed)."""
    details = case.details or {}
    old = {k: v for k, v in (details.get("portal_sync") or {}).items() if k != "synced_at"}
    new = _sync_meta(fields["row"], fields["census"], fields["network"], fields["version"], fields["policy_start"])
    new.pop("synced_at", None)
    if "individual" not in new:
        old.pop("individual", None)
    if old != new:
        return False
    if fields["numeric_id"] and str(details.get("portal_numeric_id") or "") != fields["numeric_id"]:
        return False
    if fields["display"] and case.portal_case_id != fields["display"]:
        return False
    if case_origin(case) != ORIGIN_AGENT and (case.status != _status_to_apply(case, fields["status"]) or case.channel != Channel.PORTAL):
        return False
    return True


def _apply_and_audit(db: Session, case: IntakeCase, **fields: Any) -> None:
    """Apply portal fields to an existing case; audit only when the portal status actually changed."""
    if _portal_unchanged(case, fields):
        return
    # The lookup was loaded when the sync started; the case may have been saved since (MAF, triage, emails).
    # Writing that old copy back would erase those, so re-read it under a row lock. A case Max is busy with
    # (an email being processed holds the row) is left for the next sync instead of waiting minutes for it.
    from sqlalchemy.exc import DBAPIError, InvalidRequestError

    try:
        with db.begin_nested():
            db.refresh(case, with_for_update={"nowait": True})
    except (DBAPIError, InvalidRequestError):
        return
    if _portal_unchanged(case, fields):
        return
    before = case.status
    _apply_portal_fields(case, **fields)
    if case.status != before:
        audit(
            db,
            "portal_status_changed",
            "case",
            case.case_ref,
            case_id=case.id,
            actor="portal_sync",
            details={"from": str(before) if before else None, "to": str(case.status) if case.status else None},
        )


def upsert_portal_case(
    db: Session,
    row: Dict[str, Any],
    *,
    index: Optional[Dict[str, IntakeCase]] = None,
) -> Tuple[Optional[IntakeCase], str]:
    """Insert or update an intake case from a portal list row. Returns (case, created|updated|skipped)."""
    numeric_id = str(row.get("id") or row.get("caseID") or row.get("caseId") or "").strip()
    display = _display_id(row)
    if not display and not numeric_id:
        return None, "skipped"

    status = _map_status(row.get("displayStatus") or row.get("status"))
    # Active Cases shows brokerCompanyName as the broker column; keep person name as fallback
    broker_name = (row.get("brokerCompanyName") or row.get("brokerName") or "").strip() or None
    client_name = (row.get("clientName") or "").strip() or None
    census = row.get("censusVolume")
    network = (row.get("networkName") or "").strip() or None
    version = row.get("versionNumber")
    issued = _parse_dt(row.get("issuanceDate")) or _parse_dt(row.get("displayIssuanceDate"))
    policy_start = row.get("displayPolicyStartDate") or row.get("policyStartDate")
    fields = dict(
        row=row,
        display=display,
        numeric_id=numeric_id,
        status=status,
        broker_name=broker_name,
        client_name=client_name,
        census=census,
        network=network,
        version=version,
        issued=issued,
        policy_start=policy_start,
    )

    lookup = index if index is not None else _build_lookup(db)
    existing = _find_existing(lookup, display, numeric_id)
    if existing:
        _apply_and_audit(db, existing, **fields)
        return existing, "updated"

    case_ref = _case_ref_for(display, numeric_id)
    clash = lookup.get(f"ref:{case_ref.upper()}")
    if clash:
        clash_numeric = str((clash.details or {}).get("portal_numeric_id") or "")
        clash_portal = (clash.portal_case_id or "").strip().upper()
        if (numeric_id and clash_numeric == numeric_id) or (display and clash_portal == display):
            _apply_and_audit(db, clash, **fields)
            return clash, "updated"
        alt = (f"CS-{numeric_id}" if numeric_id else f"P-{abs(hash(display)) % 10_000_000}")[:64]
        if alt.upper() != case_ref.upper() and f"ref:{alt.upper()}" not in lookup:
            case_ref = alt
        else:
            return None, "skipped"

    # Final guard — case may exist under a truncated/legacy ref not in the in-memory index
    existing_ref = db.query(IntakeCase).filter(IntakeCase.case_ref == case_ref).first()
    if existing_ref:
        _apply_and_audit(db, existing_ref, **fields)
        if index is not None:
            index[f"ref:{case_ref.upper()}"] = existing_ref
            if display:
                index[f"portal:{display}"] = existing_ref
            if numeric_id:
                index[f"num:{numeric_id}"] = existing_ref
        return existing_ref, "updated"

    # A new version (V2, V3 …) of a case Max created keeps the source of that case.
    agent_version = _agent_created_version(db, case_ref)
    case = IntakeCase(
        case_ref=case_ref,
        portal_case_id=display or (f"CS-{numeric_id}" if numeric_id else None),
        channel=Channel.PORTAL,
        status=status,
        broker_name=broker_name,
        client_name=client_name,
        plan_requested=network,
        emirate=(row.get("clientStateName") or "").strip() or None,
        details={
            "origin": ORIGIN_BROKER_PORTAL,
            "synced_from_portal": True,
            "portal_numeric_id": numeric_id or None,
            "portal_sync": _sync_meta(row, census, network, version, policy_start),
            **(
                {"intake_source": case_source(agent_version), "version_of": agent_version.case_ref}
                if agent_version is not None
                else {}
            ),
        },
        last_activity_at=issued or datetime.now(timezone.utc),
    )
    db.add(case)
    try:
        db.flush()  # assign id + surface unique violations before page commit
    except Exception:
        db.rollback()
        # Race / legacy row — reload and update instead of failing the page
        from sqlalchemy import or_

        clauses = [IntakeCase.case_ref == case_ref]
        if display:
            clauses.append(IntakeCase.portal_case_id == display)
        again = db.query(IntakeCase).filter(or_(*clauses)).first()
        if again:
            _apply_and_audit(db, again, **fields)
            if index is not None:
                index[f"ref:{(again.case_ref or '').upper()}"] = again
                if again.portal_case_id:
                    index[f"portal:{str(again.portal_case_id).upper()}"] = again
                if numeric_id:
                    index[f"num:{numeric_id}"] = again
            return again, "updated"
        raise
    audit(
        db,
        "portal_case_imported",
        "case",
        case.case_ref,
        case_id=case.id,
        actor="portal_sync",
        details={
            "portal_case_id": display or None,
            "portal_numeric_id": numeric_id or None,
            "status": str(status) if status else None,
            "client_name": client_name,
            "broker_name": broker_name,
        },
    )
    if index is not None:
        index[f"ref:{case.case_ref.upper()}"] = case
        if case.portal_case_id:
            index[f"portal:{str(case.portal_case_id).upper()}"] = case
        if numeric_id:
            index[f"num:{numeric_id}"] = case
    return case, "created"


def sync_portal_cases(
    db: Session,
    *,
    creator: Optional[BrokerCaseCreator] = None,
    page_size: int = 200,
    max_pages: int = 500,
    start_page: int = 1,
    include_archived: bool = False,
) -> Dict[str, Any]:
    """
    Pull every Broker Portal Active Case into intake_cases.
    Pages through /api/case/gets until totalRecordCount is reached (default covers 100k rows).
    """
    creator = creator or BrokerCaseCreator()
    creator.ensure_auth()
    if not creator.broker_base:
        raise BrokerCaseCreateError("BROKER_PORTAL_API_URL is not set")

    index = _build_lookup(db)
    created = updated = skipped = fetched = 0
    errors: List[str] = []
    portal_total = 0
    start = max(1, int(start_page or 1))
    # Approximate already-seen rows when resuming mid-list
    fetched = (start - 1) * page_size if start > 1 else 0

    for page in range(start, start + max_pages):
        try:
            items, portal_total = fetch_portal_cases_page(
                creator, page_no=page, page_size=page_size, include_archived=include_archived
            )
        except Exception as exc:
            log.exception("portal Active Cases page %s failed", page)
            errors.append(f"page {page}: {exc}"[:240])
            break
        if not items:
            break

        for row in items:
            fetched += 1
            try:
                _case, action = upsert_portal_case(db, row, index=index)
                if action == "created":
                    created += 1
                elif action == "updated":
                    updated += 1
                else:
                    skipped += 1
            except Exception as exc:
                log.warning(
                    "portal case sync failed for row %s: %s",
                    row.get("id") or row.get("caseNumber"),
                    exc,
                )
                try:
                    db.rollback()
                    index.clear()
                    index.update(_build_lookup(db))
                except Exception:
                    pass
                errors.append(str(exc)[:240])
                skipped += 1

        try:
            db.flush()
            db.commit()
        except Exception as exc:
            log.warning("portal sync commit failed on page %s: %s", page, exc)
            db.rollback()
            index.clear()
            index.update(_build_lookup(db))
            errors.append(f"commit page {page}: {exc}"[:240])
        print(
            f"portal sync page {page}: fetched={fetched}/{portal_total or '?'} "
            f"created={created} updated={updated}",
            flush=True,
        )
        if portal_total and fetched >= portal_total:
            break
        if len(items) < page_size:
            break

    if not errors:
        try:
            from app.agents.settings_store import set_state

            set_state(db, LAST_SYNC_STATE, datetime.now(timezone.utc).isoformat())
            db.commit()
        except Exception:
            db.rollback()
    return {
        "ok": True,
        "fetched": fetched,
        "portal_total": portal_total,
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "errors": errors[:10],
    }
