"""
Offline slot-extraction smoke tests (no LLM, no Broker Portal).

Run after changing slots.py / Ask Max clarify behaviour:

    python -m app.agents.intake.slot_eval
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

from app.agents.intake.portal_actions.slots import enrich_action_slots, missing_required
from app.agents.intake.portal_actions.catalog import get_action

# (action_id, user text, required key, expected value)
CASES: List[Tuple[str, str, str, Any]] = [
    ("change_currency", "change the currency to USD", "currency_id", "USD"),
    ("change_currency", "currently this is in AED update it to USD", "currency_id", "USD"),
    ("change_currency", "switch this case to AED", "currency_id", "AED"),
    ("set_case_status", "set the deal status to hot", "status", "hot"),
    ("set_case_status", "make the deal warm", "status", "warm"),
    ("change_bor", "turn BOR on", "bor_enabled", True),
    ("change_bor", "disable the BOR flag", "bor_enabled", False),
    ("apply_discount", "apply a 10% discount", "discount", 10.0),
    ("apply_raise", "apply a 7% raise", "raise", 7.0),
    ("apply_matching_premium", "apply the matching premium of 120000", "matching_premium", "120000"),
    ("add_case_note", "add a note: client called, wants a revised quote", "note_text", "client called, wants a revised quote"),
    ("mark_as_lost", "mark this case as lost, the client went with a competitor", "lost_reason", "went with a competitor"),
]


def run() -> Dict[str, Any]:
    rows = []
    for aid, text, key, expected in CASES:
        slots = enrich_action_slots(aid, text, {"case_ref_or_portal_id": "CS-111226-B111470-V4"})
        got = slots.get(key)
        action = get_action(aid)
        missing = missing_required(action, slots) if action else ["no_action"]
        # Currency/status/etc. must not still be missing after enrich.
        still_missing = key in missing
        ok = got == expected and not still_missing
        rows.append(
            {
                "action": aid,
                "text": text,
                "key": key,
                "expected": expected,
                "got": got,
                "missing": missing,
                "ok": ok,
            }
        )
    correct = sum(1 for r in rows if r["ok"])
    return {
        "total": len(rows),
        "correct": correct,
        "accuracy": round(correct / len(rows), 3) if rows else 0.0,
        "misses": [r for r in rows if not r["ok"]],
        "rows": rows,
    }


if __name__ == "__main__":
    out = run()
    print(f"slot_eval {out['correct']}/{out['total']} ({out['accuracy']})")
    for m in out["misses"]:
        print(" MISS", m)
    raise SystemExit(0 if out["correct"] == out["total"] else 1)
