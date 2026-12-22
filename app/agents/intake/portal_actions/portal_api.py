"""
Generic Broker Portal API access for Max AI: every endpoint the portal frontend uses.

portal_api_registry.json is generated from the .NET Web API and the portal frontend by
scripts/build_portal_registry.py (endpoint, verb, route/query params, request body schema, risk).
Max finds the endpoint, reads its schema, collects what is missing (from the user or by reading
lookups), and calls it here with the same service login the dedicated portal actions use.

Sign-in / sign-up / password endpoints are not in the registry. Password fields are stripped from
any body before sending.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REGISTRY_PATH = Path(__file__).with_name("portal_api_registry.json")

_SECRET_KEYS = re.compile(r"(?i)^(password|confirmpassword|newpassword|oldpassword|accesstoken|token)$")


class PortalApiError(RuntimeError):
    pass


@lru_cache(maxsize=1)
def _registry() -> Dict[str, Dict[str, Any]]:
    """Endpoints Max may use. The registry also documents internal / sign-in / screen-less endpoints
    (agent: false) so the reference is complete, but those are never searchable or callable."""
    data = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    return {e["id"]: e for e in data.get("endpoints") or [] if e.get("agent", True)}


def get_endpoint(endpoint_id: str) -> Optional[Dict[str, Any]]:
    return _registry().get((endpoint_id or "").strip().lower())


def areas_summary() -> str:
    """One line per portal area with its endpoint count, for the agent's system prompt."""
    counts: Dict[str, Dict[str, int]] = {}
    for e in _registry().values():
        c = counts.setdefault(e["area"], {"read": 0, "write": 0, "destructive": 0})
        c[e["risk"]] += 1
    return "\n".join(
        f"- {area}: {c['read']} read, {c['write'] + c['destructive']} change"
        for area, c in sorted(counts.items())
    )


_SYNONYMS = {
    "premium": ["price", "prices", "premium"],
    "price": ["premium", "prices"],
    "remove": ["delete", "remove"],
    "delete": ["delete", "remove", "archive"],
    "create": ["add", "create", "new"],
    "new": ["add", "create"],
    "edit": ["edit", "update", "change"],
    "change": ["update", "edit", "change"],
    "update": ["update", "edit", "change"],
    "rename": ["edit", "update"],
    "modify": ["edit", "update"],
    "user": ["user", "users", "admin"],
    "broker": ["broker", "brokers", "company"],
    "client": ["client", "account", "company"],
    "list": ["gets", "list", "get"],
    "show": ["gets", "get", "overview", "detail"],
    "rule": ["floor", "variance", "premium", "compliance"],
}


def _tokens(text: str) -> List[str]:
    return [t for t in re.split(r"[^a-z0-9]+", (text or "").lower()) if t and t not in ("the", "a", "an", "of", "to", "for", "on", "in", "and")]


def _haystack(e: Dict[str, Any]) -> str:
    body = e.get("body") or {}
    fields = " ".join((body.get("fields") or {}).keys())
    return " ".join(
        [e["id"].replace(".", " ").replace("_", " "), e["area"], e["name"], e["path"].replace("/", " ").replace("-", " "),
         fields, e.get("screen") or "", e.get("use_case") or "", " ".join(e.get("examples") or [])]
    ).lower()


def search(query: str, limit: int = 8) -> List[Dict[str, Any]]:
    words = _tokens(query)
    expanded: List[str] = []
    for w in words:
        expanded.append(w)
        expanded += _SYNONYMS.get(w, [])
        if w.endswith("ies"):
            expanded.append(w[:-3] + "y")
        elif w.endswith("s"):
            expanded.append(w[:-1])
    intent = _intent(words)
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for e in _registry().values():
        hay = _haystack(e)
        head = f"{e['area']} {e['name']}".lower()
        area = str(e.get("area") or "").lower()
        score = 0.0
        use = f"{e.get('use_case') or ''} {' '.join(e.get('examples') or [])}".lower()
        for w in set(expanded):
            if len(w) > 2 and (area == w or area.startswith(w) or (w.endswith("s") and area == w[:-1])):
                score += 6  # the thing the user names (network, product, news…) matters most
            elif re.search(rf"\b{re.escape(w)}", head):
                score += 3
            elif len(w) > 2 and re.search(rf"\b{re.escape(w)}", use):
                score += 2  # matches what the endpoint is for, in the broker's words
            elif w in hay:
                score += 1
        if score:
            # "show / get / list" questions want read screens; "add / change / delete" want writes.
            if intent == "read":
                score += 2 if e["risk"] == "read" else -2
            elif intent == "write" and e["risk"] != "read":
                score += 1.5
            scored.append((score, e))
    scored.sort(key=lambda x: -x[0])
    return [summary(e) for _, e in scored[:limit]]


