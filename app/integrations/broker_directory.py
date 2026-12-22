"""
Broker Portal broker companies and their agents, keyed by email address.

Lets mail from a broker who never signed in to Max (e.g. a client email forwarded to the shared agent mailbox)
become a portal case under that broker: the service account creates the case, then assigns it to the
broker company + agent whose email sent it (/api/case/assign-broker-agent).
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.agents.settings_store import get_state, set_state

_STATE_KEY = "broker_directory"
REFRESH_SECONDS = 6 * 3600
_APPROVED = 2


def _norm(email: Any) -> str:
    return str(email or "").strip().lower()


def _items(body: Any) -> List[Dict[str, Any]]:
    data = body.get("data") if isinstance(body, dict) else body
    if isinstance(data, dict):
        data = data.get("items")
    return [row for row in (data or []) if isinstance(row, dict)]


def mobile_digits(phone: Any) -> str:
    """Portal agent phones look like "Mobile-+971-0509999999"; the case form wants the number."""
    return re.sub(r"[^0-9]", "", str(phone or "").rsplit("-", 1)[-1])


def _fetch() -> Dict[str, Any]:
    from app.integrations.broker_case_create import BrokerCaseCreator

    creator = BrokerCaseCreator(service=True)

    def get(path: str) -> List[Dict[str, Any]]:
        resp = creator.http.get(f"{creator.broker_base}{path}", headers=creator._headers(), timeout=60)
        return _items(creator._unwrap(resp))

    by_email: Dict[str, Dict[str, Any]] = {}
    ambiguous: set = set()
    companies = get("/api/case/get-brokers")
    for company in companies:
        try:
            agents = [a for a in get(f"/api/case/get-agents/{int(company['id'])}") if a.get("status") == _APPROVED]
        except Exception as exc:
            print(f"DEBUG: broker directory: agents of {company.get('name')} not loaded ({exc})")
            continue
        for agent in agents:
            entry = {
                "broker_id": int(company["id"]),
                "broker_name": str(company.get("name") or "").strip(),
                "agent_id": int(agent["agentID"]),
                "agent_name": re.sub(r"\s+", " ", str(agent.get("name") or "")).strip(),
                "email": _norm(agent.get("primaryEmailAddress")),
                "phone": str(agent.get("primaryPhoneNumber") or ""),
            }
            for email in {_norm(agent.get("primaryEmailAddress")), _norm(agent.get("secondaryEmailAddress"))}:
                if "@" not in email:
                    continue
                known = by_email.get(email)
                if known and (known["broker_id"], known["agent_id"]) != (entry["broker_id"], entry["agent_id"]):
                    ambiguous.add(email)
                by_email.setdefault(email, entry)
        # A company inbox stands for the company's only agent.
        company_email = _norm(company.get("emailAddress"))
        if "@" in company_email and company_email not in by_email and len(agents) == 1:
            agent = agents[0]
            by_email[company_email] = {
                "broker_id": int(company["id"]),
                "broker_name": str(company.get("name") or "").strip(),
                "agent_id": int(agent["agentID"]),
                "agent_name": re.sub(r"\s+", " ", str(agent.get("name") or "")).strip(),
                "email": _norm(agent.get("primaryEmailAddress")),
                "phone": str(agent.get("primaryPhoneNumber") or ""),
            }
    for email in ambiguous:
        by_email.pop(email, None)
    return {"fetched_at": time.time(), "companies": len(companies), "agents": by_email, "ambiguous": sorted(ambiguous)}


def refresh(db: Session, *, force: bool = False) -> Dict[str, Any]:
    current = get_state(db, _STATE_KEY) or {}
    if not force and current.get("agents") and time.time() - float(current.get("fetched_at") or 0) < REFRESH_SECONDS:
        return current
    fresh = _fetch()
    set_state(db, _STATE_KEY, fresh)
    print(f"DEBUG: broker directory refreshed: {len(fresh['agents'])} agent emails across {fresh['companies']} brokers")
    return fresh


def find(db: Session, email: Optional[str]) -> Optional[Dict[str, Any]]:
    """Portal broker company + agent for this email, or None when unknown or shared by several agents."""
    email = _norm(email)
    if "@" not in email:
        return None
    directory = get_state(db, _STATE_KEY) or {}
    if not directory.get("agents"):
        try:
            directory = refresh(db, force=True)
        except Exception as exc:
            print(f"DEBUG: broker directory unavailable ({exc})")
            return None
    match = (directory.get("agents") or {}).get(email)
    return dict(match) if match else None
