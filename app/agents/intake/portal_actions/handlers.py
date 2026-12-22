"""Thin Broker Portal API handlers for catalog actions (mirrors CRA frontend)."""
from __future__ import annotations

import logging
import json
import re
import threading
import time
from collections import deque
from datetime import date, datetime
from typing import Any, Deque, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)


from app.integrations.portal_errors import PortalActionError  # noqa: E402  (re-exported)


# Agent / LLM slot keys → Broker Portal /api/case/update field names.
# Mirrors CaseDetailsForEdit in BrokerPortal-Frontend ClientApp/src/@types/case.ts
_CASE_FIELD_ALIASES: Dict[str, str] = {
    "policy_start_date": "policyEffectiveDate",
    "policy_effective_date": "policyEffectiveDate",
    "policyStartDate": "policyEffectiveDate",
    "effective_date": "policyEffectiveDate",
    "client_name": "clientName",
    "broker_email": "brokerEmail",
    "broker_company_name": "brokerCompanyName",
    "broker_mobile": "brokerMobile",
    "target_premium": "targetPremium",
    "expiring_premium": "expiringPremium",
    "current_insurer": "currentInsurer",
    "insurer_id": "insurerID",
    "network_id": "networkID",
    "product_id": "productID",
    "target_group_id": "targetGroupID",
    "client_status_id": "clientStatusID",
    "industry_id": "industryID",
    "premium_frequency": "premiumFrequency",
    "quotation_prepared_by": "quotationPreparedBy",
    "quotation_from": "quotationFrom",
    "processing_fee_percentage": "processingFeePercentage",
    "account_handling_person_name": "accountHandlingPersonName",
    "account_handling_person_email": "accountHandingPersonEmail",  # portal spelling
    "account_handing_person_email": "accountHandingPersonEmail",
    "client_handling_mobile_number": "clientHandlingMobileNumber",
    "client_id": "clientID",
}

# UI-only / nested keys from GET /api/case/get — do not POST them as-is.
_CASE_UPDATE_DROP_KEYS = {
    "tobFiles",
    "otherTobFiles",
    "claimsReportFile",
    "tobs",
    "claimReport",
    "otherTobs",
    "productList",
    "insurersList",
    "networkList",
    "industryList",
    "clientStatusList",
    "targetGroupList",
    "quotationFromList",
    "premiumFrequencyList",
}


# Recent Broker Portal responses (status codes), kept in memory for the health panel and Ask Max.
_HEALTH_WINDOW_SECONDS = 300
_health_lock = threading.Lock()
_health_events: Deque[Tuple[float, int, str]] = deque(maxlen=200)


def record_portal_response(status_code: int, label: str) -> None:
    with _health_lock:
        _health_events.append((time.time(), int(status_code or 0), label))


def portal_health_summary() -> Dict[str, Any]:
    """Derived from the last few minutes of real portal traffic (no extra probe calls)."""
    now = time.time()
    with _health_lock:
        recent = [e for e in _health_events if now - e[0] <= _HEALTH_WINDOW_SECONDS]
    total = len(recent)
    server_errors = [e for e in recent if e[1] >= 500]
    if total == 0:
        status = "unknown"
    elif len(server_errors) >= 3 or (server_errors and len(server_errors) / total >= 0.5):
        status = "degraded"
    else:
        status = "ok"
    last_error = server_errors[-1] if server_errors else None
    return {
        "status": status,
        "window_seconds": _HEALTH_WINDOW_SECONDS,
        "requests": total,
        "server_errors": len(server_errors),
        "last_server_error": (
            {"label": last_error[2], "status_code": last_error[1], "seconds_ago": int(now - last_error[0])}
            if last_error
            else None
        ),
        "message": (
            "The Broker Portal is returning server errors right now; writes may fail until it recovers."
            if status == "degraded"
            else None
        ),
    }


def _creator():
    from app.integrations.broker_case_create import BrokerCaseCreator

    return BrokerCaseCreator()


def _headers(creator, *, json_body: bool = True) -> Dict[str, str]:
    """Auth headers. For multipart uploads use json_body=False so Content-Type is not forced
    to application/json (that strips the multipart boundary and the portal sees no file)."""
    return creator._headers(json_body=json_body)


def _numeric_from_case_token(raw: str) -> Optional[str]:
    """
    Pull the Broker Portal numeric id out of a CS display number or bare id.

    Examples:
      111470                  → 111470
      CS-111465               → 111465
      CS-111226-B111470-V1    → 111470
      CS-080926-R109750-V3    → 109750
    """
    token = (raw or "").strip()
    if not token:
        return None
    if token.isdigit():
        return token
    compact = re.sub(r"\s+", "", token)
    # Standard portal display: CS-{ddmmyy}-{Letter}{id}-V{n}
    m = re.search(r"(?i)^CS-?\d{6}-[A-Z](\d+)(?:-V\d+)?$", compact)
    if m:
        return m.group(1)
    # Letter+id without date, or trailing -V
    m = re.search(r"(?i)(?:^CS-?)?[A-Z](\d+)(?:-V\d+)?$", compact)
    if m:
        return m.group(1)
    # Bare CS-{digits} / CS{digits}
    stripped = re.sub(r"(?i)^CS-?", "", compact)
    if stripped.isdigit():
        return stripped
    # Last resort: longest digit run (skip short date fragments when a longer id exists)
    runs = re.findall(r"\d+", compact)
    if not runs:
        return None
    runs_sorted = sorted(runs, key=len, reverse=True)
    for run in runs_sorted:
        if len(run) >= 5:  # portal ids are typically 5–7 digits; dates are 6 but letter-prefixed id wins above
            return run
    return runs_sorted[0]


def _cs_version_suffix(raw: str) -> Optional[str]:
    m = re.search(r"(?i)-V(\d+)\s*$", (raw or "").strip())
    return m.group(1) if m else None


def _case_get_number(creator, numeric_id: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Return (numeric_id, caseNumber, parentID) from GET /api/case/get/{id}."""
    resp = creator.http.get(f"{creator.broker_base}/api/case/get/{numeric_id}", headers=_headers(creator))
    if resp.status_code >= 400:
        return None, None, None
    body = resp.json() if resp.content else {}
    data = body.get("data") or body
    if not isinstance(data, dict):
        return str(numeric_id), None, None
    nid = str(data.get("id") or data.get("caseID") or data.get("caseId") or numeric_id)
    display = str(
        data.get("caseNumber")
        or data.get("CaseNumber")
        or data.get("displayID")
        or data.get("DisplayID")
        or ""
    ) or None
    parent = data.get("parentID") or data.get("parentId")
    parent_s = str(parent).strip() if parent not in (None, "", 0, "0") else None
    return nid, display, parent_s


def _resolve_cs_version_family(raw: str) -> Optional[Tuple[str, str]]:
    """
    Resolve CS-…-Vn to the correct portal numeric id.

    Active Cases often only lists the latest version (e.g. V4). Older versions are still
    reachable via GET and linked by parentID — walk that chain until caseNumber matches.
    """
    from app.integrations.portal_case_context import _display_id, find_portal_row_by_case_number

    want = re.sub(r"\s+", "", (raw or "")).upper()
    if not want:
        return None
    want_ver = _cs_version_suffix(want)

    # Exact Active Cases hit
    try:
        row = find_portal_row_by_case_number(raw)
    except Exception:
        row = None
    if row and row.get("id"):
        disp = re.sub(r"\s+", "", str(_display_id(row) or "")).upper()
        if disp == want or (not want_ver):
            return str(row["id"]), str(_display_id(row) or raw)

    creator = _creator()
    creator.ensure_auth()

    # Start from latest family row (search without -Vn) or letter-token id, then walk parents.
    start_ids: List[str] = []
    if row and row.get("id"):
        start_ids.append(str(row["id"]))
    base = re.sub(r"(?i)-V\d+$", "", want)
    if base and base != want:
        try:
            base_row = find_portal_row_by_case_number(base)
        except Exception:
            base_row = None
        if base_row and base_row.get("id"):
            start_ids.append(str(base_row["id"]))
    token = _numeric_from_case_token(want)
    if token:
        start_ids.append(token)

    seen: set = set()
    for start in start_ids:
        cur: Optional[str] = start
        while cur and cur not in seen:
            seen.add(cur)
            nid, display, parent = _case_get_number(creator, cur)
            if not nid:
                break
            disp_norm = re.sub(r"\s+", "", (display or "")).upper()
            if disp_norm == want or (display and display.upper() == raw.strip().upper()):
                return nid, display or raw
            if want_ver and _cs_version_suffix(display or "") == want_ver:
                return nid, display or raw
            # Also check overview parent when get lacks parentID
            if not parent:
                try:
                    ov = get_case_overview(nid, timeout=15.0)
                    p = ov.get("parentID") or ov.get("parentId")
                    parent = str(p).strip() if p not in (None, "", 0, "0") else None
                except Exception:
                    parent = None
            cur = parent
    return None


def resolve_portal_ids(display_or_numeric: str) -> Tuple[str, str]:
    """Return (numeric_id, display_id). Accepts bare ids or full CS-… display numbers."""
    creator = _creator()
    creator.ensure_auth()
    raw = (display_or_numeric or "").strip()
    if not raw:
        raise PortalActionError("Cannot resolve portal case id from an empty reference")

    # Versioned CS numbers must not collapse to the letter-token id (B111470 → V1).
    if re.search(r"(?i)^CS-.*-V\d+$", re.sub(r"\s+", "", raw)):
        hit = _resolve_cs_version_family(raw)
        if hit:
            return hit

    look = _numeric_from_case_token(raw)
    if not look:
        try:
            from app.integrations.portal_case_context import _display_id, find_portal_row_by_case_number

            row = find_portal_row_by_case_number(raw)
            if row and row.get("id"):
                return str(row["id"]), str(_display_id(row) or raw)
        except Exception:
            pass
        raise PortalActionError(f"Cannot resolve portal case id from '{display_or_numeric}'")

    nid, display, _parent = _case_get_number(creator, look)
    if not nid:
        try:
            from app.integrations.portal_case_context import _display_id, find_portal_row_by_case_number

            row = find_portal_row_by_case_number(raw if not raw.isdigit() else look)
            if row and row.get("id"):
                return str(row["id"]), str(_display_id(row) or raw)
        except Exception:
            pass
        raise PortalActionError(f"Portal get case failed for '{display_or_numeric}'")

    # If caller asked for a specific -Vn and get/{token} returned another version, re-walk family.
    want_ver = _cs_version_suffix(raw)
    got_ver = _cs_version_suffix(display or "")
    if want_ver and got_ver and want_ver != got_ver:
        hit = _resolve_cs_version_family(raw)
        if hit:
            return hit
    return nid, display or raw


def get_case_overview(numeric_id: str, *, timeout: float = 25.0) -> Dict[str, Any]:
    """Fetch case overview. Uses a short timeout so a lagging new version cannot block Ask Max for minutes."""
    creator = _creator()
    creator.ensure_auth()
    try:
        resp = creator.http.get(
            f"{creator.broker_base}/api/case/overview/{numeric_id}/0/0",
            headers=_headers(creator),
            timeout=timeout,
        )
    except Exception as exc:
        raise PortalActionError(f"overview timed out or failed for case {numeric_id}: {exc}") from exc
    if resp.status_code >= 400:
        raise PortalActionError(f"overview failed ({resp.status_code}): {(resp.text or '')[:300]}")
    body = resp.json() if resp.content else {}
    return body.get("data") or body


def get_plan_variations(
    case_id: int, plan_id: int, plan_category_id: int, member_ids: List[int]
) -> List[Dict[str, Any]]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.post(
        f"{creator.broker_base}/api/variation/get-plan-variations",
        json={
            "caseID": case_id,
            "planID": plan_id,
            "planCategoryID": plan_category_id,
            "memberIDs": member_ids,
        },
        headers=_headers(creator),
    )
    if resp.status_code >= 400:
        raise PortalActionError(f"get-plan-variations failed ({resp.status_code}): {(resp.text or '')[:300]}")
    body = resp.json() if resp.content else {}
    data = body.get("data") if isinstance(body, dict) else body
    rows: List[Any] = []
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        rows = next((data[k] for k in ("variations", "items", "data") if isinstance(data.get(k), list)), [])
    # A picked card must say which plan category it came from, or the user is asked for it again.
    return [{**r, "_planCategoryID": plan_category_id} if isinstance(r, dict) else r for r in rows]


def _norm_variation_label(value: Any) -> str:
    """Compare variation / category labels the way people type them (slashes, punctuation, case)."""
    text = str(value or "").lower().replace("/", " ")
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _variation_title(row: Dict[str, Any]) -> str:
    return str(
        row.get("description")
        or row.get("name")
        or row.get("variationName")
        or row.get("title")
        or ""
    ).strip()


def _variation_category(row: Dict[str, Any]) -> str:
    return str(
        row.get("categoryName")
        or row.get("category")
        or row.get("benefitCategoryName")
        or row.get("benefit_category_name")
        or ""
    ).strip()


def _variation_name(row: Dict[str, Any]) -> str:
    """The option's own name without the rate suffix: "Annual Limit AED 1,000,000 (-2%)" → "Annual Limit AED 1,000,000"."""
    name = str(row.get("variationName") or row.get("name") or "").strip()
    return re.sub(r"\s*\([^)]*\)\s*$", "", name).strip()


def _money_text(v: Any) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v or "")
    return f"{f:,.2f}".rstrip("0").rstrip(".") if f % 1 else f"{f:,.0f}"


