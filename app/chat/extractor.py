import json
import re
from typing import Optional, Dict, Any, Tuple

_client = None
_client_error = None


def _get_client():
    global _client, _client_error
    if _client or _client_error:
        return _client
    try:
        from app.config import settings
        if not settings.CHAT_USE_OPENAI or not settings.OPENAI_API_KEY:
            _client_error = RuntimeError("CHAT_USE_OPENAI disabled or OPENAI_API_KEY missing")
            _client = None
            return None
        from openai import AsyncOpenAI
        _client = AsyncOpenAI()
    except Exception as exc:
        _client_error = exc
        _client = None
    return _client


def _first_match(patterns, text: str) -> Optional[str]:
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            return m.group(1).strip()
    return None


def _rule_extract(message: str) -> Dict[str, Any]:
    text = message or ""
    lower = text.lower()

    data: Dict[str, Any] = {
        "location": None,
        "count": None,
        "total_premium": None,
        "claim_handler": None,
        "existing_policy_insurer": None,
        "product": None,
        "local_network": None,
        "male_age_groups": None,
        "female_age_groups": None,
        "other_age_groups": None,
        "top": None,
    }

    # Location (UAE focused)
    locations = [
        "dubai",
        "abu dhabi",
        "abudhabi",
        "al ain",
        "sharjah",
        "ajman",
        "ras al khaimah",
        "rak",
        "fujairah",
        "umm al quwain",
        "uaq",
    ]
    for loc in locations:
        if loc in lower:
            data["location"] = loc.title() if loc not in {"rak", "uaq"} else loc.upper()
            break

    # Count
    m = re.search(r"(\d{1,4})\s*(members|lives|people|employees|staff|persons|families|family)", lower)
    if m:
        data["count"] = int(m.group(1))
    else:
        m = re.search(r"\b(\d{1,4})\b", lower)
        if m:
            data["count"] = int(m.group(1))

    # Total premium
    m = re.search(r"(?:aed|sar|usd|inr)\s*([0-9,.]+)", lower)
    if not m:
        m = re.search(r"([0-9,.]+)\s*(?:aed|sar|usd|inr)", lower)
    if not m:
        m = re.search(r"(?:premium|total|annual)\s*[:\-]?\s*([0-9,.]+)", lower)
    if m:
        data["total_premium"] = float(m.group(1).replace(",", ""))

    # Claim handler / network
    for ch in ["mednet", "nas", "neuron"]:
        if ch in lower:
            data["claim_handler"] = ch.upper()
            break

    # Product
    for prod in ["maxmed", "maxflex", "maxglobal", "maxwell"]:
        if prod in lower:
            data["product"] = prod
            break

    # Local network tiers
    for tier in ["gold", "silver", "bronze", "gn", "cn", "rn", "srn"]:
        if re.search(rf"\b{tier}\b", lower):
            data["local_network"] = tier.upper() if tier in {"gn", "cn", "rn", "srn"} else tier.title()
            break

    # Existing insurer
    insurer = _first_match(
        [
            r"(?:insurer|insurance|company)\s*(?:is|:)\s*([A-Za-z][A-Za-z\s&.-]{2,})",
            r"(?:with|from)\s+([A-Za-z][A-Za-z\s&.-]{2,})",
        ],
        text,
    )
    if insurer:
        data["existing_policy_insurer"] = insurer

    # Top recommendations
    m = re.search(r"(?:top|recommendations|reco)\s*[:=]?\s*(\d{1,3})", lower)
    if m:
        data["top"] = int(m.group(1))

    # Age groups with gender tags
    def parse_age_groups(segment: str) -> Dict[str, int]:
        groups: Dict[str, int] = {}
        if not segment:
            return groups
        for m in re.finditer(r"(\d{1,3}\s*(?:-\s*\d{1,3}|\+))\s*[:=]\s*(\d+)", segment):
            label = re.sub(r"\s+", "", m.group(1))
            groups[label] = int(m.group(2))
        return groups

    male_seg = _first_match([r"\bmale\b\s*[:\-]?\s*(.+)"], text)
    female_seg = _first_match([r"\bfemale\b\s*[:\-]?\s*(.+)"], text)
    other_seg = _first_match([r"\bother\b\s*[:\-]?\s*(.+)"], text)
    if male_seg:
        parsed = parse_age_groups(male_seg)
        if parsed:
            data["male_age_groups"] = parsed
    if female_seg:
        parsed = parse_age_groups(female_seg)
        if parsed:
            data["female_age_groups"] = parsed
    if other_seg:
        parsed = parse_age_groups(other_seg)
        if parsed:
            data["other_age_groups"] = parsed

    return data


async def extract_entities(message: str):

    client = _get_client()
    if not client:
        return _rule_extract(message)

    prompt = f"""
Extract insurance info.

Return JSON only.

Fields:
location
count
total_premium
claim_handler
existing_policy_insurer
product
local_network

User message: {message}
"""

    res = await client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
    )

    return json.loads(res.choices[0].message.content)
