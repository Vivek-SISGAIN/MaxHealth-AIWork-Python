"""Clickable choices for Max's chat.

When a tool needs the user to pick one of several real portal items (variations with the same name, plans,
cases, benefits, categories…), it calls offer() with every option's details. The chat UI shows them as cards
the user can click; email gets a numbered list in the text instead. Each item's `reply` is the message the
UI sends when it is clicked, so the next turn names the exact item (usually by ID) and nothing is guessed.

The collector is per agent turn: run_agent calls start() and take(); tools anywhere below it call offer().
"""

from __future__ import annotations

import contextvars
from typing import Any, Dict, List, Optional

_current: contextvars.ContextVar[Optional[List[Dict[str, Any]]]] = contextvars.ContextVar("max_choices", default=None)


def start() -> None:
    _current.set([])


def take() -> List[Dict[str, Any]]:
    got = _current.get() or []
    _current.set(None)
    return got


def count() -> int:
    return len(_current.get() or [])


def active() -> bool:
    return _current.get() is not None


def item(
    id: Any,
    title: str,
    *,
    reply: str,
    subtitle: str = "",
    details: Optional[List[Any]] = None,
    badges: Optional[List[str]] = None,
    current: bool = False,
) -> Dict[str, Any]:
    """One option. details: [(label, value), …]; empty values are dropped."""
    rows = []
    for d in details or []:
        label, value = (d[0], d[1]) if isinstance(d, (list, tuple)) else (d.get("label"), d.get("value"))
        if value not in (None, "", [], {}):
            rows.append({"label": str(label), "value": str(value)})
    return {
        "id": str(id),
        "title": str(title),
        "subtitle": str(subtitle or ""),
        "details": rows,
        "badges": [b for b in (badges or []) if b],
        "current": bool(current),
        "reply": reply,
    }


def offer(
    question: str,
    kind: str,
    items: List[Dict[str, Any]],
    *,
    multi: bool = False,
    typeahead: bool = False,
    reply_prefix: str = "",
) -> None:
    """Record a choice for the current turn (no-op outside an agent turn).

    multi: the user may pick several (the UI sends them in one message).
    typeahead: a long list (e.g. categories): the UI filters it as the user types instead of showing every card.
    """
    box = _current.get()
    if box is None or not items:
        return
    if any(c.get("kind") == kind and c.get("question") == question for c in box):
        return
    box.append({
        "question": question,
        "kind": kind,
        "items": items[:60] if not typeahead else items,
        "more": max(0, len(items) - 60) if not typeahead else 0,
        "multi": bool(multi),
        "typeahead": bool(typeahead),
        "reply_prefix": reply_prefix,
    })


def as_text(choice: Dict[str, Any], limit: int = 15) -> str:
    """Numbered list for email, where nothing can be clicked."""
    lines = []
    for n, it in enumerate(choice.get("items") or [], 1):
        if n > limit:
            lines.append(f"…and {len(choice['items']) - limit} more")
            break
        bits = [f"{d['label']}: {d['value']}" for d in it.get("details") or []]
        lines.append(f"{n}. {it['title']}" + (f" ({it['subtitle']})" if it.get("subtitle") else "")
                     + (" — " + "; ".join(bits) if bits else ""))
    return "\n".join(lines)