def _is_wanted(row: Dict[str, Any]) -> bool:
    """The portal's "Wanted Variation for <category>" row (negative ID): a request to underwriting, not an option."""
    vid = row.get("variationID") or row.get("id") or row.get("variationId")
    try:
        return bool(row.get("isWish")) or int(vid) < 0
    except (TypeError, ValueError):
        return bool(row.get("isWish"))


def variation_choice(row: Dict[str, Any], verb: str = "Assign") -> Dict[str, Any]:
    """A clickable card for one catalog option, with everything the portal's dialog shows."""
    from app.agents.intake.choices import item

    vid = row.get("variationID") or row.get("id") or row.get("variationId")
    name = _variation_name(row) or _variation_title(row) or f"Variation {vid}"
    rate = row.get("additionalPremium")
    pct = row.get("isPercentage")
    red = row.get("isReduction")
    rate_text = ""
    if rate not in (None, ""):
        sign = "−" if red else "+"
        rate_text = f"{sign}{_money_text(rate)}{'%' if pct else ' AED'}"
    impact = row.get("premium")
    wish = _is_wanted(row)
    return item(
        vid,
        name,
        subtitle=(f"Not on this plan: request it from underwriting ({_variation_category(row)})" if wish
                  else _variation_category(row)),
        details=[
            ("What happens", "Sent to underwriting as a wanted variation; the offer waits until it is approved"
             if wish else ""),
            ("Coverage", row.get("description")),
            ("Rate", rate_text),
            ("Type", "Percentage" if pct else ("Fixed amount" if pct is False else "")),
            ("Effect", "Reduction" if red else ("Addition" if red is False else "")),
            ("Premium impact", f"AED {_money_text(impact)}" if impact not in (None, "", 0) else ""),
            ("Plan default", row.get("defaultCoverage")),
        ],
        badges=["Assigned" if row.get("isSelected") else "", "Custom" if row.get("isCustom") else "",
                "Default" if row.get("isDefault") else ""],
        current=bool(row.get("isSelected")),
        reply=(f"{verb} variation ID {vid} ({name}{', ' + rate_text if rate_text else ''})"
               + (f" in Category {category_label(row['_planCategoryID'])}"
                  if isinstance(row.get("_planCategoryID"), int) and row["_planCategoryID"] > 0 else "")),
    )


def _offer_variations(question: str, rows: List[Dict[str, Any]], verb: str) -> None:
    from app.agents.intake.choices import offer

    seen, cards = set(), []
    for r in rows:
        vid = r.get("variationID") or r.get("id")
        if vid in seen:
            continue
        seen.add(vid)
        cards.append(variation_choice(r, verb))
    offer(question, "variation", cards)


def _variation_options_text(rows: List[Dict[str, Any]]) -> str:
    out = []
    for r in rows[:15]:
        card = variation_choice(r)
        bits = ", ".join(f"{d['label'].lower()} {d['value']}" for d in card["details"]
                         if d["label"] in ("Coverage", "Rate", "Effect", "Premium impact"))
        out.append(f"ID {card['id']}: {card['title']}" + (f" ({bits})" if bits else ""))
    more = f"; …and {len(rows) - 15} more" if len(rows) > 15 else ""
    return "; ".join(out) + more


