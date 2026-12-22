"""
Check a broker's answer has the shape the Broker Portal (.NET) expects before it is sent: amounts must be
numbers, dates real dates, options one of the allowed values. A bad answer is asked for again with what
was wrong, instead of reaching the portal (which would reject it or, worse, store 0).
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

_CURRENCY = re.compile(r"(?i)\b(aed|usd|sar|eur|gbp|dhs?|dirhams?|dollars?|percent|pct)\b|[$€£]")
_AMOUNT = re.compile(r"^(-?\d+(?:\.\d+)?)\s*(k|m|thousand|million)?\s*%?$", re.I)


def parse_amount(value: Any) -> Optional[float]:
    """'AED 12,500' / '12.5k' / '5%' / 12500 → number; None when it isn't one ('xyz', 'a lot')."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = _CURRENCY.sub("", str(value or "")).replace(",", "").replace(" ", "").strip()
    m = _AMOUNT.match(text)
    if not m:
        return None
    n = float(m.group(1))
    unit = (m.group(2) or "").lower()
    return n * (1000 if unit in ("k", "thousand") else 1_000_000 if unit in ("m", "million") else 1)


_DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d %B %Y", "%d %b %Y", "%B %d %Y",
                 "%b %d %Y", "%d/%m/%y")


def parse_date_value(value: Any) -> Optional[date]:
    """ISO or day-first dates ('2027-03-01', '01/03/2027', '1 March 2027'); None when not a date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", str(value or "").strip()).replace(",", "")
    if not text:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}T", text):
        text = text[:10]
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


# Slot / field names whose value must be a number or a date (case actions, case_fields, intake details).
_NUMBER_KEYS = re.compile(r"(premium|amount|price|percentage|percent|discount|raise|fee|salary|limit$|count$)", re.I)
_DATE_KEYS = re.compile(r"(date|_dob$|^dob$|dateofbirth|effective)", re.I)
_NOT_VALUE_KEYS = re.compile(r"(frequency|type|ids?$|name|currency|mode|is_|^is[A-Z]|text|note|reason|flag)", re.I)
_FUTURE_DATE_KEYS = re.compile(r"(policy_?start|policy_?effective|policyeffectivedate|issuance)", re.I)


def _label(key: str) -> str:
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", key).replace("_", " ").lower().strip()


def check_value(key: str, value: Any, *, label: Optional[str] = None,
                kind: Optional[str] = None) -> Optional[str]:
    """Why `value` is not acceptable for `key` (a sentence to put to the broker), or None when it is fine."""
    if value in (None, "", [], {}) or isinstance(value, (dict, list)):
        return None
    name = label or _label(key)
    if name[:1].isupper() and not name[1:2].isupper():
        name = name[0].lower() + name[1:]  # "Policy effective date" → "the policy effective date"
    if kind is None and _NOT_VALUE_KEYS.search(key):
        return None
    kind = kind or ("number" if _NUMBER_KEYS.search(key) else "date" if _DATE_KEYS.search(key) else None)
    if kind == "number":
        n = parse_amount(value)
        if n is None:
            return (f"“{value}” isn't a valid number for the {name}. Please type just the amount in figures "
                    f"(for example 12500 or 12,500).")
        if n < 0:
            return f"The {name} can't be negative ({value}). Please give an amount of 0 or more."
    elif kind == "integer":
        n = parse_amount(value)
        if n is None or n != int(n):
            return f"“{value}” isn't a whole number for the {name}. Please type a number like 3."
    elif kind == "date":
        d = parse_date_value(value)
        if d is None:
            return f"“{value}” isn't a date I can read for the {name}. Please write it like 01/03/2027."
        if _FUTURE_DATE_KEYS.search(key) and d < date.today():
            return f"The {name} must be today or later — {d.strftime('%d/%m/%Y')} has already passed. Which date should I use?"
    return None


def check_slots(slots: Dict[str, Any]) -> List[Tuple[str, str]]:
    """(slot path, problem) for every number / date answer in case-action slots that has the wrong shape."""
    problems: List[Tuple[str, str]] = []
    for key, value in (slots or {}).items():
        if key.startswith("_") or key in ("limit",):
            continue
        if key == "case_fields" and isinstance(value, dict):
            for k, v in value.items():
                why = check_value(k, v)
                if why:
                    problems.append((f"case_fields.{k}", why))
            continue
        why = check_value(key, value)
        if why:
            problems.append((key, why))
    return problems


def drop_slot(slots: Dict[str, Any], path: str) -> None:
    """Forget a rejected answer so it is asked for again."""
    if "." in path:
        head, tail = path.split(".", 1)
        if isinstance(slots.get(head), dict):
            slots[head].pop(tail, None)
    else:
        slots.pop(path, None)
