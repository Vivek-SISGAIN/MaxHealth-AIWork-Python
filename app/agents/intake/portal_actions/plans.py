"""Plans library: dedicated tools so Max finds and edits plans exactly the way the portal's Plans screen does.

The portal saves a plan's variations, benefits and prices as one complete list. Anything left out of that list
is deleted (variations, benefits) or archived (prices). So every change here starts from the live list and
changes only what was asked; the model never builds these payloads itself.

Writes are not sent from here: each returns a proposal (endpoint, body, preview lines, and the body that puts
things back) that max_agent stages for the user's confirmation and records for undo.
"""
from __future__ import annotations

import contextvars
import difflib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.agents.intake.portal_actions.portal_api import call

SLOW_TIMEOUT = 900.0  # the portal's variation editor query takes 6-8 minutes per plan on UAT
WAIT_IN_CHAT = float(os.environ.get("PLANS_WAIT_IN_CHAT") or 60.0)  # how long one chat turn waits for that load before telling the user to come back
VARIATIONS_TTL = 1800.0

REGULATOR = {1: "DHA", 2: "DOH"}
ACCESS = {0: "Public", 1: "Private", 2: "Premium broker"}
TARGET = {
    -1: "Undefined", 0: "Large group", 1: "Individual", 2: "Both", 3: "Small group", 4: "Micro group",
    5: "Corporate", 6: "Large group MGN", 7: "Micro group MGN",
}


class PlanError(Exception):
    """A problem the user has to resolve (ambiguous name, missing value, portal refusal)."""


# ---------------------------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------------------------
log = logging.getLogger(__name__)
_cache: Dict[str, Tuple[float, Any]] = {}
_inflight: Dict[str, threading.Event] = {}
_lock = threading.Lock()


def _cached(key: str, ttl: float, fn: Callable[[], Any]) -> Any:
    """Cached read; a second caller for the same key waits for the first fetch instead of starting another."""
    while True:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        with _lock:
            ev = _inflight.get(key)
            mine = ev is None
            if mine:
                ev = _inflight[key] = threading.Event()
        if not mine:
            ev.wait(SLOW_TIMEOUT + 30)
            if key in _cache:
                continue
        try:
            value = fn()
            _cache[key] = (time.time(), value)
            return value
        finally:
            if mine:
                with _lock:
                    _inflight.pop(key, None)
                ev.set()


# The variation editor list is cached on disk so every process shares it: both API workers and the email
# worker mount /app/intake-files. A ".loading" marker stops two processes from asking the portal at once.
_DISK = os.environ.get("PLANS_CACHE_DIR") or "/app/intake-files/.cache/plans"


def _vpath(plan_id: int, ext: str = "json") -> str:
    return os.path.join(_DISK, f"variations_{int(plan_id)}.{ext}")


def _read_disk(plan_id: int) -> Optional[Tuple[float, List[Dict[str, Any]]]]:
    path = _vpath(plan_id)
    try:
        mtime = os.path.getmtime(path)
        if time.time() - mtime >= VARIATIONS_TTL:
            return None
        with open(path, encoding="utf-8") as fh:
            return mtime, json.load(fh)
    except (OSError, ValueError):
        return None