def match_variations_by_name(
    catalog: List[Dict[str, Any]],
    names: List[str],
    *,
    prefer_selected: bool = False,
    ask_on_choice: bool = False,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Map requested names → {variationID, description}. Unmatched names returned.

    A request can name the option ("Annual Limit AED 1,000,000"), its coverage ("AED 1,000,000"), its category
    ("Annual Limit"), or its ID ("ID 32902" — what a clicked choice card sends). When more than one option fits
    and nothing tells them apart, the user picks from cards with each option's premium and rate; nothing is
    guessed. Removals only consider what is assigned now.
    """
    matched: List[Dict[str, Any]] = []
    unmatched: List[str] = []
    rows = [r for r in catalog if isinstance(r, dict)]
    removing = prefer_selected
    if prefer_selected:
        # Removing: only what is assigned now can be removed — never a look-alike that isn't on the case.
        rows = [r for r in rows if r.get("isSelected") is True]
    verb = "Remove" if removing else "Assign"
    by_id = {}
    for r in rows:
        vid = r.get("variationID") or r.get("id") or r.get("variationId")
        try:
            by_id[int(vid)] = r
        except (TypeError, ValueError):
            pass
    for name in names:
        requested = str(name)
        # Negative IDs are the portal's wanted-variation rows ("ID -6" = Wanted Variation for Dental).
        m = re.search(r"(?i)(?:\bid\s*#?|#)\s*(-\d+|\d{2,})", str(name)) or re.fullmatch(r"\s*(\d{3,})\s*", str(name))
        if m and int(m.group(1)) in by_id:
            row = by_id[int(m.group(1))]
            card = variation_choice(row)
            rate = next((d["value"] for d in card["details"] if d["label"] == "Rate"), "")
            shown = (_variation_name(row) or _variation_title(row)) + (f" ({rate})" if rate else "")
            matched.append({"variationID": int(m.group(1)), "description": _variation_title(row) or _variation_name(row),
                            "label": shown})
            continue
        if m:
            # An ID from another plan category's list: match by the option's name, rate and coverage instead.
            inner = re.search(r"\(([^)]*)\)", str(name))
            name = re.sub(r"\s*\+?[\d,.]+\s*(?:AED|%)\s*$", "", inner.group(1).split(", +")[0].split(", −")[0]) \
                if inner else name
        needle = _norm_variation_label(name)
        if not needle:
            continue
        candidates: List[Tuple[int, Dict[str, Any]]] = []
        for row in rows:
            vname = _norm_variation_label(_variation_name(row))
            title = _norm_variation_label(_variation_title(row))
            category = _norm_variation_label(_variation_category(row))
            both = f"{category} {title}".strip()
            score = 0
            if needle in (vname, title, both) and needle:
                score = 100
            elif category and needle == category:
                score = 80
            elif any(t and (needle in t or t in needle) for t in (vname, title)):
                score = 60
            elif category and needle in category:
                # "dental" → the Dental options. Not the reverse: "dental custom" is a name, not the category.
                score = 40
            if not score:
                continue
            candidates.append((score, row))
        if not candidates:
            unmatched.append(name)
            continue
        candidates.sort(key=lambda item: item[0], reverse=True)
        best_score = candidates[0][0]
        top = [row for score, row in candidates if score == best_score]
        ids = {(r.get("variationID") or r.get("id")) for r in top}
        said_rate = re.search(r"[+−-]\s*[\d,.]+\s*(?:AED|%)", requested)
        if len(ids) > 1 and said_rate:
            # "…, +200 AED" (what a picked card says) tells same-named options apart.
            want_rate = re.sub(r"\s+", "", said_rate.group(0)).replace("-", "−")
            same_rate = [r for r in top if re.sub(r"\s+", "", next(
                (d["value"] for d in variation_choice(r)["details"] if d["label"] == "Rate"), "")) == want_rate]
            if same_rate and len({(r.get("variationID") or r.get("id")) for r in same_rate}) < len(ids):
                top = same_rate
                ids = {(r.get("variationID") or r.get("id")) for r in top}
        if len(ids) > 1 and (ask_on_choice or removing):
            cat = _variation_category(top[0]) or name
            question = (f"Which “{name}” should I {verb.lower()}? {len(ids)} options fit"
                        + (" — same name, different premium." if best_score == 100 else "."))
            _offer_variations(question, top, verb)
            raise PortalActionError(
                f"“{name}” matches {len(ids)} options in {cat}. The user must pick one (shown as cards with each "
                f"option's premium and rate): {_variation_options_text(top)}. Which one should I {verb.lower()}? "
                "If the user's reply picks one by its details (\"the cheaper one\", \"the +3% one\", \"premium 1,575\"), "
                "call again with that option's \"ID n\"."
            )
        row = top[0]
        vid = row.get("variationID") or row.get("id") or row.get("variationId")
        if vid is None:
            unmatched.append(name)
            continue
        label = _variation_title(row) or _variation_category(row) or name
        card = variation_choice(row)
        rate = next((d["value"] for d in card["details"] if d["label"] == "Rate"), "")
        shown = card["title"] + (f" ({rate})" if rate else "")
        # "label" is for Max's own messages only; the portal payload is rebuilt from variationID + description.
        matched.append({"variationID": int(vid), "description": label, "label": shown})
    return matched, unmatched


def offer_closest_variations(catalog: List[Dict[str, Any]], wanted: List[str], *, removing: bool) -> None:
    """When nothing matched: offer the options that share a word with what was asked (else the assigned ones)."""
    rows = [r for r in catalog if isinstance(r, dict)]
    if removing:
        rows = [r for r in rows if r.get("isSelected") is True]
    words = {w for n in wanted for w in _norm_variation_label(n).split() if len(w) > 3}
    close = [r for r in rows if words & set(_norm_variation_label(
        f"{_variation_name(r)} {_variation_title(r)} {_variation_category(r)}").split())]
    pick = close or (rows if removing else [])
    if pick:
        _offer_variations(
            (f"No variation called “{', '.join(wanted)}” on this plan. Did you mean one of these?" if close
             else f"“{', '.join(wanted)}” isn't assigned on this case. These are assigned now — which one?"),
            pick[:40], "Remove" if removing else "Assign",
        )


def assign_variations(
    case_id: int,
    member_ids: List[int],
    category_id: int,
    variations: List[Dict[str, Any]],
    email_for_wish: bool = False,
) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    payload = {
        "caseID": int(case_id),
        "memberIDs": [int(m) for m in member_ids],
        "categoryID": int(category_id),
        "variations": [
            {"variationID": int(v["variationID"]), "description": v.get("description") or ""}
            for v in variations
        ],
        "emailForWishVariation": bool(email_for_wish),
    }
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/assign-variations",
        json=payload,
        headers=_headers(creator),
    )
    if resp.status_code >= 400:
        raise PortalActionError(f"assign-variations failed ({resp.status_code}): {(resp.text or '')[:400]}")
    body = resp.json() if resp.content else {}
    if isinstance(body, dict) and body.get("isSuccess") is False:
        raise PortalActionError(body.get("message") or "assign-variations rejected")
    return {"payload": payload, "response": body}


def clone_case(case_id: int) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/clone/{int(case_id)}",
        headers=_headers(creator),
    )
    if resp.status_code >= 400:
        raise PortalActionError(f"clone failed ({resp.status_code}): {(resp.text or '')[:400]}")
    body = resp.json() if resp.content else {}
    if isinstance(body, dict) and body.get("isSuccess") is False:
        raise PortalActionError(body.get("message") or "clone rejected")
    new_id = body.get("data") if isinstance(body, dict) else body
    return {"new_case_id": new_id, "response": body}


def offer_members(members: List[Dict[str, Any]], question: str = "Which member?", multi: bool = True) -> None:
    """Member cards (name, relation, DOB, gender, plan category, premium) instead of a list of names."""
    from app.agents.intake import choices as _choices

    items = []
    for r in members or []:
        if not isinstance(r, dict):
            continue
        name = str(r.get("fullName") or r.get("name") or r.get("memberName") or "").strip()
        if not name:
            continue
        cat = r.get("planLevel")
        details = [
            ("Relation", r.get("relationName")),
            ("Date of birth", r.get("dateofBirthDisplay")),
            ("Gender", r.get("genderName")),
            ("Plan category", f"Category {cat}" if cat else None),
            ("Net premium", _money_text(r.get("netPremium")) if r.get("netPremium") not in (None, "") else None),
        ]
        items.append(_choices.item(
            str(r.get("id") or name), name, reply=f"Member: {name}",
            subtitle=" · ".join(str(x) for x in (r.get("relationName"), r.get("stateName")) if x),
            details=[(k, str(v)) for k, v in details if v not in (None, "")],
        ))
    if items:
        _choices.offer(question, "member", items, multi=multi)


def member_names_hint(members: List[Dict[str, Any]], limit: int = 12, question: str = "Which member?") -> str:
    """'Members on this case include: …' so the user can pick a real name (and member cards in chat)."""
    try:
        offer_members(members, question)
    except Exception:
        pass
    names = [str(r.get("fullName") or r.get("name") or r.get("memberName") or "").strip() for r in members]
    names = [n for n in names if n]
    if not names:
        return "This case has no members."
    more = f" (and {len(names) - limit} more)" if len(names) > limit else ""
    return f"Members on this case include: {', '.join(names[:limit])}{more}."


def _overview_members(overview: Dict[str, Any]) -> List[Dict[str, Any]]:
    for key in ("memberList", "members", "MemberList"):
        rows = overview.get(key)
        if isinstance(rows, list):
            return rows
    plans = overview.get("plans") or overview.get("planList") or []
    out: List[Dict[str, Any]] = []
    if isinstance(plans, list):
        for plan in plans:
            for m in plan.get("members") or []:
                out.append(m)
    return out


def overview_category_ids(overview: Dict[str, Any]) -> List[int]:
    """Distinct plan category ids on the case (order preserved)."""
    seen: List[int] = []
    for row in _overview_members(overview):
        cid = _member_plan_category(row)
        if cid is None:
            continue
        if cid not in seen:
            seen.append(cid)
    return seen


def offer_plan_categories(overview: Dict[str, Any], cats: List[int], question: str) -> None:
    """Cards for "which plan category?": each with its plan, members and premium, like the case's tabs."""
    from app.agents.intake.choices import item, offer

    members = _overview_members(overview)
    cards = []
    for c in cats:
        rows = [m for m in members if _member_plan_category(m) == c]
        plan = next((str(m.get("planName")) for m in rows if m.get("planName")), "")
        total = 0.0
        for m in rows:
            try:
                total += float(m.get("netPremium") or 0)
            except (TypeError, ValueError):
                pass
        label = category_label(c)
        cards.append(item(c, f"Category {label}", subtitle=plan, details=[
            ("Members", len(rows)), ("Net premium", f"AED {total:,.0f}" if total else ""),
        ], reply=f"Category {label}"))
    offer(question, "plan_category", cards)


def category_label(cid: int) -> str:
    """Portal categories are usually 1=A, 2=B, 3=C."""
    if 1 <= int(cid) <= 26:
        return chr(ord("A") + int(cid) - 1)
    return str(cid)


def _member_plan_category(row: Dict[str, Any]) -> Optional[int]:
    """Plan level A/B/C id — prefer planLevelCategory / planCategory / planLevel letter."""
    raw = row.get("planLevelCategory")
    if raw is None:
        raw = row.get("planCategory")
    if raw is None:
        letter = str(row.get("planLevel") or "").strip().upper()
        if len(letter) == 1 and "A" <= letter <= "Z":
            return ord(letter) - ord("A") + 1
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def pick_members_and_plan(
    overview: Dict[str, Any],
    member_names: Optional[List[str]],
    plan_category_id: Optional[int],
    across_categories: bool = False,
) -> Tuple[List[int], int, int]:
    """Return member_ids, plan_id, category_id from overview.

    When the case has more than one plan category and none is specified, raises instead of
    silently defaulting to category 1 / the first member's category.

    Member ids are always limited to the chosen plan category (A/B/C). Portal assign/remove
    APIs take memberIDs + categoryID together — sending every member with one category
    incorrectly updates other categories.
    """
    members = _overview_members(overview)
    if not members:
        raise PortalActionError("No members found on this portal case.")

    from app.agents.intake.portal_actions.slots import coerce_plan_category_id

    plan_category_id = coerce_plan_category_id(plan_category_id)

    def mid(row: Dict[str, Any]) -> Optional[int]:
        for k in ("id", "memberID", "memberId", "caseMemberID"):
            if row.get(k) is not None:
                try:
                    return int(row[k])
                except (TypeError, ValueError):
                    pass
        return None

    selected: List[int] = []
    named_subset = False
    if member_names:
        needles = [n.strip().lower() for n in member_names if n and n.strip()]
        if any(n in ("all", "all members", "*") for n in needles):
            selected = [m for m in (mid(r) for r in members) if m]
        else:
            named_subset = True

            def _nm(row: Dict[str, Any]) -> str:
                return re.sub(r"\s+", " ", str(row.get("fullName") or row.get("name") or row.get("memberName") or "")).strip()

            missing: List[str] = []
            for n in needles:
                n = re.sub(r"\s+", " ", n)
                exact = [r for r in members if _nm(r).lower() == n]
                hits = exact or [r for r in members if n in _nm(r).lower() or (_nm(r) and _nm(r).lower() in n)]
                if not hits:
                    missing.append(n)
                    continue
                if len(hits) > 1 and not exact:
                    raise PortalActionError(
                        f"“{n}” matches {len(hits)} members: " + ", ".join(_nm(r) for r in hits[:10])
                        + ". Which one(s) exactly?"
                    )
                selected += [i for i in (mid(r) for r in hits) if i]
            if missing:
                raise PortalActionError(
                    "I couldn't find " + ", ".join(f"“{m}”" for m in missing) + " on this case. "
                    + member_names_hint(members) + " I haven't changed anything."
                )
        if not selected:
            raise PortalActionError("I could not match those member names on the case. " + member_names_hint(members))
    else:
        selected = [m for m in (mid(r) for r in members) if m]

    if across_categories:
        # e.g. moving members INTO a category: they are found wherever they are now.
        return selected, 0, int(plan_category_id or 0)

    cats = overview_category_ids(overview)
    category = plan_category_id
    if category is None:
        if len(cats) > 1:
            labels = ", ".join(f"{category_label(c)} (id {c})" for c in cats)
            offer_plan_categories(overview, cats, "Which plan category?")
            raise PortalActionError(
                f"This case has {len(cats)} plan categories ({labels}). "
                "Tell me which category to use — I will not apply the change to all of them."
            )
        if len(cats) == 1:
            category = cats[0]
        else:
            sample = next((r for r in members if mid(r) in selected), members[0])
            category = int(
                sample.get("planLevelCategory") or sample.get("categoryID") or sample.get("planCategory") or 1
            )

    # Never send members from other plan categories on a category-scoped write.
    in_category = {
        mid(row)
        for row in members
        if mid(row) is not None and _member_plan_category(row) == int(category)
    }
    filtered = [m for m in selected if m in in_category]
    if not filtered:
        label = category_label(int(category))
        if named_subset:
            raise PortalActionError(
                f"None of those members are on plan category {label}. "
                f"Name members who are already in category {label}, or say “all members” for that category."
            )
        if cats and int(category) not in cats:
            real = ", ".join(category_label(c) for c in cats)
            raise PortalActionError(
                f"This case has no plan category {label}; its plan categories are: {real}. Nothing was changed."
            )
        raise PortalActionError(f"No members found on plan category {label}.")
    selected = filtered

    plan_id = None
    sample = next((r for r in members if mid(r) in selected), members[0])
    # Prefer a member already on the chosen category for plan_id.
    for row in members:
        row_cat = _member_plan_category(row)
        if row_cat == int(category) and mid(row) in selected:
            sample = row
            break
    plan_id = sample.get("planID") or sample.get("planId")
    if plan_id is None:
        plans = overview.get("plans") or overview.get("planList") or []
        if plans and isinstance(plans, list):
            plan_id = plans[0].get("planID") or plans[0].get("planId") or plans[0].get("id")
    if plan_id is None:
        raise PortalActionError("Could not determine planID for variation assignment.")
    return selected, int(plan_id), int(category)


def execute_case_status(numeric_id: str) -> Dict[str, Any]:
    overview = get_case_overview(numeric_id)
    status = overview.get("status") or overview.get("caseStatus") or overview.get("dealStatus")
    client = overview.get("clientName") or overview.get("client") or ""
    premium = overview.get("totalPremiumText") or overview.get("totalPremium")
    return {
        "status": status,
        "client": client,
        "total_premium": premium,
        "member_count": len(_overview_members(overview)),
        "summary": f"Case {numeric_id}: status={status or 'unknown'}, client={client or '—'}, "
        f"members={len(_overview_members(overview))}, premium={premium or '—'}",
    }


def _list_assigned_for_category(
    numeric_id: str,
    overview: Dict[str, Any],
    member_names: Optional[List[str]],
    category_id: int,
) -> Dict[str, Any]:
    """Assigned variations for one plan category (A/B/C), tagged with plan_category fields."""
    member_ids, plan_id, resolved_cat = pick_members_and_plan(overview, member_names, category_id)
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.post(
        f"{creator.broker_base}/api/variation/get-assigned-variations",
        json={
            "caseID": int(numeric_id),
            "planID": int(plan_id),
            "planCategoryID": int(resolved_cat),
            "memberIDs": member_ids,
        },
        headers=_headers(creator),
    )
    body = _ok(resp, "get-assigned-variations")
    data = body.get("data") if isinstance(body, dict) else body
    rows = data if isinstance(data, list) else []
    if isinstance(data, dict):
        for key in ("variations", "items", "assignedVariations", "data"):
            if isinstance(data.get(key), list):
                rows = data[key]
                break
    names: List[str] = []
    normalized: List[Dict[str, Any]] = []
    plan_letter = category_label(int(resolved_cat))
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        # Only count selected / assigned rows when the API marks selection.
        if row.get("isSelected") is False:
            continue
        name = str(
            row.get("description")
            or row.get("name")
            or row.get("variationName")
            or row.get("title")
            or ""
        ).strip()
        vid = row.get("variationID") or row.get("id") or row.get("variationId")
        if name:
            names.append(name)
        normalized.append(
            {
                "variationID": vid,
                "description": name,
                "variationName": row.get("variationName"),
                "isSelected": row.get("isSelected"),
                "isCustom": row.get("isCustom"),
                "additionalPremium": row.get("additionalPremium") or row.get("premium"),
                "plan_category_id": int(resolved_cat),
                "plan_category": plan_letter,
            }
        )
    # Fallback: scrape premiumList from members in this plan category only.
    if not names:
        for m in _overview_members(overview):
            if _member_plan_category(m) != int(resolved_cat):
                continue
            for p in m.get("premiumList") or m.get("PremiumList") or []:
                if not isinstance(p, dict):
                    continue
                label = str(p.get("description") or p.get("name") or p.get("title") or "").strip()
                if label and label.lower() not in ("base", "basic", "premium"):
                    names.append(label)
                    normalized.append(
                        {
                            "variationID": p.get("variationID") or p.get("id"),
                            "description": label,
                            "additionalPremium": p.get("additionalPremium") or p.get("premium"),
                            "plan_category_id": int(resolved_cat),
                            "plan_category": plan_letter,
                        }
                    )
    return {
        "variations": normalized,
        "variation_names": list(dict.fromkeys(names)),
        "member_ids": member_ids,
        "plan_id": plan_id,
        "category_id": int(resolved_cat),
        "plan_category": plan_letter,
    }


def execute_list_assigned_variations(
    numeric_id: str,
    member_names: Optional[List[str]] = None,
    plan_category_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Return assigned plan variations on the case (not MaxHealth/Broker/TPA/DIC loadings).

    When plan_category_id is omitted and the case has several categories, returns every
    category's variations tagged with plan_category (A/B/C) — never a flat merge that
    looks like one shared set.
    """
    from app.agents.intake.portal_actions.slots import coerce_plan_category_id

    overview = get_case_overview(numeric_id)
    cats = overview_category_ids(overview)
    plan_category_id = coerce_plan_category_id(plan_category_id)
    if plan_category_id is not None:
        target_cats = [int(plan_category_id)]
    elif len(cats) > 1:
        target_cats = list(cats)
    elif len(cats) == 1:
        target_cats = [cats[0]]
    else:
        target_cats = [1]

    all_variations: List[Dict[str, Any]] = []
    all_names: List[str] = []
    member_ids: List[int] = []
    plan_id: Optional[int] = None
    by_category: List[Dict[str, Any]] = []
    for cid in target_cats:
        try:
            part = _list_assigned_for_category(numeric_id, overview, member_names, int(cid))
        except PortalActionError as exc:
            # Empty / missing category should not hide the others on a multi-cat read.
            if len(target_cats) == 1:
                raise
            log.warning("list assigned variations skipped category %s: %s", cid, exc)
            by_category.append(
                {
                    "category_id": int(cid),
                    "plan_category": category_label(int(cid)),
                    "variations": [],
                    "variation_names": [],
                }
            )
            continue
        all_variations.extend(part["variations"])
        all_names.extend(part["variation_names"])
        member_ids.extend(part["member_ids"])
        plan_id = part["plan_id"]
        by_category.append(
            {
                "category_id": part["category_id"],
                "plan_category": part["plan_category"],
                "variations": part["variations"],
                "variation_names": part["variation_names"],
                "member_ids": part["member_ids"],
                "plan_id": part["plan_id"],
            }
        )

    unique_names = list(dict.fromkeys(all_names))
    if len(by_category) > 1:
        chunks = []
        for block in by_category:
            letter = block["plan_category"]
            names = block["variation_names"]
            chunks.append(
                f"Category {letter}: " + (", ".join(names) if names else "none")
            )
        summary = f"Case {numeric_id}: " + " | ".join(chunks)
    else:
        letter = by_category[0]["plan_category"] if by_category else "?"
        summary = (
            f"Case {numeric_id}: "
            + (", ".join(unique_names) if unique_names else "no assigned variations found")
            + f" (members checked: {len(member_ids)}, category {letter})."
        )
    return {
        "summary": summary,
        "variations": all_variations,
        "variation_names": unique_names,
        "member_ids": list(dict.fromkeys(member_ids)),
        "plan_id": plan_id,
        "category_id": int(plan_category_id) if plan_category_id is not None else (
            target_cats[0] if len(target_cats) == 1 else None
        ),
        "by_category": by_category,
    }


def _catalog_by_variation_id(catalog: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    indexed: Dict[int, Dict[str, Any]] = {}
    for row in catalog or []:
        if not isinstance(row, dict):
            continue
        vid = row.get("variationID") or row.get("id") or row.get("variationId")
        try:
            indexed[int(vid)] = row
        except (TypeError, ValueError):
            continue
    return indexed


def _currently_assigned_variations(
    catalog: List[Dict[str, Any]],
    numeric_id: str,
    member_ids: List[int],
    plan_id: int,
    category_id: int,
) -> List[Dict[str, Any]]:
    """Assigned options on the case, with category labels so we can replace one option in a category without wiping the rest."""
    by_id = _catalog_by_variation_id(catalog)
    assigned: List[Dict[str, Any]] = []
    seen: set = set()
    for row in catalog or []:
        if not isinstance(row, dict) or row.get("isSelected") is not True:
            continue
        vid = row.get("variationID") or row.get("id") or row.get("variationId")
        try:
            iv = int(vid)
        except (TypeError, ValueError):
            continue
        if iv in seen or iv <= 0:
            continue
        seen.add(iv)
        assigned.append(
            {
                "variationID": iv,
                "description": _variation_title(row) or _variation_category(row) or str(iv),
                "category": _variation_category(row),
            }
        )
    # Always merge the portal's assigned list too: some catalogs don't flag isSelected, and private / custom
    # variations on the case aren't in the plan catalog at all. assign-variations replaces the whole list, so
    # anything missed here would be removed from the case.
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.post(
        f"{creator.broker_base}/api/variation/get-assigned-variations",
        json={
            "caseID": int(numeric_id),
            "planID": int(plan_id),
            "planCategoryID": int(category_id),
            "memberIDs": member_ids,
        },
        headers=_headers(creator),
    )
    body = _ok(resp, "get-assigned-variations")
    data = body.get("data") if isinstance(body, dict) else body
    rows = data if isinstance(data, list) else []
    if isinstance(data, dict):
        for key in ("variations", "items", "assignedVariations", "data"):
            if isinstance(data.get(key), list):
                rows = data[key]
                break
    for row in rows or []:
        if not isinstance(row, dict) or row.get("isSelected") is False:
            continue
        vid = row.get("variationID") or row.get("id") or row.get("variationId")
        try:
            iv = int(vid)
        except (TypeError, ValueError):
            continue
        if iv in seen or iv <= 0:
            continue
        seen.add(iv)
        cat_row = by_id.get(iv) or {}
        assigned.append(
            {
                "variationID": iv,
                "description": _variation_title(row) or _variation_title(cat_row) or str(iv),
                "category": _variation_category(cat_row) or _variation_category(row),
            }
        )
    return assigned


def mark_assigned(catalog: List[Dict[str, Any]], numeric_id: str, member_ids: List[int], plan_id: int,
                  category_id: int) -> List[Dict[str, Any]]:
    """The catalog with what is assigned now flagged isSelected. Some catalogs don't flag it, and private / custom
    variations on the case are not in the plan catalog at all, so the portal's assigned list is merged in."""
    rows = [dict(r) for r in catalog or [] if isinstance(r, dict)]
    try:
        creator = _creator()
        creator.ensure_auth()
        resp = creator.http.post(
            f"{creator.broker_base}/api/variation/get-assigned-variations",
            json={"caseID": int(numeric_id), "planID": int(plan_id), "planCategoryID": int(category_id),
                  "memberIDs": [int(m) for m in member_ids]},
            headers=_headers(creator),
        )
        data = (_ok(resp, "get-assigned-variations") or {}).get("data")
    except PortalActionError:
        return rows
    assigned = [a for a in (data if isinstance(data, list) else []) if isinstance(a, dict) and a.get("isSelected") is not False]
    by_id = {int(r.get("variationID") or r.get("id") or 0): r for r in rows}
    for a in assigned:
        vid = int(a.get("variationID") or 0)
        if vid in by_id:
            by_id[vid]["isSelected"] = True
        elif vid:
            rows.append(dict(a, isSelected=True))
    return rows


def _merge_assign_payload(
    matched: List[Dict[str, Any]],
    existing: List[Dict[str, Any]],
    catalog: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Portal assign-variations REPLACES the full set. Keep every already-assigned option,
    and only replace an existing option when the new one is in the same benefit category
    (e.g. a different Annual Limit amount).
    """
    by_id = _catalog_by_variation_id(catalog)
    new_categories = set()
    for item in matched:
        cat_row = by_id.get(int(item["variationID"])) or {}
        cat = _norm_variation_label(_variation_category(cat_row) or item.get("description"))
        if cat:
            new_categories.add(cat)

    combined: List[Dict[str, Any]] = []
    seen: set = set()
    for item in matched:
        vid = int(item["variationID"])
        if vid in seen or vid == 0:  # negative = a "wanted variation" (request to underwriting)
            continue
        seen.add(vid)
        combined.append({"variationID": vid, "description": item.get("description") or ""})

    kept: List[Dict[str, Any]] = []
    for item in existing:
        try:
            vid = int(item["variationID"])
        except (TypeError, ValueError, KeyError):
            continue
        if vid in seen or vid == 0:  # negative = a "wanted variation" (request to underwriting)
            continue
        cat = _norm_variation_label(item.get("category") or "")
        if cat and cat in new_categories:
            continue
        seen.add(vid)
        row = {"variationID": vid, "description": item.get("description") or ""}
        combined.append(row)
        kept.append(row)
    return combined, kept


def _with_catalog_rows(matched: List[Dict[str, Any]], catalog: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Matched picks carry only id + description; rules need the catalog row (category, group, name)."""
    by_id = {str(r.get("variationID")): r for r in catalog or [] if isinstance(r, dict)}
    return [{**by_id.get(str(m.get("variationID")), {}), **{k: v for k, v in m.items() if v is not None}} for m in matched]


def execute_assign_variations(
    numeric_id: str,
    variation_names: List[str],
    member_names: Optional[List[str]] = None,
    plan_category_id: Optional[int] = None,
    email_for_wish: bool = False,
) -> Dict[str, Any]:
    from app.agents.intake.portal_actions.portal_rules import assert_variation_assign_rules

    overview = get_case_overview(numeric_id)
    member_ids, plan_id, category_id = pick_members_and_plan(overview, member_names, plan_category_id)
    catalog = get_plan_variations(int(numeric_id), plan_id, category_id, member_ids)
    matched, unmatched = match_variations_by_name(catalog, variation_names, ask_on_choice=True)
    if unmatched:
        # Hint the catalog so brokers don't have to open the portal to discover names.
        sample: List[str] = []
        for row in catalog or []:
            if not isinstance(row, dict):
                continue
            title = _variation_title(row)
            cat = _variation_category(row)
            if title:
                sample.append(f"{title}" + (f" ({cat})" if cat else ""))
            if len(sample) >= 8:
                break
        hint = (" Available options include: " + "; ".join(sample) + ".") if sample else ""
        raise PortalActionError(
            "Could not match variation(s): "
            + ", ".join(unmatched)
            + ". Ask me to “list plan variations” for the full catalog, or use the exact option name."
            + hint
        )
    if not matched:
        raise PortalActionError("No variations to assign.")
    # .NET eligibility (maternity gender/marital/age, plan required) — refuse before a false success.
    assert_variation_assign_rules(
        overview,
        member_ids,
        variation_names=variation_names,
        matched_rows=matched,
    )
    # .NET business rules: same variations across a plan category; REMOVE beats its own group.
    from app.agents.intake.portal_actions.portal_rules import (
        assert_category_wide_variations,
        assert_no_removal_group_conflict,
    )

    full = _with_catalog_rows(matched, catalog)
    assert_no_removal_group_conflict(full)
    assert_category_wide_variations(overview, member_ids, category_id, full)
    # assign-variations on the Broker Portal replaces the whole list — never send only the new ones.
    existing = _currently_assigned_variations(catalog, str(numeric_id), member_ids, int(plan_id), int(category_id))
    combined, kept = _merge_assign_payload(matched, existing, catalog)
    result = assign_variations(int(numeric_id), member_ids, category_id, combined, email_for_wish)
    return {
        "assigned": matched,
        "kept": kept,
        "all_variations": combined,
        "member_ids": member_ids,
        "category_id": category_id,
        "plan_id": plan_id,
        "portal": result,
    }


def execute_clone_version(numeric_id: str) -> Dict[str, Any]:
    return clone_case(int(numeric_id))


# --- Draft-only quotation edits -------------------------------------------------------------
# Portal rule (case-overview.tsx): variations / loading can only be edited while the case is in Draft.
# A case that was already Emailed or Confirmed is never edited in place — a new version
# (the portal's REGENERATE = POST /api/case/clone/{id}) is created and the change is applied there.
VERSIONED_EDIT_ACTIONS = frozenset(
    {
        # variations / loading
        "assign_variations", "remove_variations", "add_custom_variation", "update_loading",
        # anything else that changes the quoted premium or the case's content
        "add_member", "update_member", "delete_members", "change_member_category",
        "apply_discount", "apply_raise", "reset_premium", "update_census", "reupload_census",
        "change_currency", "update_product", "update_case", "add_member_category",
        "assign_plan_to_category", "apply_matching_premium",
        # compliance / floor raises also rewrite premiums — clone when Emailed/Confirmed
        "fix_compliance", "apply_female_premium_floor", "delete_member_category",
        "save_tob", "patch_tob_text", "edit_tob_nl", "remap_tob",
    }
)
_STATUS_DRAFT = 1
_STATUS_SOLD = 3  # "Confirmed"
_STATUS_EMAILED = 5


def plan_versioned_edit(
    numeric_id: str,
    *,
    force_new_version: bool = False,
    assume_draft: bool = False,
) -> Dict[str, Any]:
    """Read-only: decide whether a variation/loading edit runs in place, on a new version, or is refused."""
    # Multi-step Ask Max already cloned once — later steps must not re-check/re-clone.
    if assume_draft and not force_new_version:
        return {
            "mode": "in_place",
            "status_id": _STATUS_DRAFT,
            "status_name": "Draft",
            "display_id": str(numeric_id),
            "note": "Applying on the new version created earlier in this plan.",
        }
    ov = get_case_overview(numeric_id)
    try:
        status_id = int(ov.get("caseStatusID") or 0)
    except (TypeError, ValueError):
        status_id = 0
    status_name = str(ov.get("caseStatusName") or "").strip() or "not Draft"
    display = str(ov.get("caseNumber") or numeric_id)
    plan: Dict[str, Any] = {"status_id": status_id, "status_name": status_name, "display_id": display}
    if force_new_version and status_id in (0, _STATUS_DRAFT, _STATUS_EMAILED, _STATUS_SOLD):
        plan["mode"] = "new_version"
        plan["note"] = (
            f"You asked for another version — I'll create a new version from {display} "
            "and apply the change there."
        )
    elif status_id in (0, _STATUS_DRAFT):
        plan["mode"] = "in_place"
    elif status_id in (_STATUS_EMAILED, _STATUS_SOLD):
        plan["mode"] = "new_version"
        plan["note"] = (
            f"{display} is already {status_name}, so I won't change it — I'll create a new version of the case "
            "and apply the change there."
        )
    else:
        plan["mode"] = "blocked"
        plan["reason"] = (
            f"{display} is {status_name}. Variations and loadings can only be changed while a case is in Draft "
            "(or on a new version of an Emailed / Confirmed case), so I haven't changed anything."
        )
    return plan


def open_draft_version(numeric_id: str) -> Optional[Dict[str, Any]]:
    """
    The family's open Draft version when this version is no longer Draft, else None.

    Portal rule (CaseService.Clone): REGENERATE marks the source Emailed + archived and adds the new Draft as the
    family's latest version, and Active Cases lists only that latest version. So once a family has a Draft, edits
    and the offer letter belong there; cloning again would only pile up more versions.
    """
    from app.integrations.portal_case_context import _display_id, find_portal_row_by_case_number

    ov = get_case_overview(numeric_id)
    try:
        status_id = int(ov.get("caseStatusID") or 0)
    except (TypeError, ValueError):
        return None
    if status_id in (0, _STATUS_DRAFT):
        return None
    display = str(ov.get("caseNumber") or "").strip()
    base = re.sub(r"(?i)-V\d+$", "", display.replace(" ", "")).upper()
    if not base or base == display.upper():
        return None
    row = find_portal_row_by_case_number(base)
    leaf_display = re.sub(r"\s+", "", str(_display_id(row) or "")).upper() if row else ""
    if not row or not row.get("id") or not leaf_display.startswith(base + "-V"):
        return None
    leaf_id = str(row["id"])
    if leaf_id == str(numeric_id):
        return None
    leaf = get_case_overview(leaf_id)
    if int(leaf.get("caseStatusID") or 0) != _STATUS_DRAFT:
        return None
    return {
        "case_id": leaf_id,
        "display_id": str(leaf.get("caseNumber") or leaf_display),
        "from_case_id": str(numeric_id),
        "from_display_id": display,
        "from_status": str(ov.get("caseStatusName") or "not Draft").strip(),
    }


def draft_redirect_sentence(redirect: Optional[Dict[str, Any]]) -> str:
    if not redirect:
        return ""
    return (
        f"{redirect['from_display_id']} is {redirect['from_status']} (already sent, so it can't change), and "
        f"{redirect['display_id']} is this case's open Draft version, so I used {redirect['display_id']} "
        "instead of creating another version."
    )


def _new_case_id(clone_result: Dict[str, Any]) -> int:
    raw = clone_result.get("new_case_id")
    if isinstance(raw, dict):
        raw = raw.get("id") or raw.get("caseID") or raw.get("caseId")
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise PortalActionError("The portal created a new version but did not return its case id.") from None


def run_versioned_edit(action_id: str, numeric_id: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    """Apply a variation/loading edit following the Draft rule; may create a new case version first."""
    force_nv = bool(
        slots.get("force_new_version")
        or slots.get("save_as_new_version")
        or slots.get("new_version")
    )
    assume_draft = bool(slots.get("_assume_draft"))
    plan = plan_versioned_edit(
        numeric_id, force_new_version=force_nv, assume_draft=assume_draft
    )
    if plan["mode"] == "blocked":
        raise PortalActionError(plan["reason"])
    used_draft: Optional[Dict[str, Any]] = None
    if plan["mode"] == "new_version" and not force_nv:
        try:
            used_draft = open_draft_version(str(numeric_id))
        except PortalActionError:
            used_draft = None
        if used_draft:
            numeric_id = used_draft["case_id"]
            plan = {**plan, "mode": "in_place", "display_id": used_draft["display_id"]}
    # Prove the edit is valid before touching anything — and, for a new version, before cloning,
    # so a bad variation / member name never leaves an unedited new version behind.
    from app.agents.intake.portal_actions.handlers_ext import prevalidate_edit

    prevalidate_edit(action_id, str(numeric_id), slots)

    target = str(numeric_id)
    new_version: Optional[Dict[str, Any]] = None
    if plan["mode"] == "new_version":
        cloned = clone_case(int(numeric_id))
        new_id = _new_case_id(cloned)
        target = str(new_id)
        new_display = target
        try:
            _num, new_display = resolve_portal_ids(target)
        except PortalActionError:
            pass
        new_version = {
            "case_id": new_id,
            "display_id": new_display,
            "from_case_id": int(numeric_id),
            "from_display_id": plan["display_id"],
            "from_status": plan["status_name"],
        }
        # New clones can take a moment to serve overview — retry briefly with short timeouts.
        ov_new: Dict[str, Any] = {}
        last_exc: Optional[Exception] = None
        for _attempt in range(4):
            try:
                ov_new = get_case_overview(target, timeout=15.0)
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                time.sleep(1.5)
        if last_exc and not ov_new:
            raise PortalActionError(
                f"I created {new_display} from {plan['display_id']}, but Broker Portal did not finish "
                f"opening it in time ({last_exc}). Try the next step again on the new version."
            ) from None
        if int(ov_new.get("caseStatusID") or _STATUS_DRAFT) != _STATUS_DRAFT:
            raise PortalActionError(
                f"I created {new_display} from {plan['display_id']}, but it did not open as a Draft, "
                "so I did not apply the change. Please check it on the Broker Portal."
            )

    try:
        result = dispatch_action(action_id, target, slots)
    except PortalActionError as exc:
        if new_version:
            raise PortalActionError(
                f"I created new version {new_version['display_id']} from {plan['display_id']}, "
                f"but could not apply the change there: {exc}"
            ) from None
        raise
    result = dict(result) if isinstance(result, dict) else {"result": result}
    if new_version:
        result["new_version"] = new_version
    if used_draft:
        result["used_draft"] = used_draft
    result["edit_target"] = {"case_id": target, "display_id": (new_version or {}).get("display_id") or plan["display_id"]}
    return result


def _portal_reject_message(label: str, message: Optional[str]) -> str:
    text = (message or "").strip() or f"{label} rejected"
    # UAT IIS is missing Content/Languages/en.json — case/update always fails until ops restores it.
    if "Content\\Languages\\en.json" in text or "Content/Languages/en.json" in text:
        return (
            f"{text} — Broker Portal UAT is missing Content/Languages/en.json under "
            r"C:\inetpub\wwwroot\broker-uat\. Restore that file (or the Languages folder) "
            "on the IIS host, then approve again. The review item stays open."
        )
    return text


def _ok(resp, label: str) -> Dict[str, Any]:
    record_portal_response(resp.status_code, label)
    if resp.status_code >= 400:
        raise PortalActionError(f"{label} failed ({resp.status_code}): {(resp.text or '')[:400]}")
    body = resp.json() if resp.content else {}
    if isinstance(body, dict) and body.get("isSuccess") is False:
        from app.integrations.portal_session import rejected_text

        raise PortalActionError(_portal_reject_message(label, rejected_text(body.get("message"))))
    return body if isinstance(body, dict) else {"data": body}


def _as_name_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value if v]


def execute_remove_variations(
    numeric_id: str,
    variation_names: List[str],
    member_names: Optional[List[str]] = None,
    plan_category_id: Optional[int] = None,
) -> Dict[str, Any]:
    overview = get_case_overview(numeric_id)
    member_ids, plan_id, category_id = pick_members_and_plan(overview, member_names, plan_category_id)
    catalog = mark_assigned(get_plan_variations(int(numeric_id), plan_id, category_id, member_ids),
                            str(numeric_id), member_ids, int(plan_id), int(category_id))
    matched, unmatched = match_variations_by_name(catalog, variation_names, prefer_selected=True)
    if unmatched:
        raise PortalActionError("Could not match variation(s) to remove: " + ", ".join(unmatched))
    from app.agents.intake.portal_actions.portal_rules import assert_category_wide_variations

    assert_category_wide_variations(overview, member_ids, category_id, _with_catalog_rows(matched, catalog), removing=True)
    ids = [int(v["variationID"]) for v in matched]
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/remove-variations",
        json={
            "caseID": int(numeric_id),
            "memberIDs": member_ids,
            "categoryID": category_id,
            "variationIDs": ids,
        },
        headers=_headers(creator),
    )
    return {"removed": matched, "response": _ok(resp, "remove-variations")}


def _as_custom_variation_dict(custom_variation: Any) -> Dict[str, Any]:
    if isinstance(custom_variation, str):
        return {"name": custom_variation}
    if isinstance(custom_variation, dict):
        return dict(custom_variation)
    raise PortalActionError(
        "Tell me the custom variation details (for example: Annual Limit USD 2,000,000, "
        "additional premium 5%, as a reduction)."
    )


def _custom_variation_name_coverage(raw: Dict[str, Any]) -> Tuple[str, str]:
    name = str(
        raw.get("name")
        or raw.get("benefitName")
        or raw.get("benefit_name")
        or raw.get("title")
        or ""
    ).strip()
    # Description/coverage is the TOB value shown on the case (e.g. USD 2,000,000).
    coverage = str(
        raw.get("coverage")
        or raw.get("value")
        or raw.get("benefitNote")
        or raw.get("benefit_note")
        or raw.get("description")
        or raw.get("amount")
        or ""
    ).strip()
    if not name and coverage and re.search(r"(?i)annual\s*limit", coverage):
        name = "Annual Limit"
        coverage = re.sub(r"(?i)\s*annual\s*limit\s*", " ", coverage).strip(" -|:")
    if coverage and name and _norm_variation_label(coverage) == _norm_variation_label(name):
        coverage = ""  # the name repeated is not a coverage (the TOB value, e.g. AED 5,000): ask for it
    return name, coverage


def _parse_bool_flag(raw: Dict[str, Any], *keys: str) -> Optional[bool]:
    for key in keys:
        if key not in raw or raw.get(key) is None or raw.get(key) == "":
            continue
        val = raw.get(key)
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)) and val in (0, 1):
            return bool(val)
        text = str(val).strip().lower()
        if text in ("true", "yes", "y", "1"):
            return True
        if text in ("false", "no", "n", "0"):
            return False
    return None


