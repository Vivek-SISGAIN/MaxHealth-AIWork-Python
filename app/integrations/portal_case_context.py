"""
Pull live Broker Portal case context (members / TOBs / variations / loadings)
the same way the Broker Portal frontend does when a case is opened, and keep
intake MaxAI in sync.

Note: loadings (MaxHealth / Broker / TPA / DIC %) are distinct from assigned
plan variations (Maternity OP Copay, Dental, …).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

_CATALOG_LOCK = threading.Lock()
# (plan_id, category_id) -> (indexed_catalog, expires_monotonic)
_CATALOG_CACHE: Dict[Tuple[int, int], Tuple[Dict[str, Dict[str, Any]], float]] = {}
_CATALOG_TTL_SECONDS = 10 * 60.0

from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.models import IntakeCase, IntakeMember
from app.integrations.broker_case_create import BrokerCaseCreateError, BrokerCaseCreator
from app.integrations.portal_case_sync import (
    ORIGIN_BROKER_PORTAL,
    _build_lookup,
    _display_id,
    _filter_payload,
    case_origin,
    upsert_portal_case,
)

log = logging.getLogger(__name__)


def _creator() -> BrokerCaseCreator:
    return BrokerCaseCreator()


def _headers(creator: BrokerCaseCreator) -> Dict[str, str]:
    return creator._headers()


def _unwrap(resp, label: str) -> Any:
    if resp.status_code >= 400:
        raise BrokerCaseCreateError(f"{label} failed ({resp.status_code}): {(resp.text or '')[:300]}")
    body = resp.json() if resp.content else {}
    if isinstance(body, dict) and "isSuccess" in body and not body.get("isSuccess"):
        raise BrokerCaseCreateError(body.get("message") or f"{label} rejected")
    return body.get("data") if isinstance(body, dict) else body


def resolve_numeric_id(case: IntakeCase) -> Optional[str]:
    details = case.details or {}
    numeric = str(details.get("portal_numeric_id") or "").strip()
    if numeric.isdigit():
        return numeric
    portal = str(case.portal_case_id or "").strip()
    if portal.isdigit():
        return portal
    return None


def normalize_loadings(info: Any) -> Optional[Dict[str, Any]]:
    """
    Broker Portal LOADING panel — MaxHealth / Broker / TPA / DIC percentages + amounts.
    Source: case overview.loadingInfo (not assigned variations / premiumList).
    """
    if not isinstance(info, dict) or not info:
        return None
    rows: List[Dict[str, Any]] = []
    for key, label in (
        ("maxMedical", "MaxHealth"),
        ("broker", "Broker"),
        ("tpa", "TPA"),
        ("dic", "DIC"),
    ):
        pct_raw = info.get(key)
        try:
            pct = float(pct_raw) if pct_raw is not None and pct_raw != "" else None
        except (TypeError, ValueError):
            pct = None
        amt_key = "maxMedicalCommission" if key == "maxMedical" else f"{key}Commission"
        text_key = "maxMedicalCommissionText" if key == "maxMedical" else f"{key}CommissionText"
        amt_raw = info.get(amt_key)
        try:
            amt = float(amt_raw) if amt_raw is not None and amt_raw != "" else None
        except (TypeError, ValueError):
            amt = None
        rows.append(
            {
                "key": key,
                "label": label,
                "percent": pct,
                "percent_label": f"{pct:.2f}%" if pct is not None else None,
                "amount": amt,
                "amount_label": info.get(text_key) or (f"{amt:,.2f}" if amt is not None else None),
            }
        )
    total_pct = info.get("totalPercentage")
    try:
        total_pct_f = float(total_pct) if total_pct is not None and total_pct != "" else None
    except (TypeError, ValueError):
        total_pct_f = None
    total_amt = info.get("totalAmount")
    try:
        total_amt_f = float(total_amt) if total_amt is not None and total_amt != "" else None
    except (TypeError, ValueError):
        total_amt_f = None
    return {
        "rows": rows,
        "total_percent": total_pct_f,
        "total_percent_label": (
            f"{total_pct_f:.2f}%"
            if total_pct_f is not None
            else (str(info.get("totalPercentageText")) if info.get("totalPercentageText") else None)
        ),
        "total_amount": total_amt_f,
        "total_amount_label": (
            info.get("totalAmountText")
            if info.get("totalAmountText")
            else (f"AED {total_amt_f:,.2f}" if total_amt_f is not None else None)
        ),
        "net_premium": info.get("netPremium"),
        "net_premium_label": info.get("netPremiumText"),
        "currency": "AED",
    }


def fetch_case_overview(numeric_id: str) -> Dict[str, Any]:
    creator = _creator()
    creator.ensure_auth()
    resp = creator.http.get(
        f"{creator.broker_base}/api/case/overview/{numeric_id}/0/0",
        headers=_headers(creator),
    )
    data = _unwrap(resp, "case/overview")
    return data if isinstance(data, dict) else {}


def fetch_case_tobs(numeric_id: str, is_renewal: bool = False) -> Any:
    creator = _creator()
    creator.ensure_auth()
    flag = "true" if is_renewal else "false"
    resp = creator.http.get(
        f"{creator.broker_base}/api/tob/get-tob-case/{numeric_id}/{flag}",
        headers=_headers(creator),
    )
    try:
        return _unwrap(resp, "tob/get-tob-case")
    except Exception as exc:
        log.warning("TOB fetch failed for %s: %s", numeric_id, exc)
        return None


def _clean_variation_label(value: Any) -> Optional[str]:
    text = str(value or "").replace("&nbsp;", " ").strip()
    if not text:
        return None
    low = text.lower()
    if low in ("base", "basic", "premium", "total", "net", "subtotal", ""):
        return None
    return text


def _parse_money(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace(",", "").replace("AED", "").replace(" ", "").strip()
    try:
        return float(text)
    except Exception:
        return None


def _split_optional_label(optional: Any, title: Any) -> Tuple[str, Optional[str]]:
    """premiumList.optional is often 'Variation name - TOB value'."""
    opt = str(optional or "").replace("&nbsp;", " ").strip()
    title_s = _clean_variation_label(title) or ""
    if " - " in opt:
        left, right = opt.split(" - ", 1)
        name = _clean_variation_label(left) or title_s
        tob = _clean_variation_label(right.split("\n")[0])
        return name or title_s, tob
    return title_s or (_clean_variation_label(opt) or "Variation"), None


def _member_plan_category_id(row: Dict[str, Any]) -> Optional[int]:
    """Plan level A/B/C id only — do not use generic categoryID (other portal entities)."""
    raw = row.get("planLevelCategory")
    if raw is None:
        raw = row.get("planCategory")
    if raw is None:
        # Letter form from overview (planLevel: "A")
        letter = str(row.get("planLevel") or "").strip().upper()
        if len(letter) == 1 and "A" <= letter <= "Z":
            return ord(letter) - ord("A") + 1
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _plan_category_letter(cid: Optional[int]) -> Optional[str]:
    if cid is None:
        return None
    if 1 <= int(cid) <= 26:
        return chr(ord("A") + int(cid) - 1)
    return str(cid)


def _premium_list_breakdown(overview: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Premium breakdown from member premiumList — same source the Broker Portal uses.

    Aggregated per plan category (A/B/C) × variation, so Category A Dental and Category C
    Dental stay separate (portal keeps variations per category tab).
    """
    agg: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for m in _overview_member_rows(overview):
        plan_cat = _member_plan_category_id(m)
        plan_letter = _plan_category_letter(plan_cat)
        for p in m.get("premiumList") or m.get("PremiumList") or []:
            if not isinstance(p, dict):
                continue
            title = p.get("title") or p.get("description") or p.get("name")
            name, tob = _split_optional_label(p.get("optional"), title)
            if not name:
                continue
            low = name.lower()
            if low in ("total", "base", "net", "subtotal"):
                # Still capture base/total as structural rows for UI totals
                if low not in ("base", "total"):
                    continue
            vid = p.get("other") or p.get("variationID") or p.get("id")
            vid_key = str(vid) if vid not in (None, "", 0, "0") else f"name:{name.lower()}"
            # Keep A/B/C separate even when the same variation id appears on two categories.
            key = f"cat:{plan_cat or 'x'}:{vid_key}"
            amount = _parse_money(p.get("value") or p.get("additionalPremium") or p.get("premium"))
            if key not in agg:
                order.append(key)
                agg[key] = {
                    "variationID": vid,
                    "name": name,
                    "description": name,
                    "tob_value": tob,
                    "amount": 0.0 if amount is not None else None,
                    "amount_label": None,
                    "members_affected": 0,
                    "isSelected": True,
                    "kind": "base" if low in ("base", "") and not tob else ("total" if low == "total" else "variation"),
                    "plan_category_id": plan_cat,
                    "plan_category": plan_letter,
                }
            row = agg[key]
            if amount is not None:
                row["amount"] = (row.get("amount") or 0.0) + amount
                row["members_affected"] = int(row.get("members_affected") or 0) + 1
            if tob and not row.get("tob_value"):
                row["tob_value"] = tob
    out: List[Dict[str, Any]] = []
    for key in order:
        row = agg[key]
        amt = row.get("amount")
        if amt is not None:
            row["amount_label"] = f"{amt:,.2f}"
            row["additionalPremium"] = amt  # backward compatible field = money impact
        out.append(row)
    return out