def _write_disk(plan_id: int, items: List[Dict[str, Any]]) -> None:
    os.makedirs(_DISK, exist_ok=True)
    tmp = _vpath(plan_id, f"tmp{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(items, fh, ensure_ascii=False)
    os.replace(tmp, _vpath(plan_id))


def _loading(plan_id: int) -> bool:
    try:
        return time.time() - os.path.getmtime(_vpath(plan_id, "loading")) < SLOW_TIMEOUT + 60
    except OSError:
        return False


def prefetch(plan_id: int) -> None:
    """Start loading a plan's variations in the background (the portal takes minutes for that tab)."""
    if _read_disk(plan_id) or _loading(plan_id):
        return
    os.makedirs(_DISK, exist_ok=True)
    try:
        fd = os.open(_vpath(plan_id, "loading"), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        os.utime(_vpath(plan_id, "loading"))  # stale marker from a dead process: take it over
    for stale in (_vpath(plan_id, "failed"),):
        try:
            os.remove(stale)
        except OSError:
            pass

    def run() -> None:
        try:
            _write_disk(plan_id, _load_variations(plan_id))
        except Exception as exc:
            with open(_vpath(plan_id, "failed"), "w", encoding="utf-8") as fh:
                fh.write(str(exc)[:300])
            log.warning("plans: loading variations for plan %s failed: %s", plan_id, exc)
        finally:
            try:
                os.remove(_vpath(plan_id, "loading"))
            except OSError:
                pass

    # The thread acts as the same signed-in user (a bare thread has no acting user and would use service creds).
    ctx = contextvars.copy_context()
    threading.Thread(target=ctx.run, args=(run,), name=f"plan-variations-{plan_id}", daemon=True).start()


def after_save(endpoint_id: str, path_params: Optional[Dict[str, Any]], body: Any) -> None:
    """Keep the caches true after Max saved a plan change on the portal."""
    plan_id = (path_params or {}).get("planID") or (body.get("planID") if isinstance(body, dict) else None)
    if endpoint_id == "plan.update_plan_variations" and plan_id and isinstance(body, list):
        hit = _read_disk(int(plan_id))
        if hit:
            saved = {int(b["variationID"]): b for b in body}
            items = []
            for v in hit[1]:
                b = saved.get(int(v["variationID"]))
                if b:
                    items.append({**v, **{k: b[k] for k in ("premium", "description", "isPercentage", "isReduction", "isCovered")}, "isSelected": True})
                else:
                    items.append({**v, "isSelected": False, "premium": 0, "isPercentage": False, "isReduction": False})
            _write_disk(int(plan_id), items)
    elif endpoint_id in ("plan.clone_plan", "plan.update_toblayouts"):
        invalidate(None)
    invalidate(int(plan_id) if plan_id else None)


def invalidate(plan_id: Optional[int] = None) -> None:
    """Forget cached reads after a change (all plans when plan_id is None). The disk copy of a plan's
    variations is kept: after_save() updates it, and nothing else changes it."""
    for key in list(_cache):
        if plan_id is None or key == "plans" or key.endswith(f":{plan_id}"):
            _cache.pop(key, None)


def _data(endpoint_id: str, plan_id: Optional[int] = None, *, body: Any = None, timeout: float = 120.0) -> Any:
    out = call(
        endpoint_id,
        path_params={"planID": plan_id} if plan_id is not None else None,
        body=body,
        raw=True,
        timeout=timeout,
    )
    if not out.get("ok"):
        raise PlanError(f"The portal did not return it: {out.get('message')}")
    return out.get("data")


def all_plans() -> List[Dict[str, Any]]:
    def load() -> List[Dict[str, Any]]:
        data = _data("plan.gets", body={})
        items = data.get("items") if isinstance(data, dict) else data
        if isinstance(items, dict):
            items = items.get("items")
        return list(items or [])

    return _cached("plans", 300, load)


def _row(p: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "plan_id": p.get("id"),
        "name": (p.get("name") or "").strip(),
        "network": p.get("networkName"),
        "regulator": REGULATOR.get(p.get("planCategoryID"), p.get("category")),
        "access": p.get("planAccessCategory") or ACCESS.get(p.get("accessCategoryID")),
        "target_group": TARGET.get(p.get("targetGroupID")),
        "year": p.get("planYear"),
        "status": "archived" if p.get("isArchived") else "active",
        "last_updated": p.get("lastUpdatedOn"),
    }


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").lower()).strip()


def _words(text: Any) -> List[str]:
    return [w for w in re.split(r"[^a-z0-9]+", _norm(text)) if w]


def find(
    query: str = "",
    *,
    network: Optional[str] = None,
    year: Optional[int] = None,
    status: str = "active",
    regulator: Optional[str] = None,
    limit: int = 25,
) -> Dict[str, Any]:
    status = (status or "active").lower()
    rows = [_row(p) for p in all_plans()]
    if status in ("active", "archived"):
        rows = [r for r in rows if r["status"] == status]
    if network:
        rows = [r for r in rows if _norm(network) in _norm(r["network"])]
    if year:
        rows = [r for r in rows if str(r["year"]) == str(year)]
    if regulator:
        rows = [r for r in rows if _norm(regulator) == _norm(r["regulator"])]
    q = _words(query)
    note = None
    before_query = len(rows)
    if q:
        if len(q) == 1 and q[0].isdigit() and any(str(r["plan_id"]) == q[0] for r in rows):
            rows = [r for r in rows if str(r["plan_id"]) == q[0]]
        else:
            hay = {id(r): set(_words(f"{r['name']} {r['network']}")) for r in rows}
            hits = [r for r in rows if all(any(w == h or (len(w) > 2 and h.startswith(w)) for h in hay[id(r)]) for w in q)]
            if not hits:
                scored = []
                for r in rows:
                    got = sum(1 for w in q if any(w == h or difflib.SequenceMatcher(None, w, h).ratio() > 0.8 for h in hay[id(r)]))
                    if got / len(q) >= 0.5:
                        scored.append((got, r))
                hits = [r for _g, r in sorted(scored, key=lambda x: -x[0])]
                if hits:
                    note = "No plan matches every word; these are the closest."
            exact = _norm(query)
            rows = sorted(hits, key=lambda r: (_norm(r["name"]) != exact, r["status"] != "active", -(r["plan_id"] or 0)))
    else:
        rows = sorted(rows, key=lambda r: -(r["plan_id"] or 0))
    out: Dict[str, Any] = {"matches": len(rows), "plans": rows[:limit]}
    if q and (network or year or regulator or status in ("active", "archived")):
        out["matching_filters_before_name_words"] = before_query
    if len(rows) > limit:
        out["more"] = f"{len(rows) - limit} more; narrow it with network, year or more of the name."
    if note:
        out["note"] = note
    if status == "active" and not rows and q:
        archived = find(query, network=network, year=year, status="archived", regulator=regulator, limit=5)
        if archived["matches"]:
            out["note"] = f"No active plan matches, but {archived['matches']} archived plan(s) do."
            out["archived"] = archived["plans"]
    return out


def _plan_card(r: Dict[str, Any], verb: str = "Use") -> Dict[str, Any]:
    from app.agents.intake.choices import item

    return item(r["plan_id"], r["name"], subtitle=r.get("network") or "",
                details=[("Plan ID", r["plan_id"]), ("Regulator", r.get("regulator")), ("Year", r.get("year")),
                         ("Access", r.get("access")), ("Target group", r.get("target_group")),
                         ("Last updated", r.get("last_updated"))],
                badges=[str(r.get("status") or "").capitalize()],
                reply=f"{verb} plan ID {r['plan_id']} ({r['name']})")


def _offer_plans(question: str, rows: List[Dict[str, Any]]) -> None:
    from app.agents.intake.choices import offer

    offer(question, "plan", [_plan_card(r) for r in rows])


def _item_card(i: Dict[str, Any], what: str) -> Dict[str, Any]:
    from app.agents.intake.choices import item

    if "variationID" in i:
        prem = i.get("premium") or 0
        rate = f"{_money(prem)}{'%' if i.get('isPercentage') else ' AED'}{' reduction' if i.get('isReduction') else ''}" if prem else ""
        return item(i["variationID"], str(i.get("name")), subtitle=str(i.get("variationCategoryName") or ""),
                    details=[("ID", i["variationID"]), ("Coverage", i.get("description")), ("Premium", rate)],
                    badges=["On the plan" if i.get("isSelected") else ""], current=bool(i.get("isSelected")),
                    reply=f"The {what} with ID {i['variationID']} ({i.get('name')})")
    return item(i.get("benefitID"), str(i.get("benefitName")), subtitle=str(i.get("benefitCategoryName") or ""),
                details=[("ID", i.get("benefitID")), ("Coverage", i.get("description"))],
                badges=["On the plan" if i.get("isSelected") else ""], current=bool(i.get("isSelected")),
                reply=f"The {what} with ID {i.get('benefitID')} ({i.get('benefitName')})")


def _offer_items(question: str, items: List[Dict[str, Any]], what: str) -> None:
    from app.agents.intake.choices import offer

    offer(question, "variation" if items and "variationID" in items[0] else "benefit", [_item_card(i, what) for i in items])


def _suggest(text: str = "", status: str = "active") -> str:
    rows = find(text, status=status, limit=6)["plans"] if text else []
    if not rows:
        rows = find("", status=status, limit=6)["plans"]
        head = f"Some {status} plans you could mean:"
    else:
        head = f"Closest {status} plans:"
    _offer_plans(head.rstrip(":") + "?", rows)
    return head + "\n" + "\n".join(f"- {r['name']} · ID {r['plan_id']} · {r['network']} · {r['regulator']} · {r['year'] or 'no year'}" for r in rows)


def resolve(plan: Any, status_hint: str = "active") -> Dict[str, Any]:
    """One plan from an ID or a name. Raises PlanError listing the candidates when the name is ambiguous.
    Variations are not prefetched here: that portal query takes minutes on the shared database, so it runs only
    when a variation read or change needs it."""
    text = str(plan or "").strip()
    if not text:
        raise PlanError("Which plan? Give its name or plan ID. " + _suggest(status=status_hint))
    plans = all_plans()
    m = re.fullmatch(r"#?(\d+)", text)
    if m:
        for p in plans:
            if str(p.get("id")) == m.group(1):
                return _row(p)
        raise PlanError(f"There is no plan with ID {m.group(1)}. {_suggest(status=status_hint)}")
    found = find(text, status="all", limit=10)
    rows = found["plans"]
    if not rows:
        raise PlanError(f"No plan is called “{text}”. Plans are not linked to clients, brokers or policies: "
                        f"a client's plan is on its case. {_suggest(status=status_hint)}")
    exact = [r for r in rows if _norm(r["name"]) == _norm(text)]
    pool = exact or rows
    active = [r for r in pool if r["status"] == "active"]
    if len(pool) == 1:
        return pool[0]
    if len(active) == 1 and exact:
        return active[0]
    _offer_plans(f"{len(pool)} plans match “{text}”. Which one?", pool[:20])
    lines = [f"- {r['name']} · ID {r['plan_id']} · {r['network']} · {r['regulator']} · {r['year'] or 'no year'} · {r['status']}" for r in pool[:8]]
    raise PlanError(f"{len(pool)} plans match “{text}”. Which one?\n" + "\n".join(lines))


def _strip_html(html: Any, limit: int = 4000) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", str(html or ""))
    text = re.sub(r"(?i)<br\s*/?>|</p>|</tr>|</li>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text).replace("&nbsp;", " ").replace("&amp;", "&")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text if len(text) <= limit else text[:limit] + " …"


def _basic(plan_id: int) -> Dict[str, Any]:
    return _cached(f"basic:{plan_id}", 120, lambda: dict(_data("plan.get_basic_info", plan_id) or {}))


def _load_variations(plan_id: int) -> List[Dict[str, Any]]:
    data = _data("plan.get_plan_variations2_edit", plan_id, timeout=SLOW_TIMEOUT) or {}
    return list(data.get("variations") or [])


def _variations(plan_id: int) -> List[Dict[str, Any]]:
    """The plan's variation editor list. The portal needs minutes for it, so it loads in the background and a chat
    turn waits at most WAIT_IN_CHAT before telling the user to ask again."""
    hit = _read_disk(plan_id)
    if hit:
        return hit[1]
    prefetch(plan_id)
    deadline = time.time() + WAIT_IN_CHAT
    while time.time() < deadline and _loading(plan_id):
        time.sleep(2)
    hit = _read_disk(plan_id)
    if hit:
        return hit[1]
    failed = _vpath(plan_id, "failed")
    if os.path.exists(failed) and not _loading(plan_id):
        with open(failed, encoding="utf-8") as fh:
            msg = fh.read()
        os.remove(failed)
        raise PlanError(f"The portal could not load plan {plan_id}'s variations ({msg}). Ask me again to retry.")
    raise PlanError(
        f"The portal is still loading plan {plan_id}'s variations: its variation screen takes about 6-8 minutes on "
        f"UAT (the portal's own Plans page is just as slow). I've started it, so ask me again in a few minutes and "
        f"it will be instant."
    )


def loaded_minutes_ago(plan_id: int) -> Optional[int]:
    hit = _read_disk(plan_id)
    return int((time.time() - hit[0]) // 60) if hit else None


def _benefits(plan_id: int) -> List[Dict[str, Any]]:
    def load() -> List[Dict[str, Any]]:
        data = _data("plan.get_plan_benefits2_edit", plan_id, timeout=SLOW_TIMEOUT) or {}
        return list(data.get("benefits") or [])

    return _cached(f"benefits:{plan_id}", 900, load)


def _prices(plan_id: int) -> Dict[str, Any]:
    return _cached(f"prices:{plan_id}", 120, lambda: dict(_data("plan.get_plan_prices", plan_id) or {}))


def _exclusions(plan_id: int) -> Dict[str, Any]:
    return _cached(f"exclusions:{plan_id}", 120, lambda: dict(_data("plan.get_plan_exclusion", plan_id) or {}))


def _tob(plan_id: int) -> str:
    return _cached(f"tob:{plan_id}", 120, lambda: str(_data("plan.get_tob_content", plan_id) or ""))


def _variation_view(v: Dict[str, Any]) -> Dict[str, Any]:
    out = {"id": v.get("variationID"), "name": v.get("name"), "category": v.get("variationCategoryName")}
    if v.get("isSelected"):
        prem = v.get("premium") or 0
        out["premium"] = f"{prem}%" if v.get("isPercentage") else prem
        if v.get("isReduction"):
            out["reduction"] = True
    if v.get("isMandatory"):
        out["mandatory"] = True
    if v.get("isDefault"):
        out["default"] = True
    if v.get("description"):
        out["description"] = _strip_html(v.get("description"), 200)
    return out


def show(plan: Any, section: str = "info", search: Optional[str] = None) -> Dict[str, Any]:
    row = resolve(plan)
    pid = int(row["plan_id"])
    section = (section or "info").lower()
    out: Dict[str, Any] = {"plan": row}
    if section == "info":
        b = _basic(pid)
        out["info"] = {
            "plan_name": b.get("planName"),
            "network": b.get("networkName"),
            "area_of_coverage": b.get("areaOfCoverage"),
            "effective_from": (b.get("effectiveFromDate") or "")[:10] or None,
            "effective_to": (b.get("effectiveToDate") or "")[:10] or None,
            "plan_year": b.get("planYear"),
            "plan_version": b.get("planVersion"),
            "standard_name": b.get("standardName"),
            "access": ACCESS.get(b.get("accessCategoryID")),
            "target_group": TARGET.get(b.get("targetGroupID")),
            "regulator": REGULATOR.get(b.get("planCategoryID")),
            "formula_id": b.get("formulaID"),
            "dental_exclusions": _strip_html(b.get("dentalExclusions"), 600),
            "medical_underwriting_clause": _strip_html(b.get("medicalUnderwritingClause"), 600),
            "notes": _strip_html(b.get("notes"), 1200),
        }
    elif section == "variations":
        allv = _variations(pid)
        sel = [v for v in allv if v.get("isSelected")]
        out["selected_count"] = len(sel)
        out["available_count"] = len(allv) - len(sel)
        if search:
            hits = _matches(allv, search, "name", many=True)
            out["on_plan_matching"] = [_variation_view(v) for v in hits if v.get("isSelected")][:40]
            out["not_on_plan_matching"] = [_variation_view(v) for v in hits if not v.get("isSelected")][:25]
        elif len(sel) <= 80:
            out["selected"] = [_variation_view(v) for v in sel]
        else:
            by_cat: Dict[str, int] = {}
            for v in sel:
                by_cat[v.get("variationCategoryName") or "Other"] = by_cat.get(v.get("variationCategoryName") or "Other", 0) + 1
            out["selected_by_category"] = by_cat
            out["note"] = "Too many to list: show again with search= (a name or category word) to see specific ones."

    elif section == "benefits":
        allb = _benefits(pid)
        sel = [b for b in allb if b.get("isSelected")]
        view = lambda b: {"id": b.get("benefitID"), "name": b.get("benefitName"), "category": b.get("benefitCategoryName"), "coverage": _strip_html(b.get("description"), 200)}
        out["selected_count"] = len(sel)
        out["available_count"] = len(allb) - len(sel)
        if search:
            out["on_plan_matching"] = [view(b) for b in _matches(allb, search, "benefitName", many=True) if b.get("isSelected")][:40]
        else:
            out["selected"] = [view(b) for b in sel][:120]
        if search:
            out["available_matching"] = [
                {"id": b.get("benefitID"), "name": b.get("benefitName"), "category": b.get("benefitCategoryName")}
                for b in _matches(allb, search, "benefitName", many=True) if not b.get("isSelected")
            ][:25]
    elif section == "prices":
        p = _prices(pid)
        out["premium_percentage"] = p.get("premiumPercentage")
        out["prices"] = [
            {"row": n, "age": r.get("age"), "bracket": r.get("bracket"), "gender": r.get("gender"), "marital_status": r.get("maritalStatus"),
             "net_premium": r.get("netPremium"), "other_amount": r.get("otherAmount"), "gross_premium": r.get("amount")}
            for n, r in enumerate(p.get("prices") or [], 1)
        ]
    elif section == "exclusions":
        e = _exclusions(pid)
        out["non_haad_exclusions"] = _strip_html(e.get("nonHaadExclusions"), 5000)
        out["terms_and_conditions"] = _strip_html(e.get("termsAndConditions"), 5000)
    elif section == "tob":
        out["tob_text"] = _strip_html(_tob(pid), 9000)
    else:
        raise PlanError("section must be info, variations, benefits, prices, exclusions or tob.")
    return out


# ---------------------------------------------------------------------------------------------
# matching names inside a plan (variations / benefits)
# ---------------------------------------------------------------------------------------------
def _matches(items: List[Dict[str, Any]], name: str, key: str, *, many: bool = False) -> List[Dict[str, Any]]:
    want = _norm(name)
    if not want:
        return []
    exact = [i for i in items if _norm(i.get(key)) == want]
    if exact and not many:
        return exact
    words = _words(name)
    contains = [i for i in items if all(w in _words(i.get(key)) or w in _norm(i.get(key)) for w in words)]
    if contains:
        return contains
    # Only near-typos count as a match ("helth check"). Anything looser is shown as a suggestion by the caller,
    # never picked: "inpatient hospitalization" once matched "interactive mobile application" at 0.6.
    names = {(_norm(i.get(key))): i for i in items}
    close = difflib.get_close_matches(want, list(names), n=5, cutoff=0.85)
    return [names[c] for c in close]


def _describe(i: Dict[str, Any]) -> str:
    if "variationID" in i:
        parts = [f"ID {i['variationID']}", str(i.get("name")), str(i.get("variationCategoryName") or "")]
        if i.get("isSelected"):
            prem = i.get("premium") or 0
            parts.append(f"premium {_money(prem)}{'%' if i.get('isPercentage') else ''}{' reduction' if i.get('isReduction') else ''}")
        if i.get("description"):
            parts.append(f"“{_short(i.get('description'), 40)}”")
        return " · ".join(p for p in parts if p)
    parts = [f"ID {i.get('benefitID')}", str(i.get("benefitName")), str(i.get("benefitCategoryName") or "")]
    if i.get("isSelected") and i.get("description"):
        parts.append(f"“{_short(i.get('description'), 40)}”")
    return " · ".join(p for p in parts if p)


def _nearby(items: List[Dict[str, Any]], name: str, key: str, id_key: str) -> str:
    names = [str(i.get(key) or "") for i in items]
    words = [w for w in re.findall(r"[a-z]{4,}", _norm(name)) if w not in ("coverage", "cover", "benefit", "plan")]
    close = [i for i in items if any(w in _norm(i.get(key)) for w in words)]
    if not close:
        best = set(difflib.get_close_matches(_norm(name), [_norm(n) for n in names], n=8, cutoff=0.3))
        close = [i for i in items if _norm(i.get(key)) in best]
    if not close:
        close = items[:8]
        head = "Some you can use:"
    else:
        head = "Closest:"
    _offer_items(f"No exact match for “{name}”. Did you mean one of these?", close[:20], "item")
    return head + "\n" + "\n".join(f"- {_describe(i)}" for i in close[:10])


def _pick_many(items: List[Dict[str, Any]], change: Dict[str, Any], key: str, id_key: str, what: str,
               prefer: Optional[Callable[[Dict[str, Any]], bool]] = None) -> List[Dict[str, Any]]:
    """The item(s) a change refers to: by ID (exact), else by name. Several matches → ask, unless all=True."""
    ref = change.get("id") or change.get(id_key)
    name = str(change.get("name") or "").strip()
    m = re.fullmatch(r"(?:id\s*)?#?(\d{3,})", name, re.I)
    if ref is None and m:
        ref = m.group(1)
    if ref is not None:
        hit = [i for i in items if str(i.get(id_key)) == str(ref).lstrip("#")]
        if not hit:
            raise PlanError(f"No {what} has ID {ref}. {_nearby(items, name, key, id_key)}")
        return hit
    hits = _matches(items, name, key)
    if prefer and len(hits) > 1:
        preferred = [h for h in hits if prefer(h)]
        if preferred:
            hits = preferred
    if not hits:
        raise PlanError(f"No {what} is called “{name}”. Only items from the portal's list can be used; "
                        f"new names can't be invented here. {_nearby(items, name, key, id_key)}")
    if len(hits) == 1 or _bool(change.get("all")):
        return hits
    _offer_items(f"“{name}” matches {len(hits)} {what}s. Which one?", hits[:40], what)
    lines = "\n".join(f"- {_describe(h)}" for h in hits[:12])
    more = f"\n…and {len(hits) - 12} more" if len(hits) > 12 else ""
    raise PlanError(
        f"“{name}” matches {len(hits)} {what.replace(' on this plan', 's on this plan') if ' on this plan' in what else what + 's'}. "
        f"Which one (by ID)? Or say “all of them”.\n{lines}{more}"
    )


def _pick(items: List[Dict[str, Any]], change: Dict[str, Any], key: str, id_key: str, what: str,
          prefer: Optional[Callable[[Dict[str, Any]], bool]] = None) -> Dict[str, Any]:
    hits = _pick_many(items, dict(change, all=False), key, id_key, what, prefer)
    return hits[0]


def _money(v: Any) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return f"{f:,.0f}" if f == int(f) else f"{f:,.2f}"


def _short(text: Any, n: int = 80) -> str:
    t = _strip_html(text, 10000).replace("\n", " ")
    return t if len(t) <= n else t[: n - 1] + "…"


def _bool(v: Any) -> Optional[bool]:
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "y", "percent", "percentage", "%")


def _num(v: Any, what: str) -> float:
    try:
        return float(str(v).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        raise PlanError(f"{what} must be a number (got “{v}”).")


def _proposal(row: Dict[str, Any], endpoint_id: str, body: Any, summary: str, preview: List[str],
              restore: Optional[Dict[str, Any]], path: bool = True) -> Dict[str, Any]:
    pid = int(row["plan_id"])
    return {
        "endpoint_id": endpoint_id,
        "path_params": {"planID": pid} if path else {},
        "body": body,
        "summary": summary,
        "preview": preview,
        "restore": restore,
        "plan_id": pid,
    }


# ---------------------------------------------------------------------------------------------
# changes (each returns a proposal; nothing is sent here)
# ---------------------------------------------------------------------------------------------
_INFO_FIELDS = {
    "plan_name": "planName", "name": "planName", "area_of_coverage": "areaOfCoverage",
    "dental_exclusions": "dentalExclusions", "medical_underwriting_clause": "medicalUnderwritingClause",
    "notes": "notes", "effective_from_date": "effectiveFromDate", "effective_from": "effectiveFromDate",
    "effective_to_date": "effectiveToDate", "effective_to": "effectiveToDate", "plan_year": "planYear",
    "plan_version": "planVersion", "standard_name": "standardName", "access": "accessCategoryID",
    "target_group": "targetGroupID",
}
_LABELS = {
    "planName": "Plan name", "areaOfCoverage": "Area of coverage", "dentalExclusions": "Dental exclusions",
    "medicalUnderwritingClause": "Medical underwriting clause", "notes": "Notes", "effectiveFromDate": "Effective from",
    "effectiveToDate": "Effective to", "planYear": "Plan year", "planVersion": "Plan version", "standardName": "Standard name",
    "accessCategoryID": "Access", "targetGroupID": "Target group", "formulaID": "Formula",
}


def _show_value(field: str, value: Any) -> str:
    if value in (None, ""):
        return "—"
    if field in ("effectiveFromDate", "effectiveToDate"):
        try:
            return datetime.strptime(str(value)[:10], "%Y-%m-%d").strftime("%d-%b-%Y")
        except ValueError:
            return str(value)
    if field == "accessCategoryID":
        return ACCESS.get(value, str(value))
    if field == "targetGroupID":
        return TARGET.get(value, str(value))
    return _short(value)


_BASIC_KEYS = (
    "planID", "networkID", "productID", "formulaID", "ageGroupMasterID", "currencyID", "planCategoryID",
    "accessCategoryID", "targetGroupID", "planName", "networkName", "areaOfCoverage", "dentalExclusions",
    "medicalUnderwritingClause", "notes", "effectiveFromDate", "effectiveToDate", "planYear", "planVersion",
    "standardName",
)


def _date(v: Any) -> Optional[str]:
    if v in (None, ""):
        return None
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d %b %Y", "%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%dT%H:%M:%S", "%d %B %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(s[:19] if "T" in s else s, fmt).strftime("%Y-%m-%dT00:00:00")
        except ValueError:
            continue
    raise PlanError(f"I can't read the date “{s}”. Use a format like 01-Jan-2026.")


def _enum(value: Any, table: Dict[int, str], what: str) -> int:
    if isinstance(value, int) or str(value).lstrip("-").isdigit():
        if int(value) in table:
            return int(value)
    for k, label in table.items():
        if _norm(label) == _norm(value):
            return k
    raise PlanError(f"{what} must be one of: {', '.join(table.values())}.")


def update_info(plan: Any, changes: Optional[Dict[str, Any]] = None, replacements: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    row = resolve(plan)
    pid = int(row["plan_id"])
    before = _basic(pid)
    body = {k: before.get(k) for k in _BASIC_KEYS}
    body["planID"] = pid
    preview: List[str] = []
    for key, value in (changes or {}).items():
        field = _INFO_FIELDS.get(_norm(key).replace(" ", "_"), key if key in _BASIC_KEYS else None)
        if not field or field in ("planID", "networkID", "productID", "ageGroupMasterID", "currencyID", "planCategoryID"):
            raise PlanError(f"“{key}” can't be changed here. Editable: {', '.join(sorted(set(_INFO_FIELDS)))}.")
        if field in ("effectiveFromDate", "effectiveToDate"):
            value = _date(value)
        elif field == "accessCategoryID":
            value = _enum(value, ACCESS, "Access")
        elif field == "targetGroupID":
            value = _enum(value, TARGET, "Target group")
        elif field == "planYear":
            value = int(_num(value, "Plan year")) if value not in (None, "") else None
        elif field == "formulaID":
            value = int(_num(value, "Formula ID"))
        old = before.get(field)
        body[field] = value
        if str(old) != str(value):
            preview.append(f"{_LABELS.get(field, field)}: {_show_value(field, old)} → {_show_value(field, value)}")
    for op in replacements or []:
        field = _INFO_FIELDS.get(_norm(op.get("field") or "notes").replace(" ", "_"), "notes")
        from app.agents.intake.portal_actions.handlers_parity import _apply_html_replacements

        new, notes = _apply_html_replacements(str(body.get(field) or ""), [op])
        if any(n.startswith("missed") for n in notes):
            raise PlanError(f"“{op.get('find')}” is not in the plan's {field}.")
        body[field] = new
        preview.append(f"{_LABELS.get(field, field)}: “{_short(op.get('find'), 60)}” → “{_short(op.get('replace'), 60)}”")
    if not preview:
        raise PlanError("Nothing would change: tell me which detail to set and its new value.")
    restore = {"endpoint_id": "plan.update_basic_info", "path_params": {}, "body": {k: before.get(k) for k in _BASIC_KEYS} | {"planID": pid}}
    return _proposal(row, "plan.update_basic_info", body, f"Update the basic details of plan {row['name']} (ID {pid})", preview, restore, path=False)


def _variation_body(v: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "variationID": int(v["variationID"]),
        "name": v.get("name"),
        "categoryID": v.get("categoryID"),
        "isMandatory": bool(v.get("isMandatory")),
        "isDefault": bool(v.get("isDefault")),
        "premium": float(v.get("premium") or 0),
        "description": v.get("description") or "",
        "isCovered": True,
        "isPercentage": bool(v.get("isPercentage")),
        "isReduction": bool(v.get("isReduction")),
        "isSelected": True,
    }


def _apply_variation_values(item: Dict[str, Any], change: Dict[str, Any], preview: List[str], verb: str) -> None:
    before = (item.get("premium"), item.get("isPercentage"), item.get("isReduction"), item.get("description"))
    if change.get("premium") not in (None, ""):
        item["premium"] = _num(change["premium"], f"Premium for {item.get('name')}")
        if "%" in str(change["premium"]) and change.get("is_percentage") is None:
            item["isPercentage"] = True
    for src, dst in (("is_percentage", "isPercentage"), ("is_reduction", "isReduction")):
        if change.get(src) is not None:
            item[dst] = bool(_bool(change[src]))
    if change.get("description") not in (None, ""):
        item["description"] = str(change["description"])
    prem = item.get("premium") or 0
    shown = f"{_money(prem)}%" if item.get("isPercentage") else _money(prem)
    if item.get("isReduction"):
        shown += " reduction"
    if verb == "add":
        preview.append(f"+ add {item.get('name')} · premium {shown}")
    elif before != (item.get("premium"), item.get("isPercentage"), item.get("isReduction"), item.get("description")):
        preview.append(f"~ {item.get('name')}: premium {shown}" + (" · new description" if before[3] != item.get("description") else ""))


def _as_changes(items: Any) -> List[Dict[str, Any]]:
    out = []
    for it in items or []:
        out.append({"name": it} if isinstance(it, str) else dict(it))
    return out


def set_variations(plan: Any, add: Any = None, remove: Any = None, update: Any = None) -> Dict[str, Any]:
    row = resolve(plan)
    pid = int(row["plan_id"])
    allv = [dict(v) for v in _variations(pid)]
    original = [_variation_body(v) for v in allv if v.get("isSelected")]
    selected = {int(v["variationID"]): v for v in allv if v.get("isSelected")}
    preview: List[str] = []
    for ch in _as_changes(add):
        v = _pick(allv, ch, "name", "variationID", "variation", prefer=lambda x: not x.get("isSelected"))
        vid = int(v["variationID"])
        if vid in selected:
            _apply_variation_values(selected[vid], ch, preview, "update")
            continue
        if not v.get("isDefault") and ch.get("premium") in (None, ""):
            raise PlanError(
                f"What premium should {v.get('name')} carry on this plan? The portal needs an amount above 0 "
                f"(say if it is a percentage or a reduction)."
            )
        v = dict(v, isSelected=True, premium=0, isPercentage=False, isReduction=False)
        _apply_variation_values(v, ch, preview, "add")
        selected[vid] = v
    for ch in _as_changes(remove):
        for v in _pick_many(list(selected.values()), ch, "name", "variationID", "variation on this plan"):
            selected.pop(int(v["variationID"]))
            preview.append(f"− remove {_describe(v)}" + (" (marked mandatory)" if v.get("isMandatory") else ""))
    for ch in _as_changes(update):
        for v in _pick_many(list(selected.values()), ch, "name", "variationID", "variation on this plan"):
            _apply_variation_values(v, ch, preview, "update")
    if not preview:
        raise PlanError("Nothing would change on the plan's variations.")
    body = [_variation_body(v) for v in selected.values()]
    bad = [b["name"] for b in body if not b["isDefault"] and b["premium"] <= 0]
    if bad:
        raise PlanError("The portal needs a premium above 0 for: " + ", ".join(bad) + ". What should they be?")
    preview.append(f"The plan will have {len(body)} variation(s) (was {len(original)}).")
    age = loaded_minutes_ago(pid)
    if age and age >= 2:
        preview.append(f"Based on the plan's variations as read {age} min ago (changes made on the portal since then would be replaced).")
    restore = {"endpoint_id": "plan.update_plan_variations", "path_params": {"planID": pid}, "body": original}
    return _proposal(row, "plan.update_plan_variations", body, f"Change the variations of plan {row['name']} (ID {pid})", preview, restore)


def set_benefits(plan: Any, add: Any = None, remove: Any = None, update: Any = None) -> Dict[str, Any]:
    row = resolve(plan)
    pid = int(row["plan_id"])
    allb = [dict(b) for b in _benefits(pid)]
    original = [{"benefitID": int(b["benefitID"]), "description": b.get("description") or "", "isCovered": True} for b in allb if b.get("isSelected")]
    selected = {int(b["benefitID"]): b for b in allb if b.get("isSelected")}
    preview: List[str] = []
    for ch in _as_changes(add):
        b = _pick(allb, ch, "benefitName", "benefitID", "benefit", prefer=lambda x: not x.get("isSelected"))
        bid = int(b["benefitID"])
        desc = str(ch.get("description") or ch.get("coverage") or "")
        if bid in selected:
            if desc:
                selected[bid]["description"] = desc
                preview.append(f"~ {b.get('benefitName')}: {_short(desc)}")
            continue
        selected[bid] = dict(b, isSelected=True, description=desc)
        preview.append(f"+ add {b.get('benefitName')}: {_short(desc) or 'Covered'}")
    for ch in _as_changes(remove):
        for b in _pick_many(list(selected.values()), ch, "benefitName", "benefitID", "benefit on this plan"):
            selected.pop(int(b["benefitID"]))
            preview.append(f"− remove {b.get('benefitName')}")
    for ch in _as_changes(update):
        b = _pick(list(selected.values()), ch, "benefitName", "benefitID", "benefit on this plan")
        desc = str(ch.get("description") or ch.get("coverage") or "")
        if not desc:
            raise PlanError(f"What should the coverage text for {b.get('benefitName')} say?")
        preview.append(f"~ {b.get('benefitName')}: {_short(b.get('description'), 50)} → {_short(desc, 50)}")
        b["description"] = desc
    if not preview:
        raise PlanError("Nothing would change on the plan's benefits.")
    body = [{"benefitID": int(b["benefitID"]), "description": b.get("description") or "", "isCovered": True} for b in selected.values()]
    if not body:
        raise PlanError("A plan must keep at least one benefit.")
    preview.append(f"The plan will have {len(body)} benefit(s) (was {len(original)}).")
    restore = {"endpoint_id": "plan.update_plan_benefits", "path_params": {"planID": pid}, "body": original}
    return _proposal(row, "plan.update_plan_benefits", body, f"Change the benefits of plan {row['name']} (ID {pid})", preview, restore)


def _age_key(s: Any) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


def update_prices(plan: Any, percent: Any = None, rows: Any = None) -> Dict[str, Any]:
    row = resolve(plan)
    pid = int(row["plan_id"])
    data = _prices(pid)
    prices = [dict(p) for p in data.get("prices") or []]
    if not prices:
        raise PlanError("This plan has no price rows to change.")
    pct = float(data.get("premiumPercentage") or 1) or 1
    original = [{"priceID": p["priceID"], "netPremium": p.get("netPremium"), "otherAmount": p.get("otherAmount") or 0} for p in prices]
    changed: Dict[int, Tuple[float, float]] = {}

    def apply(p: Dict[str, Any], new_net: float) -> None:
        if new_net <= 0:
            raise PlanError("A net premium must stay above 0.")
        changed[p["priceID"]] = (float(p.get("netPremium") or 0), round(new_net))
        p["netPremium"] = round(new_net)

    if percent not in (None, ""):
        f = 1 + _num(percent, "Percent") / 100
        for p in prices:
            apply(p, float(p.get("netPremium") or 0) * f)
    for spec in rows or []:
        spec = dict(spec or {})
        if spec.get("row") not in (None, ""):
            n = int(_num(spec["row"], "Row"))
            if not 1 <= n <= len(prices):
                raise PlanError(f"This plan has {len(prices)} price rows; row {n} doesn't exist.")
            hits = [prices[n - 1]]
        elif not any(spec.get(k) for k in ("age", "bracket", "gender", "marital_status")) and not _bool(spec.get("all")):
            raise PlanError("Which price row? Give its row number, age band, bracket or gender (or all=true for every "
                            "row). The plan's rows:\n" + "\n".join(
                                f"{i}. {r.get('age')} · {r.get('bracket')} · {r.get('gender')} · {r.get('maritalStatus') or ''} · net {_money(r.get('netPremium'))}"
                                for i, r in enumerate(prices, 1)))
        else:
            hits = None
        hits = hits if hits is not None else [
            p for p in prices
            if (not spec.get("age") or _age_key(spec["age"]) == _age_key(p.get("age")))
            and (not spec.get("bracket") or _norm(spec["bracket"]) == _norm(p.get("bracket")))
            and (not spec.get("gender") or _norm(spec["gender"]) == _norm(p.get("gender")))
            and (not spec.get("marital_status") or _norm(spec["marital_status"]) == _norm(p.get("maritalStatus")))
        ]
        if not hits:
            ages = ", ".join(sorted({str(p.get("age")) for p in prices}))
            raise PlanError(f"No price row matches {spec}. Age bands on this plan: {ages}.")
        for p in hits:
            if spec.get("net_premium") not in (None, ""):
                apply(p, _num(spec["net_premium"], "Net premium"))
            elif spec.get("percent") not in (None, ""):
                apply(p, float(p.get("netPremium") or 0) * (1 + _num(spec["percent"], "Percent") / 100))
            if spec.get("other_amount") not in (None, ""):
                p["otherAmount"] = _num(spec["other_amount"], "Other amount")
                changed.setdefault(p["priceID"], (float(p.get("netPremium") or 0), float(p.get("netPremium") or 0)))
    if not changed:
        raise PlanError("Nothing would change: give a percentage for all prices, or the rows and their new net premium.")
    preview = [f"{len(changed)} of {len(prices)} price rows change (gross = (net + other) ÷ {pct})."]
    for p in prices:
        if p["priceID"] in changed and len(preview) < 9:
            old, new = changed[p["priceID"]]
            gross = round((new + float(p.get("otherAmount") or 0)) / pct)
            preview.append(f"{p.get('age')} · {p.get('bracket')} · {p.get('gender')}: net {_money(old)} → {_money(new)} (gross {_money(gross)})")
    body = [{"priceID": p["priceID"], "netPremium": p.get("netPremium"), "otherAmount": p.get("otherAmount") or 0} for p in prices]
    restore = {"endpoint_id": "plan.update_plan_prices", "path_params": {"planID": pid}, "body": original}
    return _proposal(row, "plan.update_plan_prices", body, f"Change the premiums of plan {row['name']} (ID {pid})", preview, restore)


def update_exclusions(plan: Any, non_haad_exclusions: Any = None, terms_and_conditions: Any = None,
                      replacements: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    from app.agents.intake.portal_actions.handlers_parity import _apply_html_replacements

    row = resolve(plan)
    pid = int(row["plan_id"])
    before = _exclusions(pid)
    body = {"nonHaadExclusions": before.get("nonHaadExclusions") or "", "termsAndConditions": before.get("termsAndConditions") or ""}
    preview: List[str] = []
    if non_haad_exclusions not in (None, ""):
        body["nonHaadExclusions"] = str(non_haad_exclusions)
        preview.append("Exclusions text replaced")
    if terms_and_conditions not in (None, ""):
        body["termsAndConditions"] = str(terms_and_conditions)
        preview.append("Terms and conditions text replaced")
    for op in replacements or []:
        field = "termsAndConditions" if "term" in _norm(op.get("field")) else "nonHaadExclusions"
        new, notes = _apply_html_replacements(body[field], [op])
        if any(n.startswith("missed") for n in notes):
            raise PlanError(f"“{op.get('find')}” is not in the plan's {'terms' if field == 'termsAndConditions' else 'exclusions'}.")
        body[field] = new
        preview.append(f"“{_short(op.get('find'), 60)}” → “{_short(op.get('replace'), 60)}”")
    if not preview:
        raise PlanError("Nothing would change in the exclusions.")
    restore = {"endpoint_id": "plan.update_plan_exclusion", "path_params": {"planID": pid}, "body": {k: before.get(k) or "" for k in body}}
    return _proposal(row, "plan.update_plan_exclusion", body, f"Update the exclusions of plan {row['name']} (ID {pid})", preview, restore)


def edit_tob(plan: Any, replacements: Optional[List[Dict[str, Any]]] = None, new_html: Optional[str] = None) -> Dict[str, Any]:
    from app.agents.intake.portal_actions.handlers_parity import _apply_html_replacements

    row = resolve(plan)
    pid = int(row["plan_id"])
    html = _tob(pid)
    restore = {"endpoint_id": "plan.update_tob_content", "path_params": {}, "body": {"planID": pid, "tobContentHtml": html}}
    if new_html and str(new_html).strip():
        preview = [f"Replace the whole TOB ({len(re.sub('<[^>]+>', ' ', html or '').split())} words now) with: "
                   f"“{_short(re.sub('<[^>]+>', ' ', new_html).strip(), 120)}”"]
        return _proposal(row, "plan.update_tob_content", {"planID": pid, "tobContentHtml": str(new_html)},
                         f"Replace the TOB of plan {row['name']} (ID {pid})", preview, restore, path=False)
    replacements = [r for r in (replacements or []) if str(r.get("find") or "").strip()]
    if not replacements:
        raise PlanError("Tell me which text in the TOB to change and what it should say, or give the complete new "
                        "TOB (html) to replace all of it.")
    new, notes = _apply_html_replacements(html, replacements)
    missed = [n for n in notes if n.startswith("missed")]
    if missed:
        raise PlanError("Not found in the plan's TOB: " + "; ".join(m.replace("missed: ", "") for m in missed) + ". Check the wording with show (section tob).")
    preview = [f"“{_short(op.get('find'), 60)}” → “{_short(op.get('replace'), 60)}”" for op in replacements]
    return _proposal(row, "plan.update_tob_content", {"planID": pid, "tobContentHtml": new}, f"Edit the TOB of plan {row['name']} (ID {pid})", preview, restore, path=False)


def set_status(plans: Any, active: bool) -> Dict[str, Any]:
    refs = plans if isinstance(plans, list) else [plans]
    other = "archived" if active else "active"
    rows = [resolve(p, status_hint=other) for p in refs if str(p or "").strip()]
    if not rows:
        raise PlanError("Which plan(s)? " + _suggest(status=other))
    want = "active" if active else "archived"
    todo = [r for r in rows if r["status"] != want]
    if not todo:
        raise PlanError(f"{'That plan is' if len(rows) == 1 else 'Those plans are'} already {want}, so there is nothing to do. "
                        + _suggest(status=other))
    ids = [int(r["plan_id"]) for r in todo]
    verb = "Activate" if active else "Archive"
    preview = [f"{verb} {r['name']} · ID {r['plan_id']} · {r['network']} · {r['year'] or 'no year'}" for r in todo[:12]]
    if len(todo) > 12:
        preview.append(f"…and {len(todo) - 12} more")
    if len(ids) == 1:
        ep, inverse = ("plan.move_to_active", "plan.delete") if active else ("plan.delete", "plan.move_to_active")
        prop = _proposal(todo[0], ep, None, f"{verb} plan {todo[0]['name']} (ID {ids[0]})", preview,
                         {"endpoint_id": inverse, "path_params": {"planID": ids[0]}, "body": None})
        return prop
    ep, inverse = ("plan.move_to_active_in_bulk", "plan.delete_in_bulk") if active else ("plan.delete_in_bulk", "plan.move_to_active_in_bulk")
    return {
        "endpoint_id": ep, "path_params": {}, "body": {"IDs": ids}, "summary": f"{verb} {len(ids)} plans",
        "preview": preview, "restore": {"endpoint_id": inverse, "path_params": {}, "body": {"IDs": ids}}, "plan_id": None,
    }


def clone(plan: Any, percentage: Any = 0, is_decrease: Any = False, other_amount: Any = 0) -> Dict[str, Any]:
    row = resolve(plan)
    pid = int(row["plan_id"])
    pct = _num(percentage or 0, "Percentage")
    dec = bool(_bool(is_decrease)) or pct < 0
    body = {"planID": pid, "percentage": abs(pct), "isDecrease": dec, "otherAmount": _num(other_amount or 0, "Other amount")}
    change = "same prices" if not pct else f"prices {'down' if dec else 'up'} {abs(pct):g}%"
    preview = [f"New copy of {row['name']} (ID {pid}) with {change}" + (f", other amount {_money(body['otherAmount'])}" if body["otherAmount"] else "")]
    return _proposal(row, "plan.clone_plan", body, f"Copy plan {row['name']} (ID {pid})", preview, None, path=False)


def download_prices(plan: Any) -> Dict[str, Any]:
    row = resolve(plan)
    data = _data("plan.download_prices", int(row["plan_id"])) or {}
    return {"plan": row, "file_name": data.get("fileName"), "download_url": data.get("url")}


def lookups(kind: str = "filters") -> Dict[str, Any]:
    ep = "plan.get_lookups_to_add" if "add" in _norm(kind) or "new" in _norm(kind) else "plan.get_lookups"
    data = _data(ep) or {}
    out: Dict[str, Any] = {}
    for k, v in (data.items() if isinstance(data, dict) else []):
        if isinstance(v, list):
            out[k] = [{"id": i.get("value"), "name": i.get("title")} if isinstance(i, dict) and "title" in i else i for i in v][:150]
        else:
            out[k] = v
    return {"source": "add-plan drop-downs" if ep.endswith("to_add") else "plan list filters", **out}


def refresh_tob_layouts() -> Dict[str, Any]:
    return {
        "endpoint_id": "plan.update_toblayouts", "path_params": {}, "body": None,
        "summary": f"Rebuild the TOB layout of all {len(all_plans())} plans",
        "preview": ["Regenerates the Table of Benefits layout of EVERY plan from its benefits and variations. "
                    "The portal has no single-plan refresh: one plan's TOB is changed with edit_tob."],
        "restore": None, "plan_id": None,
    }


OPERATIONS = ("find", "show", "update_info", "set_variations", "set_benefits", "update_prices",
              "update_exclusions", "edit_tob", "activate", "archive", "clone")


def run(op: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """Run a read, or build a change proposal. Raises PlanError for anything the user must settle."""
    a = args
    if op == "find":
        return find(a.get("query") or a.get("plan") or "", network=a.get("network"), year=a.get("year"),
                    status=a.get("status") or "active", regulator=a.get("regulator"),
                    limit=max(1, min(80, int(a.get("limit") or 25))))
    if op == "show":
        return show(a.get("plan"), a.get("section") or "info", a.get("search"))
    if op == "update_info":
        return update_info(a.get("plan"), a.get("changes"), a.get("replacements"))
    if op == "set_variations":
        return set_variations(a.get("plan"), a.get("add"), a.get("remove"), a.get("update"))
    if op == "set_benefits":
        return set_benefits(a.get("plan"), a.get("add"), a.get("remove"), a.get("update"))
    if op == "update_prices":
        return update_prices(a.get("plan"), a.get("percent"), a.get("rows"))
    if op == "update_exclusions":
        return update_exclusions(a.get("plan"), a.get("non_haad_exclusions"), a.get("terms_and_conditions"), a.get("replacements"))
    if op == "edit_tob":
        return edit_tob(a.get("plan"), a.get("replacements"), a.get("html"))
    if op in ("activate", "archive"):
        return set_status(a.get("plans") or a.get("plan"), op == "activate")
    if op == "download_prices":
        return download_prices(a.get("plan"))
    if op == "lookups":
        return lookups(a.get("section") or a.get("query") or "filters")
    if op == "refresh_tob_layouts":
        return refresh_tob_layouts()
    if op == "clone":
        return clone(a.get("plan"), a.get("percentage"), a.get("is_decrease"), a.get("other_amount"))
    raise PlanError(f"Unknown operation {op!r}.")