_CATEGORY_CACHE: Dict[str, Any] = {}


def variation_categories() -> List[Dict[str, Any]]:
    """The portal's variation categories (Add Custom Variation dropdown): [{id, name}], cached 1 h."""
    import time as _t

    hit = _CATEGORY_CACHE.get("rows")
    if hit and _t.time() - hit[0] < 3600:
        return hit[1]
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.get(f"{creator.broker_base}/api/variation/get-variation-categories", headers=_headers(creator))
    body = _ok(resp, "get-variation-categories")
    rows = [
        {"id": int(r["value"]), "name": str(r.get("title") or "").strip()}
        for r in (body.get("data") or []) if isinstance(r, dict) and str(r.get("value") or "").isdigit()
        # CommonConstants.UNAVAILABLE_VARIATION_CATEGORY_IDS: the portal hides Hospital Accommodation (3).
        and int(r["value"]) not in (3,)
    ]
    if rows:
        _CATEGORY_CACHE["rows"] = (_t.time(), rows)
    return rows


def _category_by_id(cid: Any) -> Optional[Dict[str, Any]]:
    try:
        cid = int(cid)
    except (TypeError, ValueError):
        return None
    return next((c for c in variation_categories() if c["id"] == cid), None)


def match_category(text: str) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """A typed category → (accepted category or None, close candidates). Accepted only when it is really that
    category: same name, the only category containing the words, or a near-typo."""
    import difflib

    cats = variation_categories()
    # A clicked category card replies "Category: Annual Limit"; only the name after the label is the category.
    text = re.sub(r"(?i)^\s*(?:the\s+)?(?:variation\s+)?category\s*(?:is|=|:|-)\s*", "", str(text or "")).strip()
    want = _norm_variation_label(text)
    if not want:
        return None, []
    m = re.fullmatch(r"(?:id\s*)?#?(\d+)", want)
    if m and _category_by_id(m.group(1)):
        return _category_by_id(m.group(1)), []
    norm = {c["id"]: _norm_variation_label(c["name"]) for c in cats}
    exact = [c for c in cats if norm[c["id"]] == want]
    if exact:
        return exact[0], []
    words = [w for w in want.split() if len(w) > 2]
    containing = [c for c in cats if words and all(w in norm[c["id"]] for w in words)]
    # "dental" → Dental, Dental - Co-Payment, Dental - Major: the category named exactly by the words wins.
    shortest = sorted(containing, key=lambda c: len(norm[c["id"]]))
    if len(containing) == 1:
        return containing[0], []
    if shortest and norm[shortest[0]["id"]] == " ".join(words):
        return shortest[0], containing
    close = difflib.get_close_matches(want, list(norm.values()), n=6, cutoff=0.5)
    near = [c for c in cats if norm[c["id"]] in close]
    if near and difflib.SequenceMatcher(None, want, norm[near[0]["id"]]).ratio() >= 0.85:
        return near[0], []
    related = containing or near or [c for c in cats if any(w in norm[c["id"]] for w in words)]
    return None, related


