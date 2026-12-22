"""Combine several extracted Medical Application Forms (one per member, or one per family) into a single prefill."""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional


def _tokens(name: Any) -> frozenset:
    text = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode()
    return frozenset(t for t in re.split(r"[^a-z]+", text.lower()) if t)


def _member_name(member: Dict[str, Any]) -> Any:
    return ((member.get("fields") or {}).get("personal.full_name") or {}).get("value")


def _filled(member: Dict[str, Any]) -> int:
    return sum(1 for f in (member.get("fields") or {}).values() if isinstance(f, dict) and f.get("value") not in (None, ""))


def merge_maf_prefills(first: Optional[Dict[str, Any]], second: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not first:
        return second
    if not second:
        return first
    members: List[Dict[str, Any]] = [dict(m) for m in (first.get("members") or [])]
    for incoming in second.get("members") or []:
        tokens = _tokens(_member_name(incoming))
        slot = None
        if tokens:
            for idx, existing in enumerate(members):
                if _tokens(_member_name(existing)) == tokens:
                    slot = idx
                    break
        if slot is None:
            members.append(incoming)
        elif _filled(incoming) > _filled(members[slot]):
            members[slot] = incoming
    low = list(dict.fromkeys([*(first.get("low_confidence_fields") or []), *(second.get("low_confidence_fields") or [])]))
    confidences = [c for c in (first.get("overall_confidence"), second.get("overall_confidence")) if isinstance(c, (int, float))]
    merged = {**first, **{k: v for k, v in second.items() if k not in ("members", "low_confidence_fields", "overall_confidence", "any_declaration_yes")}}
    merged.update(
        members=members,
        low_confidence_fields=low,
        overall_confidence=round(sum(confidences) / len(confidences), 4) if confidences else 0.0,
        any_declaration_yes=bool(first.get("any_declaration_yes") or second.get("any_declaration_yes")),
    )
    return merged