_READ_WORDS = {"show", "get", "view", "see", "list", "what", "which", "details", "detail", "overview", "find",
               "fetch", "display", "check", "lookup", "look", "read", "tell", "how", "many", "count", "status"}
_WRITE_WORDS = {"add", "create", "new", "update", "edit", "change", "modify", "rename", "set", "delete", "remove",
                "approve", "activate", "deactivate", "save", "assign", "upload", "move", "reject", "send", "enable",
                "disable"}


def _intent(words: List[str]) -> str:
    w = set(words)
    if w & _WRITE_WORDS and not (w & {"show", "view", "see", "list", "what", "which"}):
        return "write"
    if w & _READ_WORDS:
        return "read"
    return ""


def _does(e: Dict[str, Any]) -> str:
    name = str(e.get("name") or "").lower()
    if e["risk"] == "read":
        if "edit" in name:
            return "READ ONLY: loads the current values shown on the edit form. Changes nothing."
        return "READ ONLY: fetches data. Changes nothing."
    if e["risk"] == "destructive":
        return "CHANGES DATA (deletes or deactivates). Confirm the exact record with the user first."
    return "CHANGES DATA on the portal. Confirm the values with the user first."


def _id_hint(e: Dict[str, Any]) -> Optional[str]:
    ids = [k for k in (e.get("path_params") or {}) if k.lower().endswith("id") or k.lower().endswith("ids")]
    if not ids:
        return None
    return (
        f"Needs the portal's internal number for {', '.join(ids)}. A reference the user gives (DL-…, CS-…, a "
        "policy number, a name) is NOT that number: search the matching list endpoint first and take the id "
        "from the result."
    )


def summary(e: Dict[str, Any]) -> Dict[str, Any]:
    out = {
        "endpoint_id": e["id"],
        "what": f"{e['area']}: {e['name']}",
        "risk": e["risk"],
        "does": _does(e),
        "call": f"{e['verb']} {e['path']}",
        "screen": e.get("screen"),
    }
    if e.get("use_case"):
        out["use_case"] = e["use_case"]
    if e.get("admin_only"):
        out["admin_only"] = "Only portal administrators can do this."
    hint = _id_hint(e)
    if hint:
        out["ids"] = hint
    return out


def _input_label(i: Dict[str, Any]) -> str:
    label = str(i.get("label") or "").strip()
    q = str(i.get("question") or "").strip()
    if q:
        return q
    if label and not re.fullmatch(r"[A-Za-z]+", label):  # "Policy effective date", not "CategoryID"
        return label
    leaf = i["field"].split(".")[-1]
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", re.sub(r"I[Dd]s?$", "", leaf)).strip().lower() or leaf


def ask_plan(e: Dict[str, Any]) -> Dict[str, Any]:
    """What the broker must answer, may answer, and what Max fills itself, for one endpoint."""
    plan: Dict[str, Any] = {"ask_required": [], "ask_if": [], "ask_optional": [], "auto": []}
    for i in e.get("inputs") or []:
        if i.get("source") == "group":
            continue
        item: Dict[str, Any] = {"field": i["field"], "say": _input_label(i)}
        t = i.get("type")
        if isinstance(t, dict) and t.get("enum"):
            item["options"] = [str(o).split("=")[0].strip() for o in t["enum"] if not str(o).startswith(("UnDefined", "Undefined", "None"))]
        if i.get("rules"):
            item["rules"] = i["rules"]
        if i["ask"] == "required":
            plan["ask_required"].append(item)
        elif i["ask"] == "required_if":
            plan["ask_if"].append({**item, "when": i.get("required_if")})
        elif i["ask"] == "optional" and i.get("source") in ("broker", "choice") and i["in"] != "path":
            plan["ask_optional"].append(item)
        elif i["ask"] == "auto" and (i.get("required") or i.get("required_if")):
            plan["auto"].append({"field": i["field"], "from": i.get("source")})
    return plan