def ai_pick_category(name: str, coverage: str, hint: str = "") -> Optional[Dict[str, Any]]:
    """Let the model choose the portal category a custom variation belongs to (from the real list only)."""
    cats = variation_categories()
    if not cats:
        return None
    key = ("ai", _norm_variation_label(name), _norm_variation_label(coverage), _norm_variation_label(hint))
    if key in _CATEGORY_CACHE:
        return _CATEGORY_CACHE[key]
    _CATEGORY_CACHE[key] = _ai_pick(cats, name, coverage, hint)
    return _CATEGORY_CACHE[key]


def _ai_pick(cats: List[Dict[str, Any]], name: str, coverage: str, hint: str) -> Optional[Dict[str, Any]]:
    try:
        from app.agents.llm import _get_client
        from app.config import settings
        import os as _os

        client = _get_client()
        listing = "\n".join(f"{c['id']}: {c['name']}" for c in cats)
        resp = client.chat.completions.create(
            model=_os.environ.get("ASK_MAX_AGENT_MODEL") or settings.OPENAI_MODEL,
            temperature=0,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": "You file a health-insurance plan variation under the right portal "
                 "category. Answer JSON only: {\"id\": <category id from the list>, \"user_named_it\": true|false}. "
                 "user_named_it is true only when what the user said names that exact category (in any wording, "
                 "e.g. 'it goes under dental' → Dental). Use 'Other' only if none fits."},
                {"role": "user", "content": f"Categories:\n{listing}\n\nVariation name: {name}\nCoverage: {coverage}\n"
                 f"What the user called the category: {hint or '(nothing)'}"},
            ],
        )
        data = json.loads(resp.choices[0].message.content or "{}")
        cat = _category_by_id(data.get("id")) if data.get("id") is not None else None
        return dict(cat, user_named_it=bool(data.get("user_named_it"))) if cat else None
    except Exception:
        log.warning("custom variation: AI category pick failed", exc_info=True)
        return None


