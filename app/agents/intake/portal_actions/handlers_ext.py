"""
Portal actions added/corrected for full UI parity (payloads copied from the Broker Portal frontend).

Everything a user can do in the portal case screen is reachable from Ask Max and email through
``dispatch_extended`` (called first by ``handlers.dispatch_action``). Every handler returns a
human-readable ``summary`` so replies never fall back to raw JSON.
"""
from __future__ import annotations

import re
from pathlib import Path
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.agents.intake.portal_actions.handlers import (
    PortalActionError,
    _as_name_list,
    _creator,
    _headers,
    _ok,
    _overview_members,
    get_case_overview,
    get_plan_variations,
    match_variations_by_name,
    pick_members_and_plan,
)

NOT_HANDLED = object()


# ---------------------------------------------------------------------------------------------
# tiny HTTP helpers
# ---------------------------------------------------------------------------------------------
def _get(path: str, label: str, params: Optional[Dict[str, Any]] = None, timeout: float = 60.0) -> Dict[str, Any]:
    """Reads are retried once on a dropped connection or timeout. Writes are never retried (not idempotent)."""
    import requests

    c = _creator()
    c.ensure_auth()
    last_exc: Optional[Exception] = None
    for _attempt in range(2):
        try:
            resp = c.http.get(f"{c.broker_base}{path}", params=params, headers=_headers(c), timeout=timeout)
            return _ok(resp, label)
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_exc = exc
    raise PortalActionError(
        f"The Broker Portal did not respond to {label} (connection or timeout). Please try again in a moment."
    ) from last_exc


def _post(path: str, label: str, payload: Any = None, timeout: float = 90.0, **kwargs: Any) -> Dict[str, Any]:
    c = _creator()
    c.ensure_auth()
    if payload is not None:
        kwargs["json"] = payload
    resp = c.http.post(f"{c.broker_base}{path}", headers=_headers(c), timeout=timeout, **kwargs)
    return _ok(resp, label)


def _data(body: Dict[str, Any]) -> Any:
    return body.get("data") if isinstance(body, dict) else body


def _money(v: Any) -> str:
    try:
        return f"{float(v):,.2f}"
    except (TypeError, ValueError):
        return str(v)


def _norm(s: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def _find_by_name(rows: List[Dict[str, Any]], name: str, keys: Tuple[str, ...] = ("name", "title")) -> Optional[Dict[str, Any]]:
    want = _norm(name)
    if not want:
        return None
    best = None
    for r in rows:
        for k in keys:
            have = _norm(r.get(k))
            if not have:
                continue
            if have == want:
                return r
            if want in have or have in want:
                best = best or r
    return best


# ---------------------------------------------------------------------------------------------
# files (census / rate sheets / renewal offer)  → saved locally so they can be added to Documents
# ---------------------------------------------------------------------------------------------
def _fetch_file(body: Dict[str, Any], label: str, default_name: str) -> Dict[str, Any]:
    from app.agents.storage import save_bytes
    from app.integrations.broker_offer_letter import download_offer_letter_pdf

    data = _data(body)
    if not isinstance(data, dict) or not (data.get("fileUrl") or data.get("FileUrl")):
        raise PortalActionError(body.get("message") or f"The portal has no {label} for this case yet.")
    url = str(data.get("fileUrl") or data.get("FileUrl"))
    name = str(data.get("fileName") or data.get("FileName") or default_name)
    content, working_url = download_offer_letter_pdf(url)
    meta = save_bytes(content, name)
    ctype = "application/pdf" if name.lower().endswith(".pdf") else (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if name.lower().endswith(".xlsx") else "application/octet-stream"
    )
    return {
        "url": working_url,
        "filename": name,
        "storage_path": meta["storage_path"],
        "sha256": meta["sha256"],
        "size_bytes": meta["size_bytes"],
        "content_type": ctype,
    }


def _file_result(body: Dict[str, Any], label: str, default_name: str) -> Dict[str, Any]:
    f = _fetch_file(body, label, default_name)
    return {
        "file": f,
        "summary": f"Here is the {label} ({f['filename']}). I've also kept a copy in Max's Documents for this case.",
    }


# ---------------------------------------------------------------------------------------------
# READS
# ---------------------------------------------------------------------------------------------
def execute_get_case_versions(nid: str) -> Dict[str, Any]:
    rows = _data(_get(f"/api/case/get-case-versions/{nid}", "get-case-versions")) or []
    lines = []
    for r in rows if isinstance(rows, list) else []:
        lines.append(
            f"- V{r.get('versionNo')}: {r.get('displayID')} — {r.get('statusText')}, {r.get('noOfMember')} members, "
            f"AED {r.get('displayTotalPremium') or _money(r.get('totalPremium'))} ({r.get('issuanceDateText') or '—'})"
        )
    return {"versions": rows, "summary": ("Versions of this case:\n" + "\n".join(lines)) if lines else "This case has no other versions."}


def execute_get_case_summary(nid: str) -> Dict[str, Any]:
    d = _data(_get(f"/api/case/get-summary/{nid}", "get-summary")) or {}
    ld = d.get("loading") or {}
    parts = [
        f"Total premium {d.get('totalPremiumText') or _money(d.get('totalPremium'))}",
        f"{d.get('noOfTotalMember')} members",
    ]
    if d.get("targetPremiumText"):
        parts.append(f"target {d['targetPremiumText']}")
    text = ", ".join(parts) + "."
    if ld:
        text += (
            f" Loadings — MaxHealth {ld.get('maxMedical')}%, Broker {ld.get('broker')}%, TPA {ld.get('tpa')}%, "
            f"DIC {ld.get('dic')}% (total {ld.get('totalPercentageText') or ld.get('totalPercentage')}%)."
        )
    return {"data": d, "summary": text}


def execute_get_census(nid: str) -> Dict[str, Any]:
    return _file_result(_get(f"/api/case/get-census/{nid}", "get-census"), "census list", f"census-{nid}.xlsx")


def execute_get_detail_rate_sheet(nid: str) -> Dict[str, Any]:
    return _file_result(
        _get(f"/api/case/get-detail-rate-sheet/{nid}", "get-detail-rate-sheet"), "detailed rate sheet", f"detail-ratesheet-{nid}.xlsx"
    )


def execute_get_rate_sheet_file(nid: str) -> Dict[str, Any]:
    return _file_result(_get(f"/api/case/get-rate-sheet/{nid}", "get-rate-sheet"), "rate sheet", f"ratesheet-{nid}.pdf")


def execute_get_renewal_offer(nid: str) -> Dict[str, Any]:
    out = _file_result(_get(f"/api/case/get-renewal-offer/{nid}", "get-renewal-offer"), "renewal offer letter", f"renewal-offer-{nid}.pdf")
    out["file"]["as_offer_letter"] = True
    return out


# Topic presets → substrings matched against activity text (case-insensitive).
_ACTIVITY_TOPIC_PATTERNS: Dict[str, Tuple[str, ...]] = {
    "variations": (
        "variation", "variations", "custom variation", "benefit", "maternity", "dental",
        "optical", "alternative medicine", "annual limit", "deductible", "assigned",
        "removed variation", "added custom",
    ),
    "compliance": ("compliance", "minimum premium", "below minimum", "doh minimum", "compliance failed"),
    "loadings": ("loading", "loadings", "maxhealth loading", "broker loading", "tpa", "dic"),
    "members": ("member", "members", "census", "added member", "deleted member", "updated member"),
    "notes": ("note", "notes", "added a note", "deleted note"),
    "premium": ("premium", "discount", "raise", "matching premium", "reset premium"),
    "status": ("status", "mark as lost", "confirm", "moved to active", "deal status"),
    "offer": ("offer letter", "quotation", "sent quotation", "offer"),
    "underwriting": ("underwriting", "uw ", " medical "),
    "policy": ("policy start", "policy effective", "effective date", "case updated", "updated case"),
    "product": ("product", "network", "plan category", "category"),
}


def _activity_topic_key(raw: Any) -> Optional[str]:
    text = str(raw or "").strip().lower().replace("-", " ").replace("_", " ")
    if not text:
        return None
    aliases = {
        "variation": "variations",
        "custom variation": "variations",
        "custom variations": "variations",
        "loading": "loadings",
        "member": "members",
        "census": "members",
        "note": "notes",
        "compliance failed": "compliance",
        "minimum premium": "compliance",
        "offer letter": "offer",
        "quotation": "offer",
        "uw": "underwriting",
        "policy start": "policy",
        "effective date": "policy",
    }
    if text in _ACTIVITY_TOPIC_PATTERNS:
        return text
    if text in aliases:
        return aliases[text]
    for key in _ACTIVITY_TOPIC_PATTERNS:
        if key in text or text in key:
            return key
    return None


def _activity_matches(text: str, topic: Optional[str], query: Optional[str]) -> bool:
    hay = (text or "").lower()
    if not hay:
        return False
    if query:
        # Free-text: every significant token should appear (AND), so "dental variation" is precise.
        tokens = [t for t in re.findall(r"[a-z0-9]{3,}", str(query).lower()) if t not in {"the", "and", "for", "only", "related", "about", "with", "from", "this", "case", "activity", "activities", "history", "log", "logs", "show", "give", "tell"}]
        if tokens and all(t in hay for t in tokens):
            return True
        if tokens and any(t in hay for t in tokens) and len(tokens) == 1:
            return True
        # If free-text didn't match and no topic, reject
        if not topic:
            return False
    if topic:
        key = _activity_topic_key(topic) or topic
        patterns = _ACTIVITY_TOPIC_PATTERNS.get(str(key), ())
        if patterns:
            return any(p in hay for p in patterns)
        return str(key).lower() in hay
    return True


def _load_compliance_issues(
    nid: str, *, include_resolved: bool = False
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], bool]:
    """Validate case premiums and return (validate_data, open_issue_dicts, has_error)."""
    ov = get_case_overview(nid)
    try:
        body = _post(f"/api/compliance-premium/validate-case/{nid}", "compliance-premium/validate-case", {})
    except PortalActionError:
        body = _get(f"/api/compliance-premium/validate-case/{nid}", "compliance-premium/validate-case")
    data = _data(body) or {}
    issues_body = _get(
        f"/api/compliance-premium/case-issues/{nid}",
        "compliance-premium/case-issues",
        params={"includeResolved": "true" if include_resolved else "false"},
    )
    raw_issues = _data(issues_body) or []
    if isinstance(raw_issues, dict):
        raw_issues = raw_issues.get("items") or raw_issues.get("issues") or []
    open_issues: List[Dict[str, Any]] = []
    for item in raw_issues if isinstance(raw_issues, list) else []:
        if not isinstance(item, dict):
            continue
        if include_resolved or not item.get("isResolved"):
            open_issues.append(item)
    has_err = bool(
        (isinstance(data, dict) and data.get("hasComplianceError"))
        or ov.get("hasComplianceError")
        or any(not i.get("isResolved") for i in open_issues)
    )
    return data if isinstance(data, dict) else {}, open_issues, has_err


def execute_get_compliance_issues(nid: str, include_resolved: Any = False) -> Dict[str, Any]:
    """Validate + list compliance issues. MaxWell → informational only."""
    from app.integrations.broker_offer_letter import overview_is_maxwell

    ov = get_case_overview(nid)
    is_mw = overview_is_maxwell(ov)
    resolved = bool(include_resolved in (True, "true", "1", 1, "yes"))
    data, open_issues, has_err = _load_compliance_issues(nid, include_resolved=resolved)
    lines: List[str] = []
    for item in open_issues:
        msg = item.get("message") or item.get("Message") or item.get("description")
        if msg:
            lines.append(f"- {msg}")
    if not lines and isinstance(data, dict):
        for msg in data.get("issues") or []:
            lines.append(f"- {msg}")
    if is_mw:
        head = (
            f"MaxWell case — DHA/DOH minimum-premium findings are informational for Max AI "
            f"({'open issues below' if has_err else 'none open'})."
        )
    else:
        head = f"Compliance {'FAILED' if has_err else 'OK'} for this case."
    summary = head + (("\n" + "\n".join(lines[:20])) if lines else "\nNo open compliance messages.")
    if has_err:
        summary += "\nSay “fix compliance” and I will raise premiums to clear the DOH/DHA minimum gaps."
    return {
        "data": data,
        "issues": open_issues,
        "is_maxwell": is_mw,
        "has_compliance_error": has_err,
        "summary": summary,
    }


def _raise_pct_to_clear(current: float, required: float) -> float:
    """Percentage raise so current * (1 + pct/100) >= required, with a small buffer."""
    import math

    if current <= 0:
        raise PortalActionError("Member premium is zero, so I can't compute a raise percentage.")
    if required <= current:
        return 0.0
    # ceil to 2 decimals + buffer — portal rounding / loadings can undershoot
    raw = (required / current - 1.0) * 100.0
    return float(math.ceil((raw + 0.5) * 100) / 100.0)


def _plan_category_for_member(members: List[Dict[str, Any]], issue: Dict[str, Any]) -> Tuple[Optional[int], str]:
    """Map a compliance issue to (category_id, member_name)."""
    name = str(issue.get("memberName") or issue.get("MemberName") or "").strip()
    member_id = issue.get("memberID") or issue.get("MemberID")
    row = None
    if member_id:
        row = next((m for m in members if str(m.get("id") or m.get("memberID") or "") == str(member_id)), None)
    if row is None and name:
        row = _find_by_name(members, name, ("name", "fullName", "full_name"))
    if row is None:
        return None, name or str(member_id) or "unknown member"
    try:
        cat = int(row.get("planLevelCategory") or row.get("categoryID") or 0)
    except (TypeError, ValueError):
        cat = 0
    # planLevel may be letter "B" — map A=1… when numeric category missing
    if cat <= 0:
        pl = row.get("planLevel")
        if isinstance(pl, str) and len(pl) == 1 and pl.isalpha():
            cat = ord(pl.upper()) - ord("A") + 1
        else:
            try:
                cat = int(pl or 0)
            except (TypeError, ValueError):
                cat = 0
    return (cat if cat > 0 else None), (name or str(member_id) or "Member")


