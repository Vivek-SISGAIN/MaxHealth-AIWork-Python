"""Resolve intake + portal case identifiers without guessing when ambiguous."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.agents.models import CaseStatus, IntakeCase


@dataclass
class CaseResolution:
    case: Optional[IntakeCase]
    portal_display_id: Optional[str]
    portal_numeric_id: Optional[str]
    ambiguous: List[Dict[str, str]]
    error: Optional[str] = None


def _norm_cs(value: str) -> str:
    text = re.sub(r"\s+", "", (value or "").upper())
    if text.startswith("CS") and not text.startswith("CS-"):
        text = "CS-" + text[2:]
    if text.startswith("MH") and not text.startswith("MH-"):
        text = "MH-" + text[2:]
    return text


def portal_numeric_from_case(case: IntakeCase) -> Optional[str]:
    details = case.details or {}
    numeric = details.get("portal_numeric_id")
    if numeric and str(numeric).isdigit():
        return str(numeric)
    portal = str(case.portal_case_id or "").strip()
    if portal.isdigit():
        return portal
    return None


def resolve_intake_case(db: Session, token: Optional[str], fallback: Optional[IntakeCase] = None) -> CaseResolution:
    """Resolve case_ref (MH-…) or portal CS-… / numeric id to an intake case."""
    if not token:
        if fallback and fallback.portal_case_id:
            return CaseResolution(
                case=fallback,
                portal_display_id=str(fallback.portal_case_id),
                portal_numeric_id=portal_numeric_from_case(fallback),
                ambiguous=[],
            )
        if fallback:
            return CaseResolution(
                case=fallback,
                portal_display_id=None,
                portal_numeric_id=None,
                ambiguous=[],
                error="This thread has no Broker Portal case number yet.",
            )
        return CaseResolution(None, None, None, [], error="Which case number should I use?")

    key = _norm_cs(token)
    matches: List[IntakeCase] = []

    # Direct case_ref hit (agent MH-/CS-…-A… or synced CS-…)
    row = db.query(IntakeCase).filter(IntakeCase.case_ref == key).first()
    if row:
        matches.append(row)

    # Exact portal_case_id match (indexed path — avoid scanning the whole table)
    if not matches:
        row = db.query(IntakeCase).filter(IntakeCase.portal_case_id == key).first()
        if row:
            matches.append(row)
    if not matches and key.startswith("CS-"):
        # Common variants: missing dashes / lowercase storage
        compact = key.replace("-", "")
        row = (
            db.query(IntakeCase)
            .filter(IntakeCase.portal_case_id.isnot(None))
            .filter(IntakeCase.portal_case_id.ilike(f"%{key[3:]}%"))
            .limit(20)
            .all()
        )
        for cand in row:
            pid = _norm_cs(str(cand.portal_case_id or ""))
            if pid == key or pid.replace("-", "") == compact:
                matches.append(cand)
    if not matches and key.isdigit():
        # Numeric portal id stored as portal_case_id, or in details.portal_numeric_id
        row = db.query(IntakeCase).filter(IntakeCase.portal_case_id == key).first()
        if row:
            matches.append(row)
        else:
            # Narrow JSON lookup when the dialect supports it; otherwise leave unmatched
            # so ensure_numeric_id / live portal resolve can finish the job.
            try:
                from sqlalchemy import String, cast

                row = (
                    db.query(IntakeCase)
                    .filter(cast(IntakeCase.details["portal_numeric_id"], String) == key)
                    .first()
                )
                if row:
                    matches.append(row)
            except Exception:
                pass

    # Deduplicate by id
    uniq: Dict[int, IntakeCase] = {c.id: c for c in matches}
    matches = list(uniq.values())

    if len(matches) > 1:
        return CaseResolution(
            case=None,
            portal_display_id=None,
            portal_numeric_id=None,
            ambiguous=[
                {
                    "case_ref": c.case_ref,
                    "portal_case_id": str(c.portal_case_id or ""),
                    "client": c.client_name or "",
                }
                for c in matches
            ],
            error="Several cases match that reference. Please confirm the exact CS number.",
        )

    if len(matches) == 1:
        case = matches[0]
        return CaseResolution(
            case=case,
            portal_display_id=str(case.portal_case_id or "") or None,
            portal_numeric_id=portal_numeric_from_case(case),
            ambiguous=[],
        )

    # Token looks like a portal id but not in intake DB — still usable for live portal APIs.
    if key.startswith("CS-") or key.isdigit():
        from app.agents.intake.portal_actions.handlers import _numeric_from_case_token

        numeric = key if key.isdigit() else _numeric_from_case_token(key)
        return CaseResolution(
            case=fallback,
            portal_display_id=key if key.startswith("CS-") else (None if key.isdigit() else key),
            portal_numeric_id=numeric,
            ambiguous=[],
            error=None if (numeric or key.startswith("CS-")) else "Case not found.",
        )

    return CaseResolution(None, None, None, [], error=f"I could not find case {token}.")


def ensure_numeric_id(resolution: CaseResolution, creator: Any = None) -> Tuple[Optional[str], Optional[str]]:
    """Return (numeric_id, display_id), looking up portal when needed."""
    numeric = resolution.portal_numeric_id
    display = resolution.portal_display_id
    if numeric and numeric.isdigit():
        return numeric, display or numeric
    if not display and not numeric:
        return None, None
    if creator is None:
        try:
            from app.integrations.broker_case_create import BrokerCaseCreator

            creator = BrokerCaseCreator()
        except Exception:
            return numeric, display
    try:
        from app.agents.intake.portal_actions.handlers import resolve_portal_ids

        return resolve_portal_ids(str(numeric or display))
    except Exception as exc:
        print(f"DEBUG: ensure_numeric_id failed: {exc}")
    return numeric, display