def _catalog_by_id(numeric_id: str, overview: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Index get-plan-variations by id for benefit-category / rate / access enrichment.

    Loads each plan category on multi-category cases (portal catalogs differ per A/B/C).
    """
    try:
        from app.agents.intake.portal_actions.handlers import (
            get_plan_variations,
            overview_category_ids,
            pick_members_and_plan,
        )

        cats = overview_category_ids(overview) or [None]
    except Exception as exc:
        log.warning("plan variations catalog failed for %s: %s", numeric_id, exc)
        return {}

    indexed: Dict[str, Dict[str, Any]] = {}
    for cid in cats:
        try:
            member_ids, plan_id, category_id = pick_members_and_plan(overview, None, cid)
            cache_key = (int(plan_id), int(category_id))
            with _CATALOG_LOCK:
                cached = _CATALOG_CACHE.get(cache_key)
                if cached and cached[1] > time.monotonic():
                    for k, v in cached[0].items():
                        indexed.setdefault(k, v)
                    continue
            sample = member_ids[:1] or member_ids
            catalog = get_plan_variations(int(numeric_id), int(plan_id), int(category_id), sample)
        except Exception as exc:
            log.warning("plan variations catalog failed for %s cat %s: %s", numeric_id, cid, exc)
            continue
        part: Dict[str, Dict[str, Any]] = {}
        for row in catalog or []:
            if not isinstance(row, dict):
                continue
            vid = row.get("variationID") or row.get("id") or row.get("variationId")
            if vid is None:
                continue
            part[str(vid)] = row
            indexed.setdefault(str(vid), row)
        if part:
            with _CATALOG_LOCK:
                _CATALOG_CACHE[cache_key] = (part, time.monotonic() + _CATALOG_TTL_SECONDS)
    return indexed


def _enrich_with_catalog(rows: List[Dict[str, Any]], catalog: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Enrich by variationID only — never fuzzy-match TOB values (many share 'Not Covered')."""
    for row in rows:
        vid = row.get("variationID")
        if vid is None:
            continue
        cat = catalog.get(str(vid))
        if not cat:
            continue
        name = cat.get("variationName") or cat.get("categoryName") or row.get("name")
        if name:
            # Strip trailing rate noise: "Annual Limit AED 350,000  (-2.5%)"
            clean = re.sub(r"\s*\([^)]*\)\s*$", "", str(name)).strip()
            row["name"] = clean or str(name).strip()
            row["description"] = row["name"]
        row["category"] = cat.get("categoryName") or row.get("category")
        # Keep assigned TOB value when present; else catalog description
        row["tob_value"] = row.get("tob_value") or cat.get("description") or cat.get("defaultCoverage")
        row["access_type"] = (
            cat.get("accessCategory")
            or cat.get("accessType")
            or (f"Access {cat['accessCategoryID']}" if cat.get("accessCategoryID") else None)
            or row.get("access_type")
        )
        rate = cat.get("additionalPremium")
        if rate is not None:
            row["rate"] = rate
            row["isReduction"] = cat.get("isReduction")
            row["isPercentage"] = cat.get("isPercentage")
            sign = "-" if cat.get("isReduction") else "+"
            pct = bool(cat.get("isPercentage", True))
            row["rate_label"] = f"{sign}{rate}{'%' if pct else ''}"
        row["isSelected"] = True if row.get("isSelected") is None else row.get("isSelected")
    return rows


def fetch_assigned_variations(
    numeric_id: str,
    overview: Optional[Dict[str, Any]] = None,
    *,
    assigned_raw: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Professional premium-breakdown style variations (same fields the Broker Portal shows):
    start from selected assigned variations, enrich name/category/rate from plan catalog,
    and AED amounts from member premiumList.

    Rows are scoped by plan category (A/B/C) — matching Broker Portal category tabs —
    not flattened into one shared list.
    """
    overview = overview or {}
    if not overview:
        try:
            overview = fetch_case_overview(str(numeric_id))
        except Exception as exc:
            log.warning("overview for variations failed %s: %s", numeric_id, exc)
            overview = {}

    premium_rows = _premium_list_breakdown(overview)
    # Key by plan category + variation id so Cat A and Cat C stay distinct.
    by_cat_id: Dict[str, Dict[str, Any]] = {}
    for r in premium_rows:
        if r.get("variationID") in (None, "", 0, "0"):
            continue
        cat_key = str(r.get("plan_category_id") if r.get("plan_category_id") is not None else "x")
        by_cat_id[f"{cat_key}:{r['variationID']}"] = r

    assigned: List[Dict[str, Any]] = []
    seen_ids: set = set()
    try:
        if assigned_raw is not None:
            result = assigned_raw
        else:
            from app.agents.intake.portal_actions.handlers import execute_list_assigned_variations

            result = execute_list_assigned_variations(str(numeric_id))
        for row in (result or {}).get("variations") or []:
            if not isinstance(row, dict):
                continue
            tob = _clean_variation_label(row.get("description") or row.get("name"))
            if not tob:
                continue
            vid = row.get("variationID") or row.get("id")
            plan_cat = row.get("plan_category_id")
            plan_letter = row.get("plan_category") or _plan_category_letter(
                int(plan_cat) if plan_cat is not None else None
            )
            key = f"{plan_cat or 'x'}:{vid if vid is not None else tob.lower()}"
            if key in seen_ids:
                continue
            seen_ids.add(key)
            assigned.append(
                {
                    "variationID": vid,
                    "name": tob,
                    "description": tob,
                    "tob_value": tob,
                    "rate": row.get("additionalPremium"),
                    "isSelected": row.get("isSelected", True),
                    "kind": "variation",
                    "plan_category_id": plan_cat,
                    "plan_category": plan_letter,
                }
            )
    except Exception as exc:
        log.warning("assigned variations failed for %s: %s", numeric_id, exc)

    # If assigned API empty, premiumList lines per plan category (excluding base/total)
    if not assigned:
        for r in premium_rows:
            if r.get("kind") in ("base", "total"):
                continue
            name = r.get("name")
            if not name or str(name).lower() in ("variation", "nbsp;", "&nbsp;"):
                continue
            key = f"{r.get('plan_category_id') or 'x'}:{r.get('variationID') or name.lower()}"
            if key in seen_ids:
                continue
            seen_ids.add(key)
            assigned.append(r)

    catalog = _catalog_by_id(str(numeric_id), overview) if (overview and assigned) else {}
    rows = _enrich_with_catalog(assigned, catalog) if catalog else assigned

    # Attach amounts from premiumList by plan category + variation ID
    for row in rows:
        vid = row.get("variationID")
        cat_key = str(row.get("plan_category_id") if row.get("plan_category_id") is not None else "x")
        hit = by_cat_id.get(f"{cat_key}:{vid}") if vid is not None else None
        if hit is None and vid is not None:
            # Fallback when assigned API omitted plan_category_id
            hit = next(
                (r for k, r in by_cat_id.items() if k.endswith(f":{vid}")),
                None,
            )
            if hit and not row.get("plan_category_id") and hit.get("plan_category_id") is not None:
                row["plan_category_id"] = hit["plan_category_id"]
                row["plan_category"] = hit.get("plan_category") or _plan_category_letter(
                    hit.get("plan_category_id")
                )
        if hit:
            affected = int(hit.get("members_affected") or 0)
            total_amt = hit.get("amount")
            if total_amt is not None and affected > 0:
                avg = float(total_amt) / affected
                row["amount"] = avg
                row["amount_label"] = f"{avg:,.2f}"
                row["case_amount"] = total_amt
                row["case_amount_label"] = f"{float(total_amt):,.2f}"
                row["additionalPremium"] = avg
            row["members_affected"] = affected
            # Prefer premiumList display name when catalog left a TOB-only title
            if hit.get("name") and (
                row.get("name") == row.get("tob_value")
                or len(str(row.get("name") or "")) < 12
            ):
                row["name"] = hit["name"]
                row["description"] = hit["name"]
            if hit.get("tob_value") and (
                not row.get("tob_value") or " - " in str(row.get("tob_value"))
            ):
                row["tob_value"] = hit["tob_value"]

        if row.get("rate") is not None and not row.get("rate_label"):
            rate = float(row["rate"])
            amt = row.get("amount")
            if row.get("isReduction") is True:
                sign = "-"
            elif amt is not None and float(amt) < 0:
                sign = "-"
            elif rate != 0:
                sign = "+"
            else:
                sign = ""
            is_pct = row.get("isPercentage")
            if is_pct is None:
                is_pct = abs(rate) <= 100
            row["rate_label"] = f"{sign}{rate:g}{'%' if is_pct else ''}"
        # Friendly category when catalog miss — first words before Option/Limit/Covered
        if not row.get("category") and row.get("name"):
            name = str(row["name"])
            for tip in (
                "Annual Limit", "Deductible", "Health Check", "Dental", "Optical",
                "Alternative Medicine", "Physiotherapy", "Maternity", "Pharmaceuticals",
                "Pre-existing", "Renewal",
            ):
                if tip.lower() in name.lower():
                    row["category"] = tip
                    break

    rows = [
        r
        for r in rows
        if r.get("name")
        and str(r.get("name")).lower() not in ("variation", "nbsp;", "&nbsp;", "")
    ]
    return rows


def _overview_member_rows(overview: Dict[str, Any]) -> List[Dict[str, Any]]:
    for key in (
        "memberList",
        "membersForDetailListView",
        "membersForSummaryView",
        "members",
        "Members",
    ):
        rows = overview.get(key)
        if isinstance(rows, list) and rows:
            return [r for r in rows if isinstance(r, dict)]
    # Nested by category
    for key in ("membersForDetailListView", "membersDetailViewByCategory", "categories"):
        rows = overview.get(key)
        if isinstance(rows, list):
            flat: List[Dict[str, Any]] = []
            for block in rows:
                if isinstance(block, dict):
                    for m in block.get("members") or block.get("memberList") or []:
                        if isinstance(m, dict):
                            flat.append(m)
                elif isinstance(block, list):
                    flat.extend([m for m in block if isinstance(m, dict)])
            if flat:
                return flat
    return []


def _parse_dob(value: Any) -> Optional[date]:
    if not value:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%d/%m/%Y", "%d-%m-%Y", "%d %b %Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(text[:19] if "T" in text else text[:11], fmt if "T" not in text else "%Y-%m-%dT%H:%M:%S").date()
        except Exception:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except Exception:
        return None


def _label(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).replace("&nbsp;", " ").strip()
    if not text or text.isdigit():
        return None
    return text


def normalize_overview_members(overview: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for m in _overview_member_rows(overview):
        name = (
            m.get("name")
            or m.get("fullName")
            or m.get("full_name")
            or m.get("memberName")
            or ""
        )
        gender = _label(m.get("genderName") or m.get("genderCode")) or _label(m.get("gender"))
        relation = _label(m.get("relationName")) or _label(m.get("relation"))
        # Plan category A/B/C only — never the plan product name (that broke the Variations tab).
        plan_level = _label(m.get("planLevel"))
        if not plan_level or len(str(plan_level).strip()) > 1:
            raw_cid = m.get("planLevelCategory")
            if raw_cid is None:
                raw_cid = m.get("planCategory")
            try:
                cid = int(raw_cid)
                if 1 <= cid <= 26:
                    plan_level = chr(ord("A") + cid - 1)
            except (TypeError, ValueError):
                plan_level = None
        if plan_level:
            plan_level = str(plan_level).strip().upper()[:1]
        out.append(
            {
                "full_name": str(name).strip() or None,
                "dob": _parse_dob(m.get("dateofBirth") or m.get("dob") or m.get("dateOfBirth")),
                "gender": gender,
                "relation": relation,
                "nationality": _label(m.get("nationality") or m.get("nationalityName")),
                "emirate": _label(m.get("emirate") or m.get("stateName") or m.get("clientStateName")),
                "category": plan_level,
                "plan_name": _label(m.get("planName") or m.get("categoryName")),
                "source": "portal",
                "confidence": 1.0,
                "portal_member_id": m.get("memberID") or m.get("id") or m.get("memberId"),
            }
        )
    return out


def normalize_tobs(raw: Any) -> List[Dict[str, Any]]:
    if raw is None:
        return []
    rows = raw
    zip_url = None
    if isinstance(raw, dict):
        zip_url = raw.get("zipFileUrl") or raw.get("zipFileURL")
        for key in ("files", "tobs", "tobList", "items", "data"):
            if isinstance(raw.get(key), list):
                rows = raw[key]
                break
        else:
            rows = [raw]
    if not isinstance(rows, list):
        return []
    out: List[Dict[str, Any]] = []
    for t in rows:
        if not isinstance(t, dict):
            continue
        name = t.get("fileName") or t.get("name") or t.get("title") or t.get("documentName")
        url = (
            t.get("fileUrl")
            or t.get("fileURL")
            or t.get("url")
            or t.get("downloadUrl")
            or zip_url
        )
        out.append(
            {
                "id": t.get("id") or t.get("tobID") or t.get("fileID") or t.get("caseID"),
                "name": name,
                "category": t.get("category") or t.get("planLevelCategory") or t.get("categoryName"),
                "url": url,
                "insurer": t.get("insurerName") or t.get("insurer"),
                "product": t.get("productName") or t.get("product") or t.get("planName"),
                "raw": {
                    k: t.get(k)
                    for k in ("id", "fileName", "category", "fileUrl", "fileURL", "insurerName", "productName")
                    if k in t
                },
            }
        )
    if not out and zip_url:
        out.append({"id": None, "name": "TOB package (zip)", "category": None, "url": zip_url, "insurer": None, "product": None})
    return out


def _fmt_portal_date(value: Any) -> Optional[str]:
    """Prefer portal display strings; skip .NET null dates."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        s = value.strip()
        if not s or s.startswith("0001-01-01"):
            return None
        return s
    if isinstance(value, datetime):
        if value.year <= 1:
            return None
        return value.strftime("%d-%b-%Y")
    if isinstance(value, date):
        if value.year <= 1:
            return None
        return value.strftime("%d-%b-%Y")
    return str(value)


def normalize_case_overview(overview: Dict[str, Any], *, member_count: int = 0) -> Dict[str, Any]:
    """Flatten Broker Portal overview into Ask Max–friendly case details."""
    ov = overview if isinstance(overview, dict) else {}
    census = ov.get("censusVolume")
    try:
        census_n = int(census) if census not in (None, "") else member_count
    except (TypeError, ValueError):
        census_n = member_count
    if not census_n:
        census_n = member_count

    issuance = _fmt_portal_date(
        ov.get("issuanceDateDisplay") or ov.get("displayIssuanceDate") or ov.get("issuanceDate")
    )
    policy_start = _fmt_portal_date(
        ov.get("policyEffectiveDateDisplay")
        or ov.get("displayPolicyStartDate")
        or ov.get("policyEffectiveDate")
        or ov.get("policyStartDate")
    )
    created = _fmt_portal_date(ov.get("createDateDisplay") or ov.get("createDate"))
    quote_expiry = _fmt_portal_date(ov.get("quotationExpiryDate"))

    return {
        "clientName": ov.get("clientName"),
        "brokerName": ov.get("brokerName"),
        "brokerCompanyName": ov.get("brokerCompanyName") or ov.get("brokerName"),
        "brokerEmail": ov.get("brokerEmail"),
        "brokerMobile": ov.get("brokerMobile"),
        "brokerType": ov.get("brokerType"),
        "status": ov.get("caseStatusName") or ov.get("displayStatus") or ov.get("status"),
        "networkName": ov.get("healthInsurancePlanNetworkName") or ov.get("networkName"),
        "productName": ov.get("healthInsuranceProductName"),
        "emirate": ov.get("clientStateName"),
        "clientStatusName": ov.get("clientStatusName"),
        "currencyName": ov.get("currencyName"),
        "premiumFrequency": ov.get("premiumFrequencyName"),
        "totalPremium": ov.get("displayTotalPremium") or ov.get("totalPremium"),
        "targetPremium": ov.get("targetPremiumDisplay") or ov.get("targetPremium"),
        "censusVolume": census_n,
        "issuanceDate": issuance,
        "policyStartDate": policy_start,
        "createdDate": created,
        "quotationExpiryDate": quote_expiry,
        "targetGroup": ov.get("targetGroupCategoryName"),
        "censusListFileName": ov.get("censusListFileName") or ov.get("uploadedCensusListFileName"),
        "loadingInfo": ov.get("loadingInfo") if isinstance(ov.get("loadingInfo"), dict) else None,
    }


# Canonical Ask Max detail keys → labels + overview keys
CASE_DETAIL_CATALOG: Dict[str, Dict[str, Any]] = {
    "policy_start_date": {"label": "Policy start date", "keys": ["policyStartDate"]},
    "issuance_date": {"label": "Issuance date", "keys": ["issuanceDate"]},
    "created_date": {"label": "Created date", "keys": ["createdDate"]},
    "quotation_expiry": {"label": "Quotation expiry", "keys": ["quotationExpiryDate"]},
    "client_name": {"label": "Client", "keys": ["clientName"]},
    "broker_name": {"label": "Broker", "keys": ["brokerName"]},
    "broker_company": {"label": "Broker company", "keys": ["brokerCompanyName"]},
    "broker_email": {"label": "Broker email", "keys": ["brokerEmail"]},
    "broker_mobile": {"label": "Broker mobile", "keys": ["brokerMobile"]},
    "status": {"label": "Status", "keys": ["status"]},
    "product": {"label": "Product", "keys": ["productName"]},
    "network": {"label": "Network", "keys": ["networkName"]},
    "emirate": {"label": "Emirate", "keys": ["emirate"]},
    "client_status": {"label": "Client status", "keys": ["clientStatusName"]},
    "currency": {"label": "Currency", "keys": ["currencyName"]},
    "premium": {"label": "Premium", "keys": ["totalPremium"]},
    "target_premium": {"label": "Target premium", "keys": ["targetPremium"]},
    "premium_frequency": {"label": "Premium frequency", "keys": ["premiumFrequency"]},
    "census": {"label": "Census / members", "keys": ["censusVolume"]},
    "target_group": {"label": "Target group", "keys": ["targetGroup"]},
}


def format_case_details(
    overview: Dict[str, Any],
    *,
    case_ref: str,
    fields: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Build a natural-language answer (+ structured details) for case field asks.
    fields=None → full snapshot; otherwise only requested canonical keys.
    """
    ov = overview if isinstance(overview, dict) else {}
    wanted = [f for f in (fields or list(CASE_DETAIL_CATALOG.keys())) if f in CASE_DETAIL_CATALOG]
    if not wanted:
        wanted = list(CASE_DETAIL_CATALOG.keys())

    details: Dict[str, Any] = {}
    lines: List[str] = []
    for key in wanted:
        meta = CASE_DETAIL_CATALOG[key]
        value = None
        for src in meta["keys"]:
            raw = ov.get(src)
            if raw is not None and raw != "" and raw != "—":
                value = raw
                break
        details[key] = value
        label = meta["label"]
        if value is None or value == "":
            lines.append(f"{label}: not set on Broker Portal for {case_ref}.")
        else:
            lines.append(f"{label}: {value}.")

    if fields and len(fields) == 1 and wanted:
        # Single-field ask → one clear sentence
        key = wanted[0]
        label = CASE_DETAIL_CATALOG[key]["label"]
        value = details.get(key)
        if value is None or value == "":
            text = f"I couldn't find a {label.lower()} on {case_ref} in Broker Portal."
        else:
            text = f"The {label.lower()} for {case_ref} is {value}."
    elif fields:
        text = "\n".join(lines)
    else:
        head = f"{case_ref}: {ov.get('clientName') or '—'} · status {ov.get('status') or '—'} · "
        head += f"premium {ov.get('totalPremium') or '—'} · {ov.get('censusVolume') or 0} members."
        extras = []
        if ov.get("policyStartDate"):
            extras.append(f"policy start {ov['policyStartDate']}")
        if ov.get("issuanceDate"):
            extras.append(f"issuance {ov['issuanceDate']}")
        if ov.get("productName"):
            extras.append(str(ov["productName"]))
        if ov.get("networkName"):
            extras.append(f"network {ov['networkName']}")
        if ov.get("emirate"):
            extras.append(str(ov["emirate"]))
        if ov.get("brokerCompanyName") or ov.get("brokerName"):
            extras.append(f"broker {ov.get('brokerCompanyName') or ov.get('brokerName')}")
        text = head if not extras else head + "\n" + " · ".join(extras) + "."

    return {"text": text, "details": details, "overview": ov}


def fetch_portal_bundle(
    numeric_id: str,
    *,
    include_tobs: bool = True,
    include_variations: bool = True,
) -> Dict[str, Any]:
    """Pull live portal context in parallel. Skip TOB/variation calls when not needed."""
    # Warm auth once before spawning threads so all parallel calls share the cached JWT.
    _creator().ensure_auth()

    def _safe_assigned() -> Optional[Dict[str, Any]]:
        try:
            from app.agents.intake.portal_actions.handlers import execute_list_assigned_variations

            return execute_list_assigned_variations(str(numeric_id))
        except Exception as exc:
            log.warning("assigned variations failed for %s: %s", numeric_id, exc)
            return None

    raw_tobs: Any = None
    assigned_raw: Optional[Dict[str, Any]] = None
    if include_tobs or include_variations:
        import contextvars

        def as_caller(fn, *a):
            # Each worker acts as the signed-in user (a bare thread has no acting user → service creds).
            return pool.submit(contextvars.copy_context().run, fn, *a)

        with ThreadPoolExecutor(max_workers=3) as pool:
            f_ov = as_caller(fetch_case_overview, numeric_id)
            f_tob = as_caller(fetch_case_tobs, numeric_id) if include_tobs else None
            f_var = as_caller(_safe_assigned) if include_variations else None
            overview = f_ov.result()
            raw_tobs = f_tob.result() if f_tob is not None else None
            assigned_raw = f_var.result() if f_var is not None else None
    else:
        overview = fetch_case_overview(numeric_id)

    members = normalize_overview_members(overview)
    tobs: List[Dict[str, Any]] = []
    variations: List[Dict[str, Any]] = []
    if include_tobs:
        tobs = normalize_tobs(raw_tobs)
        if not tobs:
            tobs = normalize_tobs(overview.get("tobs") or overview.get("tobList"))
    if include_variations:
        variations = fetch_assigned_variations(numeric_id, overview, assigned_raw=assigned_raw)
    loadings = normalize_loadings(overview.get("loadingInfo"))
    return {
        "overview": normalize_case_overview(overview, member_count=len(members)),
        "members": members,
        "tobs": tobs,
        "variations": variations,
        "loadings": loadings,
    }


def find_portal_row_by_case_number(case_number: str) -> Optional[Dict[str, Any]]:
    """Locate a portal Active Cases row by case number (for ensure-on-open)."""
    creator = _creator()
    creator.ensure_auth()
    key = (case_number or "").strip()
    if not key:
        return None
    want = key.upper().replace(" ", "")
    first: Optional[Dict[str, Any]] = None
    # Active Cases lists only the latest version: an older one (V2 when V10 exists) needs includeAllVersions.
    for all_versions in (False, True):
        payload = _filter_payload(1, 20, include_archived=False)
        payload["caseNumber"] = key
        payload["keyword"] = key
        payload["includeAllVersions"] = all_versions
        resp = creator.http.post(
            f"{creator.broker_base}/api/case/gets",
            headers=_headers(creator),
            json=payload,
        )
        body = creator._unwrap(resp, expect_success=True)
        data = body.get("data") if isinstance(body, dict) else {}
        items = (data or {}).get("items") or []
        for row in items:
            if not isinstance(row, dict):
                continue
            disp = _display_id(row).replace(" ", "")
            if disp == want or disp.replace("-", "") == want.replace("-", ""):
                return row
            if str(row.get("id") or "") == key:
                return row
        if first is None and items and isinstance(items[0], dict):
            first = items[0]
    return first


def _older_version_row(key: str, family_row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Active Cases (even with includeAllVersions) lists only a family's latest version, so V2 of a case that is
    now at V10 is never found there: walk the version chain, then describe that version from its overview."""
    try:
        from app.agents.intake.portal_actions.handlers import _resolve_cs_version_family, get_case_overview

        hit = _resolve_cs_version_family(key)
        if not hit or str(hit[1]).upper().replace(" ", "") != key:
            return None
        ov = get_case_overview(hit[0])
    except Exception:
        return None
    m = re.search(r"-V(\d+)$", key)
    return {
        **(family_row or {}),
        "id": int(hit[0]),
        "caseNumber": key,
        "versionNumber": int(m.group(1)) if m else None,
        "status": ov.get("caseStatusID") or (family_row or {}).get("status"),
        "displayStatus": ov.get("caseStatusName") or (family_row or {}).get("displayStatus"),
        "clientName": ov.get("clientName") or (family_row or {}).get("clientName"),
    }


def ensure_intake_case(db: Session, case_ref: str) -> IntakeCase:
    """Return intake case, creating from Broker Portal Active Cases if needed."""
    key = (case_ref or "").strip().upper()
    if key.startswith("CS") and not key.startswith("CS-"):
        key = "CS-" + key[2:]
    case = db.query(IntakeCase).filter(IntakeCase.case_ref == key).first()
    if case is None:
        case = db.query(IntakeCase).filter(IntakeCase.portal_case_id == key).first()
    if case is not None:
        return case

    row = find_portal_row_by_case_number(key)
    if re.search(r"-V\d+$", key) and (not row or _display_id(row).replace(" ", "") != key):
        row = _older_version_row(key, row) or row
    if not row:
        raise LookupError(f"Case {case_ref} not found in intake or Broker Portal Active Cases")
    index = _build_lookup(db)
    case, _action = upsert_portal_case(db, row, index=index)
    if case is None:
        raise LookupError(f"Could not import portal case {case_ref}")
    db.commit()
    db.refresh(case)
    return case


def hydrate_case_members(db: Session, case: IntakeCase, members: List[Dict[str, Any]]) -> None:
    """Write portal overview members onto the intake case for MaxAI (skipping DB writes when unchanged)."""
    if not members:
        return
    # Read the stored rows directly: the case.members relationship can be stale within one session.
    existing = list(
        db.query(IntakeMember).filter(IntakeMember.case_id == case.id).order_by(IntakeMember.id).all()
    )
    portal_only = case_origin(case) == ORIGIN_BROKER_PORTAL
    agent_extracted = [m for m in existing if (m.source or "") not in ("", "portal")]
    replace_all = portal_only or not agent_extracted

    def _sig_row(row: Dict[str, Any]) -> tuple:
        dob = row.get("dob")
        return (
            row.get("full_name") or "",
            dob.isoformat() if hasattr(dob, "isoformat") else (str(dob) if dob else ""),
            str(row.get("gender") or "")[:20],
            str(row.get("relation") or "")[:50],
            str(row.get("nationality") or "")[:100],
            str(row.get("emirate") or "")[:50],
            str(row.get("category") or "")[:50],
        )

    def _sig_model(m: IntakeMember) -> tuple:
        return (
            m.full_name or "",
            m.dob.isoformat() if m.dob else "",
            m.gender or "",
            m.relation or "",
            m.nationality or "",
            m.emirate or "",
            m.category or "",
        )

    existing_portal = existing if replace_all else [m for m in existing if (m.source or "") == "portal"]
    if len(existing_portal) == len(members) and [_sig_model(m) for m in existing_portal] == [_sig_row(r) for r in members]:
        return

    if not replace_all:
        _merge_portal_members(db, case, existing, members)
        return

    if replace_all:
        db.query(IntakeMember).filter(IntakeMember.case_id == case.id).delete(synchronize_session=False)
    else:
        db.query(IntakeMember).filter(IntakeMember.case_id == case.id, IntakeMember.source == "portal").delete(
            synchronize_session=False
        )
    db.flush()
    db.add_all(
        [
            IntakeMember(
                case_id=case.id,
                full_name=row.get("full_name"),
                dob=row.get("dob"),
                gender=(str(row.get("gender"))[:20] if row.get("gender") else None),
                relation=(str(row.get("relation"))[:50] if row.get("relation") else None),
                nationality=(str(row.get("nationality") or "")[:100] or None),
                emirate=(str(row.get("emirate") or "")[:50] or None),
                category=(str(row.get("category"))[:50] if row.get("category") else None),
                source="portal",
                confidence=row.get("confidence") if row.get("confidence") is not None else 1.0,
                extra={"portal_member_id": row.get("portal_member_id")},
            )
            for row in members
        ]
    )
    audit(
        db,
        "portal_members_synced",
        "case",
        case.case_ref,
        case_id=case.id,
        actor="portal_sync",
        details={
            "count": len(members),
            "previous_count": len(existing_portal),
            "replaced_all": replace_all,
        },
    )
    db.expire(case, ["members"])  # bulk delete bypassed the session; reload the relationship on next access


def _person_key(name: Any) -> str:
    return " ".join(re.sub(r"[^a-z ]+", " ", str(name or "").lower()).split())


def _merge_portal_members(db: Session, case: IntakeCase, existing: List[IntakeMember], members: List[Dict[str, Any]]) -> None:
    """
    A case Max built from an email/census is the same people the portal now lists: link each portal member to the
    member Max already has (same name, and same DOB when both are known) instead of adding a second copy, so the
    MAF, triage and documents keep one row per person. Portal values win for the fields the portal holds.
    """
    by_pid = {(m.extra or {}).get("portal_member_id"): m for m in existing if (m.extra or {}).get("portal_member_id")}
    if len(by_pid) == len(members) and not [m for m in existing if (m.source or "") == "portal" and m not in by_pid.values()]:
        def same(m: IntakeMember, row: Dict[str, Any]) -> bool:
            return (m.full_name or "") == (row.get("full_name") or "") and (not row.get("dob") or m.dob == row.get("dob")) \
                and all(not row.get(a) or str(getattr(m, a) or "") == str(row[a])[:n]
                        for a, n in (("gender", 20), ("relation", 50), ("nationality", 100), ("emirate", 50), ("category", 50)))
        if all(r.get("portal_member_id") in by_pid and same(by_pid[r["portal_member_id"]], r) for r in members):
            return
    unclaimed = list(existing)
    seen_portal_rows: List[IntakeMember] = []
    added = updated = 0
    for row in members:
        dob = row.get("dob")
        pid = row.get("portal_member_id")
        match = next((m for m in unclaimed if pid and (m.extra or {}).get("portal_member_id") == pid), None)
        if match is None:
            match = next(
                (m for m in unclaimed if _person_key(m.full_name) == _person_key(row.get("full_name"))
                 and (not m.dob or not dob or m.dob == dob)),
                None,
            )
        if match is None:
            match = IntakeMember(case_id=case.id, source="portal", confidence=1.0, extra={})
            db.add(match)
            added += 1
        else:
            unclaimed.remove(match)
            updated += 1
        match.full_name = row.get("full_name") or match.full_name
        match.dob = dob or match.dob
        for attr, size in (("gender", 20), ("relation", 50), ("nationality", 100), ("emirate", 50), ("category", 50)):
            if row.get(attr):
                setattr(match, attr, str(row[attr])[:size])
        match.extra = {**(match.extra or {}), "portal_member_id": pid}
        seen_portal_rows.append(match)
    removed = 0
    for m in unclaimed:
        if (m.source or "") == "portal":  # gone from the portal
            db.delete(m)
            removed += 1
    db.flush()
    audit(
        db,
        "portal_members_synced",
        "case",
        case.case_ref,
        case_id=case.id,
        actor="portal_sync",
        details={"count": len(members), "linked": updated, "added": added, "removed": removed, "merged": True},
    )
    db.expire(case, ["members"])


def _is_fresh(hydrated_at: Any, max_age_seconds: Optional[float]) -> bool:
    if max_age_seconds is None or not hydrated_at:
        return False
    try:
        ts = datetime.fromisoformat(str(hydrated_at).replace("Z", "+00:00"))
        age = (datetime.utcnow() - ts.replace(tzinfo=None)).total_seconds()
        return 0 <= age <= max_age_seconds
    except Exception:
        return False


def hydrate_case_from_portal(
    db: Session,
    case: IntakeCase,
    *,
    include_tobs: bool = True,
    include_variations: bool = True,
    max_age_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Fetch overview/TOBs/variations and store on the case for MaxAI + UI."""
    stored_ctx = (case.details or {}).get("portal_context") or {}
    if max_age_seconds is not None and stored_ctx.get("overview") and _is_fresh(stored_ctx.get("hydrated_at"), max_age_seconds):
        return stored_ctx

    numeric = resolve_numeric_id(case)
    if not numeric:
        # Try to resolve via Active Cases search
        row = find_portal_row_by_case_number(case.case_ref or case.portal_case_id or "")
        if row and row.get("id"):
            details = dict(case.details or {})
            details["portal_numeric_id"] = str(row["id"])
            case.details = details
            if not case.portal_case_id:
                case.portal_case_id = _display_id(row)
            numeric = str(row["id"])
            db.flush()
    if not numeric:
        return {"members": [], "tobs": [], "variations": [], "loadings": None, "overview": {}}

    bundle = fetch_portal_bundle(
        numeric, include_tobs=include_tobs, include_variations=include_variations
    )
    hydrate_case_members(db, case, bundle.get("members") or [])
    details = dict(case.details or {})
    prev = dict(details.get("portal_context") or {})
    details["portal_context"] = {
        "overview": bundle.get("overview"),
        "tobs": bundle.get("tobs") if include_tobs else (prev.get("tobs") or []),
        "variations": bundle.get("variations") if include_variations else (prev.get("variations") or []),
        "loadings": bundle.get("loadings"),
        "hydrated_at": datetime.utcnow().isoformat() + "Z",
    }
    # Keep sync meta census in line with overview
    census = (bundle.get("overview") or {}).get("censusVolume")
    if census is not None:
        sync = dict(details.get("portal_sync") or {})
        sync["census_volume"] = census
        details["portal_sync"] = sync
    ov = bundle.get("overview") or {}
    if ov.get("clientName") and not case.client_name:
        case.client_name = ov["clientName"]
    if ov.get("brokerName") and not case.broker_name:
        case.broker_name = ov["brokerName"]
    if ov.get("networkName") and not case.plan_requested:
        case.plan_requested = ov["networkName"]
    case.details = details
    db.flush()
    return bundle


def upsert_portal_rows(db: Session, rows: List[Dict[str, Any]]) -> Dict[str, int]:
    """Upsert a batch of Active Cases rows (used after live list + periodic sync)."""
    index = _build_lookup(db)
    created = updated = skipped = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            _case, action = upsert_portal_case(db, row, index=index)
            if action == "created":
                created += 1
            elif action == "updated":
                updated += 1
            else:
                skipped += 1
        except Exception as exc:
            log.warning("auto upsert failed: %s", exc)
            try:
                db.rollback()
                index = _build_lookup(db)
            except Exception:
                pass
            skipped += 1
    db.commit()
    return {"created": created, "updated": updated, "skipped": skipped}


def sync_recent_portal_cases(db: Session, *, pages: int = 3, page_size: int = 200) -> Dict[str, Any]:
    """Periodic catch-up: refresh the newest Active Cases pages into intake for MaxAI."""
    from app.integrations.portal_case_sync import fetch_portal_cases_page

    creator = _creator()
    creator.ensure_auth()
    all_rows: List[Dict[str, Any]] = []
    portal_total = 0
    for page in range(1, pages + 1):
        items, portal_total = fetch_portal_cases_page(
            creator, page_no=page, page_size=page_size, include_archived=False
        )
        if not items:
            break
        all_rows.extend(items)
        if len(items) < page_size:
            break
    stats = upsert_portal_rows(db, all_rows)
    return {"ok": True, "fetched": len(all_rows), "portal_total": portal_total, **stats}