def execute_fix_compliance(nid: str) -> Dict[str, Any]:
    """
    Clear PremiumBelowMinimum issues by applying category raises.
    Broker Portal apply-raise is category-scoped; useStraightLine=True is required for
    DOH/DHA minimum bands (compound raise undershoots / can move the DOH base the wrong way).
    """
    data, open_issues, has_err = _load_compliance_issues(nid)
    premium_issues = [
        i for i in open_issues
        if str(i.get("issueType") or i.get("IssueType") or "PremiumBelowMinimum") in (
            "PremiumBelowMinimum",
            "premium_below_minimum",
            "",
        )
        or float(i.get("requiredMinimum") or i.get("RequiredMinimum") or 0) > 0
    ]
    if not premium_issues:
        premium_issues = [
            i for i in open_issues
            if float(i.get("gap") or i.get("Gap") or 0) > 0
            or float(i.get("requiredMinimum") or i.get("RequiredMinimum") or 0)
            > float(i.get("memberPremium") or i.get("MemberPremium") or 0)
        ]
    if not has_err or not premium_issues:
        return {
            "issues": open_issues,
            "summary": "No open minimum-premium compliance issues to fix — the case already looks clear.",
        }

    ov = get_case_overview(nid)
    members = _overview_members(ov)
    cat_raise: Dict[int, float] = {}
    details: List[str] = []
    unmatched: List[str] = []

    for issue in premium_issues:
        current = float(issue.get("memberPremium") or issue.get("MemberPremium") or 0)
        required = float(issue.get("requiredMinimum") or issue.get("RequiredMinimum") or 0)
        cat, name = _plan_category_for_member(members, issue)
        if cat is None:
            unmatched.append(name)
            continue
        pct = _raise_pct_to_clear(current, required)
        if pct <= 0:
            continue
        cat_raise[cat] = max(cat_raise.get(cat, 0.0), pct)
        details.append(
            f"{name}: {current:,.2f} → need {required:,.2f} "
            f"(gap {required - current:,.2f}) → raise ~{pct:g}% on category {cat}"
        )

    if not cat_raise:
        raise PortalActionError(
            "I found compliance gaps but couldn't map them to a plan category"
            + (f" (unmatched: {', '.join(unmatched)})" if unmatched else "")
            + ". Open the case and apply a raise manually, or tell me the category id."
        )

    applied: List[str] = []
    # Up to 3 passes: recompute from remaining gap if portal still fails after the first raise
    after_issues = open_issues
    still_bad = True
    for attempt in range(3):
        if attempt == 0:
            raises_now = dict(cat_raise)
        else:
            _, after_issues, still_bad = _load_compliance_issues(nid)
            if not still_bad:
                break
            members = _overview_members(get_case_overview(nid))
            raises_now = {}
            for issue in after_issues:
                current = float(issue.get("memberPremium") or 0)
                required = float(issue.get("requiredMinimum") or 0)
                cat, name = _plan_category_for_member(members, issue)
                if cat is None or current <= 0 or required <= current:
                    continue
                # bump a bit more each retry (loadings / band math)
                pct = max(_raise_pct_to_clear(current, required), cat_raise.get(cat, 0) + 2.0 * attempt)
                raises_now[cat] = max(raises_now.get(cat, 0.0), pct)
                details.append(f"Retry {attempt}: {name} still short → raise ~{pct:g}% on category {cat}")
            if not raises_now:
                break
            for cat, pct in raises_now.items():
                cat_raise[cat] = max(cat_raise.get(cat, 0.0), pct)

        for cat, pct in sorted(raises_now.items()):
            body = _post(
                "/api/case-member/apply-raise",
                "apply-raise",
                {
                    "caseID": int(nid),
                    "percentage": pct,
                    "categoryID": int(cat),
                    # Straight-line matches how portal clears DOH/DHA minimum bands
                    "useStraightLine": True,
                },
            )
            applied.append(
                body.get("message")
                or f"Applied {pct:g}% straight-line raise to category {cat}."
            )

        _, after_issues, still_bad = _load_compliance_issues(nid)
        if not still_bad:
            break

    after_lines = [
        f"- {i.get('message') or i.get('Message')}"
        for i in after_issues
        if i.get("message") or i.get("Message")
    ]
    head = "Compliance fixed." if not still_bad else "I applied raises but compliance is still open."
    summary = head + "\n" + "\n".join(details[:12]) + "\n" + "\n".join(applied[-6:])
    if still_bad and after_lines:
        summary += "\nStill open:\n" + "\n".join(after_lines[:10])
    elif not still_bad:
        summary += "\nRe-check: all members meet DHA/DOH minimum premium. You can generate the offer letter now."
    return {
        "before": data,
        "raises": cat_raise,
        "details": details,
        "after_issues": after_issues,
        "has_compliance_error": still_bad,
        "summary": summary,
    }


def execute_get_offer_readiness(nid: str) -> Dict[str, Any]:
    from app.integrations.broker_offer_letter import (
        CASE_STATUS_DRAFT,
        overview_is_individual,
        overview_is_maxwell,
    )

    ov = get_case_overview(nid)
    display = ov.get("caseNumber") or nid
    checks: List[str] = []
    blockers: List[str] = []
    status_id = ov.get("caseStatusID")
    if status_id is not None and int(status_id) != CASE_STATUS_DRAFT:
        blockers.append(f"Case status is {ov.get('caseStatusName') or status_id} (must be Draft).")
    else:
        checks.append("Draft status — OK")
    if ov.get("hasWantedVariation"):
        blockers.append("Wanted variation is pending approval.")
    else:
        checks.append("No wanted variation — OK")
    is_mw = overview_is_maxwell(ov)
    if ov.get("hasComplianceError"):
        if is_mw:
            checks.append("Compliance flag present — ignored by Max AI for MaxWell (portal API may still enforce).")
        else:
            blockers.append("Compliance errors are open (resolve before GENERATE OFFER).")
    else:
        checks.append("No compliance error flag — OK")
    if is_mw:
        checks.append("Product MaxWell — compliance is not a Max AI hard stop")
    if overview_is_individual(ov):
        checks.append("Target group Individual")
    if not blockers:
        # The same portal-side check GENERATE OFFER runs (quotation summary: dates, premium…).
        from app.integrations.broker_offer_letter import assert_can_generate_offer_letter
        from app.agents.intake.portal_actions.handlers import _creator

        try:
            creator = _creator()
            creator.ensure_auth()
            assert_can_generate_offer_letter(nid, creator)
            checks.append("Portal quotation check — OK")
        except RuntimeError as exc:
            blockers.append(f"Portal check: {exc}")
        except Exception as exc:  # network etc.: say so instead of claiming ready
            blockers.append(f"Couldn't run the portal's own check ({str(exc)[:120]}).")
    ready = not blockers
    summary = (
        f"{'Ready' if ready else 'Not ready'} to generate offer letter for {display}.\n"
        + ("\n".join(f"• {c}" for c in checks) if checks else "")
        + (("\nBlockers:\n" + "\n".join(f"• {b}" for b in blockers)) if blockers else "")
    )
    return {
        "ready": ready,
        "is_maxwell": is_mw,
        "checks": checks,
        "blockers": blockers,
        "summary": summary,
    }


def execute_get_tob(nid: str, is_renewal: Any = False) -> Dict[str, Any]:
    flag = "true" if bool(is_renewal) else "false"
    # Prefer download endpoint; fall back to get-tob-case metadata.
    try:
        body = _get(f"/api/tob/download-tob-case/{nid}", "tob/download-tob-case")
        return _file_result(body, "TOB", f"tob-{nid}.pdf")
    except Exception:
        body = _get(f"/api/tob/get-tob-case/{nid}/{flag}", "tob/get-tob-case")
        data = _data(body)
        if isinstance(data, dict) and (data.get("fileUrl") or data.get("FileUrl")):
            return _file_result(body, "TOB", f"tob-{nid}.pdf")
        return {
            "data": data,
            "summary": (
                "TOB metadata loaded for this case."
                if data
                else "No TOB file is available on this case yet."
            ),
        }


def execute_apply_female_premium_floor(nid: str) -> Dict[str, Any]:
    body = _post(f"/api/female-premium-floor/apply/{nid}", "female-premium-floor/apply", {})
    return {"response": body, "summary": body.get("message") or "Female premium floor applied on this case."}


def execute_delete_member_category(nid: str, plan_category_id: Any) -> Dict[str, Any]:
    if plan_category_id is None or plan_category_id == "":
        raise PortalActionError("Which plan category should I delete (A/B/C id)?")
    cat = int(plan_category_id)
    c = _creator()
    c.ensure_auth()
    resp = c.http.delete(
        f"{c.broker_base}/api/case-member-category/delete/{nid}/{cat}",
        headers=_headers(c),
        timeout=60.0,
    )
    body = _ok(resp, "case-member-category/delete")
    return {"response": body, "summary": body.get("message") or f"Deleted member category {cat}."}


