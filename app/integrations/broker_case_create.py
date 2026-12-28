"""
Orchestrate real broker-portal case creation using the same API chain as the
Broker Portal Frontend wizard (ClientApp redux/slices/case.ts):

  1. Auth (JWT login or static token)
  2. GET  /api/case/case-lookups
  3. POST {AI}/api/v1/tobs/analyze-tob?total_members=N   (manual=true when no TOB)
  4. POST /api/case/upload-census                        (synthesized or attached xlsx)
  5. POST /api/variation/get-plan-detail                 (per category)
  6. Optional: extract-benefits + plan-variations when TOB present
  7. POST /api/case/add                                  → numeric portal case id

This replaces the fictional POST /api/individual/cases path.
"""
from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

_AUTH_LOCK = threading.Lock()
# (broker_base, email) -> (token, expires_monotonic)
_TOKEN_CACHE: Dict[Tuple[str, str], Tuple[str, float]] = {}
_TOKEN_TTL_SECONDS = 20 * 60.0
# (broker_base, email) -> (retry_after_monotonic, last_error): prevents hammering /api/auth/login during lockouts.
_LOGIN_BACKOFF: Dict[Tuple[str, str], Tuple[float, str]] = {}
_LOGIN_BACKOFF_SECONDS = 15 * 60.0
from app.config import settings
from app.integrations.census_xlsx import build_census_xlsx_bytes
from app.integrations.family_units import (
    family_unit_summary,
    normalize_individual_relations,
    validate_individual_family,
)
from app.integrations.portal_errors import PortalActionError


class BrokerCaseCreateError(RuntimeError):
    pass


class PortalPermissionError(PortalActionError, BrokerCaseCreateError):
    """The signed-in user's Broker Portal token was refused (no permission, or session no longer valid)."""


# Portal endpoint -> what the user was trying to do, for the refusal message.
_ACTION_WORDS = (
    ("/api/case/add", "create cases"),
    ("/api/case/update", "edit cases"),
    ("/api/case/clone", "clone cases"),
    ("variation", "change variations"),
    ("/api/case-member", "change case members"),
    ("/api/case/upload", "upload case documents"),
    ("/api/case/assign-broker", "reassign brokers"),
    ("/api/case/move", "change case status"),
    ("/api/plan", "manage plans"),
    ("/api/user", "manage users"),
    ("/api/case", "access this case"),
)


def _portal_host() -> str:
    return httpx.URL(settings.BROKER_PORTAL_API_URL or "http://invalid").host


def _check_portal_permission(resp: httpx.Response) -> None:
    """Refuse politely when the portal denies the acting user's token (403) or no longer accepts it (401)."""
    if resp.status_code not in (401, 403) or resp.request.url.host != _portal_host():
        return
    from app.integrations.portal_session import acting_user

    user = acting_user()
    if not user:
        return  # service account: BrokerCaseCreator re-logs in on 401
    path = resp.request.url.path.lower()
    action = next((words for key, words in _ACTION_WORDS if key in path), "do this on the Broker Portal")
    if resp.status_code == 403:
        raise PortalPermissionError(
            f"Sorry, your Broker Portal account ({user}) doesn't have permission to {action}, so I haven't "
            "changed anything. If you need this, please ask your administrator to grant you access."
        )
    raise PortalPermissionError(
        "Your Broker Portal session has expired or is no longer valid, so I haven't changed anything. "
        "Please sign in to Max again and then retry."
    )


_SHARED_HTTP = httpx.Client(
    timeout=120.0,
    limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
    event_hooks={"response": [_check_portal_permission]},
)


def _server_date(d: Optional[date] = None) -> str:
    d = d or (date.today() + timedelta(days=14))
    return f"{d.isoformat()}T00:00:00.000Z"


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _pick_dropdown(items: Sequence[Dict[str, Any]], *needles: str, default: Any = None) -> Any:
    """Match DropDownItem by title/label containing any needle (case-insensitive)."""
    lowered = [n.lower() for n in needles if n]
    for item in items or []:
        title = str(item.get("title") or item.get("label") or item.get("name") or "").lower()
        value = item.get("value") if item.get("value") is not None else item.get("id")
        if any(n in title for n in lowered):
            try:
                return int(value)
            except (TypeError, ValueError):
                return value
    if default is not None:
        return default
    if items:
        value = items[0].get("value") if items[0].get("value") is not None else items[0].get("id")
        try:
            return int(value)
        except (TypeError, ValueError):
            return value
    return None


def _file_to_tob_entry(path: str, category: str = "A", location: str = "Dubai") -> Dict[str, Any]:
    raw = Path(path).read_bytes()
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    b64 = base64.b64encode(raw).decode("ascii")
    return {
        "path": os.path.basename(path),
        "preview": f"data:{mime};base64,{b64}",
        "category": category,
        "location": location,
    }


# One case runs the same TOB through analyze / extract / variations up to three times (intake TOB step,
# case create, post-create TOB upload); each AI call takes 30–70s, so identical inputs reuse the answer.
_AI_CACHE: Dict[str, Tuple[float, Any]] = {}
_AI_CACHE_TTL_SECONDS = 30 * 60.0
_AI_CACHE_LOCK = threading.Lock()


def _ai_cache_key(kind: str, paths: Sequence[str] = (), **params: Any) -> str:
    import hashlib

    h = hashlib.sha256(kind.encode())
    for p in paths:
        h.update(hashlib.sha256(Path(p).read_bytes()).digest())
    h.update(json.dumps(params, sort_keys=True, default=str).encode())
    return h.hexdigest()


def _ai_cache_get(key: str) -> Any:
    import copy

    with _AI_CACHE_LOCK:
        hit = _AI_CACHE.get(key)
        if hit and time.time() - hit[0] < _AI_CACHE_TTL_SECONDS:
            return copy.deepcopy(hit[1])
        _AI_CACHE.pop(key, None)
    return None


def _ai_cache_put(key: str, value: Any) -> None:
    import copy

    if not value or (isinstance(value, dict) and (value.get("isSuccess") is False or set(value) == {"raw"})):
        return
    with _AI_CACHE_LOCK:
        now = time.time()
        for k in [k for k, (t, _) in _AI_CACHE.items() if now - t >= _AI_CACHE_TTL_SECONDS]:
            _AI_CACHE.pop(k, None)
        _AI_CACHE[key] = (now, copy.deepcopy(value))