def _offer_categories(question: str, ranked: List[Dict[str, Any]]) -> None:
    """Every category as a type-ahead list (the UI filters as the user types), best guesses first."""
    from app.agents.intake.choices import item, offer

    first = {c["id"] for c in ranked}
    ordered = list(ranked) + [c for c in variation_categories() if c["id"] not in first]
    offer(question, "category", [
        item(c["id"], c["name"], reply=f"Category: {c['name']}", badges=["Suggested" if c["id"] in first else ""])
        for c in ordered
    ], typeahead=True)


def resolve_custom_category(raw: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    """(category, how) for a custom variation. how: "id" | "typed" | "ai" | "" (still unknown → ask)."""
    cid = raw.get("categoryID") or raw.get("category_id") or raw.get("variationCategoryID")
    if cid not in (None, "", 0, "0") and _category_by_id(cid):
        return _category_by_id(cid), "id"
    typed = str(raw.get("category") or raw.get("categoryName") or raw.get("category_name") or "").strip()
    if not typed:
        return None, ""
    hit, _related = match_category(typed)
    if hit:
        return hit, "typed"
    name, coverage = _custom_variation_name_coverage(raw)
    pick = ai_pick_category(name, coverage, typed)
    if not pick:
        return None, ""
    clean = {k: v for k, v in pick.items() if k != "user_named_it"}
    return clean, ("typed" if pick.get("user_named_it") else "ai")


def custom_variation_missing(custom_variation: Any) -> List[str]:
    """What is still needed before add-custom-variation, in the order to ask (ask the first one only)."""
    try:
        raw = _as_custom_variation_dict(custom_variation)
    except PortalActionError:
        return ["the name of the custom variation (e.g. Dental Top-up)"]
    missing: List[str] = []
    name, coverage = _custom_variation_name_coverage(raw)
    if not name:
        missing.append("the name of the custom variation (e.g. Dental Top-up)")
    if name and resolve_custom_category(raw)[0] is None:
        hint = name
        ranked = []
        typed = str(raw.get("category") or "").strip()
        if typed:
            ranked = match_category(typed)[1]
        guess = ai_pick_category(name, coverage, typed)
        if guess:
            ranked = [guess] + [c for c in ranked if c["id"] != guess["id"]]
        _offer_categories(f"Which variation category does “{hint}” belong to?", ranked[:6])
        missing.append(
            "the category (the portal files the variation under it"
            + (f"; best fit looks like {guess['name']}" if guess else "") + ")"
        )
    if not coverage:
        missing.append("the coverage shown in the TOB (e.g. AED 5,000)")
    premium = raw.get("additionalPremium")
    if premium is None:
        premium = raw.get("premium")
    try:
        premium_f = float(str(premium).replace("%", "").replace(",", "").strip()) if premium is not None and premium != "" else None
    except (TypeError, ValueError):
        premium_f = None
    if premium_f is None and premium not in (None, ""):
        missing.append(f"“{premium}” isn't a number. What is the additional premium? Please type just the amount, e.g. 150")
    elif premium_f is None or premium_f <= 0:
        missing.append("the additional premium (a number above 0)")
    if _parse_bool_flag(raw, "isPercentage", "is_percentage", "percentage") is None:
        missing.append("whether that premium is a percentage or a fixed AED amount")
    if _parse_bool_flag(raw, "isReduction", "is_reduction", "reduction") is None:
        missing.append("whether it reduces the premium (a reduction) or adds to it")
    return missing


def _normalize_custom_variation(custom_variation: Any) -> Dict[str, Any]:
    """Map Ask Max / LLM shapes onto the Broker Portal add-custom-variation contract.

    Custom variations are always Private with Undefined group. Access is not asked.
    categoryID is the portal category the variation is filed under (never silently "Other").
    """
    raw = _as_custom_variation_dict(custom_variation)
    gaps = custom_variation_missing(raw)
    if gaps:
        raise PortalActionError(f"To add this custom variation, I still need {gaps[0]}.")

    name, coverage = _custom_variation_name_coverage(raw)
    category, _how = resolve_custom_category(raw)
    assert category is not None  # guarded by custom_variation_missing

    premium = raw.get("additionalPremium")
    if premium is None:
        premium = raw.get("premium")
    premium_f = float(str(premium).replace("%", "").replace(",", "").strip())
    is_pct = _parse_bool_flag(raw, "isPercentage", "is_percentage", "percentage")
    is_red = _parse_bool_flag(raw, "isReduction", "is_reduction", "reduction")
    assert is_pct is not None and is_red is not None  # guarded by custom_variation_missing

    description = str(raw.get("description") or coverage).strip() or coverage
    return {
        "categoryID": int(category["id"]),
        "name": name,
        "coverage": coverage,
        "description": description,
        "additionalPremium": premium_f,
        "isPercentage": bool(is_pct),
        "isReduction": bool(is_red),
        "benefitName": str(raw.get("benefitName") or raw.get("benefit_name") or name),
        "benefitNote": str(raw.get("benefitNote") or raw.get("benefit_note") or description),
        # Custom rows are always Private + Undefined group (Edit Variations UI).
        "accessCategory": "Private",
        "accessCategoryID": 1,
        "groupCategoryID": 0,
        "group": "UnDefined",
        "isPrivate": True,
        "isCustom": True,
    }


def describe_custom_variation(custom_variation: Any) -> List[str]:
    """Preview lines for the confirmation step (what the portal form would show)."""
    raw = _as_custom_variation_dict(custom_variation)
    name, coverage = _custom_variation_name_coverage(raw)
    category, how = resolve_custom_category(raw)
    premium = raw.get("additionalPremium") if raw.get("additionalPremium") is not None else raw.get("premium")
    is_pct = _parse_bool_flag(raw, "isPercentage", "is_percentage", "percentage")
    is_red = _parse_bool_flag(raw, "isReduction", "is_reduction", "reduction")
    cat = (category or {}).get("name", "?")
    if how == "ai":
        cat += f" (you said “{raw.get('category')}”, which isn't a portal category; this is the closest real one)"
    return [
        f"Name: {name}",
        f"Variation category: {cat}",
        f"Coverage: {coverage}",
        f"Additional premium: {'−' if is_red else '+'}{premium}{'%' if is_pct else ' AED'}"
        f" ({'percentage' if is_pct else 'fixed amount'}, {'reduction' if is_red else 'addition'})",
        "Private, on the case's assigned plan only",
    ]


def execute_add_custom_variation(
    numeric_id: str,
    custom_variation: Dict[str, Any],
    member_names: Optional[List[str]] = None,
    plan_category_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Create a Private custom variation on the case's currently assigned plan only."""
    overview = get_case_overview(numeric_id)
    member_ids, plan_id, category_id = pick_members_and_plan(overview, member_names, plan_category_id)
    creator = _creator()
    creator.ensure_auth()
    normalized = _normalize_custom_variation(custom_variation)
    from app.agents.intake.portal_actions.portal_rules import assert_category_wide_variations

    assert_category_wide_variations(
        overview, member_ids, category_id,
        [{"categoryID": normalized.get("categoryID"), "variationName": normalized.get("name") or "this custom variation"}],
    )
    req = {
        **normalized,
        "caseID": int(numeric_id),
        "memberIDs": member_ids,
        "planLevelCategoryID": category_id,
        "planID": int(plan_id),
    }
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/add-custom-variation",
        json=req,
        headers=_headers(creator),
    )
    return {"request": req, "response": _ok(resp, "add-custom-variation"), "plan_id": int(plan_id)}


def execute_send_quotation(numeric_id: str) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.get(
        f"{creator.broker_base}/api/case/send-quotation/{numeric_id}",
        headers=_headers(creator),
    )
    return _ok(resp, "send-quotation")


def execute_get_quotation_summary(numeric_id: str) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.get(
        f"{creator.broker_base}/api/case/get-quotation-summary/{numeric_id}",
        headers=_headers(creator),
    )
    body = _ok(resp, "get-quotation-summary")
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    lines = []
    for row in data.get("premiumList") or []:
        if isinstance(row, dict) and row.get("title"):
            members = f" ({row['value']} members)" if str(row.get("value") or "").isdigit() else ""
            lines.append(f"- {str(row['title']).strip()}{members}: {row.get('other') or '—'}")
    body["summary"] = (
        "Quotation summary:\n" + "\n".join(lines) if lines
        else (body.get("message") or "The portal returned no premium lines for this case yet.")
    )
    return body


def execute_send_offer_letter(
    numeric_id: str,
    *,
    is_send_to_broker: bool = False,
    is_rate_sheet_view: bool = False,
    options: Optional[Dict[str, bool]] = None,
) -> Dict[str, Any]:
    """Generate and send the offer exactly as the portal's Generate Offer dialog does (one send-offer-letter call,
    isFromWizard so the portal logs "generated offer letter"). options: the dialog's checkboxes."""
    from app.integrations.broker_offer_letter import assert_can_generate_offer_letter

    creator = _creator()
    creator.ensure_auth()
    # Portal parity: GENERATE OFFER exists only for Draft cases with no wanted variation / compliance error.
    try:
        assert_can_generate_offer_letter(numeric_id, creator)
    except RuntimeError as exc:
        raise PortalActionError(f"I can't generate the offer letter — {exc}.") from None
    o = options or {}
    payload = {
        "caseID": int(numeric_id),
        # Portal naming: isSendToBroker is the "Do not send email to broker" checkbox.
        "isSendToBroker": bool(o.get("do_not_email_broker", False)),
        "isRateSheetView": bool(o.get("rate_sheet_view", is_rate_sheet_view)),
        "isPremiumBreakdown": bool(o.get("premium_breakdown", False)),
        "isVariationBreakdown": bool(o.get("variation_breakdown", False)),
        "isShowVariation": bool(o.get("show_variations", False)),
        "isFromWizard": True,
    }
    from app.integrations.broker_offer_letter import case_is_renewal

    is_renewal = case_is_renewal(numeric_id, creator)
    send = creator.http.post(
        f"{creator.broker_base}/api/case/send-offer-letter",
        json={**payload, "isRenewal": is_renewal},
        headers=_headers(creator),
    )
    body = _ok(send, "send-offer-letter")
    return {"generated": body, "sent": body, "options": o}


def execute_send_email_to_review(numeric_id: str) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/send-email-2-review/{numeric_id}",
        headers=_headers(creator),
    )
    return _ok(resp, "send-email-2-review")