def execute_get_case_activity(
    nid: str,
    limit: int = 15,
    topic: Optional[str] = None,
    query: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Read portal activity. Optional topic/query filters client-side because
    /api/activity/gets only supports pagination (+ username), not keyword search.
    When filtering, we page through more history so variation/compliance/etc.
    rows are not buried under repeated compliance failures.
    """
    topic_key = _activity_topic_key(topic)
    free = (str(query).strip() if query else "") or None
    filtering = bool(topic_key or free)

    page_size = 50 if filtering else max(int(limit), 15)
    max_pages = 8 if filtering else 1
    want = max(int(limit), 15) if filtering else int(limit)
    collected: List[Dict[str, Any]] = []
    matched: List[Dict[str, Any]] = []
    total_scanned = 0

    for page in range(1, max_pages + 1):
        body = _post(
            "/api/activity/gets",
            "activity/gets",
            {
                "caseID": int(nid),
                "pageSize": page_size,
                "pageNo": page,
                "timezoneOffset": -240,
            },
        )
        chunk = (_data(body) or {}).get("items") or []
        if not isinstance(chunk, list) or not chunk:
            break
        collected.extend(chunk)
        total_scanned += len(chunk)
        if filtering:
            for item in chunk:
                text = str(item.get("activity") or "")
                if _activity_matches(text, topic_key, free):
                    matched.append(item)
                if len(matched) >= want:
                    break
            if len(matched) >= want:
                break
        else:
            matched = collected[:want]
            break
        if len(chunk) < page_size:
            break

    items = matched[:want]
    label = None
    if topic_key:
        label = topic_key.replace("_", " ")
    elif free:
        label = free

    if not items:
        if filtering:
            hint = label or "that filter"
            summary = (
                f"No activity matching “{hint}” in the last {total_scanned} log entries "
                f"on this case. Try a broader ask (for example “all activity” or “compliance activity”)."
            )
        else:
            summary = "No activity recorded yet."
        return {
            "items": [],
            "filter": {"topic": topic_key, "query": free, "scanned": total_scanned},
            "summary": summary,
        }

    lines = [f"- {i.get('activityDate')} — {i.get('activity')}" for i in items]
    head = f"Recent activity on this case"
    if label:
        head = f"Activity related to {label}"
    more = ""
    if filtering and total_scanned > len(items):
        more = f" (showing {len(items)} match(es) from {total_scanned} recent entries)"
    summary = f"{head}{more}:\n" + "\n".join(lines)
    return {
        "items": items,
        "filter": {"topic": topic_key, "query": free, "scanned": total_scanned},
        "summary": summary,
    }


def execute_get_matching_premium(nid: str) -> Dict[str, Any]:
    try:
        d = _data(_get(f"/api/case/matching-premium/{nid}", "matching-premium")) or {}
    except Exception as exc:
        if "(500)" in str(exc):
            raise PortalActionError(
                "The portal's matching-premium service returned a server error for this case (HTTP 500), "
                "so I can't read it right now. This is a portal-side problem, not something wrong with the case."
            ) from None
        raise
    cats = d.get("categories") or []
    lines = [f"- {c.get('name')}: original {c.get('originalPremium')} → matching {c.get('matchingPremium')}" for c in cats]
    head = f"Net premium {d.get('netPremium')}, proposed {d.get('proposedPremium')}, matching {d.get('matchingPremium')}."
    return {"data": d, "summary": head + ("\n" + "\n".join(lines) if lines else "")}


def execute_compare_tob(nid: str) -> Dict[str, Any]:
    d = _data(_post("/api/case/compare-tob", "compare-tob", {"caseID": int(nid)})) or {}
    cats = d.get("selectedPlans") or []
    lines = []
    for c in cats:
        for p in c.get("plans") or []:
            lines.append(f"- {c.get('categoryName')}: {str(p.get('planName') or '').strip()} ({len(p.get('variations') or [])} benefit lines)")
    return {"data": d, "summary": ("Table-of-benefits comparison:\n" + "\n".join(lines)) if lines else "No TOB comparison data is available for this case."}


def execute_get_underwriting_summary(nid: str) -> Dict[str, Any]:
    d = _data(_get(f"/api/medical/underwriting-case-summary/{nid}", "underwriting-case-summary"))
    if not d:
        return {"summary": "There is no medical underwriting activity on this case."}
    return {"data": d, "summary": format_result("get_underwriting_summary", {"data": d})}


def execute_list_brokers(_nid: str = "") -> Dict[str, Any]:
    items = (_data(_get("/api/case/get-brokers", "get-brokers")) or {}).get("items") or []
    names = [f"- {i.get('name')} ({i.get('categoryName') or 'broker'})" for i in items[:40]]
    return {"brokers": items, "summary": f"{len(items)} broker companies:\n" + "\n".join(names)}


def _agents_for(company_id: int) -> List[Dict[str, Any]]:
    return (_data(_get(f"/api/case/get-agents/{company_id}", "get-agents")) or {}).get("items") or []


# ---------------------------------------------------------------------------------------------
# WRITES — corrected / new
# ---------------------------------------------------------------------------------------------
def execute_mark_as_lost(nid: str, lost_reason: Optional[str] = None) -> Dict[str, Any]:
    body = _post("/api/case/mark-as-lost", "mark-as-lost", {"caseIDs": [int(nid)], "note": lost_reason or "Marked as lost via Max AI", "isExternal": False})
    return {"response": body, "summary": body.get("message") or "The case was marked as lost."}


def execute_delete_case(nid: str) -> Dict[str, Any]:
    body = _post(f"/api/case/delete?ids={int(nid)}", "case/delete", None)
    return {"response": body, "summary": body.get("message") or "The case was deleted."}


def _category_ids(ov: Dict[str, Any]) -> List[int]:
    from app.agents.intake.portal_actions.handlers import overview_category_ids

    return overview_category_ids(ov)


def _require_plan_category(slots: Dict[str, Any]) -> int:
    from app.agents.intake.portal_actions.slots import coerce_plan_category_id

    raw = slots.get("plan_category_id")
    if raw is None or raw == "":
        raise PortalActionError(
            "Tell me which plan category to use (for example category A)."
        )
    cat = coerce_plan_category_id(raw)  # "A", "Category B", "2" → id
    if cat is None:
        raise PortalActionError(
            f"“{raw}” isn't a plan category. Tell me the category letter (A, B, C…) the TOB belongs to."
        )
    return int(cat)


def _pct_args(value: Any) -> Tuple[float, bool]:
    straight = False
    if isinstance(value, dict):
        straight = bool(value.get("use_straight_line") or value.get("useStraightLine"))
        value = value.get("percentage", value.get("percent", value.get("value")))
    try:
        return float(str(value).replace("%", "").strip()), straight
    except (TypeError, ValueError):
        raise PortalActionError("I need the percentage as a number, for example 10.") from None


def _discount_or_raise(nid: str, kind: str, value: Any, plan_category_id: Optional[int]) -> Dict[str, Any]:
    pct, straight = _pct_args(value)
    ov = get_case_overview(nid)
    cats = [int(plan_category_id)] if plan_category_id else _category_ids(ov)
    if not cats:
        raise PortalActionError("I couldn't find any plan category on this case.")
    if len(cats) > 1 and not plan_category_id:
        from app.agents.intake.portal_actions.handlers import offer_plan_categories

        offer_plan_categories(ov, cats, f"Which plan category should get the {kind}?")
        raise PortalActionError(
            f"This case has {len(cats)} plan categories ({', '.join(str(c) for c in cats)}). Tell me which category to apply the {kind} to."
        )
    cat = cats[0]
    body = _post(
        f"/api/case-member/apply-{kind}",
        f"apply-{kind}",
        {"caseID": int(nid), "percentage": pct, "categoryID": cat, "useStraightLine": straight},
    )
    return {"response": body, "summary": body.get("message") or f"Applied a {pct:g}% {kind} to category {cat}."}


def execute_apply_discount(nid: str, discount: Any, plan_category_id: Optional[int] = None) -> Dict[str, Any]:
    return _discount_or_raise(nid, "discount", discount, plan_category_id)


def execute_apply_raise(nid: str, raise_val: Any, plan_category_id: Optional[int] = None) -> Dict[str, Any]:
    return _discount_or_raise(nid, "raise", raise_val, plan_category_id)


def _upload_path_items(slots: Dict[str, Any], *, multiple: bool = False, label: str = "file") -> List[Tuple[str, Any, str]]:
    """Resolve local paths from slots → (field_name, file_handle, mime) tuples for multipart upload."""
    from pathlib import Path

    paths: List[str] = []
    if isinstance(slots.get("file_paths"), list):
        paths.extend(str(p) for p in slots["file_paths"] if p)
    if slots.get("file_path"):
        paths.append(str(slots["file_path"]))
    if slots.get("note_file_path") and str(slots["note_file_path"]) not in paths:
        paths.append(str(slots["note_file_path"]))
    seen: set = set()
    unique: List[str] = []
    for p in paths:
        if p not in seen:
            seen.add(p)
            unique.append(p)
    if not unique:
        raise PortalActionError(f"Attach the {label} to the email (or add it to the case Documents) and ask again.")
    if not multiple and len(unique) > 1:
        unique = unique[:1]
    from app.integrations.portal_files import convert_for_endpoint

    unique = convert_for_endpoint(label, unique)  # PDF for TOB/claim uploads, template .xlsx for census
    out: List[Tuple[str, Any, str]] = []
    for p in unique:
        path = Path(p)
        if not path.is_file():
            raise PortalActionError(f"File not found: {p}")
        ext = path.suffix.lower()
        if ext == ".pdf":
            mime = "application/pdf"
        elif ext in (".xlsx", ".xls"):
            mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            mime = "application/octet-stream"
        out.append((path.name, open(path, "rb"), mime))
    return out


def _multipart_upload(
    path: str,
    field: str,
    slots: Dict[str, Any],
    *,
    multiple: bool = False,
    form: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    c = _creator()
    c.ensure_auth()
    items = _upload_path_items(slots, multiple=multiple, label=path)
    files = []
    opened = []
    try:
        for name, fh, mime in items:
            opened.append(fh)
            key = field if multiple else field
            # Prefer original display name when staging renamed the file on disk.
            display = str(slots.get("original_filename") or "").strip()
            if display and Path(display).suffix.lower() != Path(name).suffix.lower():
                display = f"{Path(display).stem}{Path(name).suffix}"  # converted file: .NET checks the extension
            upload_name = display if display and len(items) == 1 else name
            files.append((key, (upload_name, fh, mime)))
        # Never set Content-Type: application/json on multipart — portal then sees no PDF
        # and returns “This is not valid tob file”.
        resp = c.http.post(
            f"{c.broker_base}{path}",
            data=form or None,
            files=files,
            headers=_headers(c, json_body=False),
            timeout=180.0,
        )
        return _ok(resp, path)
    finally:
        for fh in opened:
            try:
                fh.close()
            except Exception:
                pass


def _portal_blob_upload(local_path: str, file_for: int) -> str:
    """Azure blob upload (same as portal Documents add flow). Returns server filePath."""
    import requests
    from pathlib import Path

    p = Path(local_path)
    if not p.is_file():
        raise PortalActionError(f"File not found: {local_path}")
    ext = p.suffix or ""
    size = p.stat().st_size
    meta = _data(
        _post(
            "/api/upload/get-upload-url",
            "get-upload-url",
            {
                "fileExtension": ext,
                "fileFor": int(file_for),
                "fileSizeInByte": size / 8.0,
                "caseID": 0,
            },
        )
    )
    if not isinstance(meta, dict) or not meta.get("uploadUrl"):
        raise PortalActionError("The portal could not allocate an upload URL for this document.")
    upload_url = str(meta["uploadUrl"])
    file_path = str(meta.get("filePath") or "")
    with open(p, "rb") as fh:
        put = requests.put(upload_url, data=fh, headers={"x-ms-blob-type": "BlockBlob"}, timeout=180.0)
    if put.status_code not in (200, 201):
        raise PortalActionError("Upload to document storage failed.")
    return file_path


def execute_upload_case_note_attachment(slots: Dict[str, Any]) -> Dict[str, Any]:
    body = _multipart_upload("/api/case-note/upload-attachment", "file", slots, multiple=False)
    name = _data(body)
    return {
        "file_name": name,
        "summary": body.get("message") or f"Note attachment uploaded ({name}). Use this filename in add_case_note filePath.",
    }


def execute_add_case_note(nid: str, note_text: str, slots: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    slots = slots or {}
    ov = get_case_overview(nid)
    file_path = str(slots.get("note_attachment") or slots.get("note_file_path") or "")
    if not file_path and (slots.get("file_path") or slots.get("note_file_path")):
        up = execute_upload_case_note_attachment(slots)
        file_path = str(up.get("file_name") or "")
    body = _post(
        "/api/case-note/add",
        "case-note/add",
        {"caseID": int(nid), "caseNumber": ov.get("caseNumber"), "note": note_text, "filePath": file_path or ""},
    )
    tail = " (with attachment)" if file_path else ""
    return {"response": body, "summary": body.get("message") or f"Note added to the case{tail}."}


def execute_list_case_notes(nid: str) -> Dict[str, Any]:
    rows = _data(_get(f"/api/case-note/get/{nid}", "case-note/get")) or []
    lines = []
    for r in rows if isinstance(rows, list) else []:
        who = r.get("userName") or r.get("createdBy") or ""
        when = r.get("createDateDisplay") or r.get("createdOn") or r.get("date") or ""
        lines.append(f"- [{r.get('id')}] {when} {who}: {r.get('note') or r.get('text')}".strip())
    return {"notes": rows, "summary": ("Notes on this case:\n" + "\n".join(lines)) if lines else "There are no notes on this case."}


def execute_delete_case_note(_nid: str, note_id: Any) -> Dict[str, Any]:
    try:
        nid = int(note_id)
    except (TypeError, ValueError):
        raise PortalActionError("Tell me which note to delete (its number from the notes list).") from None
    body = _get(f"/api/case-note/delete/{nid}", "case-note/delete")
    return {"response": body, "summary": body.get("message") or "Note deleted."}


def execute_add_member_category(nid: str) -> Dict[str, Any]:
    body = _post(f"/api/case-member-category/add/{int(nid)}", "case-member-category/add", None)
    return {"response": body, "summary": body.get("message") or "A new plan category was added to the case."}


def execute_assign_plan_to_category(nid: str, plan_id: Any, plan_category_id: Any) -> Dict[str, Any]:
    from app.agents.intake.portal_actions.portal_rules import (
        assert_bronze_child_principal,
        assert_plan_emirate_rules,
    )

    try:
        payload = {"planID": int(plan_id), "caseID": int(nid), "categoryID": int(plan_category_id)}
    except (TypeError, ValueError):
        raise PortalActionError("I need the numeric plan id and the plan category.") from None
    ov = get_case_overview(nid)
    # Prefer plan name from overview when the id matches a known member plan; else use id string.
    plan_name = str(plan_id)
    for row in _overview_members(ov):
        if str(row.get("planID") or row.get("planId") or "") == str(plan_id):
            plan_name = str(row.get("planName") or plan_name)
            break
        # Some overviews expose available plans on the case
    for p in ov.get("plans") or ov.get("planList") or []:
        if isinstance(p, dict) and str(p.get("planID") or p.get("id") or "") == str(plan_id):
            plan_name = str(p.get("planName") or p.get("name") or plan_name)
            break
    assert_bronze_child_principal(ov, plan_name)
    for row in _overview_members(ov):
        try:
            cat = int(row.get("planLevelCategory") or row.get("categoryID") or 0)
        except (TypeError, ValueError):
            cat = 0
        if cat and cat != int(plan_category_id):
            continue
        assert_plan_emirate_rules(row.get("stateID") or row.get("stateName"), plan_name)
    body = _post("/api/plan/assign-2-members", "plan/assign-2-members", payload)
    return {"response": body, "summary": body.get("message") or f"Plan {payload['planID']} assigned to category {payload['categoryID']}."}


def execute_change_member_category(nid: str, member_names: List[str], plan_category_id: int) -> Dict[str, Any]:
    from app.agents.intake.portal_actions.handlers import category_label, overview_category_ids
    from app.agents.intake.portal_actions.slots import coerce_plan_category_id

    ov = get_case_overview(nid)
    cat = coerce_plan_category_id(plan_category_id)
    cats = [int(c) for c in (overview_category_ids(ov) or [])]
    if cat is None:
        raise PortalActionError("Which plan category should they move to (A, B, C…)?")
    if cats and int(cat) not in cats:
        raise PortalActionError(
            f"This case has no category {category_label(int(cat))}. "
            f"Its categories are: {', '.join(category_label(c) for c in cats)}."
        )
    member_ids, _p, _c = pick_members_and_plan(ov, member_names, cat, across_categories=True)
    plan_category_id = cat
    body = _post(
        "/api/case-member/change-category",
        "change-category",
        {"categoryID": int(plan_category_id), "memberIDs": member_ids, "stateID": 0},
    )
    return {"response": body, "summary": body.get("message") or f"Moved {len(member_ids)} member(s) to category {plan_category_id}."}


def execute_delete_members(nid: str, member_names: List[str]) -> Dict[str, Any]:
    from app.agents.intake.portal_actions.portal_rules import assert_delete_members_rules

    ov = get_case_overview(nid)
    member_ids, _p, _c = pick_members_and_plan(ov, member_names, None, across_categories=True)
    assert_delete_members_rules(ov, member_ids)
    body = _post("/api/case-member/delete", "case-member/delete", {"memberIDs": member_ids})
    return {"member_ids": member_ids, "response": body, "summary": body.get("message") or f"Deleted {len(member_ids)} member(s)."}


def execute_update_product(nid: str, product_id: Any, plan_assignments: Any = None) -> Dict[str, Any]:
    try:
        pid = int(product_id)
    except (TypeError, ValueError):
        raise PortalActionError("I need the product id to switch to.") from None
    if plan_assignments:
        body = _post(
            "/api/case/complete-product-change",
            "complete-product-change",
            {"caseID": int(nid), "productID": pid, "skipProductUpdate": False, "planAssignments": plan_assignments},
        )
    else:
        body = _post("/api/case/update-product", "update-product", {"caseID": int(nid), "productID": pid})
    return {"response": body, "summary": body.get("message") or f"Product changed to {pid}."}


def execute_change_currency(nid: str, currency_id: Any) -> Dict[str, Any]:
    ov = get_case_overview(nid)
    raw = currency_id
    if raw in (None, ""):
        raise PortalActionError("Tell me which currency to use (AED, USD, or SAR).")
    label = str(raw).strip()
    if isinstance(raw, str) and not raw.strip().isdigit():
        rows = ov.get("currencyList") or []
        hit = _find_by_name(rows, raw, ("title", "name", "code", "currencyCode", "currencyName"))
        if not hit:
            # Alias map for common wording → portal title
            aliases = {
                "dollar": "USD",
                "dollars": "USD",
                "us dollar": "USD",
                "us dollars": "USD",
                "dirham": "AED",
                "dirhams": "AED",
                "uae dirham": "AED",
                "uae dirhams": "AED",
                "riyal": "SAR",
                "riyals": "SAR",
            }
            mapped = aliases.get(_norm(raw))
            if mapped:
                hit = _find_by_name(rows, mapped, ("title", "name", "code"))
        if not hit:
            opts = ", ".join(
                str(r.get("title") or r.get("name") or r.get("value"))
                for r in rows
                if isinstance(r, dict)
            ) or "AED, USD, SAR"
            raise PortalActionError(f"I couldn't match the currency “{raw}”. Available: {opts}.")
        raw = hit.get("value")
        label = str(hit.get("title") or hit.get("name") or label)
    try:
        cid = int(raw)
    except (TypeError, ValueError) as exc:
        raise PortalActionError(f"I couldn't resolve currency id from “{currency_id}”.") from exc
    body = _post(f"/api/case/change-currency/{int(nid)}/{cid}", "change-currency", None)
    return {
        "response": body,
        "currency_id": cid,
        "currency": label,
        "summary": body.get("message") or f"Currency changed to {label}.",
    }


def execute_set_case_status(nid: str, status: Any) -> Dict[str, Any]:
    # Portal "Deal priority" dialog: 1 High, 2 Medium, 3 Low (legacy 4 Cold = Low).
    names = {"high": "1", "hot": "1", "1": "1", "medium": "2", "warm": "2", "2": "2",
             "low": "3", "cold": "3", "3": "3", "4": "3"}
    raw = str(status or "").strip().lower().replace(" priority", "")
    key = names.get(raw)
    if not key:
        raise PortalActionError(
            f"“{status}” isn't a deal priority. The portal offers High, Medium or Low. "
            "(To change where the case is in its lifecycle use confirm / mark as lost / move to active instead.)"
        )
    body = _post(f"/api/case/status/{int(nid)}", "case/status", {"status": key})
    label = {"1": "High", "2": "Medium", "3": "Low"}[key]
    return {"response": body, "summary": body.get("message") or f"Deal priority set to {label}."}


def execute_assign_broker_agent(nid: str, broker_name: str, agent_name: Optional[str] = None) -> Dict[str, Any]:
    brokers = (_data(_get("/api/case/get-brokers", "get-brokers")) or {}).get("items") or []
    broker = _find_by_name(brokers, broker_name)
    if not broker:
        raise PortalActionError(f"I couldn't find a broker company called “{broker_name}”.")
    agents = _agents_for(int(broker["id"]))
    if not agents:
        raise PortalActionError(f"{broker['name']} has no approved agents to assign.")
    agent = _find_by_name(agents, agent_name) if agent_name else (agents[0] if len(agents) == 1 else None)
    if not agent:
        opts = ", ".join(a.get("name", "").strip() for a in agents[:8])
        raise PortalActionError(f"Which agent at {broker['name']}? Options: {opts}.")
    body = _post(
        "/api/case/assign-broker-agent",
        "assign-broker-agent",
        {
            "CaseID": int(nid),
            "BrokerID": int(broker["id"]),
            "AgentID": int(agent["agentID"]),
            "BrokerName": broker["name"],
            "AgentName": str(agent.get("name") or "").strip(),
            "Email": agent.get("primaryEmailAddress") or "",
            "Mobile": agent.get("primaryPhoneNumber") or "",
        },
    )
    return {"response": body, "summary": body.get("message") or f"Assigned {agent.get('name', '').strip()} at {broker['name']} to the case."}


def _confirm_upload_parts(documents: Any) -> tuple:
    """(fileInfos JSON, [("files", (name, bytes, mime))...], [uploaded names]) for the Confirm drawer's documents.

    documents: [{"portal_document_id": 200, "path": "...", "filename": "..."}]. The backend pairs each multipart file
    to its document type by file name, so names are made unique here.
    """
    import json as _json
    import mimetypes
    from pathlib import Path

    by_doc: Dict[int, list] = {}
    parts: list = []
    used: set = set()
    for item in documents or []:
        if not isinstance(item, dict):
            continue
        path = Path(str(item.get("path") or ""))
        if not path.is_file():
            raise PortalActionError(f"The stored file for {item.get('filename') or item.get('portal_document_id')} is missing, so the case cannot be confirmed with it.")
        try:
            doc_id = int(item.get("portal_document_id"))
        except (TypeError, ValueError):
            continue
        name = str(item.get("filename") or path.name)
        base, dot, ext = name.rpartition(".")
        stem, suffix = (base, "." + ext) if dot else (name, "")
        candidate, n = name, 1
        while candidate.lower() in used:
            n += 1
            candidate = f"{stem} ({n}){suffix}"
        used.add(candidate.lower())
        mime = mimetypes.guess_type(candidate)[0] or "application/octet-stream"
        parts.append(("files", (candidate, path.read_bytes(), mime)))
        by_doc.setdefault(doc_id, []).append({"fileName": candidate, "filePath": ""})
    infos = [{"documentID": doc_id, "files": files} for doc_id, files in by_doc.items()]
    return _json.dumps(infos), parts, [p[1][0] for p in parts]


def execute_confirm_case(nid: str, note: Optional[str] = None, documents: Optional[list] = None) -> Dict[str, Any]:
    """The portal's CONFIRM (mark as sold) flow: communication lookups + add-response with isCaseConfirm.

    ``documents`` are the confirmation documents the Confirm drawer uploads (census, signed quote / TOB, company
    documents, signed MAF, IDs); the backend itself only requires the case and a note.
    """
    ov = get_case_overview(nid)
    look = _data(_get("/api/crm/communication/confirm-case-lookups", "confirm-case-lookups", params={"caseID": int(nid)})) or {}
    file_infos, file_parts, uploaded = _confirm_upload_parts(documents)
    data = {
        "categoryID": str(look.get("categoryID") or 0),
        "subject": f"Case {ov.get('caseNumber')} confirmed",
        "body": (f"<p>{note}</p>" if note else look.get("body") or "<p>Case confirmed.</p>"),
        "customField": "",
        "caseID": str(int(nid)),
        "isCaseConfirm": "true",
        "fileInfos": file_infos,
    }
    if ov.get("dealID"):
        data["dealID"] = str(ov["dealID"])
    c = _creator()
    c.ensure_auth()
    # The portal posts this as multipart/form-data (FormData) — send every field as a multipart part.
    form = [(k, (None, v)) for k, v in data.items()] + file_parts
    resp = c.http.post(
        f"{c.broker_base}/api/crm/communication/add-response",
        files=form,
        headers=_headers(c, json_body=False),
        timeout=180.0,
    )
    body = _ok(resp, "confirm case")
    summary = body.get("message") or f"{ov.get('caseNumber')} was confirmed."
    if uploaded:
        summary += f" {len(uploaded)} document(s) uploaded."
    return {"response": body, "summary": summary, "documents_uploaded": uploaded}


def execute_apply_matching_premium(nid: str, matching_premium: Any) -> Dict[str, Any]:
    info = _data(_get(f"/api/case/matching-premium/{nid}", "matching-premium")) or {}
    form = {
        "caseID": int(nid),
        "maxHealthPercentage": info.get("maxHealthPercentage"),
        "brokerPercentage": info.get("brokerPercentage"),
        "tpaPercentage": info.get("tpaPercentage"),
        "dicPercentage": info.get("dicPercentage"),
        "matchingPremium": str(matching_premium),
        "plans": [],
    }
    calc = _data(_post("/api/case/calculate-matching-premium", "calculate-matching-premium", form)) or {}
    if isinstance(calc, dict) and calc.get("plans"):
        form["plans"] = calc["plans"]
    body = _post("/api/case/apply-matching-premium", "apply-matching-premium", form)
    return {"response": body, "summary": body.get("message") or f"Matching premium {matching_premium} applied."}


# ---- renewal (portal RENEWAL button: reupload census as renewal → renewquotation) -------------
def execute_renewal(nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    from pathlib import Path

    from app.agents.intake.portal_actions.handlers_parity import find_census_path

    path = find_census_path(slots) or slots.get("census_file_path")
    if path:
        slots = {**slots, "census_file_path": path}
    if not path or not Path(str(path)).is_file():
        raise PortalActionError(
            "The portal's renewal needs the renewal census. Attach the renewal census Excel (or add it to the case's Documents) and ask again."
        )
    from app.integrations.portal_files import ensure_census_xlsx

    p = Path(ensure_census_xlsx(str(path)))
    start = str(slots.get("policy_start_date") or "")
    c = _creator()
    c.ensure_auth()
    with open(p, "rb") as fh:
        up = c.http.post(
            f"{c.broker_base}/api/case/reupload-census",
            data={"caseID": str(nid), "isFromRenewal": "true", "policyStartDate": start},
            files=[("files", (p.name, fh, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))],
            headers=_headers(c, json_body=False),
            timeout=180.0,
        )
    ub = _ok(up, "reupload-census (renewal)")
    ud = _data(ub) or {}
    if ud.get("isError"):
        raise PortalActionError(ub.get("message") or "The renewal census has errors — please fix and resend.")
    ov = get_case_overview(nid)
    # Same inputs as the portal's Renew Case dialog; broker / account handler default to the case's current ones.
    try:
        percentage = float(str(slots.get("percentage")).replace("%", "").strip())
    except (TypeError, ValueError):
        raise PortalActionError("Please give the renewal premium change in % (for example 5, or 0 for no change).")
    issuance = slots.get("issuance_date")
    if not issuance or not start:
        raise PortalActionError("The renewal needs both the policy start date and the issuance date.")
    payload = {
        "caseID": int(nid),
        "percentage": percentage,
        "issuanceDate": issuance,
        "policyEffectiveDate": start,
        "censusFileName": ud.get("filePath"),
        "censusFilePath": ud.get("filePath"),
        "members": ud.get("members"),
        "accountHandlingPersonName": slots.get("account_handling_person_name") or ov.get("accountHandlingPersonName"),
        "brokerSecondaryEmail": slots.get("broker_secondary_email") or ov.get("brokerSecondaryEmail"),
        "brokerMobile": slots.get("broker_mobile") or ov.get("brokerMobile"),
        "brokerCompanyName": slots.get("broker_company_name") or ov.get("brokerCompanyName"),
    }
    missing_contact = [k for k in ("brokerCompanyName", "accountHandlingPersonName", "brokerMobile") if not payload.get(k)]
    if missing_contact:
        raise PortalActionError(
            "The portal needs the broker company name, account handling person name and their mobile for a renewal; "
            "this case doesn't have " + ", ".join(missing_contact) + ". Please give them."
        )
    body = _post("/api/case/renewquotation", "renewquotation", payload, timeout=240.0)
    return {"response": body, "new_case_id": _data(body), "summary": body.get("message") or "Renewal quotation created."}


# ---- members (add / update) -------------------------------------------------------------------
_RELATION_SYNONYMS = {
    "principal": "principal", "self": "principal", "employee": "principal", "main": "principal", "primary": "principal",
    "spouse": "spouse", "wife": "spouse", "husband": "spouse", "partner": "spouse",
    "child": "child", "son": "child", "daughter": "child", "kid": "child", "children": "child",
    "parent": "parents", "parents": "parents", "father": "parents", "mother": "parents",
    "other": "others", "others": "others",
}


def _parse_dob(value: Any) -> str:
    s = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d %b %Y", "%d %B %Y", "%Y/%m/%d", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s[:19] if "T" in s else s, fmt).strftime("%Y-%m-%dT00:00:00")
        except ValueError:
            continue
    raise PortalActionError(f"I couldn't read the date of birth “{value}”. Please give it as DD/MM/YYYY.")


def _lookup_id(rows: List[Dict[str, Any]], text: Any, what: str, synonyms: Optional[Dict[str, str]] = None) -> int:
    if isinstance(text, int) or str(text).strip().isdigit():
        return int(text)
    key = _norm(text)
    if synonyms:
        key = synonyms.get(key, key)
    hit = _find_by_name(rows, key)
    if not hit:
        raise PortalActionError(f"I couldn't match {what} “{text}”.")
    return int(hit["value"])


def _nationality_value(value: Any) -> str:
    s = str(value or "").strip()
    if re.search(r"\(\d+\)\s*$", s):
        return s
    look = _data(_get("/api/case/case-lookups", "case-lookups")) or {}
    for k, rows in look.items():
        if "national" in k.lower() and isinstance(rows, list):
            hit = _find_by_name(rows, s)
            if hit:
                return f"{hit.get('title')} ({hit.get('value')})"
    return s


_MEMBER_KEY_ALIASES = {
    "relation": ("relation", "relationship", "relation_to_principal", "relationship_to_policyholder", "relationType"),
    "marital_status": ("marital_status", "maritalStatus", "marital", "marital_status_name"),
    "nationality": ("nationality", "country", "nationality_name"),
    "gender": ("gender", "sex"),
    "dob": ("dob", "date_of_birth", "dateOfBirth", "birth_date"),
    "name": ("name", "full_name", "fullName", "member_name"),
    "emirate": ("emirate", "state", "visa_emirate", "stateName"),
    "principal_name": ("principal_name", "principal", "employee_name", "policyholder_name", "dependent_of"),
}


def _member_aliases(member: Dict[str, Any]) -> Dict[str, Any]:
    """Accept the usual ways of naming member fields, so nothing the user said is silently defaulted."""
    out = dict(member)
    for canon, keys in _MEMBER_KEY_ALIASES.items():
        if str(out.get(canon) or "").strip():
            continue
        for k in keys:
            if str(member.get(k) or "").strip():
                out[canon] = member[k]
                break
    return out


def _principal_and_plan(ov: Dict[str, Any], category: Optional[int]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    members = _overview_members(ov)
    in_cat = [m for m in members if category is None or int(m.get("planLevelCategory") or 0) == int(category)]
    pool = in_cat or members
    if not pool:
        raise PortalActionError("This case has no members yet, so I can't infer the plan. Re-upload the census instead.")
    principal = next((m for m in pool if int(m.get("relation") or 0) == 1), None) or {}
    return principal, pool[0]


def execute_add_member(nid: str, member: Dict[str, Any]) -> Dict[str, Any]:
    from app.agents.intake.portal_actions.portal_rules import (
        assert_member_write_rules,
        assert_plan_emirate_rules,
    )

    if not isinstance(member, dict):
        raise PortalActionError("Give me the member's name, date of birth, gender and relation.")
    member = _member_aliases(member)
    assert_member_write_rules(member, updating=False)
    ov = get_case_overview(nid)
    missing = [label for key, label in (
        ("gender", "gender"), ("relation", "relation to the employee (principal, spouse, child or parent)"),
        ("marital_status", "marital status"), ("nationality", "nationality"),
    ) if not str(member.get(key) or "").strip()]
    if missing:
        raise PortalActionError("To add the member I still need their " + ", ".join(missing) + ".")
    name = member.get("name") or member.get("full_name") or member.get("fullName")
    if not name or not (member.get("dob") or member.get("date_of_birth") or member.get("dateOfBirth")):
        raise PortalActionError("To add a member I need at least their name and date of birth (and ideally gender and relation).")
    cat = member.get("plan_category_id") or member.get("planLevel")
    principal, sample = _principal_and_plan(ov, int(cat) if cat else None)
    rel = _lookup_id(ov.get("relationList") or [], member.get("relation"), "the relation", _RELATION_SYNONYMS)
    if rel != 1:
        # A dependent belongs to one employee: use the one the user named, ask when there is a choice.
        principals = [m for m in _overview_members(ov) if int(m.get("relation") or 0) == 1]
        wanted = str(member.get("principal_name") or "").strip()
        if wanted:
            hit = _find_by_name(principals, wanted, ("name", "fullName", "full_name", "memberName"))
            if not hit:
                names = [str(m.get("name") or m.get("fullName") or m.get("memberName") or "").strip() for m in principals]
                names = [n for n in names if n]
                shown = ", ".join(names[:15]) + (f" and {len(names) - 15} more" if len(names) > 15 else "")
                raise PortalActionError(
                    f"I couldn't find an employee named “{wanted}” on this case. "
                    + (f"The employees on this case are: {shown}. Which one is the principal?" if names
                       else "This case has no employees yet, so a dependent can't be added.")
                )
            principal = hit
        elif len(principals) > 1:
            names = ", ".join(str(m.get("name") or m.get("fullName") or "").strip() for m in principals[:10])
            raise PortalActionError(
                f"Which employee is {name} a dependent of? Employees on this case include: {names}"
                + ("…" if len(principals) > 10 else "") + "."
            )
    state_id = (
        _lookup_id(ov.get("stateList") or [], member.get("emirate"), "the emirate")
        if member.get("emirate")
        else int(sample.get("stateID") or 0)
    )
    plan_id = int(sample.get("planID") or 0)
    plan_name = sample.get("planName") or sample.get("plan") or ""
    assert_plan_emirate_rules(member.get("emirate") or state_id, plan_name)
    payload = {
        "caseID": int(nid),
        "planLevel": int(cat) if cat else int(sample.get("planLevelCategory") or 1),
        "name": str(name).strip(),
        "maritalStatusID": _lookup_id(ov.get("maritalStatusList") or [], member.get("marital_status") or "single", "the marital status"),
        "genderID": _lookup_id(ov.get("genderList") or [], member.get("gender") or "", "the gender"),
        "relationID": rel,
        "primaryPolicyHolderID": 0 if rel == 1 else int(principal.get("id") or 0),
        "stateID": state_id,
        "salary": member.get("salary") or "",
        "planID": plan_id,
        "dateOfBirth": _parse_dob(member.get("dob") or member.get("date_of_birth") or member.get("dateOfBirth")),
        "nationality": _nationality_value(member.get("nationality")),
        "addOnsIDs": member.get("add_ons") or "",
    }
    body = _post("/api/case-member/add", "case-member/add", payload)
    return {"response": body, "summary": body.get("message") or f"Added {payload['name']} to the case."}


def execute_update_member(nid: str, member: Dict[str, Any]) -> Dict[str, Any]:
    from app.agents.intake.portal_actions.portal_rules import (
        assert_member_write_rules,
        assert_plan_emirate_rules,
    )

    if not isinstance(member, dict):
        raise PortalActionError("Tell me which member to change and what to change.")
    member = _member_aliases(member)
    assert_member_write_rules(member, updating=True)
    ov = get_case_overview(nid)
    who = member.get("match_name") or member.get("current_name") or member.get("name") or member.get("full_name")
    rows = _overview_members(ov)
    hit = _find_by_name(rows, who or "", ("name",))
    if not hit:
        from app.agents.intake.portal_actions.handlers import member_names_hint

        raise PortalActionError(f"I couldn't find a member called “{who}” on this case. {member_names_hint(rows)}")
    cur = _data(_get(f"/api/case-member/get/{hit['id']}", "case-member/get")) or {}
    payload: Dict[str, Any] = {
        "memberID": int(hit["id"]),
        "caseID": int(nid),
        "planLevel": cur.get("planLevel"),
        "name": cur.get("name"),
        "maritalStatusID": cur.get("maritalStatusID"),
        "genderID": cur.get("genderID"),
        "relationID": cur.get("relationID"),
        "primaryPolicyHolderID": cur.get("primaryPolicyHolderID"),
        "stateID": cur.get("stateID"),
        "salary": cur.get("salary") or "",
        "planID": cur.get("planID"),
        "dateOfBirth": cur.get("dateofBirth"),
        "nationality": cur.get("nationality"),
        "addOnsIDs": cur.get("addOnsIDs") or "",
    }
    new_name = member.get("new_name") or (member.get("name") if member.get("match_name") or member.get("current_name") else None)
    if new_name:
        payload["name"] = str(new_name).strip()
    if member.get("dob") or member.get("date_of_birth"):
        payload["dateOfBirth"] = _parse_dob(member.get("dob") or member.get("date_of_birth"))
    if member.get("gender"):
        payload["genderID"] = _lookup_id(ov.get("genderList") or [], member["gender"], "the gender")
    if member.get("relation"):
        payload["relationID"] = _lookup_id(ov.get("relationList") or [], member["relation"], "the relation", _RELATION_SYNONYMS)
    if member.get("marital_status"):
        payload["maritalStatusID"] = _lookup_id(ov.get("maritalStatusList") or [], member["marital_status"], "the marital status")
    if member.get("nationality"):
        payload["nationality"] = _nationality_value(member["nationality"])
    if member.get("emirate"):
        payload["stateID"] = _lookup_id(ov.get("stateList") or [], member["emirate"], "the emirate")
    if member.get("salary") is not None and member.get("salary") != "":
        payload["salary"] = member["salary"]
    if member.get("plan_category_id"):
        payload["planLevel"] = int(member["plan_category_id"])
    # Spouse + Single after merges (use final payload ids / names)
    assert_member_write_rules(
        {
            "relation": payload.get("relationID"),
            "marital_status": payload.get("maritalStatusID"),
            "dob": payload.get("dateOfBirth"),
        },
        updating=True,
    )
    plan_name = hit.get("planName") or cur.get("planName") or ""
    assert_plan_emirate_rules(payload.get("stateID"), plan_name)
    body = _post("/api/case-member/update", "case-member/update", payload)
    return {"response": body, "summary": body.get("message") or f"Updated {payload['name']}."}


# ---------------------------------------------------------------------------------------------
# TOB edit/save, underwriting workflow, uploads, documents, payments, product change
# ---------------------------------------------------------------------------------------------
def execute_edit_tob(nid: str, plan_category_id: Any) -> Dict[str, Any]:
    cat = int(_require_plan_category({"plan_category_id": plan_category_id}))
    d = _data(_get(f"/api/tob/edit-tob-case/{nid}/{cat}", "edit-tob-case")) or {}
    name = d.get("name") or d.get("Name") or f"category {cat}"
    content = str(d.get("content") or d.get("Content") or "")
    preview = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", content))[:240].strip()
    return {
        "tob": d,
        "summary": (
            f"Editable TOB for {name} (category {cat}). "
            + (f"Preview: {preview}…" if preview else "HTML content loaded — use save_tob to persist changes.")
        ),
    }


def execute_save_tob(nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    cat = _require_plan_category(slots)
    raw = slots.get("tob_payload") or slots.get("tob_content") or {}
    if isinstance(raw, str):
        raw = {"content": raw}
    if not isinstance(raw, dict):
        raise PortalActionError("Give me the TOB HTML/content in tob_payload (or a content string).")
    # Merge with current editor state when only content patch is supplied
    current = _data(_get(f"/api/tob/edit-tob-case/{nid}/{cat}", "edit-tob-case")) or {}
    payload = {
        "caseID": int(nid),
        "category": int(cat),
        "planID": int(raw.get("planID") or raw.get("PlanID") or current.get("planID") or current.get("PlanID") or 0),
        "name": raw.get("name") or raw.get("Name") or current.get("name") or current.get("Name") or "",
        "filePath": raw.get("filePath") or raw.get("FilePath") or current.get("filePath") or current.get("FilePath") or "",
        "fileUrl": raw.get("fileUrl") or raw.get("FileUrl") or current.get("fileUrl") or current.get("FileUrl") or "",
        "networkListUrl": raw.get("networkListUrl") or current.get("networkListUrl") or "",
        "content": raw.get("content") or raw.get("Content") or "",
    }
    if not payload["content"]:
        raise PortalActionError("tob_payload must include content (HTML) to save.")
    body = _post("/api/tob/save-tob-case", "save-tob-case", payload)
    return {"response": body, "summary": body.get("message") or f"TOB saved for category {cat}."}


def _uw_reference(slots: Dict[str, Any]) -> str:
    ref = slots.get("uw_reference") or slots.get("reference_number") or slots.get("underwriting_reference")
    if not ref:
        raise PortalActionError("Tell me the medical underwriting reference number (for example UW-…).")
    return str(ref).strip()


def execute_get_underwriting_detail(slots: Dict[str, Any]) -> Dict[str, Any]:
    ref = _uw_reference(slots)
    d = _data(_get(f"/api/medical/underwriting/{ref}", "underwriting-detail"))
    if not d:
        return {"summary": f"No underwriting request found for {ref}."}
    head = (
        f"{ref}: status {d.get('status') or '—'}, case {d.get('caseNumber') or d.get('caseId')}, "
        f"client {d.get('clientName') or '—'}."
    )
    if d.get("remarks"):
        head += f" Remarks: {d['remarks']}"
    iters = d.get("iterations") or []
    if iters:
        head += f" {len(iters)} iteration(s) on file."
    return {"data": d, "summary": head}


def execute_download_underwriting_document(slots: Dict[str, Any]) -> Dict[str, Any]:
    ref = _uw_reference(slots)
    doc_id = slots.get("document_id")
    if doc_id is None or doc_id == "":
        raise PortalActionError("Tell me which document id to download (from the underwriting detail).")
    body = _get(f"/api/medical/underwriting/{ref}/documents/{int(doc_id)}/download", "uw-document-download")
    url = (_data(body) or {}).get("downloadUrl") or (_data(body) or {}).get("download_url")
    if not url:
        raise PortalActionError(body.get("message") or "Document download URL not available.")
    return {"download_url": url, "summary": f"Underwriting document {doc_id} for {ref}:\n{url}"}


def execute_respond_underwriting(slots: Dict[str, Any]) -> Dict[str, Any]:
    import json

    ref = _uw_reference(slots)
    remarks = str(slots.get("remarks") or slots.get("note_text") or slots.get("uw_remarks") or "")
    member_responses = slots.get("member_responses")
    if member_responses is None and slots.get("uw_decision"):
        member_responses = slots["uw_decision"]
    if member_responses is None:
        member_responses = []
    if isinstance(member_responses, dict):
        member_responses = [member_responses]
    c = _creator()
    c.ensure_auth()
    parts: Dict[str, Any] = {
        "remarks": remarks,
        "memberResponses": json.dumps(member_responses),
    }
    file_parts: List[Tuple[str, Tuple[str, Any, str]]] = []
    opened: List[Any] = []
    paths = []
    if isinstance(slots.get("file_paths"), list):
        paths.extend(str(p) for p in slots["file_paths"] if p)
    if slots.get("file_path"):
        paths.append(str(slots["file_path"]))
    member_id = slots.get("member_id")
    for p in paths:
        from pathlib import Path

        path = Path(p)
        if not path.is_file():
            continue
        fh = open(path, "rb")
        opened.append(fh)
        field = f"memberWiseDocuments_{int(member_id)}" if member_id else "memberWiseDocuments_0"
        file_parts.append((field, (path.name, fh, "application/pdf")))
    try:
        resp = c.http.post(
            f"{c.broker_base}/api/medical/underwriting/{ref}/respond",
            data=parts,
            files=file_parts,
            headers=_headers(c, json_body=False),
            timeout=180.0,
        )
        body = _ok(resp, "underwriting-respond")
    finally:
        for fh in opened:
            try:
                fh.close()
            except Exception:
                pass
    return {"response": body, "summary": body.get("message") or f"Response submitted for underwriting {ref}."}


def _upload_staging(
    path: str,
    slots: Dict[str, Any],
    *,
    multiple: bool,
    field: str,
    label: str,
    case_id: Optional[str] = None,
) -> Dict[str, Any]:
    form: Optional[Dict[str, str]] = None
    cid = str(case_id or slots.get("portal_numeric_id") or "").strip()
    if not cid.isdigit():
        # Fall back to letter-prefixed CS tokens (CS-…-B111470-V2 → 111470).
        from app.agents.intake.portal_actions.handlers import _numeric_from_case_token

        cid = str(
            _numeric_from_case_token(str(slots.get("case_ref_or_portal_id") or ""))
            or ""
        ).strip()
    if cid.isdigit():
        # .NET upload-tobs associates the file with the case only when case id is sent.
        form = {"caseID": cid, "caseId": cid, "displayID": cid}
    body = _multipart_upload(path, field, slots, multiple=multiple, form=form)
    names = _data(body)
    if names in (None, "", [], {}):
        msg = str(body.get("message") or "").strip()
        raise PortalActionError(msg or f"The portal rejected the {label} upload.")
    return {
        "file_names": names,
        "case_id": cid or None,
        "summary": body.get("message") or f"Uploaded {label} on case {cid or '?'}: {names}.",
    }


def execute_upload_claim_report(_nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    return _upload_staging(
        "/api/case/upload-claim-report",
        slots,
        multiple=True,
        field="file",
        label="claim report PDF(s)",
        case_id=_nid,
    )


def execute_upload_claim_run_off(_nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    return _upload_staging(
        "/api/case/upload-claim-run-off",
        slots,
        multiple=True,
        field="files",
        label="claim run-off PDF(s)",
        case_id=_nid,
    )


def execute_upload_case_tobs(_nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    """
    Upload TOB PDF(s) and bind them as the case's Current TOB.

    upload-tobs alone stores the blob; the portal Current TOB panel reads tobFileNames /
    currentlyUsedTOBFilePath from the case record — so we follow with case/update.
    """
    from pathlib import Path

    # Prefer human filename over hashed staging name (441b7d…_TOB_-_Cat_A.pdf).
    if not slots.get("original_filename"):
        paths: List[str] = []
        if isinstance(slots.get("file_paths"), list):
            paths.extend(str(p) for p in slots["file_paths"] if p)
        if slots.get("file_path"):
            paths.append(str(slots["file_path"]))
        if paths:
            stem = Path(paths[0]).name
            cleaned = re.sub(r"^[a-f0-9]{16}_", "", stem, flags=re.I)
            slots = {**slots, "original_filename": cleaned or stem}

    uploaded = _upload_staging(
        "/api/case/upload-tobs",
        slots,
        multiple=True,
        field="files",
        label="TOB PDF(s)",
        case_id=_nid,
    )
    names = uploaded.get("file_names")
    if isinstance(names, list):
        name_parts = [str(n).strip() for n in names if str(n).strip()]
    else:
        name_parts = [p.strip() for p in re.split(r"[,;]+", str(names or "")) if p.strip()]
    # One Current TOB entry — never "file.pdf, file.pdf" (portal renders each as A/B).
    seen_names: set = set()
    unique_names: List[str] = []
    for n in name_parts:
        key = n.lower()
        if key in seen_names:
            continue
        seen_names.add(key)
        unique_names.append(n)
    names_str = ", ".join(unique_names)
    if not names_str:
        raise PortalActionError("TOB uploaded but the portal returned no file name to bind as Current TOB.")
    # Prefer a single filename for Current TOB replace (multi-category cases still share one file).
    bind_name = unique_names[0]

    # Bind Current TOB on the case (what the portal UI shows under Current TOB).
    from app.agents.intake.portal_actions.handlers import execute_update_case

    bind_fields: Dict[str, Any] = {"tobFileNames": bind_name}
    cf = slots.get("case_fields") if isinstance(slots.get("case_fields"), dict) else {}
    industry = slots.get("industry") or cf.get("industry") or cf.get("industryID") or cf.get("industry_id")
    if industry:
        bind_fields["industry"] = industry
    bind = execute_update_case(_nid, bind_fields)
    return {
        "file_names": bind_name,
        "case_id": _nid,
        "case_update": bind,
        "summary": (
            f"Uploaded and set Current TOB on case {_nid} to “{bind_name}”. "
            f"{(bind.get('message') if isinstance(bind, dict) else '') or ''}"
        ).strip(),
    }


def execute_upload_other_tobs(_nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    return _upload_staging(
        "/api/case/upload-other-tobs",
        slots,
        multiple=True,
        field="files",
        label="other TOB PDF(s)",
        case_id=_nid,
    )


def execute_preview_compliance(slots: Dict[str, Any]) -> Dict[str, Any]:
    members = slots.get("compliance_preview_members") or slots.get("members") or []
    if not isinstance(members, list) or not members:
        raise PortalActionError(
            "Give me members to preview (compliance_preview_members): name, age, gender, planCategory, planID, premium."
        )
    body = _post("/api/compliance-premium/preview", "compliance-premium/preview", {"members": members})
    data = _data(body) or {}
    lines = []
    if isinstance(data, list):
        for row in data[:20]:
            if isinstance(row, dict):
                lines.append(
                    f"- {row.get('memberName') or row.get('name')}: "
                    f"{'FAIL' if row.get('isCompliant') is False else 'OK'}"
                )
    summary = body.get("message") or "Compliance preview complete."
    if lines:
        summary += "\n" + "\n".join(lines)
    return {"data": data, "summary": summary}


def _case_document_rows(nid: str) -> Tuple[List[Dict[str, Any]], str]:
    """Everything this case has: the files in its Documents tab (kept by Max) and the files the portal holds."""
    rows: List[Dict[str, Any]] = []
    ov = get_case_overview(nid)
    display = str(ov.get("caseNumber") or nid)
    try:
        from sqlalchemy import or_

        from app.agents.db import agent_session
        from app.agents.models import IntakeAttachment, IntakeCase

        with agent_session() as db:
            cases = db.query(IntakeCase).filter(
                or_(IntakeCase.portal_case_id == display, IntakeCase.portal_case_id == str(nid),
                    IntakeCase.case_ref == display)
            ).all()
            for c in cases:
                for a in (db.query(IntakeAttachment).filter(IntakeAttachment.case_id == c.id)
                          .order_by(IntakeAttachment.id).all()):
                    if any(r["name"] == a.filename and r["source"] == "Max" for r in rows):
                        continue  # the same file received twice (e.g. attached to two messages)
                    rows.append({
                        "name": a.filename, "kind": str(getattr(a, "doc_type", "") or "other").replace("_", " "),
                        "source": "Max", "size_bytes": a.size_bytes,
                    })
    except Exception:
        pass
    try:
        case = _data(_get(f"/api/case/get/{nid}", "case/get")) or {}
    except Exception:
        case = {}
    if isinstance(case, dict):
        seen = {str(r["name"]).lower() for r in rows if r.get("name")}
        for label, key in (("TOB", "tobFileNames"), ("Claim report", "claimFileName"),
                           ("Census", "censusListFileName"), ("Census", "censusFileName")):
            raw = case.get(key)
            names = raw if isinstance(raw, list) else str(raw or "").split(",")
            for n in names:
                n = str(n).strip()
                if n and n.lower() not in seen:
                    seen.add(n.lower())
                    rows.append({"name": n, "kind": label, "source": "Broker Portal"})
    return rows, display


def execute_list_case_documents(slots: Dict[str, Any], nid: Optional[str] = None) -> Dict[str, Any]:
    if nid and not (slots.get("keyword") or slots.get("document_keyword")):
        rows, display = _case_document_rows(str(nid))
        if not rows:
            return {"documents": [], "summary": f"There are no documents on {display} yet."}
        lines = [f"- {r['name']} ({r['kind']}, {r['source']})" for r in rows]
        return {
            "documents": rows,
            "summary": f"{len(rows)} document(s) on {display}:\n" + "\n".join(lines),
        }
    payload = {
        "pageNo": int(slots.get("page_no") or 1),
        "pageSize": int(slots.get("page_size") or 100),
        "keyword": str(slots.get("keyword") or slots.get("document_keyword") or ""),
    }
    data = _data(_post("/api/document/gets", "document/gets", payload)) or {}
    items = (data.get("items") if isinstance(data, dict) else data) or []
    if not isinstance(items, list):
        items = []
    lines = []
    for row in items[:25]:
        if isinstance(row, dict):
            lines.append(f"- [{row.get('contentID')}] {row.get('title') or row.get('fileName')}")
    summary = f"{len(items)} document(s) in the broker document library"
    if lines:
        summary += ":\n" + "\n".join(lines)
    elif not items:
        summary = "No documents matched that search."
    return {"documents": items, "summary": summary}


def execute_add_case_document(slots: Dict[str, Any]) -> Dict[str, Any]:
    from pathlib import Path

    title = str(slots.get("document_title") or slots.get("title") or "").strip()
    if not title:
        raise PortalActionError("Give me a document title.")
    raw_cat = slots.get("document_category_id") or slots.get("category_id") or slots.get("document_category") or ""
    try:
        cat_id = int(raw_cat or 0)
    except (TypeError, ValueError):
        cat_id = 0
    if cat_id <= 0:
        # Accept the category NAME the user gave (as shown on the portal's Documents screen).
        cats = execute_list_document_types().get("types") or []
        names = [(str(r.get("title") or r.get("name") or ""), r.get("id") or r.get("documentCategoryID")) for r in cats if isinstance(r, dict)]
        want = str(raw_cat or "").strip().lower()
        hits = [(n, i) for n, i in names if want and n.lower() == want] or [
            (n, i) for n, i in names if want and (want in n.lower() or n.lower() in want)
        ]
        if len(hits) == 1:
            cat_id = int(hits[0][1])
        else:
            shown = ", ".join(n for n, _ in (hits or names)[:25])
            from app.agents.intake import choices as _choices

            q = ("Which document category?" if not want else
                 f"“{raw_cat}” {'matches several document categories' if hits else 'is not a document category'}. Which one?")
            _choices.offer(q, "document_category", [
                _choices.item(str(i), n, reply=f"Document category: {n} (ID {i})") for n, i in (hits or names)
            ], typeahead=not hits and len(names) > 8)
            raise PortalActionError(
                ("Which document category? " if not want else f"“{raw_cat}” {'matches several' if hits else 'is not a'} "
                 "document category. ") + f"The portal's categories are: {shown}."
            )
    paths: List[str] = []
    if isinstance(slots.get("file_paths"), list):
        paths.extend(str(p) for p in slots["file_paths"] if p)
    if slots.get("file_path"):
        paths.append(str(slots["file_path"]))
    if not paths:
        raise PortalActionError("Attach the document file and try again.")
    p = Path(paths[0])
    blob_path = _portal_blob_upload(str(p), cat_id)
    payload = {
        "title": title,
        "categoryID": cat_id,
        "networkID": slots.get("network_id"),
        "files": [{"fileName": p.name, "filePath": blob_path}],
    }
    body = _post("/api/document/add", "document/add", payload)
    return {"response": body, "summary": body.get("message") or f"Document “{title}” added."}


def execute_archive_case_document(slots: Dict[str, Any]) -> Dict[str, Any]:
    doc_id = slots.get("document_id")
    if doc_id is None or doc_id == "":
        raise PortalActionError("Tell me which document id to archive.")
    body = _post(f"/api/document/archive/{int(doc_id)}", "document/archive", None)
    return {"response": body, "summary": body.get("message") or f"Document {doc_id} archived."}


def execute_list_payments(nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    ov = get_case_overview(nid)
    keyword = str(slots.get("keyword") or ov.get("caseNumber") or "")
    payload = {
        "pageNo": int(slots.get("page_no") or 1),
        "pageSize": int(slots.get("page_size") or 50),
        "keyword": keyword,
        "isInstallmentOrder": bool(slots.get("is_installment_order")),
        "isPaidOrder": bool(slots.get("is_paid_order")),
    }
    body = _post("/api/payment/list", "payment/list", payload)
    data = _data(body) or {}
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list):
        items = []
    lines = []
    for row in items[:20]:
        if isinstance(row, dict):
            lines.append(
                f"- {row.get('orderRef') or row.get('reference') or row.get('id')}: "
                f"{row.get('statusName') or row.get('status') or '—'} "
                f"{row.get('amountText') or row.get('amount') or ''}"
            )
    summary = f"Payments{f' matching “{keyword}”' if keyword else ''} ({len(items)}):"
    summary += ("\n" + "\n".join(lines)) if lines else "\nNo payment rows returned."
    return {"payments": items, "summary": summary}


def execute_get_members_by_category(nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    cat = _require_plan_category(slots)
    view = str(slots.get("view_type") or "detail").lower().replace("-", "_")
    if view in ("ratesheet", "rate_sheet", "ratesheetview"):
        path = f"/api/case/get-members-ratesheetview-by-category/{nid}/{cat}"
        label = "rate sheet view"
    elif view in ("simple", "list", "by_category"):
        path = f"/api/case/get-members-by-category/{nid}/{cat}"
        label = "member list"
    else:
        path = f"/api/case/get-members-detailview-by-category/{nid}/{cat}"
        label = "detail view"
    rows = _data(_get(path, "members-by-category")) or []
    if isinstance(rows, dict):
        members = rows.get("members") or rows.get("items") or []
    else:
        members = rows if isinstance(rows, list) else []
    lines = []
    for m in members[:30] if isinstance(members, list) else []:
        if isinstance(m, dict):
            lines.append(f"- {m.get('name') or m.get('memberName')}: premium {m.get('premium') or m.get('discountedPremium') or '—'}")
    summary = f"Category {cat} ({label}), {len(members) if isinstance(members, list) else 0} member(s)."
    if lines:
        summary += "\n" + "\n".join(lines)
    return {"members": members, "summary": summary}


def execute_list_product_change_plans(nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    try:
        pid = int(slots.get("product_id"))
    except (TypeError, ValueError):
        raise PortalActionError("Give me the product_id to preview plans for.") from None
    params: Dict[str, Any] = {}
    if slots.get("network_id") is not None:
        params["networkID"] = int(slots["network_id"])
    if slots.get("policy_start_date"):
        params["policyStartDate"] = slots["policy_start_date"]
    if slots.get("target_group_id") is not None:
        params["targetGroupID"] = int(slots["target_group_id"])
    data = _data(_get(f"/api/case/product-change-plans/{nid}/{pid}", "product-change-plans", params=params)) or {}
    plans = data.get("plans") or data.get("items") or (data if isinstance(data, list) else [])
    if not isinstance(plans, list):
        plans = []
    lines = [f"- {p.get('planName') or p.get('name')} (id {p.get('planID') or p.get('id')})" for p in plans[:25] if isinstance(p, dict)]
    summary = f"Product {pid}: {len(plans)} assignable plan(s) on this case."
    if lines:
        summary += "\n" + "\n".join(lines)
    return {"plans": plans, "summary": summary}


def execute_list_document_types() -> Dict[str, Any]:
    data = _data(_get("/api/document/document-types", "document-types")) or {}
    cats = data if isinstance(data, list) else (
        data.get("categoryList") or data.get("categories") or data.get("items") or []
    )
    lines = []
    for row in cats if isinstance(cats, list) else []:
        if isinstance(row, dict):
            lines.append(
                f"- {row.get('title') or row.get('name')} "
                f"(id {row.get('id') or row.get('documentCategoryID')})"
            )
    return {
        "types": cats,
        "summary": ("Document categories:\n" + "\n".join(lines[:40])) if lines else "No document categories returned.",
    }


def execute_list_all_underwriting(slots: Dict[str, Any]) -> Dict[str, Any]:
    params: Dict[str, Any] = {}
    if slots.get("status"):
        params["Status"] = slots["status"]
    if slots.get("case_type") or slots.get("uw_case_type"):
        params["CaseType"] = slots.get("case_type") or slots.get("uw_case_type")
    if slots.get("keyword") or slots.get("search"):
        params["Search"] = slots.get("keyword") or slots.get("search")
    if slots.get("page_no"):
        params["PageNo"] = int(slots["page_no"])
    if slots.get("page_size"):
        params["PageSize"] = int(slots["page_size"])
    body = _get("/api/medical/underwriting-list-all", "underwriting-list-all", params=params or None)
    data = _data(body) or {}
    rows = data if isinstance(data, list) else (data.get("items") or data.get("rows") or [])
    lines = []
    for r in rows[:20] if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        lines.append(
            f"- {r.get('referenceNumber') or r.get('reference')}: "
            f"{r.get('caseNumber') or r.get('caseId')} · {r.get('status') or '—'} · "
            f"{r.get('clientName') or ''}".strip()
        )
    summary = f"Underwriting queue: {len(rows) if isinstance(rows, list) else 0} row(s)."
    if lines:
        summary += "\n" + "\n".join(lines)
    return {"rows": rows, "summary": summary}


def execute_list_case_tobs(nid: str) -> Dict[str, Any]:
    # /api/case/get-tobs is disabled in the .NET backend; the live route is tob/get-tob-case/{caseID}/{isRenewal}.
    data = _data(_get(f"/api/tob/get-tob-case/{nid}/false", "tob/get-tob-case")) or []
    if isinstance(data, dict) and not (data.get("files") or data.get("items")):
        data = _data(_get(f"/api/tob/get-tob-case/{nid}/true", "tob/get-tob-case")) or data
    rows = data if isinstance(data, list) else (data.get("files") or data.get("items") or [])
    lines = []
    for t in rows[:25] if isinstance(rows, list) else []:
        if isinstance(t, dict):
            name = t.get("name") or t.get("fileName") or "TOB"
            if t.get("category"):
                name = f"{name} (category {'ABCDEFGH'[int(t['category']) - 1] if str(t['category']).isdigit() and 0 < int(t['category']) < 9 else t['category']})"
            url = t.get("url") or t.get("fileUrl") or ""
            lines.append(f"- {name}" + (f"\n  {url}" if url else ""))
    return {
        "tobs": rows,
        "summary": ("TOBs on this case:\n" + "\n".join(lines)) if lines else "No TOB files listed on this case.",
    }


def execute_get_tob_benefits_cache(nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    cat = slots.get("plan_category_id") or slots.get("category") or slots.get("category_letter")
    if cat is None or cat == "":
        raise PortalActionError("Tell me which category (A/B/… or id) for the TOB benefits cache.")
    # Portal cache key is often a letter; accept id → letter
    try:
        cid = int(cat)
        from app.agents.intake.portal_actions.handlers import category_label

        cat_key = category_label(cid)
    except (TypeError, ValueError):
        cat_key = str(cat).strip().upper()
    data = _data(_get(f"/api/case/tob-benefits-cache/{nid}/{cat_key}", "tob-benefits-cache")) or {}
    cached = bool(data.get("isCached"))
    summary = f"TOB benefits cache for category {cat_key}: {'hit' if cached else 'empty'}."
    if cached and data.get("benefitsJson"):
        summary += " Benefits JSON is available (use save_tob_benefits_cache to refresh)."
    return {"cache": data, "summary": summary}


def execute_save_tob_benefits_cache(nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    cat = slots.get("plan_category_id") or slots.get("category") or slots.get("category_letter")
    benefits = slots.get("benefits_json") or slots.get("tob_benefits") or slots.get("benefits")
    if cat is None or cat == "":
        raise PortalActionError("Tell me which category for the TOB benefits cache.")
    if benefits is None:
        raise PortalActionError("Provide benefits_json (object or JSON string) to cache.")
    try:
        cid = int(cat)
        from app.agents.intake.portal_actions.handlers import category_label

        cat_key = category_label(cid)
    except (TypeError, ValueError):
        cat_key = str(cat).strip().upper()
    import json

    payload = {
        "caseID": int(nid),
        "category": cat_key,
        "benefitsJson": benefits if isinstance(benefits, str) else json.dumps(benefits),
        "currentTobFilePath": slots.get("current_tob_file_path") or "",
        "otherTobFilePath": slots.get("other_tob_file_path") or "",
    }
    body = _post("/api/case/tob-benefits-cache/save", "tob-benefits-cache/save", payload)
    return {"response": body, "summary": body.get("message") or f"Saved TOB benefits cache for category {cat_key}."}


def execute_get_member_plan_benefits(nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    plan_id = slots.get("plan_id")
    dob = slots.get("date_of_birth") or slots.get("dob")
    gender_id = slots.get("gender_id")
    if plan_id is None or not dob or gender_id is None:
        raise PortalActionError(
            "I need plan_id, date_of_birth (DOB), and gender_id to look up plan benefits for a member."
        )
    params: Dict[str, Any] = {
        "caseID": int(nid),
        "planID": int(plan_id),
        "dateOfBirth": dob,
        "genderID": int(gender_id),
    }
    if slots.get("plan_category_id") is not None:
        params["planLevel"] = int(slots["plan_category_id"])
    data = _data(_get("/api/case-member/plan-benefits", "plan-benefits", params=params)) or {}
    return {
        "benefits": data,
        "summary": f"Plan benefits loaded for plan {plan_id} (DOB {dob}).",
    }


def execute_get_offer_letter(nid: str) -> Dict[str, Any]:
    from app.integrations.broker_offer_letter import fetch_existing_offer_letter, generate_and_store_offer_letter

    try:
        existing = fetch_existing_offer_letter(nid)
        url = existing.get("file_url") or ""
        name = existing.get("filename") or "offer letter"
        return {
            "offer_letter": existing,
            "summary": f"Offer letter ready: {name}" + (f"\n{url}" if url else ""),
        }
    except Exception:
        result = generate_and_store_offer_letter(nid, prefer_existing=True)
        url = (result or {}).get("file_url") or ""
        return {
            "offer_letter": result,
            "summary": (result or {}).get("message")
            or ("Offer letter generated." + (f"\n{url}" if url else "")),
        }


def execute_calculate_matching_premium(nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    info = _data(_get(f"/api/case/matching-premium/{nid}", "matching-premium")) or {}
    form: Dict[str, Any] = {
        "caseID": int(nid),
        "maxHealthPercentage": info.get("maxHealthPercentage"),
        "brokerPercentage": info.get("brokerPercentage"),
        "tpaPercentage": info.get("tpaPercentage"),
        "dicPercentage": info.get("dicPercentage"),
        "plans": slots.get("matching_plans") or [],
    }
    if slots.get("matching_premium") is not None:
        form["matchingPremium"] = slots.get("matching_premium")
    calc = _data(_post("/api/case/calculate-matching-premium", "calculate-matching-premium", form)) or {}
    cats = calc.get("categories") or []
    lines = [
        f"- {c.get('name') or c.get('planName')}: matching {c.get('matchingPremium') or c.get('netPremium')}"
        for c in cats
        if isinstance(c, dict)
    ]
    head = f"Calculated matching premium {calc.get('matchingPremium') or calc.get('netPremium') or '—'}."
    return {"data": calc, "summary": head + ("\n" + "\n".join(lines) if lines else "")}


# ---------------------------------------------------------------------------------------------
# generic summary (for older handlers that return raw portal JSON)
# ---------------------------------------------------------------------------------------------
def _humanize(key: str) -> str:
    s = re.sub(r"(?<!^)(?=[A-Z])", " ", str(key)).replace("_", " ").strip()
    return s[:1].upper() + s[1:]


def _scalars(d: Dict[str, Any], limit: int = 14) -> List[str]:
    out = []
    for k, v in d.items():
        if v in (None, "", [], {}) or isinstance(v, (list, dict)):
            continue
        if re.search(r"(url|path|html|token|password|sig)", str(k), re.I):
            continue
        out.append(f"- {_humanize(k)}: {v}")
        if len(out) >= limit:
            break
    return out


def format_result(action_id: str, result: Any) -> str:
    """Human-readable reply for any action result (never raw JSON)."""
    if not isinstance(result, dict):
        return str(result) if result else "Done."
    if result.get("summary"):
        return str(result["summary"])
    if action_id == "assign_variations" and result.get("assigned"):
        added = [str(v.get("label") or v.get("description") or v.get("variationID")) for v in (result.get("assigned") or [])]
        kept_n = len(result.get("kept") or [])
        total_n = len(result.get("all_variations") or [])
        head = "Assigned " + ", ".join(added) + "."
        if kept_n:
            head += f" Kept {kept_n} variation(s) already on the case ({total_n} in total now)."
        return head
    body = result.get("response") if isinstance(result.get("response"), dict) else result
    msg = (body.get("message") or "").strip() if isinstance(body, dict) else ""
    data = body.get("data") if isinstance(body, dict) else None
    lines: List[str] = []
    if isinstance(data, list):
        for item in data[:15]:
            if isinstance(item, dict):
                bits = _scalars(item, 4)
                lines.append("• " + "; ".join(b[2:] for b in bits) if bits else "•")
            else:
                lines.append(f"• {item}")
        if len(data) > 15:
            lines.append(f"… and {len(data) - 15} more")
    elif isinstance(data, dict):
        lines = _scalars(data)
    elif data not in (None, ""):
        lines = [str(data)]
    head = msg or ("Done." if not lines else "")
    return (head + ("\n" if head and lines else "") + "\n".join(lines)).strip() or "Done."


# ---------------------------------------------------------------------------------------------
# dispatch hook
# ---------------------------------------------------------------------------------------------
def dispatch_extended(action_id: str, nid: str, slots: Dict[str, Any]) -> Any:
    names = _as_name_list(slots.get("member_names"))
    table: Dict[str, Callable[[], Dict[str, Any]]] = {
        "get_case_versions": lambda: execute_get_case_versions(nid),
        "get_case_summary": lambda: execute_get_case_summary(nid),
        "get_census": lambda: execute_get_census(nid),
        "get_rate_sheet": lambda: execute_get_rate_sheet_file(nid),
        "get_detail_rate_sheet": lambda: execute_get_detail_rate_sheet(nid),
        "get_renewal_offer": lambda: execute_get_renewal_offer(nid),
        "get_case_activity": lambda: execute_get_case_activity(
            nid,
            topic=slots.get("activity_topic") or slots.get("topic"),
            query=slots.get("activity_query") or slots.get("query"),
            limit=int(slots.get("limit") or 15),
        ),
        "get_matching_premium": lambda: execute_get_matching_premium(nid),
        "compare_tob": lambda: execute_compare_tob(nid),
        "get_underwriting_summary": lambda: execute_get_underwriting_summary(nid),
        "list_brokers": lambda: execute_list_brokers(nid),
        "mark_as_lost": lambda: execute_mark_as_lost(nid, slots.get("lost_reason")),
        "delete_case": lambda: execute_delete_case(nid),
        "apply_discount": lambda: execute_apply_discount(nid, slots.get("discount"), slots.get("plan_category_id")),
        "apply_raise": lambda: execute_apply_raise(nid, slots.get("raise"), slots.get("plan_category_id")),
        "add_case_note": lambda: execute_add_case_note(nid, str(slots.get("note_text") or ""), slots),
        "upload_case_note_attachment": lambda: execute_upload_case_note_attachment(slots),
        "list_case_notes": lambda: execute_list_case_notes(nid),
        "delete_case_note": lambda: execute_delete_case_note(nid, slots.get("note_id")),
        "add_member_category": lambda: execute_add_member_category(nid),
        "assign_plan_to_category": lambda: execute_assign_plan_to_category(nid, slots.get("plan_id"), slots.get("plan_category_id")),
        "change_member_category": lambda: execute_change_member_category(
            nid, names, _require_plan_category(slots)
        ),
        "delete_members": lambda: execute_delete_members(nid, names),
        "update_product": lambda: execute_update_product(nid, slots.get("product_id"), slots.get("plan_assignments")),
        "change_currency": lambda: execute_change_currency(nid, slots.get("currency_id")),
        "set_case_status": lambda: execute_set_case_status(nid, slots.get("status")),
        "assign_broker_agent": lambda: execute_assign_broker_agent(nid, str(slots.get("broker_name") or ""), slots.get("agent_name")),
        "confirm_case": lambda: execute_confirm_case(nid, slots.get("note_text"), slots.get("documents")),
        "apply_matching_premium": lambda: execute_apply_matching_premium(nid, slots.get("matching_premium")),
        "renewal": lambda: execute_renewal(nid, slots),
        "add_member": lambda: execute_add_member(nid, slots.get("member") or {}),
        "update_member": lambda: execute_update_member(nid, slots.get("member") or {}),
        "get_compliance_issues": lambda: execute_get_compliance_issues(
            nid, slots.get("include_resolved")
        ),
        "fix_compliance": lambda: execute_fix_compliance(nid),
        "get_offer_readiness": lambda: execute_get_offer_readiness(nid),
        "get_tob": lambda: execute_get_tob(nid, slots.get("is_renewal")),
        "apply_female_premium_floor": lambda: execute_apply_female_premium_floor(nid),
        "delete_member_category": lambda: execute_delete_member_category(nid, slots.get("plan_category_id")),
        "edit_tob": lambda: execute_edit_tob(nid, slots.get("plan_category_id")),
        "save_tob": lambda: execute_save_tob(nid, slots),
        "get_underwriting_detail": lambda: execute_get_underwriting_detail(slots),
        "download_underwriting_document": lambda: execute_download_underwriting_document(slots),
        "respond_underwriting": lambda: execute_respond_underwriting(slots),
        "upload_claim_report": lambda: execute_upload_claim_report(nid, slots),
        "upload_claim_run_off": lambda: execute_upload_claim_run_off(nid, slots),
        "upload_case_tobs": lambda: execute_upload_case_tobs(nid, slots),
        "upload_other_tobs": lambda: execute_upload_other_tobs(nid, slots),
        "preview_compliance": lambda: execute_preview_compliance(slots),
        "list_case_documents": lambda: execute_list_case_documents(slots, nid),
        "add_case_document": lambda: execute_add_case_document(slots),
        "archive_case_document": lambda: execute_archive_case_document(slots),
        "list_payments": lambda: execute_list_payments(nid, slots),
        "get_members_by_category": lambda: execute_get_members_by_category(nid, slots),
        "list_product_change_plans": lambda: execute_list_product_change_plans(nid, slots),
        "calculate_matching_premium": lambda: execute_calculate_matching_premium(nid, slots),
        "list_document_types": lambda: execute_list_document_types(),
        "list_all_underwriting": lambda: execute_list_all_underwriting(slots),
        "list_case_tobs": lambda: execute_list_case_tobs(nid),
        "get_tob_benefits_cache": lambda: execute_get_tob_benefits_cache(nid, slots),
        "save_tob_benefits_cache": lambda: execute_save_tob_benefits_cache(nid, slots),
        "get_member_plan_benefits": lambda: execute_get_member_plan_benefits(nid, slots),
        "get_offer_letter": lambda: execute_get_offer_letter(nid),
        # Parity gaps
        "list_plan_variations": lambda: _parity().execute_list_plan_variations(
            nid, _as_name_list(slots.get("member_names")) or None, slots.get("plan_category_id")
        ),
        "compare_versions": lambda: _parity().execute_compare_versions_smart(nid, slots),
        "create_portal_task": lambda: _parity().execute_create_portal_task(nid, slots),
        "list_portal_tasks": lambda: _parity().execute_list_portal_tasks(nid, slots),
        "confirm_maf": lambda: _parity().execute_confirm_maf_action(
            str(slots.get("case_ref_or_portal_id") or slots.get("case_ref") or nid), slots
        ),
        "send_maf_link": lambda: _parity().execute_send_maf_link_action(
            str(slots.get("case_ref_or_portal_id") or slots.get("case_ref") or nid), slots
        ),
        "remap_tob": lambda: _parity().execute_remap_tob(nid, slots),
        "patch_tob_text": lambda: _parity().execute_patch_tob_text(nid, slots),
        "edit_tob_nl": lambda: _parity().execute_edit_tob_nl(nid, slots),
        "bulk_portal_action": lambda: {"summary": "bulk_portal_action is handled by the Ask Max / email bulk runner."},
    }
    fn = table.get(action_id)
    if fn is None:
        return NOT_HANDLED
    return fn()


def _parity():
    from app.agents.intake.portal_actions import handlers_parity

    return handlers_parity


# ---------------------------------------------------------------------------------------------
# pre-validation (read-only) so a new version is never created for an edit that can't succeed
# ---------------------------------------------------------------------------------------------
def _prevalidate_case_fields(nid: str, slots: Dict[str, Any]) -> None:
    """A policy start date / network / product change is re-checked by the portal against the plans on sale
    (POST /api/case/update: "There is no plan available under selected product line"). Ask the same question first
    (GET /api/case/product-change-plans) so a date with no plans never clones a version that cannot be edited."""
    from app.agents.intake.portal_actions.handlers import (
        _creator, _headers, _normalize_case_fields, _portal_date,
    )

    fields = slots.get("case_fields")
    updates = _normalize_case_fields(fields) if isinstance(fields, dict) else {}
    if not any(k in updates for k in ("policyEffectiveDate", "networkID", "productID", "targetGroupID")):
        return
    creator = _creator()
    creator.ensure_auth()
    cur = creator.http.get(f"{creator.broker_base}/api/case/get/{nid}", headers=_headers(creator))
    try:
        data = (cur.json() or {}).get("data") or {}
    except Exception:
        return
    product = updates.get("productID") or data.get("productID")
    if not product:
        return
    params = {
        "networkID": updates.get("networkID") or data.get("networkID"),
        "targetGroupID": updates.get("targetGroupID") or data.get("targetGroupID"),
    }
    when = updates.get("policyEffectiveDate") or data.get("policyEffectiveDate")
    dated = _portal_date(when) if when else None
    if dated:
        params["policyStartDate"] = str(dated)[:10]
    resp = creator.http.get(
        f"{creator.broker_base}/api/case/product-change-plans/{nid}/{product}",
        params={k: v for k, v in params.items() if v not in (None, "")},
        headers=_headers(creator),
    )
    try:
        body = resp.json() or {}
    except Exception:
        return
    if body.get("isSuccess") is False and "no plan available" in str(body.get("message") or "").lower():
        when_txt = f" starting {str(dated)[:10]}" if dated else ""
        raise PortalActionError(
            f"The Broker Portal has no plans on sale for this product, network and policy holder type{when_txt}, so "
            "it won't accept that change. I haven't changed anything and no new version was created. "
            "Try a different policy start date (or ask your administrator to load the plans for that period)."
        )


def prevalidate_edit(action_id: str, nid: str, slots: Dict[str, Any]) -> None:
    from app.agents.intake.portal_actions.portal_rules import (
        assert_delete_members_rules,
        assert_member_write_rules,
        assert_variation_assign_rules,
        loading_values_ok,
    )

    names = _as_name_list(slots.get("member_names"))
    if action_id == "update_case":
        _prevalidate_case_fields(nid, slots)
        return
    if action_id in ("assign_variations", "remove_variations"):
        ov = get_case_overview(nid)
        member_ids, plan_id, cat = pick_members_and_plan(ov, names or None, slots.get("plan_category_id"))
        wanted = _as_name_list(slots.get("variation_names"))
        if not wanted:
            raise PortalActionError("Tell me which variation(s) to " + ("add." if action_id == "assign_variations" else "remove."))
        catalog = get_plan_variations(int(nid), plan_id, cat, member_ids)
        removing = action_id == "remove_variations"
        if removing:
            from app.agents.intake.portal_actions.handlers import mark_assigned

            catalog = mark_assigned(catalog, str(nid), member_ids, int(plan_id), int(cat))
        matched, unmatched = match_variations_by_name(
            catalog, wanted, prefer_selected=removing, ask_on_choice=not removing
        )
        if unmatched:
            from app.agents.intake.portal_actions.handlers import (
                _variation_category, _variation_name, _variation_title, offer_closest_variations,
            )

            offer_closest_variations(catalog, unmatched, removing=removing)
            rows = [r for r in catalog if isinstance(r, dict)]
            if removing:
                have = [f"{_variation_name(r) or _variation_category(r)}: {_variation_title(r)}".strip(": ")
                        for r in rows if r.get("isSelected") is True]
                hint = ("Assigned now: " + "; ".join(have)) if have else "Nothing is assigned in this category."
            else:
                cats = list(dict.fromkeys(_variation_category(r) for r in rows if _variation_category(r)))
                hint = "Available on this plan: " + ", ".join(cats[:40])
            raise PortalActionError(
                "I couldn't find " + ", ".join(f"“{u}”" for u in unmatched)
                + (" among the variations assigned to this category" if removing else " on this plan")
                + ". " + hint + ". I haven't changed anything."
            )
        if action_id == "assign_variations":
            assert_variation_assign_rules(
                ov,
                member_ids,
                variation_names=wanted,
                matched_rows=matched,
            )
        return
    if action_id == "update_loading":
        loading = slots.get("loading")
        if not isinstance(loading, dict):
            raise PortalActionError("Give me the loading percentages (MaxHealth, Broker, TPA, DIC).")
        loading_values_ok(loading)
        for key in ("maxMedical", "broker", "tpa", "dic"):
            try:
                v = float(loading.get(key))
            except (TypeError, ValueError):
                raise PortalActionError(f"loading.{key} must be a number between 0 and 100.") from None
            if v < 0 or v > 100:
                raise PortalActionError(f"loading.{key} must be between 0 and 100.")
        return
    if action_id == "add_member":
        assert_member_write_rules(slots.get("member") or slots, updating=False)
        return
    if action_id in ("delete_members", "change_member_category", "update_member") and (names or action_id == "update_member"):
        ov = get_case_overview(nid)
        if action_id == "update_member":
            m = slots.get("member") or {}
            who = m.get("match_name") or m.get("current_name") or m.get("name") or m.get("full_name")
            if not _find_by_name(_overview_members(ov), who or "", ("name",)):
                from app.agents.intake.portal_actions.handlers import member_names_hint

                raise PortalActionError(
                    f"I couldn't find a member called “{who}” on this case. {member_names_hint(_overview_members(ov))} "
                    "I haven't changed anything."
                )
            assert_member_write_rules(m, updating=True)
        elif action_id == "delete_members":
            member_ids, _p, _c = pick_members_and_plan(ov, names, None, across_categories=True)
            assert_delete_members_rules(ov, member_ids)
        else:
            pick_members_and_plan(ov, names, slots.get("plan_category_id"), across_categories=True)
        return
    if action_id in ("apply_discount", "apply_raise"):
        _pct_args(slots.get("discount" if action_id == "apply_discount" else "raise"))
    if action_id == "save_tob":
        _require_plan_category(slots)
        raw = slots.get("tob_payload") or slots.get("tob_content")
        if isinstance(raw, dict) and not (raw.get("content") or raw.get("Content")):
            if not isinstance(raw, str):
                raise PortalActionError("tob_payload must include content (HTML) to save.")
        elif not raw:
            raise PortalActionError("Give me the TOB HTML/content in tob_payload.")
