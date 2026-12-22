"""Per-broker Ask Max memory: a compact, encrypted context carried across sessions (not the full chat).

Each answered turn is noted briefly; when the session ends (tab closed, logout) or the broker signs in again,
the notes are folded by the LLM into a short summary. That summary, the cases discussed and the last few
exchanges are given to Max at the start of every later conversation.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.orm import Session

from app.agents.models import AgentSetting
from app.config import settings

log = logging.getLogger(__name__)

_KEY = "state:ask-memory:"
_MAX_PENDING = 24  # turns noted since the last summary; folded early past this
_MAX_CASES = 15
_USER_CHARS = 600
_REPLY_CHARS = 900
_LOCK = threading.Lock()


def _fernet() -> Fernet:
    secret = settings.OUTLOOK_TOKEN_KEY or settings.INTAKE_API_KEY or "maxhealth"
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("ask-memory:" + secret).encode()).digest()))


def _row_key(user: str) -> str:
    return _KEY + hashlib.sha1(user.strip().lower().encode()).hexdigest()[:20]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _empty() -> Dict[str, Any]:
    return {"summary": "", "cases": [], "pending": [], "updated_at": None}


def load(db: Session, user: Optional[str]) -> Dict[str, Any]:
    if not user:
        return _empty()
    row = db.get(AgentSetting, _row_key(user))
    if row is None or not isinstance(row.value, dict) or not row.value.get("blob"):
        return _empty()
    try:
        data = json.loads(_fernet().decrypt(str(row.value["blob"]).encode()).decode())
    except (InvalidToken, ValueError):
        return _empty()
    return {**_empty(), **data}


def _save(db: Session, user: str, mem: Dict[str, Any]) -> None:
    key = _row_key(user)
    row = db.get(AgentSetting, key)
    if row is None:
        row = AgentSetting(key=key)
        db.add(row)
    row.value = {"blob": _fernet().encrypt(json.dumps(mem, default=str).encode()).decode()}
    row.updated_by = "agent"


def forget(db: Session, user: Optional[str]) -> None:
    if not user:
        return
    row = db.get(AgentSetting, _row_key(user))
    if row is not None:
        db.delete(row)


def remember_turn(db: Session, user: Optional[str], message: str, result: Dict[str, Any]) -> bool:
    """Note one Ask Max exchange for this broker (trimmed), and the case it was about.

    Returns True when enough turns are waiting that the caller should fold them (after committing)."""
    if not user or not (message or "").strip():
        return False
    from app.agents.models import IntakeCase

    ref = str(result.get("case_ref") or "").strip().upper() or None
    reply = str(result.get("text") or "").strip()
    with _LOCK:
        mem = load(db, user)
        at = _now()
        mem["pending"].append({"role": "user", "text": message.strip()[:_USER_CHARS], "case_ref": ref, "at": at})
        if reply:
            mem["pending"].append({"role": "max", "text": reply[:_REPLY_CHARS], "case_ref": ref, "at": at})
        if ref:
            case = db.query(IntakeCase).filter(IntakeCase.case_ref == ref).first()
            cases = [c for c in mem["cases"] if c.get("ref") != ref]
            cases.insert(0, {"ref": ref, "client": getattr(case, "client_name", None), "at": at})
            mem["cases"] = cases[:_MAX_CASES]
        mem["updated_at"] = at
        _save(db, user, mem)
    return len(mem["pending"]) > _MAX_PENDING


_FOLD_SYSTEM = (
    "You keep the working memory of Max, an AI assistant that helps one insurance broker manage group medical "
    "cases on the MaxHealth Broker Portal. Merge the previous memory with the new conversation turns into one "
    "updated memory. Keep what the broker may ask about later: case references (CS-...) with client names, what "
    "was asked, what Max did or changed (variations, members, loadings, plans, emails, case creation) and the "
    "outcome, anything refused or failed, open items and follow-ups, and the broker's stated preferences. Use "
    "dates (YYYY-MM-DD). Drop greetings and chit-chat. Be factual: never invent. At most 250 words, short "
    "bullet lines.\n"
    "Also write a recap the broker sees when they come back, about the most recent work (mostly the new turns), "
    "addressed to them as 'you', warm but brief:\n"
    "- headline: one sentence, e.g. 'Last time we worked on Al Noor Trading (CS-...) and added two variations.'\n"
    "- done: up to 4 short items Max completed (include case refs)\n"
    "- open: up to 3 short items still pending, refused or failed, or promised follow-ups (empty if none)\n"
    "- next: up to 3 suggested follow-ups, each {label: short button text, ask: the exact message to send Max}; "
    "only case work Max can do on the portal (show a case's status, members, variations, TOBs or loadings, "
    "make a change the broker asked for, generate or send the offer letter); never account, permission or "
    "admin requests, and never retry something that was refused for permissions\n"
    'Return JSON: {"summary": "...", "recap": {"headline": "...", "done": [], "open": [], "next": []}}'
)


def _clean_recap(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict) or not str(raw.get("headline") or "").strip():
        return None
    strs = lambda v, n: [str(x).strip() for x in (v or []) if str(x).strip()][:n]  # noqa: E731
    nxt = [
        {"label": str(n.get("label")).strip()[:60], "ask": str(n.get("ask")).strip()[:300]}
        for n in (raw.get("next") or [])
        if isinstance(n, dict) and str(n.get("label") or "").strip() and str(n.get("ask") or "").strip()
    ][:3]
    return {"headline": str(raw["headline"]).strip()[:300], "done": strs(raw.get("done"), 4),
            "open": strs(raw.get("open"), 3), "next": nxt}


def fold(db: Session, user: Optional[str]) -> bool:
    """Fold the noted turns into the summary. Keeps the notes if the LLM is unreachable (nothing is lost)."""
    if not user:
        return False
    from app.agents.llm import complete_json

    mem = load(db, user)
    pending = mem["pending"]
    if not pending:
        return False
    convo = "\n".join(
        f"[{p.get('at', '')[:10]}] {'Broker' if p.get('role') == 'user' else 'Max'}"
        f"{' (case ' + p['case_ref'] + ')' if p.get('case_ref') else ''}: {p.get('text')}"
        for p in pending
    )
    try:
        out = complete_json(_FOLD_SYSTEM, f"Previous memory:\n{mem['summary'] or '(none)'}\n\nNew turns:\n{convo}")
        summary = str(out.get("summary") or "").strip()
        recap = _clean_recap(out.get("recap"))
    except Exception:
        log.warning("ask memory fold failed for %s", user, exc_info=True)
        return False
    if not summary:
        return False
    with _LOCK:
        latest = load(db, user)
        # Turns noted while the LLM was summarising stay pending for the next fold.
        latest["pending"] = latest["pending"][len(pending):]
        latest["summary"] = summary
        if recap:
            latest["recap"] = recap
            latest["recap_session_at"] = pending[-1].get("at")
        latest["folded_at"] = _now()
        _save(db, user, latest)
    return True


def fold_async(user: str) -> None:
    def run() -> None:
        from app.agents.db import agent_session

        try:
            with agent_session() as db:
                if fold(db, user):
                    db.commit()
        except Exception:
            log.warning("ask memory background fold failed", exc_info=True)

    threading.Thread(target=run, daemon=True, name="ask-memory-fold").start()


def prompt_context(db: Session, user: Optional[str], *, has_history: bool) -> str:
    """What Max remembers about this broker, for the system prompt. Empty when there is nothing yet."""
    mem = load(db, user)
    if not (mem["summary"] or mem["cases"] or mem["pending"]):
        return ""
    parts = [
        "MEMORY FROM THIS BROKER'S EARLIER SESSIONS WITH YOU (their own conversations only). Use it to answer "
        "questions about earlier conversations, cases or activity, e.g. 'the case we discussed last week'. It can be "
        "out of date: read the case again with your tools before stating its current status or changing anything. "
        "Never repeat an earlier refusal or error from memory (e.g. 'turned off in agent settings'): settings and "
        "permissions may have changed, so call the tool again. "
        "If the memory doesn't cover what they ask, say you don't have it rather than guessing."
    ]
    if mem["summary"]:
        parts.append(f"Summary (updated {str(mem.get('folded_at') or mem.get('updated_at') or '')[:10]}):\n{mem['summary']}")
    if mem["cases"]:
        lines = [
            f"- {c['ref']}" + (f" · {c['client']}" if c.get("client") else "") + f" · last discussed {str(c.get('at') or '')[:10]}"
            for c in mem["cases"][:10]
        ]
        parts.append("Cases discussed recently (newest first):\n" + "\n".join(lines))
    if mem["pending"] and not has_history:
        tail = mem["pending"][-8:]
        parts.append(
            "Last exchanges before this session:\n"
            + "\n".join(
                f"[{str(p.get('at') or '')[:10]}] {'Broker' if p.get('role') == 'user' else 'Max'}: {str(p.get('text') or '')[:400]}"
                for p in tail
            )
        )
    return "\n\n".join(parts)