def execute_get_rate_sheet(numeric_id: str) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.get(
        f"{creator.broker_base}/api/case/get-rate-sheet/{numeric_id}",
        headers=_headers(creator),
    )
    return _ok(resp, "get-rate-sheet")


def _portal_date(value: Any) -> Optional[str]:
    """Format a date the way Broker Portal editCase expects: YYYY-MM-DDT00:00:00.000Z."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return f"{value.date().isoformat()}T00:00:00.000Z"
    if isinstance(value, date):
        return f"{value.isoformat()}T00:00:00.000Z"
    text = str(value).strip()
    if not text:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}", text):
        return f"{text[:10]}T00:00:00.000Z"
    m = re.match(r"^(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})$", text)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}T00:00:00.000Z"
    return text


_INDUSTRY_KEYS = {"industry", "industry_name", "industryName", "industryID", "industry_id", "industryId"}

INDUSTRY_REQUIRED_HINT = "industry_required"


def industry_options() -> List[Dict[str, Any]]:
    """Portal industry dropdown (case-lookups → industries): [{id, title}]."""
    try:
        lookups = _creator().get_lookups() or {}
    except Exception as exc:
        log.warning("industry lookups failed: %s", exc)
        return []
    out: List[Dict[str, Any]] = []
    for row in lookups.get("industries") or []:
        if not isinstance(row, dict):
            continue
        try:
            iid = int(row.get("value") or row.get("id"))
        except (TypeError, ValueError):
            continue
        title = str(row.get("title") or row.get("name") or "").strip()
        if title:
            out.append({"id": iid, "title": title})
    return out


def resolve_industry_id(value: Any) -> Optional[int]:
    """Map an industry id or a plain-English name ("airlines", "bank") to the portal industryID."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    options = industry_options()
    if isinstance(value, int) or str(value).strip().isdigit():
        iid = int(str(value).strip())
        if iid <= 0:
            return None
        return iid if not options or any(o["id"] == iid for o in options) else None
    want = re.sub(r"[^a-z0-9 ]+", " ", str(value).lower()).strip()
    if not want or not options:
        return None

    def norm(s: str) -> str:
        words = re.sub(r"[^a-z0-9 ]+", " ", s.lower()).split()
        return " ".join(w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words)

    w = norm(want)
    for o in options:
        if norm(o["title"]) == w:
            return o["id"]
    for o in options:
        t = norm(o["title"])
        if w and (w in t or t in w):
            return o["id"]
    wset = set(w.split())
    best, best_score = None, 0
    for o in options:
        score = len(wset & set(norm(o["title"]).split()))
        if score > best_score:
            best, best_score = o["id"], score
    return best


def industry_prompt(sample: int = 10) -> str:
    titles = [o["title"] for o in industry_options()][:sample]
    hint = f" For example: {', '.join(titles)}." if titles else ""
    return (
        "The Broker Portal needs the client's industry on this case before it can save changes to it. "
        f"Which industry is the client in?{hint}"
    )


def _normalize_case_fields(case_fields: Dict[str, Any]) -> Dict[str, Any]:
    """Map agent/LLM keys onto portal camelCase update fields."""
    out: Dict[str, Any] = {}
    for raw_key, raw_val in case_fields.items():
        if raw_val is None or raw_val == "":
            continue
        if str(raw_key) in _INDUSTRY_KEYS:
            iid = resolve_industry_id(raw_val)
            if iid is None:
                raise PortalActionError(
                    f"I couldn't match “{raw_val}” to a Broker Portal industry. " + industry_prompt()
                )
            out["industryID"] = iid
            continue
        key = _CASE_FIELD_ALIASES.get(str(raw_key), str(raw_key))
        if isinstance(raw_val, dict) and key in ("case_fields", "fields"):
            out.update(_normalize_case_fields(raw_val))
            continue
        if key in ("policyEffectiveDate", "policyStartDate"):
            dated = _portal_date(raw_val)
            if dated:
                out["policyEffectiveDate"] = dated
            continue
        out[key] = raw_val
    return out


def _existing_tob_names(case: Dict[str, Any]) -> str:
    existing = case.get("tobFileNames")
    if isinstance(existing, str) and existing.strip():
        return existing.strip()
    names: List[str] = []
    for item in case.get("tobs") or []:
        if isinstance(item, dict):
            title = item.get("title") or item.get("name") or item.get("value")
            if title:
                names.append(str(title))
        elif item:
            names.append(str(item))
    return ",".join(names)


def _existing_claim_name(case: Dict[str, Any]) -> Any:
    existing = case.get("claimFileName")
    if existing not in (None, "", []):
        return existing
    report = case.get("claimReport")
    if isinstance(report, dict):
        return report.get("title") or report.get("name") or ""
    return ""


def execute_update_case(numeric_id: str, case_fields: Dict[str, Any]) -> Dict[str, Any]:
    """
    POST /api/case/update with a full CaseDetailsForEdit payload.

    The Broker Portal rejects sparse patches ("Some essential information is missing."),
    so we load GET /api/case/get/{id}, merge the requested field changes, then post.
    """
    if not isinstance(case_fields, dict) or not case_fields:
        raise PortalActionError("case_fields must be a non-empty object of fields to update.")
    updates = _normalize_case_fields(case_fields)
    if not updates:
        raise PortalActionError("case_fields must include at least one field value to change.")

    creator = _creator()
    creator.ensure_auth()
    get_resp = creator.http.get(
        f"{creator.broker_base}/api/case/get/{numeric_id}",
        headers=_headers(creator),
    )
    current = _ok(get_resp, "case/get")
    data = current.get("data") if isinstance(current.get("data"), dict) else current
    if not isinstance(data, dict) or not data:
        raise PortalActionError(f"Could not load case {numeric_id} for update.")

    payload = {k: v for k, v in data.items() if k not in _CASE_UPDATE_DROP_KEYS}
    payload.update(updates)
    payload["caseID"] = int(data.get("caseID") or data.get("id") or numeric_id)
    payload["id"] = int(data.get("id") or data.get("caseID") or numeric_id)
    payload.setdefault("tobFileNames", _existing_tob_names(data))
    payload.setdefault("claimFileName", _existing_claim_name(data))

    if payload.get("policyEffectiveDate"):
        dated = _portal_date(payload["policyEffectiveDate"])
        if dated:
            payload["policyEffectiveDate"] = dated

    resp = creator.http.post(
        f"{creator.broker_base}/api/case/update",
        json=payload,
        headers=_headers(creator),
    )
    try:
        return _ok(resp, "case/update")
    except PortalActionError as exc:
        if "industry" in str(exc).lower() and "required" in str(exc).lower():
            others = resolve_industry_id("Others")
            individual = str(payload.get("targetGroupID") or payload.get("actualTargetGroupID") or "") == "1"
            if individual and others and not payload.get("industryID"):
                # Individual / family policies have no employer industry; the portal still demands one.
                payload["industryID"] = others
                resp = creator.http.post(
                    f"{creator.broker_base}/api/case/update", json=payload, headers=_headers(creator)
                )
                return _ok(resp, "case/update")
            raise PortalActionError(f"[{INDUSTRY_REQUIRED_HINT}] " + industry_prompt()) from None
        raise


def execute_set_case_status(numeric_id: str, status: Any) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/status/{numeric_id}",
        json={"status": status},
        headers=_headers(creator),
    )
    return _ok(resp, "case/status")


def execute_mark_as_lost(numeric_id: str, lost_reason: Optional[str] = None) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    payload: Dict[str, Any] = {"caseID": int(numeric_id)}
    if lost_reason:
        payload["reason"] = lost_reason
        payload["lostReason"] = lost_reason
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/mark-as-lost",
        json=payload,
        headers=_headers(creator),
    )
    return _ok(resp, "mark-as-lost")


def execute_move_to_active(numeric_id: str) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/move-2-active/{numeric_id}",
        headers=_headers(creator),
    )
    return _ok(resp, "move-2-active")


def execute_change_currency(numeric_id: str, currency_id: Any) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/change-currency/{numeric_id}/{int(currency_id)}",
        headers=_headers(creator),
    )
    return _ok(resp, "change-currency")


def execute_change_bor(numeric_id: str, bor_enabled: Any) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    flag = "true" if bool(bor_enabled) else "false"
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/change-bor/{numeric_id}/{flag}",
        headers=_headers(creator),
    )
    return _ok(resp, "change-bor")


def execute_update_loading(numeric_id: str, loading: Dict[str, Any]) -> Dict[str, Any]:
    from app.agents.intake.portal_actions.portal_rules import loading_values_ok

    if not isinstance(loading, dict):
        raise PortalActionError("loading must be an object with maxMedical/broker/tpa/dic percentages.")
    loading_values_ok(loading)
    # Same shape as Broker Portal CaseLoadingReq: percentages 0–100
    cleaned: Dict[str, float] = {}
    for key in ("maxMedical", "broker", "tpa", "dic"):
        raw = loading.get(key)
        if raw is None or raw == "":
            raise PortalActionError(f"loading.{key} is required (percentage 0–100).")
        try:
            val = float(raw)
        except (TypeError, ValueError) as exc:
            raise PortalActionError(f"loading.{key} must be a number.") from exc
        if val < 0 or val > 100:
            raise PortalActionError(f"loading.{key} must be between 0 and 100.")
        cleaned[key] = val
    creator = _creator()
    creator.ensure_auth()
    payload = {"caseID": int(numeric_id), **cleaned}
    try:
        resp = creator.http.post(
            f"{creator.broker_base}/api/case/update-loading",
            json=payload,
            headers=_headers(creator),
            timeout=45.0,
        )
    except Exception as exc:
        raise PortalActionError(f"update-loading timed out or failed: {exc}") from exc
    body = _ok(resp, "update-loading")
    return {
        "summary": (
            f"Updated loadings to MaxHealth {cleaned['maxMedical']}%, "
            f"Broker {cleaned['broker']}%, TPA {cleaned['tpa']}%, DIC {cleaned['dic']}%."
        ),
        "loading": cleaned,
        "response": body,
    }


def execute_update_product(numeric_id: str, product_id: Any) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/update-product",
        json={"caseID": int(numeric_id), "productID": int(product_id)},
        headers=_headers(creator),
    )
    return _ok(resp, "update-product")


def execute_compare_versions(first_id: Any, second_id: Any) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/case-compare",
        json={"caseFirstVersionID": int(first_id), "caseSecondVersionID": int(second_id)},
        headers=_headers(creator),
    )
    return _ok(resp, "case-compare")


def execute_update_census(numeric_id: str, members: Any, file_path: Optional[str] = None) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    payload = {"caseID": int(numeric_id), "members": members, "filePath": file_path or ""}
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/update-census",
        json=payload,
        headers=_headers(creator),
    )
    return _ok(resp, "update-census")