class BrokerCaseCreator:
    """HTTP client that mirrors the frontend new-case wizard."""

    def __init__(
        self,
        *,
        broker_base: Optional[str] = None,
        ai_base: Optional[str] = None,
        token: Optional[str] = None,
        email: Optional[str] = None,
        password: Optional[str] = None,
        http: Optional[httpx.Client] = None,
        user_bound: bool = False,
        service: bool = False,
    ):
        self.broker_base = (broker_base or settings.BROKER_PORTAL_API_URL or "").rstrip("/")
        self.ai_base = (ai_base or settings.BROKER_PORTAL_AI_URL or settings.BROKER_PORTAL_API_URL or "").rstrip("/")
        if token is None and not service:
            from app.integrations.portal_session import PortalLoginError, acting_user_token

            try:
                token = acting_user_token()
            except PortalLoginError as exc:
                raise BrokerCaseCreateError(str(exc)) from exc
            user_bound = user_bound or token is not None
        # A user-bound creator only ever acts as that user; it never falls back to service credentials.
        self._user_bound = user_bound
        self._token = token or settings.BROKER_PORTAL_API_TOKEN
        self._email = email or settings.BROKER_PORTAL_EMAIL
        self._password = password or settings.BROKER_PORTAL_PASSWORD
        self.http = http or _SHARED_HTTP
        self._lookups: Optional[Dict[str, Any]] = None

    # ------------------------------------------------------------------ auth
    def _auth_cache_key(self) -> Optional[Tuple[str, str]]:
        if self.broker_base and self._email:
            return (self.broker_base, self._email.lower())
        return None

    def invalidate_auth(self) -> None:
        self._token = None
        self._skip_stored_session = True
        key = self._auth_cache_key()
        if key:
            with _AUTH_LOCK:
                _TOKEN_CACHE.pop(key, None)

    def _stored_portal_session_token(self, *, any_admin: bool = False) -> Optional[str]:
        """A real Max sign-in instead of the service password: this email's own session, or (any_admin) the session
        of any administrator signed in to Max. Admins see every case on the portal, like the service account."""
        if getattr(self, "_skip_stored_session", False):
            return None
        try:
            from app.agents.db import agent_session
            from app.integrations.portal_session import any_admin_token, get_session

            with agent_session() as sdb:
                if any_admin:
                    return any_admin_token(sdb)
                sess = get_session(sdb, self._email) if self._email else None
            if sess and sess.get("token"):
                return str(sess["token"])
        except Exception:
            return None
        return None

    def ensure_auth(self) -> str:
        if self._token:
            return self._token
        if self._user_bound:
            raise BrokerCaseCreateError("Broker Portal session expired. Sign in to Max again.")
        key = self._auth_cache_key()
        if key:
            with _AUTH_LOCK:
                cached = _TOKEN_CACHE.get(key)
                if cached and cached[1] > time.monotonic():
                    self._token = cached[0]
                    return self._token
        stored = self._stored_portal_session_token() or self._stored_portal_session_token(any_admin=True)
        if stored:
            self._token = stored
            if key:
                with _AUTH_LOCK:
                    _TOKEN_CACHE[key] = (stored, time.monotonic() + 300.0)
            return stored
        if not self._email or not self._password:
            raise BrokerCaseCreateError(
                "Broker portal auth missing: no administrator is signed in to Max, and "
                "BROKER_PORTAL_EMAIL + BROKER_PORTAL_PASSWORD are not set"
            )
        if not self.broker_base:
            raise BrokerCaseCreateError("BROKER_PORTAL_API_URL is not set")
        return self._password_login(key)

    def _password_login(self, key: Optional[Tuple[str, str]]) -> str:
        with _AUTH_LOCK:
            # Double-check after acquiring lock so concurrent requests share one login
            if key:
                cached = _TOKEN_CACHE.get(key)
                if cached and cached[1] > time.monotonic():
                    self._token = cached[0]
                    return self._token
                backoff = _LOGIN_BACKOFF.get(key)
                if backoff and backoff[0] > time.monotonic():
                    mins = max(1, int((backoff[0] - time.monotonic()) // 60) + 1)
                    raise BrokerCaseCreateError(f"{backoff[1]} (login paused for ~{mins}m to avoid extending lockout)")
            payload = {
                "email": self._email,
                "password": self._password,
                "remember": True,
                "systemType": int(settings.BROKER_PORTAL_SYSTEM_TYPE or 1),
                "timeZoneOffset": 240,  # GST / Asia/Dubai
            }
            resp = self.http.post(f"{self.broker_base}/api/auth/login", json=payload)
            try:
                data = self._unwrap(resp, expect_success=True)
            except BrokerCaseCreateError as exc:
                low = str(exc).lower()
                if key and any(w in low for w in ("locked", "failed login", "invalid", "incorrect", "password")):
                    _LOGIN_BACKOFF[key] = (time.monotonic() + _LOGIN_BACKOFF_SECONDS, str(exc))
                raise
            if key:
                _LOGIN_BACKOFF.pop(key, None)
            token = (data.get("data") or {}).get("accessToken") or data.get("accessToken")
            if not token:
                raise BrokerCaseCreateError(f"Login succeeded but no accessToken: {data}")
            self._token = token
            if key:
                _TOKEN_CACHE[key] = (token, time.monotonic() + _TOKEN_TTL_SECONDS)
            return token

    def _headers(self, json_body: bool = True) -> Dict[str, str]:
        token = self.ensure_auth()
        headers = {"Authorization": f"bearer {token}"}
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _unwrap(self, resp: httpx.Response, expect_success: bool = False) -> Dict[str, Any]:
        if resp.status_code == 401:
            self.invalidate_auth()
        try:
            data = resp.json()
        except Exception:
            data = {"raw": resp.text}
        if resp.status_code >= 400:
            raise BrokerCaseCreateError(f"HTTP {resp.status_code}: {data}")
        if expect_success and isinstance(data, dict) and "isSuccess" in data and not data.get("isSuccess"):
            from app.integrations.portal_session import rejected_text

            if self._user_bound:
                raise BrokerCaseCreateError(rejected_text(data.get("message")) or str(data))
            raise BrokerCaseCreateError(data.get("message") or str(data))
        return data if isinstance(data, dict) else {"data": data}

    # -------------------------------------------------------------- lookups
    def get_lookups(self) -> Dict[str, Any]:
        if self._lookups is not None:
            return self._lookups
        resp = self.http.get(f"{self.broker_base}/api/case/case-lookups", headers=self._headers())
        body = self._unwrap(resp, expect_success=True)
        self._lookups = body.get("data") or body
        return self._lookups

    def _industry_id_for(self, case: Dict[str, Any], *, individual: bool = False) -> int:
        """Portal industryID from the case's stated industry; 0 when unknown (Ask Max asks before the next save).

        Individual / family policies have no employer industry, but the portal still refuses later case saves
        (e.g. binding a TOB) while industryID is 0, so they default to the portal's "Others".
        """
        raw = case.get("industry") or case.get("industry_id") or ("Others" if individual else None)
        if not raw:
            return 0
        try:
            from app.agents.intake.portal_actions.handlers import resolve_industry_id

            return int(resolve_industry_id(raw) or 0)
        except Exception:
            return 0

    def _keep_maxwell(self, analyze: Dict[str, Any], *, total_members: int, category: str, location: str) -> Dict[str, Any]:
        """Agent cases are one or two families (Individual), which are always MaxWell plans, whatever TOB was sent.

        analyze-tob already forces MaxWell for 1–2 families; if it ever recommends another product, use the
        no-TOB MaxWell recommendation instead, or nothing (lookups + BROKER_DEFAULT_PLAN_ID pick MaxWell).
        """
        maxwell_id = _pick_dropdown(self.get_lookups().get("products") or [], "maxwell", "max well") or _safe_int(
            settings.BROKER_DEFAULT_PRODUCT_ID
        )
        product_id = _safe_int(analyze.get("product_id"))
        if not maxwell_id or not product_id or int(product_id) == int(maxwell_id):
            return analyze
        print(f"DEBUG: analyze-tob picked product {product_id} for an Individual case; switching to MaxWell ({maxwell_id})")
        try:
            manual = self.analyze_tob(total_members=total_members, tob_paths=None, category=category, location=location, manual=True)
            if int(_safe_int(manual.get("product_id")) or 0) == int(maxwell_id):
                return manual
        except Exception as exc:
            print(f"DEBUG: manual MaxWell analyze-tob failed: {exc}")
        return {"product_id": maxwell_id, "plan_id": None, "recommendations": []}

    def _resolve_ids(self, case: Dict[str, Any], analyze: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        lookups = self.get_lookups()
        emirate_name = (case.get("emirate") or (case.get("members") or [{}])[0].get("emirate") or "Dubai")
        states = lookups.get("states") or lookups.get("emirates") or []
        products = lookups.get("products") or []
        networks = lookups.get("networks") or lookups.get("claimHandlers") or []
        insurers = lookups.get("insurers") or []
        target_groups = lookups.get("targetGroups") or []
        currencies = lookups.get("currencies") or []
        frequencies = lookups.get("premiumFrequencies") or lookups.get("frequencies") or []
        references = lookups.get("references") or []
        client_statuses = lookups.get("clientStatuses") or []

        analyze0 = analyze or {}
        # Individual / MaxWell agent: always prefer MaxWell / Individual product when resolving IDs.
        product_id = (
            _safe_int(analyze0.get("product_id"))
            or _pick_dropdown(products, "maxwell", "max well", "individual")
            or _safe_int(settings.BROKER_DEFAULT_PRODUCT_ID)
        )
        network_id = (
            _safe_int(analyze0.get("claim_handler_id"))
            or _safe_int(settings.BROKER_DEFAULT_NETWORK_ID)
            or _pick_dropdown(networks, "neuron", "nas", "nextcare")
        )
        target_group_id = (
            _safe_int(analyze0.get("policy_holder_type_id"))
            or _safe_int(settings.BROKER_DEFAULT_TARGET_GROUP_ID)
            or _pick_dropdown(target_groups, "individual")
            or 1
        )
        insurer_id = (
            _safe_int(analyze0.get("insurer_id"))
            # Individual plans are MaxWell (MaxHealth) unless the broker / TOB says otherwise.
            or (individual_insurer_id(insurers) if int(target_group_id) == 1 else None)
            or _safe_int(settings.BROKER_DEFAULT_INSURER_ID)
            or _pick_dropdown(insurers, "orient", "daman", "sukoon", "neuron")
        )
        client_state_id = _pick_dropdown(states, str(emirate_name), "dubai") or _safe_int(
            settings.BROKER_DEFAULT_CLIENT_STATE_ID
        )
        currency_id = _pick_dropdown(currencies, "aed") or 2
        premium_frequency = _pick_dropdown(frequencies, "annual", "yearly") or 1
        # .NET enums: ClientStatusCategory NewClient=10 / ExistingClient=20 / Renewal=30;
        # QuotationFrom (Reference) Direct=0 / Broker=1 / Renewal=2.
        # The portal fixes ClientStatus to Individual (5) for the Individual policy-holder type.
        wanted = str(case.get("quotation_for") or "").lower()
        if int(target_group_id or 0) == 1:
            client_status = 5
        else:
            client_status = {"renewal": 30, "existing_client": 20}.get(wanted, 10)
        quotation_from = 2 if wanted == "renewal" else 1

        if not product_id or not network_id:
            raise BrokerCaseCreateError(
                f"Could not resolve product/network from analyze-tob or lookups "
                f"(product={product_id}, network={network_id}). "
                f"Set BROKER_DEFAULT_PRODUCT_ID / BROKER_DEFAULT_NETWORK_ID."
            )

        return {
            "productID": int(product_id),
            "networkID": int(network_id),
            "insurerID": int(insurer_id or 0),
            "targetGroupID": int(target_group_id),
            "clientStateID": int(client_state_id or 0),
            "currencyID": int(currency_id),
            "premiumFrequency": int(premium_frequency),
            "quotationFrom": int(quotation_from),
            "clientStatus": int(client_status),
            "emirate": str(emirate_name),
        }

    # -------------------------------------------------------------- AI steps
    def analyze_tob(
        self,
        *,
        total_members: int,
        tob_paths: Optional[List[str]] = None,
        category: str = "A",
        location: str = "Dubai",
        manual: bool = False,
    ) -> Dict[str, Any]:
        if not self.ai_base:
            raise BrokerCaseCreateError("BROKER_PORTAL_AI_URL is not set")
        tob_files: List[Dict[str, Any]] = []
        if not manual and tob_paths:
            for p in tob_paths:
                tob_files.append(_file_to_tob_entry(p, category=category, location=location))
        else:
            manual = True
        payload = {"tobFiles": tob_files, "manual": manual}
        url = f"{self.ai_base}/api/v1/tobs/analyze-tob?total_members={max(1, total_members)}"
        cache_key = _ai_cache_key(
            "analyze", [] if manual else list(tob_paths or []), total=max(1, total_members),
            category=category, location=location, manual=manual,
        )
        data = _ai_cache_get(cache_key)
        if data is None:
            # AI endpoint typically does not require broker JWT; send if we have one.
            headers = {"Content-Type": "application/json"}
            try:
                headers["Authorization"] = f"bearer {self.ensure_auth()}"
            except BrokerCaseCreateError:
                pass
            resp = self.http.post(url, json=payload, headers=headers)
            data = self._unwrap(resp)
            _ai_cache_put(cache_key, data)
        results = (
            (data.get("results") or {}).get("data")
            if isinstance(data.get("results"), dict)
            else data.get("results")
        )
        if not isinstance(results, list):
            results = ((data.get("data") or {}).get("results") or {}).get("data") or []
        first = results[0] if results else {}
        plan_rec = first.get("plan_recommendation") or {}
        return {
            "raw": data,
            "results": results,
            "product_id": first.get("product_id") or plan_rec.get("product_id"),
            "product": first.get("product") or plan_rec.get("product_name"),
            "claim_handler_id": first.get("claim_handler_id"),
            "claim_handler": first.get("claim_handler"),
            "insurer_id": first.get("insurer_id"),
            "insurer": first.get("insurer"),
            "policy_holder_type_id": first.get("policy_holder_type_id"),
            "policy_holder_type": first.get("policy_holder_type"),
            "plan_id": plan_rec.get("plan_id"),
            "plan_name": plan_rec.get("plan_name"),
            "category": first.get("category") or plan_rec.get("category") or "A",
            "recommendations": [
                {
                    "plan_id": str((r.get("plan_recommendation") or {}).get("plan_id") or ""),
                    "plan_name": (r.get("plan_recommendation") or {}).get("plan_name"),
                    "category": r.get("category") or (r.get("plan_recommendation") or {}).get("category") or "A",
                    "product_id": r.get("product_id"),
                    "claim_handler_id": r.get("claim_handler_id"),
                }
                for r in results
                if (r.get("plan_recommendation") or {}).get("plan_id")
            ],
        }

    def extract_benefits(self, tob_paths: List[str], category: str, location: str) -> Optional[Dict[str, Any]]:
        if not tob_paths or not self.ai_base:
            return None
        cache_key = _ai_cache_key("extract", list(tob_paths), category=category, location=location)
        cached = _ai_cache_get(cache_key)
        if cached is not None:
            return cached
        entries = [_file_to_tob_entry(p, category=category, location=location) for p in tob_paths]
        payload = {"tobFiles": {"current_tob": entries, "other_tob": []}}
        headers = {"Content-Type": "application/json"}
        try:
            headers["Authorization"] = f"bearer {self.ensure_auth()}"
        except BrokerCaseCreateError:
            pass
        resp = self.http.post(f"{self.ai_base}/api/v1/tobs/extract-benefits", json=payload, headers=headers)
        data = self._unwrap(resp)
        _ai_cache_put(cache_key, data)
        return data

    def plan_variations(
        self,
        extract_result: Dict[str, Any],
        *,
        female: bool,
        plan_id: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        if not extract_result or not self.ai_base:
            return None
        current = extract_result.get("current_tobs") or extract_result.get("current_tob") or []
        if isinstance(current, dict):
            current = [current]
        enriched: List[Dict[str, Any]] = []
        for item in current:
            if not isinstance(item, dict):
                continue
            entry = dict(item)
            pid = _safe_int(entry.get("plan_id")) or _safe_int(plan_id)
            if not pid:
                raise BrokerCaseCreateError(
                    "plan-variations requires plan_id on each TOB (from analyze-tob / plan recommendation)"
                )
            entry["plan_id"] = int(pid)
            if not entry.get("filename"):
                entry["filename"] = "tob.pdf"
            if not isinstance(entry.get("benefit_pointers"), dict):
                entry["benefit_pointers"] = entry.get("benefit_pointers") or {}
            enriched.append(entry)
        if not enriched:
            return None
        payload = {"current_tobs": enriched}
        cache_key = _ai_cache_key("variations", payload=payload, female=bool(female))
        cached = _ai_cache_get(cache_key)
        if cached is not None:
            return cached
        headers = {"Content-Type": "application/json"}
        try:
            headers["Authorization"] = f"bearer {self.ensure_auth()}"
        except BrokerCaseCreateError:
            pass
        resp = self.http.post(
            f"{self.ai_base}/api/v1/plan-variations/plans/variations?female={'true' if female else 'false'}",
            json=payload,
            headers=headers,
        )
        data = self._unwrap(resp)
        _ai_cache_put(cache_key, data)
        return data

    # ----------------------------------------------------------- .NET steps
    def upload_census(
        self,
        *,
        census_bytes: bytes,
        filename: str,
        network_id: int,
        product_id: int,
        target_group_id: int,
        policy_start: str,
    ) -> Dict[str, Any]:
        files = {"files": (filename, census_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
        data = {
            "networkID": str(network_id),
            "productID": str(product_id),
            "targetGroupCategoryID": str(target_group_id),
            "policyStartDate": policy_start,
        }
        headers = {"Authorization": f"bearer {self.ensure_auth()}"}
        resp = self.http.post(
            f"{self.broker_base}/api/case/upload-census",
            data=data,
            files=files,
            headers=headers,
        )
        body = self._unwrap(resp, expect_success=True)
        return body.get("data") or body

    def get_plan_detail(
        self,
        *,
        plan_id: int,
        policy_effective_date: str,
        members: List[Dict[str, Any]],
        industry_id: int = 0,
    ) -> Dict[str, Any]:
        payload = {
            "planID": plan_id,
            "policyEffectiveDate": policy_effective_date,
            "members": members,
            "industryID": industry_id,
        }
        resp = self.http.post(
            f"{self.broker_base}/api/variation/get-plan-detail",
            json=payload,
            headers=self._headers(),
        )
        body = self._unwrap(resp, expect_success=True)
        return body.get("data") or body

    def upload_tob_names(self, tob_paths: List[Any]) -> str:
        """Upload TOB binaries the way the wizard does, before /api/case/add.

        Each item is a path, or (path, display_filename).
        """
        if not tob_paths:
            return ""
        files = []
        handles = []
        try:
            for i, item in enumerate(tob_paths):
                if isinstance(item, (tuple, list)):
                    path, display = item[0], item[1]
                else:
                    path, display = item, Path(str(item)).name
                from app.integrations.portal_files import ensure_pdf

                path = ensure_pdf(str(path))  # upload-tobs accepts PDF only
                if display and Path(display).suffix.lower() != ".pdf":
                    display = f"{Path(display).stem}.pdf"
                fh = open(path, "rb")
                handles.append(fh)
                files.append(("files", (display or f"tob_{i}.pdf", fh, "application/pdf")))
            resp = self.http.post(
                f"{self.broker_base}/api/case/upload-tobs",
                files=files,
                headers={"Authorization": f"bearer {self.ensure_auth()}"},
            )
            body = self._unwrap(resp, expect_success=True)
            data = body.get("data") if isinstance(body, dict) else body
            return str(data or "").strip()
        finally:
            for fh in handles:
                try:
                    fh.close()
                except Exception:
                    pass

    def plan_addons(self, *, case_id: int, plan_id: int, member: Dict[str, Any], plan_level: int = 1) -> List[Dict[str, Any]]:
        """Add-on catalogue the portal uses for variation names (id, name, value)."""
        dob = member.get("dateofBirth") or member.get("dateOfBirth") or "1990-01-01"
        gender = member.get("gender") or member.get("genderID") or 1
        resp = self.http.get(
            f"{self.broker_base}/api/case-member/plan-benefits",
            params={
                "caseID": int(case_id),
                "planID": int(plan_id),
                "dateOfBirth": dob,
                "genderID": gender,
                "planLevel": plan_level,
            },
            headers=self._headers(),
        )
        body = resp.json() if resp.content else {}
        data = body.get("data") if isinstance(body, dict) else {}
        addons = (data or {}).get("addOnsList") if isinstance(data, dict) else None
        return addons if isinstance(addons, list) else []

    def apply_variations_to_case(
        self,
        case_id: str,
        plans_payload: List[Dict[str, Any]],
        *,
        benefit_matches: Optional[List[List[Dict[str, Any]]]] = None,
        extract_result: Optional[Dict[str, Any]] = None,
        tob_file_names: str = "",
    ) -> None:
        """Assign TOB-matched add-ons using the portal's own benefit name and coverage text."""
        numeric = str(case_id).strip()
        if not numeric.isdigit():
            return
        overview = self.http.get(
            f"{self.broker_base}/api/case/overview/{numeric}/1/0",
            headers=self._headers(),
        )
        body = overview.json() if overview.content else {}
        data = body.get("data") if isinstance(body, dict) else {}
        members = []
        if isinstance(data, dict):
            members = data.get("membersForDetailListView") or data.get("memberList") or []
        saved_ids: List[int] = []
        for index, plan in enumerate(plans_payload or []):
            matches = []
            if benefit_matches and index < len(benefit_matches):
                matches = benefit_matches[index] or []
            level = str(plan.get("planLevel") or "A").strip().upper()[:1] or "A"
            category_id = int(plan.get("planCategory") or (ord(level) - 64))
            plan_id = _safe_int(plan.get("planID"))
            member_ids = [
                int(m["id"])
                for m in members
                if m.get("id") and (
                    int(m.get("planLevelCategory") or category_id) == category_id
                    or str(m.get("planLevel") or "").upper().startswith(level)
                )
            ]
            if not member_ids:
                member_ids = [int(m["id"]) for m in members if m.get("id")]
            sample = next((m for m in members if m.get("id") in member_ids), None) or (members[0] if members else None)
            variations = []
            if plan_id and sample and matches:
                addons = self.plan_addons(
                    case_id=int(numeric),
                    plan_id=int(plan_id),
                    member=sample,
                    plan_level=category_id,
                )
                variations = _variations_from_plan_addons(addons, matches)
            if not variations or not member_ids:
                continue
            if member_ids:
                assign_rows = [
                    {"variationID": v["variationID"], "description": v.get("description") or ""}
                    for v in variations
                ]
                resp = self.http.post(
                    f"{self.broker_base}/api/case/assign-variations",
                    json={
                        "caseID": int(numeric),
                        "memberIDs": member_ids,
                        "categoryID": category_id,
                        "variations": assign_rows,
                        "emailForWishVariation": False,
                    },
                    headers=self._headers(),
                )
                print(
                    f"DEBUG: assign-variations case={numeric} cat={category_id} "
                    f"n={len(assign_rows)} status={resp.status_code} "
                    f"names={[v.get('description') for v in assign_rows[:8]]}"
                )
                # Add-on ids stay on the member, but the premium breakdown only
                # lists variation records. Create those under the add-on name.
                self._add_premium_variation_lines(
                    int(numeric),
                    member_ids,
                    category_id,
                    plan_id,
                    variations,
                )
                saved_ids.extend(int(v["variationID"]) for v in variations if v.get("variationID"))
        display_ids = self._assigned_variation_ids(numeric)
        if display_ids:
            self._store_ai_variation_ids(numeric, display_ids)
        elif saved_ids:
            self._store_ai_variation_ids(numeric, saved_ids)
        if extract_result and tob_file_names:
            self.save_tob_benefits_cache(numeric, extract_result, tob_file_names)

    def _add_premium_variation_lines(
        self,
        case_id: int,
        member_ids: List[int],
        category_id: int,
        plan_id: Optional[int],
        variations: List[Dict[str, Any]],
    ) -> None:
        """Create premium-breakdown rows titled with the portal benefit name.

        additionalPremium 0 is rejected. 0.01 is stored and the overview shows 0.00,
        so the base premium does not change.
        """
        if not member_ids or not variations:
            return
        existing = self._assigned_variation_rows(case_id, plan_id, category_id, member_ids)
        already = set()
        for row in existing:
            label = str(row.get("variationName") or row.get("name") or "")
            label = label.split("(+")[0].split("(-")[0].strip().lower()
            if label:
                already.add(label)
        for item in variations:
            name = str(item.get("name") or "").strip()
            coverage = str(item.get("description") or "").strip()
            if not name or name.lower() in already:
                continue
            payload = {
                "categoryID": _premium_category_id(name),
                "name": name,
                "coverage": coverage,
                "additionalPremium": 0.01,
                "isPercentage": False,
                "isReduction": False,
                "benefitName": name,
                "benefitNote": coverage,
                "caseID": int(case_id),
                "memberIDs": [int(mid) for mid in member_ids],
                "planLevelCategoryID": int(category_id),
            }
            resp = self.http.post(
                f"{self.broker_base}/api/case/add-custom-variation",
                json=payload,
                headers=self._headers(),
            )
            print(
                f"DEBUG: premium variation case={case_id} {name}={coverage} "
                f"status={resp.status_code} {(resp.text or '')[:120]}"
            )
            already.add(name.lower())

    def _assigned_variation_rows(
        self,
        case_id: int,
        plan_id: Optional[int],
        category_id: int,
        member_ids: List[int],
    ) -> List[Dict[str, Any]]:
        if not plan_id or not member_ids:
            return []
        resp = self.http.post(
            f"{self.broker_base}/api/variation/get-assigned-variations",
            json={
                "caseID": int(case_id),
                "planID": int(plan_id),
                "planCategoryID": int(category_id),
                "memberIDs": [int(mid) for mid in member_ids],
            },
            headers=self._headers(),
        )
        data = (resp.json() or {}).get("data") if resp.content else None
        return data if isinstance(data, list) else []

    def _assigned_variation_ids(self, case_id: str) -> List[int]:
        overview = self.http.get(
            f"{self.broker_base}/api/case/overview/{case_id}/1/0",
            headers=self._headers(),
        )
        data = (overview.json() or {}).get("data") if overview.content else {}
        members = data.get("membersForDetailListView") if isinstance(data, dict) else []
        if not members:
            return []
        member = members[0]
        rows = self._assigned_variation_rows(
            int(case_id),
            _safe_int(member.get("planID")),
            int(member.get("planLevelCategory") or 1),
            [int(member["id"])],
        )
        ids = []
        for row in rows:
            vid = _safe_int(row.get("variationID"))
            if vid and vid > 0:
                ids.append(int(vid))
        return list(dict.fromkeys(ids))

    def _store_ai_variation_ids(self, case_id: str, variation_ids: List[int]) -> None:
        """Point the overview stars at the add-on ids whose names we just saved."""
        got = self.http.get(
            f"{self.broker_base}/api/case/get/{case_id}",
            headers=self._headers(),
        )
        data = (got.json() or {}).get("data") if got.content else None
        if not isinstance(data, dict):
            return
        payload = dict(data)
        payload["caseID"] = int(case_id)
        overview = self.http.get(
            f"{self.broker_base}/api/case/overview/{case_id}/1/0",
            headers=self._headers(),
        )
        ov = (overview.json() or {}).get("data") if overview.content else {}
        plan_id = None
        if isinstance(ov, dict):
            members = ov.get("membersForDetailListView") or []
            if members:
                plan_id = members[0].get("planID")
            prev = ov.get("aiRecommendations") or []
            if prev and isinstance(prev, list) and prev[0].get("plan_id"):
                plan_id = plan_id or prev[0].get("plan_id")
        payload["aiRecommendations"] = [
            {
                "plan_id": str(plan_id or ""),
                "category": "A",
                "variation_ids": list(dict.fromkeys(int(v) for v in variation_ids)),
            }
        ]
        resp = self.http.post(
            f"{self.broker_base}/api/case/update",
            json=payload,
            headers=self._headers(),
        )
        print(f"DEBUG: aiRecommendations update {resp.status_code} {(resp.text or '')[:180]}")

    def save_tob_benefits_cache(
        self, case_id: str, extract_result: Dict[str, Any], tob_file_names: str
    ) -> None:
        current = extract_result.get("current_tobs") or extract_result.get("current_tob") or []
        if isinstance(current, dict):
            current = [current]
        for item in current or []:
            if not isinstance(item, dict):
                continue
            category = str(item.get("category") or "A").strip().upper()[:1] or "A"
            pointers = item.get("benefit_pointers") or {}
            if not isinstance(pointers, dict) or not pointers:
                continue
            benefits = {
                "current": [
                    {"benefitName": name, "value": value, "description": value}
                    for name, value in pointers.items()
                ],
                "other": [],
            }
            self.http.post(
                f"{self.broker_base}/api/case/tob-benefits-cache/save",
                json={
                    "caseID": int(case_id),
                    "category": category,
                    "benefitsJson": json.dumps(benefits),
                    "currentTobFilePath": tob_file_names,
                    "otherTobFilePath": "",
                },
                headers=self._headers(),
            )

    def add_case(self, payload: Dict[str, Any]) -> str:
        resp = self.http.post(
            f"{self.broker_base}/api/case/add",
            json=payload,
            headers=self._headers(),
        )
        body = self._unwrap(resp, expect_success=True)
        case_id = body.get("data")
        if case_id is None:
            raise BrokerCaseCreateError(f"/api/case/add returned no case id: {body}")
        return str(case_id)

    # -------------------------------------------------------------- public
    def create_case(self, case: Dict[str, Any]) -> str:
        if not self.broker_base:
            raise BrokerCaseCreateError("BROKER_PORTAL_API_URL is not set")

        members_in = list(case.get("members") or [])
        if not members_in:
            raise BrokerCaseCreateError("Cannot create portal case without members")

        attachments = list(case.get("attachments") or [])
        def _is_tob(a: Dict[str, Any]) -> bool:
            dtype = str(a.get("doc_type") or "").lower()
            name = str(a.get("filename") or "").lower()
            if dtype in ("tob", "table_of_benefits", "benefits", "benefit"):
                return True
            if "tob" in name or "table of benefit" in name or "table_of_benefit" in name:
                return True
            if "benefit schedule" in name or "cigna" in name:
                return True
            if name.endswith(".pdf") and any(
                k in name for k in ("benefit", "schedule", "sc.pdf", "policy wording")
            ):
                return True
            return False

        from app.integrations.portal_files import PortalFileError, ensure_pdf

        tob_files = []
        for a in attachments:
            if not (a.get("storage_path") and _is_tob(a) and Path(a["storage_path"]).is_file()):
                continue
            name = a.get("filename") or Path(a["storage_path"]).name
            try:
                # The portal reads TOBs as PDF only: Word / Excel / image TOBs are rendered to PDF first.
                pdf = ensure_pdf(a["storage_path"])
            except PortalFileError as exc:
                raise BrokerCaseCreateError(str(exc)) from exc
            tob_files.append((pdf, f"{Path(name).stem}.pdf" if pdf != a["storage_path"] else name))
        tob_paths = [p for p, _name in tob_files]
        def _is_xlsx_census(a: Dict[str, Any]) -> bool:
            """Portal upload-census only accepts .xlsx (not PDF / .xls / images)."""
            name = str(a.get("filename") or Path(a.get("storage_path") or "").name).lower()
            return name.endswith(".xlsx")

        # Prefer an attached .xlsx census; otherwise synthesize from extracted members.
        census_att = next(
            (
                a
                for a in attachments
                if a.get("storage_path")
                and str(a.get("doc_type") or "").lower() == "census"
                and Path(a["storage_path"]).is_file()
                and _is_xlsx_census(a)
            ),
            None,
        )
        if census_att is None:
            # Fallback: any .xlsx attachment named like a census (even if doc_type missed).
            census_att = next(
                (
                    a
                    for a in attachments
                    if a.get("storage_path")
                    and Path(a["storage_path"]).is_file()
                    and _is_xlsx_census(a)
                    and any(
                        k in str(a.get("filename") or "").lower()
                        for k in ("census", "member", "enrol", "enroll")
                    )
                ),
                None,
            )

        parsed_policy = _parse_date(case.get("policy_effective_date"))
        if parsed_policy and parsed_policy < date.today():
            raise BrokerCaseCreateError(
                f"The policy start date must be today or later — {parsed_policy.strftime('%d/%m/%Y')} has already passed. "
                "Which date should I use?"
            )
        policy_date = parsed_policy or (date.today() + timedelta(days=14))
        policy_start = _server_date(policy_date)
        emirate = case.get("emirate") or members_in[0].get("emirate") or "Dubai"
        has_female = any(
            str(m.get("gender") or "").lower() in ("f", "female", "2") for m in members_in
        )
        # Individual / MaxWell — same bands as .NET AppCommonHelper (1–2 principals).
        normalize_individual_relations(members_in)
        family_check = validate_individual_family(members_in)
        if not family_check.get("ok"):
            raise BrokerCaseCreateError(
                "Individual / MaxWell requires 1–2 principals (same as Broker Portal). "
                + "; ".join(family_check.get("issues") or [])
            )
        family_stats = family_unit_summary(members_in)
        family_count = int(family_stats["family_count"] or 1)
        person_count = int(family_stats["person_count"] or len(members_in))
        # analyze-tob total_members = getAiMemberCount (family count when < 3 principals).
        ai_total_members = int(
            family_check.get("total_members_for_recommendation")
            or family_stats.get("total_members_for_recommendation")
            or family_count
        )

        # 1) analyze-tob — prefer TOB when attached; fall back to manual if LLM/AI disconnects
        #    so tobFiles still land on /api/case/add.
        try:
            analyze = self.analyze_tob(
                total_members=ai_total_members,
                tob_paths=tob_paths,
                category=str(members_in[0].get("category") or "A"),
                location=str(emirate),
                manual=not tob_paths,
            )
        except Exception as exc:
            if not tob_paths:
                raise
            print(f"ERROR: analyze-tob with TOB failed ({exc}); falling back to manual analyze")
            analyze = self.analyze_tob(
                total_members=ai_total_members,
                tob_paths=None,
                category=str(members_in[0].get("category") or "A"),
                location=str(emirate),
                manual=True,
            )
        analyze = self._keep_maxwell(analyze, total_members=ai_total_members, category=str(members_in[0].get("category") or "A"),
                                     location=str(emirate))
        ids = self._resolve_ids(case, analyze)
        rec_by_cat = {
            str(r.get("category") or "").upper(): r for r in (analyze.get("recommendations") or [])
        }
        default_plan_id = _safe_int(analyze.get("plan_id")) or _safe_int(settings.BROKER_DEFAULT_PLAN_ID)

        # 2) census bytes + upload-census — .NET requires extension .xlsx only.
        # Prefer official template built from extracted members (reliable). Attached .xlsx
        # is tried first only when present; empty portal response → retry with synthesized file.
        synthetic_bytes = build_census_xlsx_bytes(members_in, default_emirate=emirate)
        synthetic_name = f"{case.get('case_ref') or 'intake'}-census.xlsx"
        attempts: List[Tuple[bytes, str, str]] = []
        if census_att:
            raw_name = str(census_att.get("filename") or "census.xlsx")
            att_name = raw_name if raw_name.lower().endswith(".xlsx") else f"{Path(raw_name).stem}.xlsx"
            attempts.append((Path(census_att["storage_path"]).read_bytes(), att_name, "attached"))
        attempts.append((synthetic_bytes, synthetic_name, "synthesized"))

        census_data: Dict[str, Any] = {}
        last_err: Optional[str] = None
        mednet_id = _pick_dropdown(self.get_lookups().get("networks") or [], "mednet")
        for census_bytes, census_name, source in list(attempts):
            print(f"DEBUG: upload-census trying {source} file={census_name} bytes={len(census_bytes)}")
            try:
                census_data = self.upload_census(
                    census_bytes=census_bytes,
                    filename=census_name,
                    network_id=ids["networkID"],
                    product_id=ids["productID"],
                    target_group_id=ids["targetGroupID"],
                    policy_start=policy_start,
                )
            except BrokerCaseCreateError as exc:
                last_err = str(exc)
                print(f"DEBUG: upload-census {source} failed: {exc}")
                # The portal has Individual / Micro-group plans on MedNet only (its New case form says so).
                if "only available in MedNet" in last_err and mednet_id and int(ids["networkID"]) != int(mednet_id):
                    print(f"DEBUG: upload-census retrying on MedNet (was network {ids['networkID']})")
                    ids["networkID"] = int(mednet_id)
                    try:
                        census_data = self.upload_census(
                            census_bytes=census_bytes, filename=census_name, network_id=ids["networkID"],
                            product_id=ids["productID"], target_group_id=ids["targetGroupID"], policy_start=policy_start,
                        )
                    except BrokerCaseCreateError as exc2:
                        last_err = str(exc2)
                        continue
                else:
                    continue
            categories = census_data.get("categories") or []
            all_members = (
                census_data.get("members")
                or census_data.get("Members")
                or []
            )
            if not categories and all_members:
                categories = [
                    {
                        "categoryLevel": "A",
                        "planCategory": 1,
                        "members": all_members,
                        "variations": [],
                    }
                ]
                census_data["categories"] = categories
            if categories:
                print(f"DEBUG: upload-census ok via {source} categories={len(categories)}")
                break
            # Portal often returns isSuccess with empty members + validation errors.
            errs = census_data.get("errors") or census_data.get("Errors") or []
            last_err = f"empty categories/members; errors={errs!r}"
            print(f"DEBUG: upload-census {source} returned no members: {last_err}")
            census_data = {}

        categories = (census_data or {}).get("categories") or []
        all_members = (census_data or {}).get("members") or (census_data or {}).get("Members") or []
        census_file_path = (
            (census_data or {}).get("censusFilePath")
            or (census_data or {}).get("CensusFilePath")
            or ""
        )
        if not categories:
            raise BrokerCaseCreateError(
                "upload-census returned no categories/members"
                + (f" ({last_err})" if last_err else "")
            )

        # 3) extract-benefits + plan-variations (AI) — same as SelectPlans.tsx
        variation_ids_by_cat: Dict[str, List[int]] = {}
        variation_matches_by_cat: Dict[str, List[Dict[str, Any]]] = {}
        extract_result = None
        variation_ai = None
        tob_variation_error: Optional[str] = None
        if tob_paths:
            try:
                extract_result = self.extract_benefits(tob_paths, category="A", location=str(emirate))
                if extract_result:
                    if not default_plan_id:
                        raise BrokerCaseCreateError(
                            "analyze-tob returned no plan_id; cannot call plan-variations for attached TOB"
                        )
                    variation_ai = self.plan_variations(
                        extract_result, female=has_female, plan_id=int(default_plan_id)
                    )
                    # Mirror frontend: prefer ai_recommended benefit_ids; else matched defaults.
                    variation_ids_by_cat = _ai_variation_ids(variation_ai, ai_recommended_only=True)
                    if not any(variation_ids_by_cat.values()):
                        variation_ids_by_cat = _ai_variation_ids(variation_ai, ai_recommended_only=False)
                    variation_matches_by_cat = _ai_variation_matches(variation_ai)
                    print(
                        f"DEBUG: plan-variations ok plan_id={default_plan_id} "
                        f"cats={list(variation_ids_by_cat.keys())} ids={variation_ids_by_cat}"
                    )
                else:
                    tob_variation_error = "extract-benefits returned empty result"
            except Exception as exc:
                tob_variation_error = str(exc)[:1000]
                print(f"ERROR: extract-benefits / plan-variations failed: {exc}")
                variation_ids_by_cat = {}

        # 4) get-plan-detail per category and select catalog variationIDs == AI benefit_ids
        #    (aiVariationHelpers.getMatchingVariationsFromPlanBenefits)
        plans_payload: List[Dict[str, Any]] = []
        ai_recommendations: List[Dict[str, Any]] = []

        for cat in categories:
            level = str(cat.get("categoryLevel") or cat.get("category") or "A")
            plan_category = int(cat.get("planCategory") or cat.get("categoryID") or 1)
            members = cat.get("members") or all_members
            rec = rec_by_cat.get(level.upper()) or rec_by_cat.get("A") or {}
            plan_id = _safe_int(rec.get("plan_id")) or default_plan_id
            if not plan_id:
                plans_by_group = census_data.get("plansByGroup") or {}
                for key in ("dhaPlans", "dohPlans", "plans"):
                    opts = plans_by_group.get(key) or []
                    if opts:
                        plan_id = _safe_int(opts[0].get("value") or opts[0].get("id"))
                        break
            if not plan_id:
                raise BrokerCaseCreateError(
                    f"No planID for category {level}. analyze-tob returned none and "
                    f"BROKER_DEFAULT_PLAN_ID is unset."
                )

            detail = self.get_plan_detail(
                plan_id=int(plan_id),
                policy_effective_date=policy_start,
                members=members,
                industry_id=0,
            )
            preferred_ids = variation_ids_by_cat.get(level.upper()) or variation_ids_by_cat.get("A") or []
            text_matches = variation_matches_by_cat.get(level.upper()) or variation_matches_by_cat.get("A") or []
            # Same as wizard: match AI benefit_id → plan catalog variationID; never pick loadings by text.
            selected = _select_variations(detail, preferred_ids, text_matches)
            # aiRecommendations.variation_ids = AI benefit ids that landed on the catalog (frontend stars).
            ai_variation_ids = [int(v["variationID"]) for v in selected if v.get("variationID")]
            if not ai_variation_ids and preferred_ids:
                # Still store AI ids for the banner even if catalog sanitize dropped some.
                ai_variation_ids = [int(i) for i in preferred_ids if _safe_int(i)]
            plan_name = (
                analyze.get("plan_name")
                or rec.get("plan_name")
                or detail.get("planName")
                or detail.get("PlanName")
                or detail.get("name")
                or ""
            )
            print(
                f"DEBUG: category {level} plan={plan_id} selected_variations="
                f"{[v.get('variationID') for v in selected]} ai_ids={ai_variation_ids}"
            )

            plans_payload.append(
                {
                    "planID": int(plan_id),
                    "planLevel": level,
                    "planCategory": plan_category,
                    "variations": [
                        {"variationID": v["variationID"], "description": v.get("description") or ""}
                        for v in selected
                    ],
                    "members": members,
                }
            )
            ai_recommendations.append(
                {
                    "plan_id": str(plan_id),
                    "category": level,
                    "variation_ids": list(dict.fromkeys(ai_variation_ids)),
                }
            )

        # 5) upload-tobs immediately before /api/case/add (frontend addCase order)
        uploaded_names = self.upload_tob_names(tob_files) if tob_files else ""
        tob_file_names = uploaded_names
        if tob_files and not tob_file_names:
            raise BrokerCaseCreateError(
                "upload-tobs returned empty tobFileNames; refusing to create a case without TOB linkage"
            )
        print(f"DEBUG: tobFileNames for add={tob_file_names!r} files={len(tob_files)}")
        if tob_variation_error:
            print(f"DEBUG: tob variation note: {tob_variation_error}")

        broker = case.get("broker") or {}
        client = case.get("client") or {}
        client_name = str(client.get("name") or case.get("client_name") or "").strip()
        if not client_name:
            raise BrokerCaseCreateError("Client name is required to create the Broker Portal case")
        # The acting broker's own login profile is the truth for who handles the account.
        from app.agents.intake.portal_actions.portal_api import acting_profile

        me = acting_profile()
        broker_name = me.get("name") or broker.get("name") or case.get("broker_name") or "Broker"
        broker_email = me.get("email") or broker.get("email") or case.get("broker_email") or ""
        broker_mobile = (me.get("mobile") or case.get("broker_mobile") or settings.BROKER_DEFAULT_MOBILE or "0500000000")
        client_email = client.get("email") or case.get("client_email") or ""

        client_info = {
            "networkID": ids["networkID"],
            "productID": ids["productID"],
            "accountHandlingPersonName": broker_name,
            "brokerSecondaryEmail": broker_email,
            "brokerMobile": str(broker_mobile),
            "clientStatus": ids["clientStatus"],
            "quotationFrom": ids["quotationFrom"],
            "clientName": client_name,
            "clientID": 0,
            "clientContactPersonEmail": client_email or broker_email,
            "policyEffectiveDate": policy_start,
            "currentInsurer": str(
                case.get("current_insurer") or (INDIVIDUAL_INSURER_NAME if int(ids["targetGroupID"]) == 1 else "N/A")
            ),
            "targetGroupID": ids["targetGroupID"],
            "actualTargetGroupID": ids["targetGroupID"],
            "targetPremium": _money(case.get("target_premium")) or float(settings.BROKER_DEFAULT_TARGET_PREMIUM or 1),
            "expiringPremium": _money(case.get("expiring_premium")),
            "renewalPremium": 0,
            "viewCategory": 0,
            # Frontend strips File blobs before add and only sends tobFileNames from upload-tobs.
            "tobFiles": [],
            "otherTobFiles": [],
            "tobFileNames": tob_file_names,
            "otherTobFileNames": "",
            "claimFileName": "",
            "isDisabled": False,
            "premiumFrequency": ids["premiumFrequency"],
            "clientStateID": ids["clientStateID"],
            "currencyID": ids["currencyID"],
            "accountID": 0,
            "insurerID": ids["insurerID"],
            "industryID": self._industry_id_for(case, individual=int(ids["targetGroupID"]) == 1),
            "brokerCommissionPercentage": 0,
            "censusFilePath": census_file_path,
            "aiRecommendations": ai_recommendations,
            # Recommendation / product APIs treat "members" as family units.
            "totalMemberCount": family_count,
            "totalFamilyCount": family_count,
            "totalEmployeeCount": family_count,
            "analyzeWithoutTob": not bool(tob_paths),
        }

        # Claims census volume stays as lives (persons) on the sheet.
        n = max(1, person_count)
        claim_info = {
            "caseID": 0,
            "inceptionDate": policy_start,
            "claimsTillDate": _server_date(date.today()),
            "inceptionCensusVolume": n,
            "closingCensusVolume": n,
            "paidClaimsAmount": 1,
            "outstandingClaimsAmount": 1,
            "ibnrAmount": 1,
            "inflationPercentage": 9,
            "tlrPercentage": 95,
            "files": [],
            "fileNames": "",
            "fileTitles": [],
            "brokerPercentage": 0,
            "dicPercentage": 0,
            "tpaPercentage": 0,
            "maxMedicalPercentage": 0,
        }

        add_payload = {"clientInfo": client_info, "plans": plans_payload, "claimInfo": claim_info}
        case_id = self.add_case(add_payload)
        # Frontend only runs tob-benefits-cache/save after add — variations already on plans[].
        try:
            if extract_result and tob_file_names:
                self.save_tob_benefits_cache(case_id, extract_result, tob_file_names)
        except Exception as exc:
            print(f"ERROR: post-create tob-benefits-cache failed for {case_id}: {exc}")
        return case_id


def _safe_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


INDIVIDUAL_INSURER_NAME = "MaxWell"


def individual_insurer_id(insurers: Optional[Sequence[Dict[str, Any]]] = None) -> Optional[int]:
    """Portal insurer id used by default for Individual plans: MaxWell, listed in the portal as MaxHealth."""
    if insurers is None:
        try:
            insurers = BrokerCaseCreator().get_lookups().get("insurers") or []
        except Exception:
            return None
    for wanted in ("maxwell", "maxhealth"):
        for item in insurers or []:
            title = re.sub(r"[^a-z]", "", str(item.get("title") or item.get("label") or item.get("name") or "").lower())
            if title == wanted:
                return _safe_int(item.get("value") if item.get("value") is not None else item.get("id"))
    return None


def _money(value: Any) -> float:
    """'AED 12,500' / '12.5k' / 12500 → 12500.0; 0 when absent or unreadable (the pipeline asks first)."""
    from app.agents.intake.portal_actions.value_checks import parse_amount

    return parse_amount(value) or 0.0


def _parse_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        from app.agents.intake.portal_actions.value_checks import parse_date_value

        return parse_date_value(text)  # day-first forms brokers type: 01/03/2027, 1 March 2027


def _variation_row_id(row: Dict[str, Any]) -> Optional[int]:
    """Portal plan rows use variationID; default rows from get-plan-detail use addonID. Both are benefit ids."""
    return _safe_int(
        row.get("variationID")
        or row.get("variationId")
        or row.get("addonID")
        or row.get("addOnsID")
    )


def _norm_benefit(value: Any) -> str:
    import re

    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    text = text.replace("&nbsp;", " ")
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _is_loading_variation(*parts: Any) -> bool:
    text = " ".join(str(part or "") for part in parts).lower()
    return any(word in text for word in ("loading", "renewal", "adjustment", "bmi", "wanted variation", "pec "))


def _plan_variation_catalog(detail: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Collect variation rows from get-plan-detail the same way the wizard freezes aiPlanDetails."""
    if not isinstance(detail, dict):
        return []
    rows: List[Dict[str, Any]] = []
    for key in ("allVariations", "variations", "defaultVariations", "planVariations"):
        chunk = detail.get(key) or []
        if isinstance(chunk, list):
            rows.extend(v for v in chunk if isinstance(v, dict))
    # Deduplicate by variationID / addonID.
    seen = set()
    out: List[Dict[str, Any]] = []
    for row in rows:
        vid = _variation_row_id(row)
        key = int(vid) if vid else id(row)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def _select_variations(
    detail: Dict[str, Any],
    preferred_ids: List[int],
    text_matches: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Match AI benefit_id → get-plan-detail variationID (frontend getMatchingVariationsFromPlanBenefits)."""
    catalog = _plan_variation_catalog(detail)
    by_id: Dict[int, Dict[str, Any]] = {}
    for row in catalog:
        # Frontend matches Number(v.variationID) === Number(benefit_id). Also accept addonID.
        for key in ("variationID", "variationId", "addonID", "addOnsID"):
            vid = _safe_int(row.get(key))
            if vid and vid > 0 and int(vid) not in by_id:
                by_id[int(vid)] = row

    chosen: List[Dict[str, Any]] = []
    seen = set()

    def _add(row: Dict[str, Any], forced_id: Optional[int] = None) -> None:
        vid = forced_id or _variation_row_id(row)
        if not vid or vid <= 0 or int(vid) in seen:
            return
        name = row.get("name") or row.get("variationName") or ""
        desc = row.get("description") or row.get("defaultCoverage") or ""
        if _is_loading_variation(name, desc, row.get("categoryName")):
            return
        seen.add(int(vid))
        chosen.append(
            {
                "variationID": int(vid),
                "description": desc or name or "",
            }
        )

    for vid in preferred_ids or []:
        row = by_id.get(int(vid)) if _safe_int(vid) else None
        if row:
            # Prefer the preferred id itself when the row was keyed by addonID.
            _add(row, forced_id=int(vid))

    # Text fallback only when ID match found nothing — never match loadings via shared coverage text.
    if not chosen:
        for match in text_matches or []:
            cat = _norm_benefit(match.get("category") or match.get("category_name") or match.get("benefit_name"))
            desc = _norm_benefit(match.get("description") or match.get("benefit_description"))
            bid = _safe_int(match.get("benefit_id"))
            if bid and bid in by_id:
                _add(by_id[int(bid)], forced_id=int(bid))
                continue
            if not cat or not desc:
                continue
            for row in catalog:
                if _norm_benefit(row.get("categoryName")) != cat:
                    continue
                if _is_loading_variation(row.get("name"), row.get("variationName"), row.get("description")):
                    continue
                labels = (
                    _norm_benefit(row.get("name")),
                    _norm_benefit(row.get("description")),
                )
                if desc and desc in labels:
                    _add(row)
                    break
    return chosen


def _premium_category_id(name: str) -> int:
    """Variation-category ids this plan catalogue actually has."""
    text = (name or "").lower()
    if "annual limit" in text:
        return 1
    if "health check" in text:
        return 5
    if "pre-existing" in text or "chronic" in text:
        return 26
    return 16


def _names_align(category: Any, benefit_name: Any, addon_name: Any) -> bool:
    """True when the portal add-on is the same benefit, not a loading that reused an id."""
    cat = _norm_benefit(category)
    benefit = _norm_benefit(benefit_name)
    addon = _norm_benefit(addon_name)
    if not addon or _is_loading_variation(addon_name):
        return False
    for left in (cat, benefit):
        if not left:
            continue
        if left == addon or left.startswith(addon) or addon.startswith(left):
            return True
    return False


def _variations_from_plan_addons(
    addons: List[Dict[str, Any]],
    matches: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Keep AI matches whose benefit_id is that plan's add-on and whose name agrees.

    The portal displays add-on name + coverage value (Annual Limit / USD 1,000,000).
    benefit_id is the add-on id. Ids that are not on this plan's list belong to other
    records and show up under the wrong name.
    """
    by_id = {}
    for addon in addons or []:
        if not isinstance(addon, dict):
            continue
        aid = _safe_int(addon.get("id") or addon.get("addonID"))
        if aid:
            by_id[int(aid)] = addon
    chosen: List[Dict[str, Any]] = []
    seen = set()
    for match in matches or []:
        if not isinstance(match, dict):
            continue
        bid = _safe_int(match.get("benefit_id"))
        addon = by_id.get(int(bid)) if bid else None
        if not addon:
            continue
        if not _names_align(match.get("category"), match.get("benefit_name") or match.get("category"), addon.get("name")):
            continue
        if int(bid) in seen:
            continue
        seen.add(int(bid))
        coverage = str(addon.get("value") or match.get("description") or "").strip()
        chosen.append(
            {
                "variationID": int(bid),
                "description": coverage,
                "name": str(addon.get("name") or match.get("benefit_name") or "").strip(),
            }
        )
    return chosen


def _ai_variation_matches(variation_ai: Optional[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Category → TOB-matched benefit text, used to find a real portal variationID."""
    by_cat: Dict[str, List[Dict[str, Any]]] = {}
    if not variation_ai:
        return by_cat
    results = variation_ai.get("results") or variation_ai.get("data") or []
    if isinstance(results, dict):
        results = results.get("results") or []
    for result in results or []:
        if not isinstance(result, dict):
            continue
        cat = str(result.get("category") or result.get("category_name") or "A").upper() or "A"
        rows = by_cat.setdefault(cat, [])
        matches = result.get("matched_variations") or result.get("member_variations") or []
        pool = [m for m in matches if isinstance(m, dict) and m.get("ai_recommended")] or [
            m for m in matches if isinstance(m, dict)
        ]
        for mv in pool[:1]:
            rows.append(
                {
                    "category": mv.get("category_name") or result.get("variation_category_name"),
                    "benefit_name": mv.get("benefit_name") or result.get("variation_category_name"),
                    "description": mv.get("benefit_description") or result.get("tob_value"),
                    "benefit_id": mv.get("benefit_id"),
                }
            )
    return by_cat


def _ai_variation_ids(
    variation_ai: Optional[Dict[str, Any]],
    *,
    ai_recommended_only: bool = False,
) -> Dict[str, List[int]]:
    """Map plan-variations results to benefit ids (same space as broker variationID).

    Frontend `collectAiBenefitIds` / `getAiVariationIdsForCategory` only keep
    `ai_recommended` rows. When those are empty (TOB above every paid option),
    call again with ai_recommended_only=False to take the matched defaults.
    """
    by_cat: Dict[str, List[int]] = {}
    if not variation_ai:
        return by_cat
    results = variation_ai.get("results") or variation_ai.get("data") or []
    if isinstance(results, dict):
        results = results.get("results") or []
    for result in results or []:
        if not isinstance(result, dict):
            continue
        cat = str(result.get("category") or result.get("category_name") or "A").upper() or "A"
        matches = [m for m in (result.get("matched_variations") or result.get("member_variations") or []) if isinstance(m, dict)]
        recommended = [m for m in matches if m.get("ai_recommended")]
        pool = recommended if ai_recommended_only else (recommended or matches)
        ids: List[int] = list(by_cat.get(cat) or [])
        for mv in pool:
            vid = _safe_int(mv.get("benefit_id") or mv.get("variationID") or mv.get("variationId"))
            if vid and vid > 0:
                ids.append(int(vid))
        if (not ai_recommended_only or result.get("ai_recommended")) and result.get("benefit_id") is not None:
            if (not ai_recommended_only) or result.get("ai_recommended"):
                vid = _safe_int(result.get("benefit_id"))
                if vid and vid > 0:
                    ids.append(int(vid))
        by_cat[cat] = list(dict.fromkeys(ids))
    return by_cat
