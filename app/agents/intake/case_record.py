"""
What Max's own database holds about cases, for Ask Max.

``case_record``: one case as the intake agent knows it (members, triage, the client's Medical Application
Form, KYC / ID documents, files received, emails sent, open review items). The Broker Portal does not
hold the MAF answers: they live here.

``coverage``: the signed-in user's Broker Portal Active Cases compared with Max's records (cases Max
does not know yet, status out of date, members or MAF missing).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.agents.models import (
    AiMaf,
    InboundMessage,
    IntakeAttachment,
    IntakeCase,
    OutboundRequest,
    ReviewItem,
    ReviewStatus,
)

_MATERNITY_FIELDS = ("currently_pregnant", "trying_to_get_pregnant", "fertility_treatment", "expected_delivery_date")


def find_case(db: Session, ref: str) -> Optional[IntakeCase]:
    key = (ref or "").strip().upper()
    if not key:
        return None
    case = db.query(IntakeCase).filter(or_(IntakeCase.case_ref == key, IntakeCase.portal_case_id == key)).first()
    if case is None and key.isdigit():
        case = db.query(IntakeCase).filter(IntakeCase.details["portal_numeric_id"].as_string() == key).first()
    return case


def _value(fields: Dict[str, Any], path: str) -> Any:
    cell = fields.get(path)
    value = cell.get("value") if isinstance(cell, dict) else cell
    return None if value in ("", "N/A", "n/a") else value


def _maf_member(member: Dict[str, Any]) -> Dict[str, Any]:
    fields = member.get("fields") or {}
    out: Dict[str, Any] = {
        "name": _value(fields, "personal.full_name"),
        "relation": _value(fields, "personal.relation"),
        "dob": _value(fields, "personal.dob"),
        "gender": _value(fields, "personal.gender"),
        "height_cm": _value(fields, "physical.height_cm"),
        "weight_kg": _value(fields, "physical.weight_kg"),
        "bmi": member.get("bmi"),
        "declared_yes": [
            {"question": d.get("question"), "details": d.get("details")}
            for d in member.get("declarations") or []
            if isinstance(d, dict) and str(d.get("answer") or "").lower() == "yes"
        ],
        "missing_required": member.get("missing_required") or [],
    }
    if (member.get("sections") or {}).get("maternity"):
        out["maternity"] = {k: _value(fields, f"maternity.{k}") for k in _MATERNITY_FIELDS}
    illness = _value(fields, "section_c.illness_or_problem")
    if illness:
        out["medical_details"] = {
            k: _value(fields, f"section_c.{k}")
            for k in ("person_affected", "illness_or_problem", "symptoms_timeline", "current_status",
                      "medication_treatment", "tests_investigations")
        }
    return {k: v for k, v in out.items() if v not in (None, [], {})}


def case_record(db: Session, ref: str) -> Dict[str, Any]:
    case = find_case(db, ref)
    if case is None:
        return {"found": False, "note": f"Max has no record of {ref}."}
    d = case.details or {}
    triage = d.get("triage") or {}
    maf = db.query(AiMaf).filter(AiMaf.case_id == case.id).order_by(AiMaf.id.desc()).first()
    record: Dict[str, Any] = {
        "found": True,
        "case_ref": case.case_ref,
        "portal_case": case.portal_case_id,
        "status": case.status,
        "channel": case.channel,
        "client": case.client_name,
        "broker_email": case.broker_email,
        "emirate": case.emirate,
        "policy_start": d.get("policy_effective_date"),
        "created": case.created_at.isoformat() if case.created_at else None,
        "members": [
            {"name": m.full_name, "dob": m.dob.isoformat() if m.dob else None, "relation": m.relation,
             "gender": m.gender, "nationality": m.nationality, "source": m.source}
            for m in case.members
        ],
        "triage": {"level": triage.get("level"), "reasons": [r.get("detail") or r.get("label") for r in triage.get("reasons") or []]}
        if triage else None,
        "maf": None,
    }
    if maf is not None:
        data = maf.data or {}
        record["maf"] = {
            "received": maf.created_at.isoformat() if maf.created_at else None,
            "source": maf.source,
            "status": maf.status,
            "confirmed_by": d.get("maf_confirmed_by"),
            "any_declaration_yes": data.get("any_declaration_yes"),
            "members": [_maf_member(m) for m in data.get("members") or [] if isinstance(m, dict)],
        }
    elif d.get("maf_link_recipient"):
        record["maf_link_sent_to"] = d.get("maf_link_recipient")
    kyc = [f.get("fields") for f in d.get("kyc_forms") or [] if isinstance(f, dict)]
    if kyc:
        record["kyc_forms"] = [{k: v for k, v in (f or {}).items() if v not in (None, "")} for f in kyc]
    ids = [s for s in d.get("identity_documents") or [] if isinstance(s, dict)]
    if ids:
        record["id_documents"] = [{k: s.get(k) for k in ("kind", "name", "member", "expired") if s.get(k) is not None} for s in ids]
    record["documents"] = [
        {"file": a.filename, "type": a.doc_type, "received": a.created_at.isoformat() if a.created_at else None}
        for a in db.query(IntakeAttachment).filter(IntakeAttachment.case_id == case.id).order_by(IntakeAttachment.id)
    ]
    record["emails_received"] = db.query(InboundMessage).filter(InboundMessage.case_id == case.id).count()
    record["emails_sent"] = [
        {"type": r.request_type, "status": r.status, "to": r.to_email,
         "at": (r.sent_at or r.created_at).isoformat() if (r.sent_at or r.created_at) else None}
        for r in db.query(OutboundRequest).filter(OutboundRequest.case_id == case.id).order_by(OutboundRequest.id)
    ]
    record["open_reviews"] = [
        r.summary for r in db.query(ReviewItem).filter(ReviewItem.case_id == case.id, ReviewItem.status == ReviewStatus.OPEN)
    ]
    return record


def coverage(db: Session, *, count: int = 50, status: Optional[str] = None) -> Dict[str, Any]:
    from app.agents.intake.ask_max import _list_portal_cases

    listed = _list_portal_cases(db, count=count, status=status)
    if not listed.get("ok"):
        return {"ok": False, "error": listed.get("error")}
    rows: List[Dict[str, Any]] = []
    missing: List[str] = []
    for entry in listed.get("cases") or []:
        ref = entry.get("case_ref")
        case = find_case(db, ref)
        if case is None:
            missing.append(ref)
            rows.append({"case_ref": ref, "client": entry.get("client"), "in_max": False})
            continue
        d = case.details or {}
        gaps: List[str] = []
        known_status = (d.get("portal_sync") or {}).get("display_status")
        if entry.get("status") and known_status and str(known_status).lower() != str(entry["status"]).lower():
            gaps.append(f"status in Max is {known_status}, portal says {entry['status']}")
        if not case.members:
            gaps.append("no members in Max")
        has_maf = bool(d.get("maf_prefill")) or db.query(AiMaf.id).filter(AiMaf.case_id == case.id).first() is not None
        if not has_maf:
            gaps.append("no MAF received" + (" (link sent)" if d.get("maf_link_recipient") else ""))
        rows.append({"case_ref": ref, "client": entry.get("client"), "portal_status": entry.get("status"),
                     "in_max": True, "gaps": gaps})
    return {
        "ok": True,
        "scoped_to": listed.get("scoped_to"),
        "portal_total": listed.get("total_matching_cases"),
        "checked": len(rows),
        "not_in_max": missing,
        "with_gaps": sum(1 for r in rows if r.get("gaps")),
        "cases": rows,
        "note": "Max picks up new portal cases on its regular Active Cases sync (every few minutes).",
    }
