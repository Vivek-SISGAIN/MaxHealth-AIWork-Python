"""What Max is busy with right now, per case, so the UI can show it while a reply is being read.

The pipeline handles one email in a single long transaction that nobody else can see until it commits, so the
marker is written in its own short session and committed straight away. Markers older than STALE_SECONDS are
ignored (a worker that died mid-email never leaves a case looking busy forever).
"""
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

_PREFIX = "working:"
EMAIL_PREFIX = "EMAIL-"  # marker for a new email that has no case yet
STALE_SECONDS = 15 * 60
_local = threading.local()


def _key(case_ref: str) -> str:
    return _PREFIX + str(case_ref or "").strip().upper()


def start(case_ref: Optional[str], text: str) -> None:
    if not case_ref:
        return
    from app.agents.db import agent_session
    from app.agents.settings_store import set_state

    try:
        with agent_session() as db:
            set_state(db, _key(case_ref), {"since": datetime.now(timezone.utc).isoformat(), "text": text[:200]})
        refs = getattr(_local, "refs", None)
        if refs is None:
            refs = _local.refs = set()
        refs.add(str(case_ref).strip().upper())
    except Exception as exc:
        print(f"DEBUG: could not mark {case_ref} as in progress: {exc}")


def finish_thread() -> None:
    """Clear every marker this thread started (called when the email is done, failed or not)."""
    refs = getattr(_local, "refs", None)
    if not refs:
        return
    _local.refs = set()
    from app.agents.db import agent_session
    from app.agents.models import AgentSetting
    from app.agents.settings_store import STATE_PREFIX

    try:
        with agent_session() as db:
            db.query(AgentSetting).filter(AgentSetting.key.in_([STATE_PREFIX + _key(r) for r in refs])).delete(
                synchronize_session=False
            )
    except Exception as exc:
        print(f"DEBUG: could not clear in-progress markers {sorted(refs)}: {exc}")


def everything(db: Any) -> List[Dict[str, Any]]:
    """Every live marker: [{"ref", "since", "text", "is_case"}], newest first."""
    from app.agents.models import AgentSetting
    from app.agents.settings_store import STATE_PREFIX

    prefix = STATE_PREFIX + _PREFIX
    now = datetime.now(timezone.utc)
    out: List[Dict[str, Any]] = []
    for row in db.query(AgentSetting).filter(AgentSetting.key.like(prefix + "%")).all():
        value = row.value if isinstance(row.value, dict) else {}
        try:
            since = datetime.fromisoformat(str(value.get("since")))
        except (TypeError, ValueError):
            continue
        if (now - since).total_seconds() > STALE_SECONDS:
            continue
        ref = row.key[len(prefix):]
        out.append({"ref": ref, "since": value.get("since"), "text": value.get("text"), "is_case": not ref.startswith(EMAIL_PREFIX)})
    return sorted(out, key=lambda m: str(m["since"]), reverse=True)


def current(db: Any, case_refs: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """case_ref -> {"since", "text"} for the given cases Max is working on now."""
    from app.agents.models import AgentSetting
    from app.agents.settings_store import STATE_PREFIX

    refs = {str(r).strip().upper() for r in case_refs if r}
    if not refs:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    now = datetime.now(timezone.utc)
    rows = db.query(AgentSetting).filter(AgentSetting.key.in_([STATE_PREFIX + _key(r) for r in refs])).all()
    for row in rows:
        value = row.value if isinstance(row.value, dict) else {}
        try:
            since = datetime.fromisoformat(str(value.get("since")))
        except (TypeError, ValueError):
            continue
        if (now - since).total_seconds() > STALE_SECONDS:
            continue
        out[row.key[len(STATE_PREFIX) + len(_PREFIX):]] = {"since": value.get("since"), "text": value.get("text")}
    return out