def execute_add_member(numeric_id: str, member: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(member, dict):
        raise PortalActionError("member must be an object with at least fullName/dob.")
    creator = _creator()
    creator.ensure_auth()
    payload = dict(member)
    payload.setdefault("caseID", int(numeric_id))
    resp = creator.http.post(
        f"{creator.broker_base}/api/case-member/add",
        json=payload,
        headers=_headers(creator),
    )
    return _ok(resp, "case-member/add")


def execute_update_member(numeric_id: str, member: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(member, dict):
        raise PortalActionError("member must be an object.")
    creator = _creator()
    creator.ensure_auth()
    payload = dict(member)
    payload.setdefault("caseID", int(numeric_id))
    resp = creator.http.post(
        f"{creator.broker_base}/api/case-member/update",
        json=payload,
        headers=_headers(creator),
    )
    return _ok(resp, "case-member/update")


def execute_delete_members(numeric_id: str, member_names: List[str]) -> Dict[str, Any]:
    from app.agents.intake.portal_actions.portal_rules import assert_delete_members_rules

    overview = get_case_overview(numeric_id)
    member_ids, _p, _c = pick_members_and_plan(overview, member_names, None, across_categories=True)
    assert_delete_members_rules(overview, member_ids)
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.post(
        f"{creator.broker_base}/api/case-member/delete",
        json={"caseID": int(numeric_id), "memberIDs": member_ids},
        headers=_headers(creator),
    )
    return {"member_ids": member_ids, "response": _ok(resp, "case-member/delete")}


def execute_change_member_category(
    numeric_id: str, member_names: List[str], plan_category_id: int
) -> Dict[str, Any]:
    overview = get_case_overview(numeric_id)
    member_ids, _p, _c = pick_members_and_plan(overview, member_names, plan_category_id, across_categories=True)
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.post(
        f"{creator.broker_base}/api/case-member/change-category",
        json={
            "caseID": int(numeric_id),
            "memberIDs": member_ids,
            "categoryID": int(plan_category_id),
        },
        headers=_headers(creator),
    )
    return _ok(resp, "change-category")


def execute_apply_discount(numeric_id: str, discount: Any, member_names: Optional[List[str]] = None) -> Dict[str, Any]:
    overview = get_case_overview(numeric_id)
    member_ids, _p, _c = pick_members_and_plan(overview, member_names, None, across_categories=True)  # member-level: no category to ask
    creator = _creator()
    creator.ensure_auth()
    payload = discount if isinstance(discount, dict) else {"percentage": discount}
    payload = {**payload, "caseID": int(numeric_id), "memberIDs": member_ids}
    resp = creator.http.post(
        f"{creator.broker_base}/api/case-member/apply-discount",
        json=payload,
        headers=_headers(creator),
    )
    return _ok(resp, "apply-discount")


def execute_apply_raise(numeric_id: str, raise_val: Any, member_names: Optional[List[str]] = None) -> Dict[str, Any]:
    overview = get_case_overview(numeric_id)
    member_ids, _p, _c = pick_members_and_plan(overview, member_names, None, across_categories=True)  # member-level: no category to ask
    creator = _creator()
    creator.ensure_auth()
    payload = raise_val if isinstance(raise_val, dict) else {"percentage": raise_val}
    payload = {**payload, "caseID": int(numeric_id), "memberIDs": member_ids}
    resp = creator.http.post(
        f"{creator.broker_base}/api/case-member/apply-raise",
        json=payload,
        headers=_headers(creator),
    )
    return _ok(resp, "apply-raise")


def execute_reset_premium(numeric_id: str) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.get(
        f"{creator.broker_base}/api/case/resetpremium/{numeric_id}",
        headers=_headers(creator),
    )
    return _ok(resp, "resetpremium")


def execute_add_case_note(numeric_id: str, note_text: str) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.post(
        f"{creator.broker_base}/api/case-note/add",
        json={"caseID": int(numeric_id), "note": note_text, "text": note_text},
        headers=_headers(creator),
    )
    return _ok(resp, "case-note/add")


def execute_list_case_notes(numeric_id: str) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.get(
        f"{creator.broker_base}/api/case-note/get/{numeric_id}",
        headers=_headers(creator),
    )
    return _ok(resp, "case-note/get")


def execute_submit_underwriting(
    numeric_id: str,
    member_names: List[str],
    *,
    remarks: Optional[str] = None,
    tpa: Optional[str] = None,
    send_email: bool = False,
) -> Dict[str, Any]:
    overview = get_case_overview(numeric_id)
    member_ids, _p, _c = pick_members_and_plan(overview, member_names, None, across_categories=True)  # member-level: no category to ask
    creator = _creator()
    creator.ensure_auth()
    data = {
        "memberIds": ",".join(str(i) for i in member_ids),
        "remarks": remarks or "",
        "tpa": tpa or "",
        "sendEmail": "true" if send_email else "false",
        "caseType": "individual",
    }
    resp = creator.http.post(
        f"{creator.broker_base}/api/medical/underwriting-required-from-case/{numeric_id}",
        data=data,
        headers=_headers(creator),
    )
    return _ok(resp, "underwriting-required-from-case")


def execute_list_underwriting(numeric_id: str) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.get(
        f"{creator.broker_base}/api/medical/underwriting-list/{numeric_id}",
        headers=_headers(creator),
    )
    body = _ok(resp, "underwriting-list")
    rows = body.get("data") if isinstance(body.get("data"), list) else []
    lines = []
    for r in rows[:30]:
        if isinstance(r, dict):
            ref = r.get("referenceNo") or r.get("referenceNumber") or r.get("uwReference") or r.get("id")
            who = r.get("memberName") or r.get("name") or ""
            st = r.get("statusName") or r.get("status") or ""
            lines.append(f"- {ref}: {who} {('— ' + str(st)) if st else ''}".rstrip())
    body["summary"] = (
        f"Medical underwriting on this case ({len(rows)}):\n" + "\n".join(lines) if lines
        else "There are no medical underwriting requests on this case."
    )
    return body


def execute_renewal(numeric_id: str, policy_start_date: Optional[str] = None) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    payload: Dict[str, Any] = {"caseID": int(numeric_id)}
    if policy_start_date:
        payload["policyEffectiveDate"] = policy_start_date
        payload["policyStartDate"] = policy_start_date
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/renewal",
        json=payload,
        headers=_headers(creator),
    )
    return _ok(resp, "renewal")


def execute_get_claim_info(numeric_id: str) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.get(
        f"{creator.broker_base}/api/case/claim-info/{numeric_id}",
        headers=_headers(creator),
    )
    body = _ok(resp, "claim-info")
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    filled = {k: v for k, v in data.items() if k != "caseID" and v not in (None, "", 0, [], False)}
    body["summary"] = (
        "Claim information on this case:\n" + "\n".join(f"- {k}: {v}" for k, v in filled.items()) if filled
        else "No claim information has been entered on this case yet."
    )
    return body


def execute_update_claim_info(numeric_id: str, claim_info: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(claim_info, dict):
        raise PortalActionError("claim_info must be an object.")
    creator = _creator()
    creator.ensure_auth()
    payload = {**claim_info, "caseID": int(numeric_id)}
    resp = creator.http.post(
        f"{creator.broker_base}/api/case/update-claim-info",
        json=payload,
        headers=_headers(creator),
    )
    return _ok(resp, "update-claim-info")


def execute_send_payment_link(numeric_id: str) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.get(
        f"{creator.broker_base}/api/payment/send-payment-link/{numeric_id}",
        headers=_headers(creator),
    )
    return _ok(resp, "send-payment-link")


def execute_reupload_census(numeric_id: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    """Requires a census file path in slots.census_file_path (from email attachment)."""
    path = slots.get("census_file_path")
    if not path:
        raise PortalActionError(
            "Re-upload census needs a census Excel attached to the email. Please attach the file and try again."
        )
    from pathlib import Path

    p = Path(str(path))
    if not p.is_file():
        raise PortalActionError(f"Census file not found: {path}")
    from app.integrations.portal_files import ensure_census_xlsx

    p = Path(ensure_census_xlsx(str(p)))  # portal takes only its .xlsx template
    creator = _creator()
    creator.ensure_auth()
    with open(p, "rb") as fh:
        files = [("files", (p.name, fh, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))]
        data = {
            "caseID": str(numeric_id),
            "isFromRenewal": "false",
            "policyStartDate": str(slots.get("policy_start_date") or ""),
        }
        resp = creator.http.post(
            f"{creator.broker_base}/api/case/reupload-census",
            data=data,
            files=files,
            headers=_headers(creator, json_body=False),
        )
    return _ok(resp, "reupload-census")


def dispatch_action(action_id: str, numeric_id: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    """Run the live Broker Portal call for a catalog action."""
    from app.agents.intake.portal_actions import handlers_ext

    extended = handlers_ext.dispatch_extended(action_id, numeric_id, slots)
    if extended is not handlers_ext.NOT_HANDLED:
        return extended
    if action_id == "case_status":
        return execute_case_status(numeric_id)
    if action_id == "get_quotation_summary":
        return execute_get_quotation_summary(numeric_id)
    if action_id == "send_quotation":
        return execute_send_quotation(numeric_id)
    if action_id == "send_offer_letter":
        from app.agents.intake.max_agent import offer_options

        opts = slots.get("offer_options") if isinstance(slots.get("offer_options"), dict) else None
        if opts is None:
            ov = get_case_overview(numeric_id) or {}
            opts = offer_options(slots, bool(ov.get("hasWantedVariation")))
        return execute_send_offer_letter(numeric_id, options=opts)
    if action_id == "send_email_to_review":
        return execute_send_email_to_review(numeric_id)
    if action_id == "get_rate_sheet":
        return execute_get_rate_sheet(numeric_id)
    if action_id == "update_case":
        return execute_update_case(numeric_id, slots.get("case_fields") or {})
    if action_id == "set_case_status":
        return execute_set_case_status(numeric_id, slots.get("status"))
    if action_id == "mark_as_lost":
        return execute_mark_as_lost(numeric_id, slots.get("lost_reason"))
    if action_id == "move_to_active":
        return execute_move_to_active(numeric_id)
    if action_id == "change_currency":
        return execute_change_currency(numeric_id, slots.get("currency_id"))
    if action_id == "change_bor":
        return execute_change_bor(numeric_id, slots.get("bor_enabled"))
    if action_id == "update_loading":
        return execute_update_loading(numeric_id, slots.get("loading") or {})
    if action_id == "update_product":
        return execute_update_product(numeric_id, slots.get("product_id"))
    if action_id == "clone_version":
        return execute_clone_version(numeric_id)
    if action_id == "compare_versions":
        from app.agents.intake.portal_actions.handlers_parity import execute_compare_versions_smart

        return execute_compare_versions_smart(numeric_id, slots)
    if action_id == "list_assigned_variations":
        return execute_list_assigned_variations(
            numeric_id,
            member_names=_as_name_list(slots.get("member_names")) or None,
            plan_category_id=slots.get("plan_category_id"),
        )
    if action_id == "assign_variations":
        return execute_assign_variations(
            numeric_id,
            _as_name_list(slots.get("variation_names")),
            member_names=_as_name_list(slots.get("member_names")) or None,
            plan_category_id=slots.get("plan_category_id"),
            email_for_wish=bool(slots.get("email_for_wish") or False),
        )
    if action_id == "remove_variations":
        return execute_remove_variations(
            numeric_id,
            _as_name_list(slots.get("variation_names")),
            member_names=_as_name_list(slots.get("member_names")) or None,
            plan_category_id=slots.get("plan_category_id"),
        )
    if action_id == "add_custom_variation":
        return execute_add_custom_variation(
            numeric_id,
            slots.get("custom_variation") or {},
            member_names=_as_name_list(slots.get("member_names")) or None,
            plan_category_id=slots.get("plan_category_id"),
        )
    if action_id == "reupload_census":
        return execute_reupload_census(numeric_id, slots)
    if action_id == "update_census":
        return execute_update_census(numeric_id, slots.get("members"), slots.get("census_file_path"))
    if action_id == "add_member":
        return execute_add_member(numeric_id, slots.get("member") or {})
    if action_id == "update_member":
        return execute_update_member(numeric_id, slots.get("member") or {})
    if action_id == "delete_members":
        return execute_delete_members(numeric_id, _as_name_list(slots.get("member_names")))
    if action_id == "change_member_category":
        if slots.get("plan_category_id") is None:
            raise PortalActionError(
                "Tell me which plan category to move the member(s) into (for example category A)."
            )
        return execute_change_member_category(
            numeric_id, _as_name_list(slots.get("member_names")), int(slots.get("plan_category_id"))
        )
    if action_id == "apply_discount":
        return execute_apply_discount(
            numeric_id, slots.get("discount"), _as_name_list(slots.get("member_names")) or None
        )
    if action_id == "apply_raise":
        return execute_apply_raise(
            numeric_id, slots.get("raise"), _as_name_list(slots.get("member_names")) or None
        )
    if action_id == "reset_premium":
        return execute_reset_premium(numeric_id)
    if action_id == "add_case_note":
        return execute_add_case_note(numeric_id, str(slots.get("note_text") or ""))
    if action_id == "list_case_notes":
        return execute_list_case_notes(numeric_id)
    if action_id == "submit_underwriting":
        return execute_submit_underwriting(
            numeric_id,
            _as_name_list(slots.get("member_names")),
            remarks=slots.get("remarks"),
            tpa=slots.get("tpa"),
            send_email=bool(slots.get("send_email")),
        )
    if action_id == "list_underwriting":
        return execute_list_underwriting(numeric_id)
    if action_id == "renewal":
        return execute_renewal(numeric_id, slots.get("policy_start_date"))
    if action_id == "get_claim_info":
        return execute_get_claim_info(numeric_id)
    if action_id == "update_claim_info":
        from app.agents.intake.portal_actions.handlers_parity import normalize_claim_info

        info = slots.get("claim_info") or slots.get("claim_details") or {}
        return execute_update_claim_info(numeric_id, normalize_claim_info(info))
    if action_id == "send_payment_link":
        return execute_send_payment_link(numeric_id)
    raise PortalActionError(f"No executor for action '{action_id}'")