def describe(endpoint_id: str) -> Dict[str, Any]:
    e = get_endpoint(endpoint_id)
    if not e:
        raise PortalApiError(f"Unknown endpoint {endpoint_id!r}. Use find_portal_endpoints first.")
    plan = ask_plan(e)
    out = {
        **summary(e),
        "path_params": e.get("path_params") or {},
        "query_params": e.get("query_params") or {},
        "body": e.get("body"),
        "uploads_files": e.get("uploads_files", False),
        "ask_broker_required": plan["ask_required"],
        "ask_broker_if": plan["ask_if"],
        "ask_broker_optional": plan["ask_optional"][:8],
        "filled_automatically": plan["auto"],
        "notes": (
            "ask_broker_required = the .NET validator rejects the call without these: get each from the broker "
            "(ask in plain words, offer the options) unless they already said it — never guess. "
            "ask_broker_if = required only when the condition holds. ask_broker_optional = offer these in ONE short "
            "line marked optional and go on if the broker skips them. filled_automatically = never ask: profile "
            "fields come from the signed-in broker, case fields from the case, file fields from uploads, lookup "
            "ids by reading the matching list. "
            "Field names are camelCase JSON. Enum fields take the number (e.g. category A = 1). "
            "Dates as yyyy-mm-dd. The signed-in user's id/role are added by the API. "
            "Yes/no fields that change business meaning (isMandatory, isDefault, isActive, isApproved and similar) "
            "must come from the user or the record being edited: ask if neither says, never assume. When editing, "
            "first read the record and send its current values for every field the user did not change."
        ),
    }
    for k in ("preconditions", "file_rules", "examples", "notes_extra"):
        if e.get(k):
            out[k] = e[k]
    return out


# Login profile key for each broker-identity field the portal asks for on a case.
_PROFILE_MAP = (
    (re.compile(r"^(broker(display)?name|accounthandlingpersonname|quotationpreparedby|brokerusername)$"), "name"),
    (re.compile(r"^(brokeremail|brokersecondaryemail|accounthand(l)?ingpersonemail|brokeremailaddress)$"), "email"),
    (re.compile(r"^(brokermobile|brokerphone\w*|clienthandlingmobilenumber|accounthandlingperson(mobile|phone)\w*)$"), "mobile"),
    (re.compile(r"^(brokercompanyname)$"), "company_name"),
)


def acting_profile() -> Dict[str, Any]:
    try:
        from app.agents.db import agent_session
        from app.integrations.portal_session import acting_user, get_session

        email = acting_user()
        if not email:
            return {}
        with agent_session() as db:
            session = get_session(db, email)
        return dict((session or {}).get("profile") or {})
    except Exception:
        return {}


def _get_path(obj: Any, path: str) -> Any:
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _set_path(obj: Dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = obj
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            return  # never invent a parent object just to hold a profile value
        cur = nxt
    cur[parts[-1]] = value


def autofill_profile(e: Dict[str, Any], body: Any, profile: Optional[Dict[str, Any]] = None) -> Any:
    """Fill the signed-in broker's name / email / mobile / company into fields the portal needs, when empty."""
    if not isinstance(body, dict):
        return body
    profile = profile if profile is not None else acting_profile()
    if not profile:
        return body
    body = json.loads(json.dumps(body, default=str))
    for i in e.get("inputs") or []:
        if i.get("source") != "profile" or "[]" in i["field"]:
            continue
        leaf = i["field"].split(".")[-1].lower()
        key = next((k for rx, k in _PROFILE_MAP if rx.match(leaf)), None)
        if key and profile.get(key) and _get_path(body, i["field"]) in (None, ""):
            _set_path(body, i["field"], profile[key])
    return body


_NAME_FIELDS = ("name", "searchText", "search", "searchKeyword", "searchTerm", "searchValue")


def _mirror_keyword(e: Dict[str, Any], body: Any) -> Any:
    """Some portal lists ignore `keyword` and filter on their own field (brokers filter on `name`).
    Send the same text in that field too, so a search by name actually narrows the list."""
    if not isinstance(body, dict):
        return body
    kw = body.get("keyword")
    if not isinstance(kw, str) or not kw.strip():
        return body
    fields = ((e.get("body") or {}).get("fields")) or {}
    for f in _NAME_FIELDS:
        if f in fields and body.get(f) in (None, ""):
            return {**body, f: kw}
    return body


def apply_defaults(e: Dict[str, Any], body: Any) -> Any:
    """Business defaults the broker need not be asked for: Individual plans are insured by MaxWell."""
    if not isinstance(body, dict):
        return body
    fields = {i["field"] for i in e.get("inputs") or []}
    for prefix in ("", "clientInfo."):
        if f"{prefix}insurerID" not in fields or str(_get_path(body, f"{prefix}targetGroupID")) != "1":
            continue
        if _empty(_get_path(body, f"{prefix}insurerID")):
            from app.integrations.broker_case_create import individual_insurer_id

            iid = individual_insurer_id()
            if iid:
                _set_path(body, f"{prefix}insurerID", iid)
        if f"{prefix}currentInsurer" in fields and not _get_path(body, f"{prefix}currentInsurer"):
            from app.integrations.broker_case_create import INDIVIDUAL_INSURER_NAME

            _set_path(body, f"{prefix}currentInsurer", INDIVIDUAL_INSURER_NAME)
    return body


def _empty(v: Any) -> bool:
    return v in (None, "", [], {}) or (isinstance(v, (int, float)) and not isinstance(v, bool) and v <= 0)


def _parent_absent(e: Dict[str, Any], body: Any, field: str) -> bool:
    """A nested field of an optional object the caller did not send is not missing."""
    if "." not in field:
        return False
    parent = field.rsplit(".", 1)[0]
    if _get_path(body, parent) is not None:
        return False
    spec = next((i for i in e.get("inputs") or [] if i["field"] == parent), None)
    return not (spec and spec.get("required"))


def missing_inputs(e: Dict[str, Any], path_params: Dict[str, Any], body: Any,
                   query: Optional[Dict[str, Any]] = None) -> List[str]:
    """Inputs the .NET validator will reject the call without (field + what to call it when asking)."""
    if e.get("inputs") is not None:
        missing = [f"path:{k}" for k in (e.get("path_params") or {}) if (path_params or {}).get(k) in (None, "")]
        for i in e["inputs"]:
            if not i.get("required") or i["in"] not in ("body", "query") or "[]" in i["field"]:
                continue
            if i.get("source") in ("group", "system"):
                continue
            if i["in"] == "query":
                val = (query or {}).get(i["field"])
            elif isinstance(body, dict) and body:
                if _parent_absent(e, body, i["field"]):
                    continue
                val = _get_path(body, i["field"])
            elif body in (None, {}):
                val = None
            else:
                continue  # list bodies: checked by the portal per item
            numeric = str(i.get("type")) in ("integer", "number")
            if val in (None, "", []) or (numeric and _empty(val)):
                how = {"profile": "from the broker's profile", "case": "from the case", "file": "from the uploaded file",
                       "census": "from the census upload", "lookup": "look up the id by name"}.get(i.get("source"), "ask the broker")
                missing.append(f"{i['in']}:{i['field']} ({_input_label(i)} — {how})")
        return missing
    missing = [f"path:{k}" for k in (e.get("path_params") or {}) if path_params.get(k) in (None, "")]
    fields = ((e.get("body") or {}).get("fields")) or {}
    if isinstance(body, dict):
        for k, spec in fields.items():
            if isinstance(spec, dict) and spec.get("required") and body.get(k) in (None, "", []):
                missing.append(f"body:{k}")
    elif e.get("body") and e["body"].get("fields") and body in (None, {}, []):
        req = [k for k, s in fields.items() if isinstance(s, dict) and s.get("required")]
        missing += [f"body:{k}" for k in req] or ["body"]
    return missing


def _enum_options(t: Any) -> List[Tuple[str, int]]:
    out = []
    for o in (t or {}).get("enum") or []:
        name, _, num = str(o).partition("=")
        try:
            out.append((name.strip(), int(num.strip())))
        except ValueError:
            continue
    return out


def validate_inputs(e: Dict[str, Any], body: Any,
                    query: Optional[Dict[str, Any]] = None) -> Tuple[Any, List[Dict[str, Any]]]:
    """Check every given value against the .NET type of its field and normalise the good ones
    ('AED 12,500' → 12500, '01/03/2027' → '2027-03-01', 'Individual' → 1, 'yes' → true).

    Returns (body, problems); each problem is {field, say, why, for_model}. for_model problems are Max's own
    mistakes (a name where an id belongs); the rest are the broker's answers to ask for again."""
    from app.agents.intake.portal_actions.value_checks import check_value, parse_amount, parse_date_value

    problems: List[Dict[str, Any]] = []
    if isinstance(body, dict):
        body = json.loads(json.dumps(body, default=str))
    query = query if isinstance(query, dict) else {}  # normalised in place
    for i in e.get("inputs") or []:
        if i["in"] not in ("body", "query") or "[]" in i["field"] or i.get("source") in ("group", "system"):
            continue
        holder = query if i["in"] == "query" else body
        if not isinstance(holder, dict):
            continue
        val = holder.get(i["field"]) if i["in"] == "query" else _get_path(holder, i["field"])
        if val in (None, "", [], {}) or isinstance(val, (dict, list)):
            continue
        t = i.get("type")
        say = _input_label({k: v for k, v in i.items() if k != "question"})  # a name ("additional premium"), not a question
        new, why, for_model = val, None, False
        if isinstance(t, dict) and t.get("enum"):
            opts = _enum_options(t)
            nums = {n for _, n in opts}
            if isinstance(val, bool):
                why = f"“{val}” isn't one of the options"
            elif parse_amount(val) is not None and int(parse_amount(val)) in nums:
                new = int(parse_amount(val))
            else:
                key = re.sub(r"[^a-z]", "", str(val).lower())
                hit = next((n for name, n in opts if re.sub(r"[^a-z]", "", name.lower()) == key), None)
                if hit is None:
                    hit = next((n for name, n in opts if key and key in re.sub(r"[^a-z]", "", name.lower())), None)
                if hit is None:
                    shown = ", ".join(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", n) for n, _ in opts
                                      if not n.lower().startswith(("undefined", "none")))
                    why = f"“{val}” isn't one of the options for {say}. Please choose one of: {shown}."
                else:
                    new = hit
        elif t in ("integer", "number"):
            if i.get("source") == "lookup" and parse_amount(val) is None:
                why, for_model = (f"{i['field']} needs the portal's numeric id, not “{val}”: read the matching "
                                  "lookup / list endpoint, find it by name and send its id."), True
            else:
                why = check_value(i["field"], val, label=say, kind="integer" if t == "integer" else "number")
                if not why:
                    n = parse_amount(val)
                    new = int(n) if t == "integer" else n
        elif isinstance(t, str) and t.startswith("string (date"):
            rules = " ".join(i.get("rules") or [])
            why = check_value("policy_effective" if "today or later" in rules else i["field"], val, label=say, kind="date")
            if not why:
                new = parse_date_value(val).isoformat()
        elif t == "boolean" and not isinstance(val, bool):
            word = str(val).strip().lower()
            if word in ("yes", "y", "true", "1"):
                new = True
            elif word in ("no", "n", "false", "0"):
                new = False
            else:
                why = f"“{val}” isn't a yes/no answer for {say}. Please answer yes or no."
        if why:
            problems.append({"field": i["field"], "say": say, "why": why, "for_model": for_model})
        elif new is not val and new != val:
            if i["in"] == "query":
                holder[i["field"]] = new
            else:
                _set_path(holder, i["field"], new)
    return body, problems


def open_questions(e: Dict[str, Any], body: Any, query: Optional[Dict[str, Any]] = None) -> Dict[str, List[str]]:
    """Conditional-required and optional broker inputs not given yet — to ask once, without blocking."""
    out: Dict[str, List[str]] = {"if": [], "optional": []}
    for i in e.get("inputs") or []:
        if i["ask"] not in ("required_if", "optional") or i["in"] not in ("body", "query") or "[]" in i["field"]:
            continue
        if i.get("source") not in ("broker", "choice", "lookup"):
            continue
        if i["ask"] == "optional" and i.get("source") == "lookup":
            continue  # ids are looked up when the broker names the thing, never asked for
        val = (query or {}).get(i["field"]) if i["in"] == "query" else (_get_path(body, i["field"]) if isinstance(body, dict) else None)
        if val not in (None, "", []):
            continue
        if isinstance(body, dict) and _parent_absent(e, body, i["field"]):
            continue
        if i["ask"] == "required_if":
            out["if"].append(f"{_input_label(i)} — required when {i.get('required_if')}")
        elif str(i.get("type")) != "object":
            out["optional"].append(_input_label(i))
    out["optional"] = out["optional"][:6]
    return out


def with_paging_defaults(e: Dict[str, Any], body: Any) -> Any:
    """List endpoints treat a missing pageSize as 0 and return no items (only the total). Default to page 1 of 50."""
    fields = ((e.get("body") or {}).get("fields")) or {}
    if "pageSize" not in fields:
        return body
    body = dict(body) if isinstance(body, dict) else {}
    if not body.get("pageSize"):
        body["pageSize"] = 50
    if not body.get("pageNo"):
        body["pageNo"] = 1
    return body


def _strip_secrets(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_secrets(v) for k, v in value.items() if not _SECRET_KEYS.match(str(k))}
    if isinstance(value, list):
        return [_strip_secrets(v) for v in value]
    return value


def _fill_path(path: str, path_params: Dict[str, Any]) -> str:
    lower = {str(k).lower(): v for k, v in (path_params or {}).items()}

    def sub(m: "re.Match[str]") -> str:
        name = m.group(1)
        val = lower.get(name.lower())
        if val in (None, ""):
            raise PortalApiError(f"Missing route value {name}")
        return str(val)

    return re.sub(r"\{(\w+)[^}]*\}", sub, path)


def _shrink(value: Any, max_chars: int = 12000) -> Any:
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= max_chars:
        return value
    if isinstance(value, dict):
        # Keep every scalar (totalRecordCount, ids, names…); trim only the big nested lists / objects.
        scalars = {k: v for k, v in value.items() if not isinstance(v, (list, dict))}
        nested = [k for k, v in value.items() if isinstance(v, (list, dict))]
        budget = max(800, (max_chars - len(json.dumps(scalars, default=str))) // max(1, len(nested)))
        return {**scalars, **{k: _shrink(value[k], budget) for k in nested}}
    if isinstance(value, list):
        keep = []
        for item in value:
            keep.append(item)
            if len(json.dumps(keep, default=str)) > max_chars:
                keep.pop()
                break
        return {"items": keep, "total_items": len(value), "truncated": True}
    return {"truncated_json": text[:max_chars], "truncated": True}


def call(
    endpoint_id: str,
    *,
    path_params: Optional[Dict[str, Any]] = None,
    query: Optional[Dict[str, Any]] = None,
    body: Any = None,
    file_paths: Optional[List[str]] = None,
    file_field: str = "files",
    _mirror: Optional[bool] = None,
    raw: bool = False,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """Call one registry endpoint on the Broker Portal and return {ok, status, message, data}.

    raw=True returns the data untrimmed (for dedicated tools that process it in code, not for the model)."""
    shrink = (lambda v, *a: v) if raw else _shrink
    e = get_endpoint(endpoint_id)
    if not e:
        raise PortalApiError(f"Unknown endpoint {endpoint_id!r}")
    if _mirror is None and e["risk"] == "read" and isinstance(body, dict) and _mirror_keyword(e, body) is not body:
        # Some lists ignore `keyword` and return everything. If no row mentions what was searched for, ask
        # again with the list's own name field (brokers filter on `name`) and keep that answer if it matches.
        first = call(endpoint_id, path_params=path_params, query=query, body=body, _mirror=False, raw=raw, timeout=timeout)
        kw = str(body.get("keyword") or "").strip().lower()
        if first.get("ok") and kw and kw not in json.dumps(first.get("data"), default=str).lower():
            second = call(endpoint_id, path_params=path_params, query=query, body=body, _mirror=True, raw=raw, timeout=timeout)
            if second.get("ok") and kw in json.dumps(second.get("data"), default=str).lower():
                return second
        return first
    from app.integrations.broker_case_create import BrokerCaseCreator
    from app.integrations.broker_portal_client import get_broker_portal_client

    if getattr(get_broker_portal_client(), "mode", None) == "stub":
        return {"ok": True, "status": 200, "message": f"[stub mode] {e['verb']} {e['path']} not sent", "data": None}

    creator = BrokerCaseCreator()
    if timeout:
        import httpx

        creator.http.timeout = httpx.Timeout(timeout)
    url = creator.broker_base + _fill_path(e["path"], path_params or {})
    query = {k: v for k, v in (query or {}).items() if v not in (None, "")}
    body = autofill_profile(e, _strip_secrets(body))
    ui_defaults = (e.get("body") or {}).get("defaults")
    if isinstance(ui_defaults, dict) and (body is None or isinstance(body, dict)):
        body = {**ui_defaults, **(body or {})}  # same starting filter the portal screen sends
    if _mirror:
        body = _mirror_keyword(e, body)
    body = with_paging_defaults(e, body)
    as_form = bool((e.get("body") or {}).get("as_form"))
    files_payload = []
    handles = []
    try:
        if file_paths:
            from app.integrations.portal_files import convert_for_endpoint

            file_paths = convert_for_endpoint(e["path"], [str(p) for p in file_paths])
            for p in file_paths:
                fp = Path(p)
                if not fp.is_file():
                    raise PortalApiError(f"File not found: {fp.name}")
                fh = fp.open("rb")
                handles.append(fh)
                files_payload.append((file_field, (re.sub(r"^[a-f0-9]{16}_", "", fp.name), fh)))
        if e["verb"] == "GET":
            resp = creator.http.get(url, params=query, headers=creator._headers(json_body=False))
        elif files_payload or as_form:
            data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in (body or {}).items()} if isinstance(body, dict) else None
            resp = creator.http.request(
                e["verb"], url, params=query, data=data, files=files_payload or None, headers=creator._headers(json_body=False)
            )
        else:
            resp = creator.http.request(
                e["verb"], url, params=query, json=body if body is not None else None, headers=creator._headers(json_body=body is not None)
            )
    finally:
        for fh in handles:
            fh.close()

    try:
        parsed = resp.json() if resp.content else None
    except ValueError:
        parsed = None
    if resp.status_code >= 400:
        detail = parsed if parsed is not None else (resp.text or "")[:600]
        return {"ok": False, "status": resp.status_code, "message": f"HTTP {resp.status_code}", "data": _shrink(detail, 1500)}
    if isinstance(parsed, dict) and ("isSuccess" in parsed or "IsSuccess" in parsed):
        ok = bool(parsed.get("isSuccess", parsed.get("IsSuccess")))
        msg = parsed.get("message") or parsed.get("Message")
        if not ok:
            from app.integrations.portal_session import rejected_text

            msg = rejected_text(msg)
        return {
            "ok": ok,
            "status": resp.status_code,
            "message": msg or ("Done" if ok else "Rejected by the portal"),
            "data": shrink(parsed.get("data", parsed.get("Data"))),
        }
    if parsed is None and resp.content:
        ctype = resp.headers.get("content-type", "")
        return {"ok": True, "status": resp.status_code, "message": f"Returned a file ({ctype}, {len(resp.content)} bytes)", "data": None}
    return {"ok": True, "status": resp.status_code, "message": "Done", "data": shrink(parsed)}
