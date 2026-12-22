"""
Ask Max console — natural-language Q&A over Broker Portal cases.

Unlike the email portal-action path, this never queues outbound emails.
It answers in the UI (and can still open a review item for write actions).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

ProgressCb = Optional[Callable[[Dict[str, Any]], None]]


def _emit(progress: ProgressCb, event: Dict[str, Any]) -> None:
    if progress is None:
        return
    try:
        progress(event)
    except Exception:
        log.debug("ask max progress callback failed", exc_info=True)


def _task_stage_label(action_id: str) -> str:
    """Human label for a planned portal / Ask Max task (UI planning strip)."""
    from app.agents.intake.portal_actions.catalog import get_action

    action = get_action(action_id)
    if action is not None:
        return action.label
    virtual = {
        "show_loadings": "Read loadings",
        "show_members": "Read members",
        "show_tobs": "Read TOBs",
        "get_offer_letter": "Fetch offer letter",
        "case_overview": "Case overview",
        "show_case_details": "Read case details",
        "show_thread_context": "Read email thread",
        "search_cases": "Portfolio search",
        "check_portal_change": "Check portal change",
        "chat": "Reply",
        "clone_version": "Create new version",
    }
    if action_id in virtual:
        return virtual[action_id]
    return (action_id or "task").replace("_", " ").strip().title()


def _plan_stages_payload(tasks: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    stages: List[Dict[str, str]] = []
    seen: set[str] = set()
    for t in tasks:
        aid = str(t.get("action_id") or "").strip()
        if not aid or aid in seen:
            continue
        seen.add(aid)
        stages.append({"id": aid, "label": _task_stage_label(aid)})
    if any(bool((t.get("slots") or {}).get("force_new_version")) for t in tasks):
        if "clone_version" not in seen and not any(
            (t.get("slots") or {}).get("force_new_version") and str(t.get("action_id")) == "clone_version"
            for t in tasks
        ):
            # Annotate first stage so the UI can show “new version” intent
            if stages:
                stages[0] = {
                    **stages[0],
                    "label": f"{stages[0]['label']} (new version)",
                }
    return stages

from app.agents.audit import audit
from app.agents.intake.ask_understand import (
    flags_for_read_action,
    is_virtual_read,
    merge_read_flags,
    understand_ask_max,
)
from app.agents.intake.portal_actions.catalog import ACTIONS, get_action
from app.agents.intake.portal_actions.executor import (
    _action_config,
    _run_handler,
    after_portal_action,
    precheck_action,
    version_sentence,
)
from app.agents.intake.portal_actions.handlers import PortalActionError, resolve_portal_ids
from app.integrations.broker_case_create import PortalPermissionError
from app.agents.intake.portal_actions.resolve_case import resolve_intake_case
from app.agents.intake.portal_actions.slots import clarifying_prompt, enrich_action_slots, missing_required
from app.agents.intake.portal_actions.slots import enrich_action_slots as _enrich_slots_from_text

_AGENT_OWNED_SLOTS = (
    "broker_name", "agent_name", "note_text", "member_names", "variation_names", "member", "custom_variation",
    "case_fields", "loading", "status", "document_name", "product_name", "members", "uw_reference", "response_text",
)
from app.agents.models import IntakeCase, ReviewItem, ReviewReason, ReviewStatus

log = logging.getLogger(__name__)

_UNDO_RE = re.compile(r"\bundo\b|\brevert (that|it|the last|this)\b", re.I)
# Whole-message pronoun removals ("ok, remove it") refer to the change Max just made.
_PRONOUN_UNDO_RE = re.compile(
    r"^\s*(?:ok(?:ay)?|yes|no|please|pls|actually|hmm)?[,.\s]*(?:please\s+)?"
    r"(?:remove|delete|take\s+(?:it|that)\s+(?:off|back)|drop|reverse|cancel|roll\s*back)"
    r"(?:\s+(?:it|that|this|the\s+last\s+one|what\s+you\s+(?:just\s+)?(?:added|did)))?"
    r"\s*(?:please)?[.!]*\s*$",
    re.I,
)

# Catalog "read" actions that download a real file — must NOT be folded into overview cards.
_FILE_FETCH_ACTIONS = frozenset(
    {
        "get_detail_rate_sheet",
        "get_rate_sheet",
        "get_census",
        "get_tob",
        "get_renewal_offer",
        "get_offer_letter",
        "download_underwriting_document",
    }
)


def _actor_for_ask(requested_by: Optional[str]) -> str:
    return f"user:{requested_by}" if requested_by else "user:ask_max"

# Full portal case numbers: CS-080926-R109750-V3, CS-AI-00001, CS-111465, …
_CASE_REF = re.compile(r"\b(CS[-A-Z0-9]+)\b", re.IGNORECASE)


def extract_case_ref(text: str) -> Optional[str]:
    m = _CASE_REF.search(text or "")
    if not m:
        return None
    token = m.group(1).upper().replace(" ", "")
    if token.startswith("CS") and not token.startswith("CS-"):
        token = "CS-" + token[2:]
    return token


def _is_case_number_reply(text: str) -> bool:
    """True when the user is mainly supplying a CS number (follow-up after 'which case?')."""
    ref = extract_case_ref(text)
    if not ref:
        return False
    rest = _CASE_REF.sub(" ", text or "")
    rest = re.sub(
        r"(?i)\b(sure|yes|yep|yeah|ok|okay|here|it'?s|it is|the|complete|full|case|number|ref|reference|is|please|thanks|thank you|that|one)\b",
        " ",
        rest,
    )
    rest = re.sub(r"[^a-z0-9]+", " ", rest.lower()).strip()
    return len(rest) < 10


_DEICTIC_CASE = re.compile(
    r"(?i)\b("
    r"this\s+case|that\s+case|same\s+case|the\s+case|current\s+case|"
    r"above\s*(one|case|it)?|the\s+one\s+above|previous\s+case|"
    r"that\s+one|this\s+one|same\s+one|it|open\s+it|for\s+it"
    r")\b"
)


_FOLLOW_UP_STATUS = re.compile(
    r"(?i)\b("
    r"i\s+(have\s+)?approved|approved\s+it|did\s+it\s+(work|run|go|apply)|"
    r"was\s+it\s+(applied|done|approved|run)|check\s+(the\s+)?status|"
    r"any\s+update|did\s+that\s+work|has\s+it\s+(been\s+)?(applied|done|run)"
    r")\b"
)


def _refers_to_prior_case(text: str) -> bool:
    """User points at a case already in the chat instead of repeating the CS number."""
    s = (text or "").strip()
    if not s:
        return False
    if extract_case_ref(s):
        return False
    if _DEICTIC_CASE.search(s):
        return True
    if _FOLLOW_UP_STATUS.search(s):
        return True
    # Short confirmations after we already showed a case
    if re.fullmatch(r"(?i)\s*(yes|yep|yeah|ok|okay|sure|same|above|that|this|please)\s*[.!?]?\s*", s):
        return True
    return False


def _wants_change_status(text: str) -> bool:
    """Follow-up after a queued portal write: did the approval run, what is the status now."""
    return bool(_FOLLOW_UP_STATUS.search(text or ""))


def _last_case_ref_from_history(history: Optional[List[Dict[str, Any]]]) -> Optional[str]:
    """Most recent CS-… mentioned in the conversation (user or agent turns)."""
    for msg in reversed(history or []):
        ref = extract_case_ref(str(msg.get("text") or ""))
        if ref:
            return ref
        # Structured case_ref from prior Ask Max responses when present
        meta_ref = msg.get("case_ref")
        if meta_ref:
            got = extract_case_ref(str(meta_ref)) or str(meta_ref).strip().upper()
            if got:
                return got
    return None


# Nouns that mean the follow-up has its own topic — never overwrite with a prior ask
# (e.g. "show case activity for this case" must not replay "generate offer letter").
_FOLLOW_UP_TOPIC = re.compile(
    r"(?i)\b("
    r"member|members|variation|variations|loading|loadings|tob|tobs|status|offer|premium|census|detail|"
    r"activit(?:y|ies)|history|histories|version|versions|note|notes|audit|timeline|"
    r"quotation|underwriting|uw|rate\s*sheet|renewal|document|documents|summary|overview|"
    r"discount|raise|currency|broker|agent|product|network|clone|confirm|lost|"
    r"compliance|fix|payment|payments|readiness|floor|"
    r"who\s+changed|what\s+changed|policy\s*start|effective\s*date"
    r")\b"
)

# Explicit "I'm changing subject" cues — even weak nouns should not revive prior intent.
_TOPIC_SWITCH_CUE = re.compile(
    r"(?i)\b("
    r"instead|actually|forget\s+(that|it|about)|never\s*mind|scratch\s+that|"
    r"now\s+(show|tell|get|check|list|give|open)|rather|"
    r"switch(?:ing)?\s+to|on\s+another\s+note|by\s+the\s+way|"
    r"different\s+(question|topic|ask)|change\s+(of\s+)?(?:topic|subject)|"
    r"leave\s+that|drop\s+that|not\s+that|something\s+else"
    r")\b"
)

# Coarse topic families — sticky pending must not cross these without a clear continue signal.
_ACTION_TOPIC: Dict[str, str] = {
    "get_offer_letter": "offer",
    "send_offer_letter": "offer",
    "get_offer_readiness": "offer",
    "get_case_activity": "activity",
    "get_case_versions": "versions",
    "compare_versions": "versions",
    "clone_version": "versions",
    "get_compliance_issues": "compliance",
    "fix_compliance": "compliance",
    "preview_compliance": "compliance",
    "apply_female_premium_floor": "compliance",
    "list_assigned_variations": "variations",
    "assign_variations": "variations",
    "remove_variations": "variations",
    "add_custom_variation": "variations",
    "update_loading": "loadings",
    "show_loadings": "loadings",
    "show_members": "members",
    "add_member": "members",
    "update_member": "members",
    "delete_members": "members",
    "update_census": "members",
    "reupload_census": "members",
    "get_census": "members",
    "change_member_category": "members",
    "add_member_category": "members",
    "delete_member_category": "members",
    "assign_plan_to_category": "members",
    "get_members_by_category": "members",
    "get_member_plan_benefits": "members",
    "apply_discount": "premium",
    "apply_raise": "premium",
    "reset_premium": "premium",
    "get_matching_premium": "premium",
    "apply_matching_premium": "premium",
    "calculate_matching_premium": "premium",
    "get_case_summary": "premium",
    "get_quotation_summary": "premium",
    "show_tobs": "tob",
    "get_tob": "tob",
    "list_case_tobs": "tob",
    "edit_tob": "tob",
    "save_tob": "tob",
    "upload_case_tobs": "tob",
    "upload_other_tobs": "tob",
    "compare_tob": "tob",
    "get_tob_benefits_cache": "tob",
    "save_tob_benefits_cache": "tob",
    "list_case_notes": "notes",
    "add_case_note": "notes",
    "delete_case_note": "notes",
    "upload_case_note_attachment": "notes",
    "list_case_documents": "documents",
    "add_case_document": "documents",
    "archive_case_document": "documents",
    "list_document_types": "documents",
    "list_underwriting": "underwriting",
    "list_all_underwriting": "underwriting",
    "get_underwriting_summary": "underwriting",
    "get_underwriting_detail": "underwriting",
    "respond_underwriting": "underwriting",
    "download_underwriting_document": "underwriting",
    "submit_underwriting": "underwriting",
    "list_payments": "payment",
    "send_payment_link": "payment",
    "get_claim_info": "claims",
    "update_claim_info": "claims",
    "upload_claim_report": "claims",
    "upload_claim_run_off": "claims",
    "renewal": "renewal",
    "get_renewal_offer": "renewal",
    "case_status": "status",
    "case_overview": "status",
    "show_case_details": "status",
    "set_case_status": "status",
    "confirm_case": "status",
    "mark_as_lost": "status",
    "move_to_active": "status",
    "update_case": "case_update",
    "update_product": "case_update",
    "list_product_change_plans": "case_update",
    "change_currency": "case_update",
    "change_bor": "case_update",
    "assign_broker_agent": "case_update",
    "list_brokers": "case_update",
    "get_rate_sheet": "rates",
    "get_detail_rate_sheet": "rates",
    "search_cases": "portfolio",
    "chat": "chat",
    "show_thread_context": "thread",
}


def _has_follow_up_topic(text: str) -> bool:
    return bool(_FOLLOW_UP_TOPIC.search(text or ""))


def _topic_of_action(action_id: Optional[str]) -> Optional[str]:
    if not action_id:
        return None
    return _ACTION_TOPIC.get(str(action_id))


def _topic_of_text(text: str) -> Optional[str]:
    """Best-effort topic family for the current utterance (independent of pending)."""
    s = (text or "").strip()
    if not s:
        return None
    h = _heuristic_action(s)
    t = _topic_of_action(h)
    if t:
        return t
    # Heuristics that intentionally return None still imply a topic
    if _wants_offer_letter(s) and not _wants_send_offer_letter(s):
        return "offer"
    if re.search(r"(?i)\b(loading|loadings)\b", s) and not re.search(r"(?i)\bactivit(?:y|ies)|history\b", s):
        return "loadings"
    if re.search(r"(?i)\b(tob|tobs|table\s+of\s+benefits)\b", s) and not re.search(
        r"(?i)\bactivit(?:y|ies)|history|value\b", s
    ):
        return "tob"
    if re.search(r"(?i)\b(member|members|census)\b", s) and not re.search(r"(?i)\bactivit(?:y|ies)|history\b", s):
        return "members"
    if re.search(r"(?i)\b(payment|payments|payment\s+link)\b", s):
        return "payment"
    if re.search(r"(?i)\b(underwriting|\buw\b)\b", s):
        return "underwriting"
    if re.search(r"(?i)\b(document|documents|library)\b", s) and not re.search(r"(?i)\bnote", s):
        return "documents"
    if re.search(r"(?i)\b(note|notes)\b", s):
        return "notes"
    if re.search(r"(?i)\b(claim|claims|run-?off)\b", s):
        return "claims"
    if re.search(r"(?i)\b(renewal|renew)\b", s):
        return "renewal"
    if re.search(r"(?i)\b(rate\s*sheet)\b", s):
        return "rates"
    if re.search(r"(?i)\b(thread|forwarded|passport|emirates\s*id)\b", s):
        return "thread"
    if _has_follow_up_topic(s):
        # Map first matching noun family loosely
        for rx, fam in (
            (r"(?i)\bcompliance|doh|dha\b", "compliance"),
            (r"(?i)\bactivit|history|who\s+changed\b", "activity"),
            (r"(?i)\bvariation", "variations"),
            (r"(?i)\boffer", "offer"),
            (r"(?i)\bversion", "versions"),
            (r"(?i)\bpremium|discount|raise|matching\b", "premium"),
        ):
            if re.search(rx, s):
                return fam
    return None


def _is_clear_topic_switch(text: str, prior_action: Optional[str]) -> bool:
    """
    True when the user clearly moved to a different subject than the sticky/pending action.
    Bare deictics ("this case", "fix it") are NOT switches — those continue the prior topic.
    """
    prior_topic = _topic_of_action(prior_action)
    if not prior_topic:
        return False
    s = (text or "").strip()
    if not s:
        return False
    # Pure case pointer / short confirmation → continue prior
    if _is_case_number_reply(s) or _wants_change_status(s):
        return False
    if _refers_to_prior_case(s) and not _has_follow_up_topic(s) and not _TOPIC_SWITCH_CUE.search(s):
        return False
    # "fix it" / "can u fix it" continues compliance — not a switch away
    if prior_topic == "compliance" and re.search(
        r"(?i)\b(fix\s+(it|this)\b|can\s+u(?:ou)?\s+fix\b|please\s+fix\b)", s
    ):
        return False
    new_topic = _topic_of_text(s)
    if not new_topic:
        # Explicit switch cue with no detectable topic → still drop sticky (ask clarify later)
        return bool(_TOPIC_SWITCH_CUE.search(s) and _has_follow_up_topic(s))
    if new_topic == prior_topic:
        return False
    # Different family → switch (cue strengthens but is not required when nouns are clear)
    return True


def _drop_sticky_pending(case: Optional[IntakeCase], text: str) -> Optional[Dict[str, Any]]:
    """Clear case pending_action when the user changed topic mid-flow."""
    if case is None:
        return None
    pending = (case.details or {}).get("pending_action") if case.details else None
    if not isinstance(pending, dict) or not pending.get("action_id"):
        return pending if isinstance(pending, dict) else None
    if (pending.get("slots") or {}).get("_awaiting") == "industry" and re.search(r"(?i)\bindustr", text or ""):
        return pending
    if (pending.get("slots") or {}).get("_awaiting") == "industry" and len((text or "").strip()) <= 40:
        return pending
    if _is_clear_topic_switch(text, str(pending.get("action_id"))):
        try:
            from app.agents.intake.portal_actions.executor import _clear_pending

            _clear_pending(case)
        except Exception:
            details = dict(case.details or {})
            details.pop("pending_action", None)
            case.details = details
        return None
    return pending


def _prior_user_intent(history: Optional[List[Dict[str, Any]]]) -> Optional[str]:
    """Last substantive user question (skip bare CS-number / deictic-only replies)."""
    for msg in reversed(history or []):
        if (msg.get("role") or "").lower() != "user":
            continue
        t = str(msg.get("text") or "").strip()
        if not t or _is_case_number_reply(t):
            continue
        # Skip pure pointers like "above one" / "this case" with no topic
        if _refers_to_prior_case(t) and not _has_follow_up_topic(t):
            continue
        if _heuristic_action(t) or _has_follow_up_topic(t):
            return t
        # Any earlier non-trivial ask before we requested a case number
        if len(t) > 12 and not re.match(r"(?i)^hi\b|^hello\b|^hey\b", t):
            return t
    return None


def _merge_follow_up(text: str, history: Optional[List[Dict[str, Any]]]) -> Tuple[str, Optional[str]]:
    """
    Keep chat context:
    - bare CS reply after “which case?” → replay prior intent
    - “this case / above one / that one” → reuse last CS from history
    - New topic + “this case” (e.g. activity / notes) keeps the new topic; never replay prior ask
    """
    prior = _prior_user_intent(history)
    ref = extract_case_ref(text)
    history_ref = _last_case_ref_from_history(history)

    if prior and ref and _is_case_number_reply(text):
        return f"{prior}\nCase number: {ref}", ref

    if not ref and history_ref and _refers_to_prior_case(text):
        # “open this case, show members” / “above one”
        topic = text.strip()
        # Only replay prior when this turn is a bare case pointer with no new topic.
        # Never replace “show me case activity for this case” with a prior offer-letter ask.
        prior_h = _heuristic_action(prior) if prior else None
        if (
            prior
            and not _is_mutation_ask(topic)
            and not _has_follow_up_topic(topic)
            and not _TOPIC_SWITCH_CUE.search(topic)
            and not (prior_h and _is_clear_topic_switch(topic, prior_h))
        ):
            topic = prior
        return f"{topic}\nCase number: {history_ref}", history_ref

    # Still carry last case when the ask clearly needs one but omitted it
    if not ref and history_ref and (
        _is_mutation_ask(text)
        or _wants_change_status(text)
        or _has_follow_up_topic(text)
        or re.search(
            r"(?i)\b(member|members|variation|variations|loading|loadings|tob|tobs|offer\s*letter|premium\s*breakdown)\b",
            text or "",
        )
    ):
        return f"{text}\nCase number: {history_ref}", history_ref

    return text, ref or history_ref


_WRITE_VERBS = re.compile(
    r"\b(update|change|edit|add|remove|delete|re-?upload|assign|apply|put|create|replace|include|attach)\b",
    re.I,
)
_READ_VERBS = re.compile(
    r"\b(know|show|list|tell|what|who|get|see|view|all|detail|details|give|need|want|lookup|look\s*up)\b",
    re.I,
)
_VARIATION_MUTATION = re.compile(
    r"(?i)\b(?:"
    r"(?:add|assign|apply|put|include|attach|create)\b.{0,100}?\b(?:variation|loading|loadings)s?\b|"
    r"\b(?:variation|loading|loadings)s?\b.{0,60}?\b(?:add|assign|apply|put|include|attach)\b|"
    r"\b(?:remove|delete|clear)\b.{0,100}?\b(?:variation|loading|loadings)s?\b|"
    r"\b(?:add|assign|apply)\b.{0,80}?\b(?:annual\s*limit|maternity|dental|optical|alternative\s*medicine)\b"
    r")",
)


def _is_variation_mutation(text: str) -> bool:
    """True when the user wants to assign/remove a variation — not merely list them."""
    return bool(_VARIATION_MUTATION.search(text or ""))


def _is_mutation_ask(text: str) -> bool:
    """Write-style Ask Max intents that must not be answered by the read-only portal dump."""
    s = text or ""
    if _extract_loading_updates(s) or _mentions_entity_loading(s):
        if re.search(r"(?i)\b(update|change|set|edit|put|make|adjust)\b", s) or _extract_loading_updates(s):
            return True
    if _is_variation_mutation(text):
        return True
    if re.search(r"(?i)\b(add|update|remove|delete|re-?upload)\b.{0,40}\b(member|members|census)\b", s):
        return True
    if re.search(r"(?i)\b(update|change|set|edit|adjust)\b.{0,40}\b(loading|loadings)\b", s):
        return True
    if _wants_send_offer_letter(s):
        return True
    if re.search(
        r"(?i)\b(fix\s+(it|this)\b|fix\b.{0,48}\b(compliance|premiums?|doh|dha|minimum)\b|"
        r"can\s+u(?:ou)?\s+fix\b|please\s+fix\b)",
        s,
    ):
        return True
    return False


def _extract_loading_updates(text: str) -> Dict[str, float]:
    """Parse MaxHealth/Broker/TPA/DIC % from NL (same fields as Broker Portal update-loading)."""
    s = text or ""
    out: Dict[str, float] = {}
    specs = [
        ("maxMedical", r"(?:max\s*health|maxmedical|max\s*medical|\bmh\b)"),
        ("broker", r"(?:broker)"),
        ("tpa", r"(?:tpa)"),
        ("dic", r"(?:dic)"),
    ]
    for key, name_rx in specs:
        patterns = [
            rf"(?i)\b{name_rx}\b(?:\s+loading)?(?:\s*%|\s+percent(?:age)?)?[^\d%,;]{{0,24}}(?:to|=|:|at)?\s*(\d+(?:\.\d+)?)\s*%?",
            rf"(?i)(\d+(?:\.\d+)?)\s*%?\s*(?:for\s+)?{name_rx}\b",
        ]
        for rx in patterns:
            m = re.search(rx, s)
            if not m:
                continue
            try:
                val = float(m.group(1))
            except (TypeError, ValueError):
                continue
            if 0 <= val <= 100:
                out[key] = val
                break
    return out


def _current_loading_percents(case: IntakeCase, bundle: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    """Baseline loadings from live bundle or stored portal_context."""
    info = None
    if bundle:
        info = (bundle.get("overview") or {}).get("loadingInfo")
        if not info and isinstance(bundle.get("loadings"), dict):
            rows = bundle["loadings"].get("rows") or []
            base: Dict[str, float] = {}
            for row in rows:
                k = row.get("key")
                if k in ("maxMedical", "broker", "tpa", "dic") and row.get("percent") is not None:
                    try:
                        base[str(k)] = float(row["percent"])
                    except (TypeError, ValueError):
                        pass
            if base:
                return base
    if not info:
        stored = ((case.details or {}).get("portal_context") or {}).get("overview") or {}
        info = stored.get("loadingInfo") if isinstance(stored, dict) else None
    base = {"maxMedical": 0.0, "broker": 0.0, "tpa": 0.0, "dic": 0.0}
    if isinstance(info, dict):
        for key in base:
            raw = info.get(key)
            try:
                base[key] = float(raw) if raw is not None and raw != "" else 0.0
            except (TypeError, ValueError):
                base[key] = 0.0
    return base


def _live_loading_base(case: Optional[IntakeCase]) -> Dict[str, float]:
    """Current loadings read live from the portal (stored copy only as fallback): parts the user did not
    name must keep their real values, never fall back to 0."""
    base = _current_loading_percents(case) if case is not None else {
        "maxMedical": 0.0, "broker": 0.0, "tpa": 0.0, "dic": 0.0,
    }
    nid = str(((case.details or {}) if case is not None else {}).get("portal_numeric_id") or "").strip()
    if not nid.isdigit() and case is not None:
        try:
            nid = str(resolve_portal_ids(str(case.portal_case_id or case.case_ref))[0])
        except Exception:
            nid = ""
    if not nid.isdigit():
        return base
    try:
        from app.agents.intake.portal_actions.handlers import get_case_overview

        info = (get_case_overview(nid, timeout=20.0) or {}).get("loadingInfo") or {}
        for key in base:
            if isinstance(info, dict) and info.get(key) not in (None, ""):
                base[key] = float(info[key])
    except Exception:
        pass
    return base


def _build_loading_slot(text: str, case: Optional[IntakeCase]) -> Optional[Dict[str, float]]:
    """Merge NL updates onto current loadings — portal form always sends all four fields."""
    updates = _extract_loading_updates(text)
    if not updates:
        return None
    base = _current_loading_percents(case) if case is not None else {
        "maxMedical": 0.0,
        "broker": 0.0,
        "tpa": 0.0,
        "dic": 0.0,
    }
    base.update(updates)
    return base


def _mentions_entity_loading(text: str) -> bool:
    s = text or ""
    return bool(
        re.search(r"(?i)\b(max\s*health|maxmedical|max\s*medical|broker|tpa|dic)\b", s)
        and re.search(r"(?i)\b(loading|loadings|percent|%|\d+(?:\.\d+)?\s*%)\b", s)
    )


_BAD_VAR_NAMES = {
    "variation",
    "variations",
    "loading",
    "loadings",
    "from this case",
    "from that case",
    "this case",
    "that case",
    "the case",
    "this",
    "that",
    "it",
    "one",
    "case",
}


def _clean_variation_name(raw: str) -> Optional[str]:
    name = (raw or "").strip()
    name = re.sub(
        r"(?i)\s+(?:on|to|for|from)\s+(?:this|that|the|my|same)?\s*(?:case|one|it|CS[-A-Z0-9]+)\b.*$",
        "",
        name,
    ).strip()
    name = re.sub(r"(?i)\s+CS[-A-Z0-9]+.*$", "", name).strip()
    name = re.sub(r"(?i)\s+(?:on|to|for|from)$", "", name).strip()
    name = re.sub(r"(?i)^(one\s+more|another|more|the|a|an)\s+", "", name).strip(" .,-:")
    if not name or len(name) < 2 or name.lower() in _BAD_VAR_NAMES:
        return None
    return name


def _extract_variation_names(text: str) -> List[str]:
    """Pull variation labels from phrases like 'remove alternative medicine variation'."""
    s = (text or "").strip()
    if not s:
        return []
    patterns = [
        # remove/add NAME variation
        r"(?i)\b(?:add|assign|apply|include|attach|create|remove|delete|clear)\s+(?:one\s+more\s+|another\s+|the\s+|a\s+|an\s+)?([^.\n;]{2,60}?)\s+(?:variation|loading)s?\b",
        # remove/add variation of/for NAME
        r"(?i)\b(?:add|assign|apply|include|attach|create|remove|delete|clear)\b(?:\s+\w+){0,8}\s+(?:variation|loading)s?\s+(?:of|for|called|:)\s*([^.\n;]+)",
    ]
    found: List[str] = []
    for rx in patterns:
        m = re.search(rx, s)
        if not m:
            continue
        cleaned = _clean_variation_name(m.group(1) or "")
        if cleaned:
            found.append(cleaned)
            break
    # Fallback: well-known benefit names next to add/remove
    if not found:
        m = re.search(
            r"(?i)\b(?:add|assign|apply|include|remove|delete|clear)\b.{0,50}?\b("
            r"annual\s*limit|maternity|dental|optical|alternative\s*medicine|"
            r"frames?\s*(?:&\s*|and\s+)?contact\s*lenses?|deductible|excess"
            r")\b",
            s,
        )
        if m:
            found.append(re.sub(r"\s+", " ", m.group(1)).strip())
    return found


def _wants_offer_letter(text: str) -> bool:
    s = (text or "").lower()
    return bool(re.search(r"\boffer\s*letter\b|\boffer\s*pdf\b|\bquotation\s*letter\b", s))


def _extract_activity_filter(text: str) -> Dict[str, str]:
    """
    Pull activity_topic / activity_query from NL so filtered asks work even when the LLM
    omits slots. Examples: "variations only", "related to dental", "compliance activity".
    """
    s = text or ""
    out: Dict[str, str] = {}
    topic_map = [
        ("variations", r"\bvariations?\b|\bcustom\s+variations?\b"),
        ("compliance", r"\bcompliance\b|\bminimum\s+premium\b|\bdoh\s+minimum\b"),
        ("loadings", r"\bloadings?\b"),
        ("members", r"\bmembers?\b|\bcensus\b"),
        ("notes", r"\bnotes?\b"),
        ("premium", r"\bpremium\b|\bdiscount\b|\braise\b"),
        ("status", r"\bstatus\b|\blost\b|\bconfirm(?:ed|ation)?\b"),
        ("offer", r"\boffer\s*letter\b|\bquotation\b"),
        ("underwriting", r"\bunderwriting\b|\buw\b"),
        ("policy", r"\bpolicy\s*start\b|\beffective\s*date\b"),
        ("product", r"\bproduct\b|\bnetwork\b|\bcategor(?:y|ies)\b"),
    ]
    _noise = re.compile(
        r"(?i)^(this|the|that|a|an)?\s*(case|one|it|above|same)?$|^(please|thanks|thank you)$"
    )

    # Prefer explicit "related to X" / "about X" / "only X" — not bare "for this case".
    m = re.search(
        r"(?i)(?:related\s+to|about|regarding|only|just|filter(?:ed)?\s*(?:to|by)?)\s+"
        r"([a-z0-9][\w\s/-]{1,40}?)(?:\s+only)?(?:\s+on\s+(?:this|the)\s+case)?[.?!]?$",
        s.strip(),
    )
    if m:
        phrase = re.sub(r"\s+", " ", m.group(1)).strip(" .")
        phrase = re.sub(r"(?i)\b(activity|activities|history|log|logs|entries)\b", "", phrase).strip()
        if phrase and not _noise.match(phrase):
            matched_topic = None
            for key, rx in topic_map:
                if re.search(rx, phrase, re.I):
                    matched_topic = key
                    break
            if matched_topic:
                out["activity_topic"] = matched_topic
            else:
                out["activity_query"] = phrase
            return out

    for key, rx in topic_map:
        if re.search(rf"(?i){rx}.{{0,20}}\b(activit(?:y|ies)|history|log)\b", s) or re.search(
            rf"(?i)\b(activit(?:y|ies)|history|log)\b.{{0,30}}{rx}", s
        ):
            out["activity_topic"] = key
            return out
    return out


def _wants_detail_rate_sheet(text: str) -> bool:
    s = text or ""
    return bool(
        re.search(r"(?i)\bdetail(?:ed)?\s*rate\s*sheet\b|\bdetail\s*ratesheet\b|\bratesheet\s*detail", s)
    )


def _expand_file_fetch_tasks(text: str, tasks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Ensure compound download asks keep every file action.

    Example: "download detail rate sheet and offer letter" must not drop offer letter
    when the model only returns get_detail_rate_sheet.
    """
    out = [t for t in (tasks or []) if isinstance(t, dict) and t.get("action_id")]
    aids = {str(t.get("action_id")) for t in out}
    base_slots = dict((out[0].get("slots") if out else {}) or {})

    if _wants_detail_rate_sheet(text) and "get_detail_rate_sheet" not in aids and "get_rate_sheet" not in aids:
        out.append({"action_id": "get_detail_rate_sheet", "slots": dict(base_slots)})
        aids.add("get_detail_rate_sheet")
    if _wants_offer_letter(text) and not _wants_send_offer_letter(text):
        if "get_offer_letter" not in aids and "send_offer_letter" not in aids:
            out.append({"action_id": "get_offer_letter", "slots": dict(base_slots)})
            aids.add("get_offer_letter")
    if re.search(r"(?i)\b(census\s+(file|list|excel|xlsx)|get\s+the\s+census|download\s+the\s+census)\b", text or ""):
        if "get_census" not in aids:
            out.append({"action_id": "get_census", "slots": dict(base_slots)})
    return out


def _file_fetch_actions_from_result(action_id: str, result: Dict[str, Any], case_ref: str) -> List[Dict[str, str]]:
    actions: List[Dict[str, str]] = []
    file_info = result.get("file") if isinstance(result, dict) else None
    if isinstance(file_info, dict) and file_info.get("url"):
        name = str(file_info.get("filename") or "file")
        actions.append({"label": f"Open {name}", "to": str(file_info.get("url"))})
        actions.append({"label": "Open in Documents", "to": f"/intake/cases/{case_ref}?tab=documents"})
    if action_id == "get_offer_letter":
        # handled by _fetch_offer_letter_for_case which already builds actions
        pass
    return actions


def _wants_send_offer_letter(text: str) -> bool:
    """True only when the user explicitly asks to email/send — not merely view/get."""
    if not _wants_offer_letter(text):
        return False
    s = (text or "").lower()
    if re.search(r"\b(send|email|mail|forward|dispatch)\b", s):
        return True
    # “give me / show / get / download / open” = view, not send
    if re.search(r"\b(give|show|get|download|open|view|see|fetch|share\s+link)\b", s):
        return False
    return False


def _fetch_offer_letter_link(case: IntakeCase, numeric_id: str, db: Optional[Session] = None) -> Dict[str, Any]:
    """Generate/fetch offer letter PDF URL for Ask Max (view) — does not email the broker."""
    from app.integrations.broker_offer_letter import generate_and_store_offer_letter

    try:
        result = generate_and_store_offer_letter(numeric_id)
    except Exception as exc:
        return {
            "text": (
                f"I couldn't generate the offer letter for {case.case_ref}: {exc}. "
                "You can also open the case on Broker Portal → quotation → Offer letter."
            ),
            "case_ref": case.case_ref,
            "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
            "meta": {"action_id": "get_offer_letter", "error": str(exc)},
        }

    file_url = result.get("file_url") or ""
    filename = result.get("filename") or "OfferLetter.pdf"
    source = result.get("source") or "generated"
    details = dict(case.details or {})
    details["offer_letter_file_url"] = file_url
    details["offer_letter_filename"] = filename
    details["offer_letter_path"] = result.get("local_path")
    case.details = details

    in_documents = False
    if db is not None:
        from app.agents.case_documents import attach_offer_letter

        in_documents = attach_offer_letter(
            db,
            case,
            filename=filename,
            local_path=result.get("local_path"),
            file_url=file_url,
            source="portal" if source == "existing" else "generated",
            actor="ask_max",
        ) is not None

    actions = [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}]
    if in_documents:
        actions.insert(0, {"label": "Open in Documents", "to": f"/intake/cases/{case.case_ref}?tab=documents"})
    if file_url:
        actions.insert(0, {"label": "Open offer letter PDF", "to": file_url})

    if source == "existing":
        blurb = (
            f"Here is the existing offer letter for {case.case_ref} ({filename}). "
            "It was already on the Broker Portal case — I did not regenerate it "
            "(new generation can fail when the policy start date is not in the future)."
        )
    else:
        blurb = (
            f"Here is the offer letter for {case.case_ref} ({filename}). "
            "Generated on Broker Portal and stored on the case "
            "(not emailed to the broker unless you ask me to send it)."
        )
    if in_documents:
        blurb += " It's also saved in this case's Documents tab."
    if file_url:
        blurb += " Use “Open offer letter PDF” below."
    else:
        blurb += " Open the case on Broker Portal to download it."

    return {
        "text": blurb,
        "case_ref": case.case_ref,
        "actions": actions,
        "offer_letter": {"file_url": file_url, "filename": filename, "source": source},
        "meta": {"action_id": "get_offer_letter", "file_url": file_url, "source": source},
    }


_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def _parse_policy_start_date(text: str) -> Optional[str]:
    """Return yyyy-mm-dd when the message names a calendar date (policy start / effective)."""
    s = text or ""
    m = re.search(
        r"(?i)\b(\d{1,2})(?:st|nd|rd|th)?[\s\-/]+([A-Za-z]{3,9})[\s\-/]+(\d{4})\b",
        s,
    )
    if m:
        day, mon, year = int(m.group(1)), _MONTHS.get(m.group(2).lower()), int(m.group(3))
        if mon and 1 <= day <= 31:
            return f"{year:04d}-{mon:02d}-{day:02d}"
    m = re.search(
        r"(?i)\b([A-Za-z]{3,9})\s+(\d{1,2})(?:st|nd|rd|th)?(?:[\s,]+|-)(\d{4})\b",
        s,
    )
    if m:
        mon, day, year = _MONTHS.get(m.group(1).lower()), int(m.group(2)), int(m.group(3))
        if mon and 1 <= day <= 31:
            return f"{year:04d}-{mon:02d}-{day:02d}"
    m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", s)
    if m:
        year, mon, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mon <= 12 and 1 <= day <= 31:
            return f"{year:04d}-{mon:02d}-{day:02d}"
    m = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b", s)
    if m:
        a, b, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        # Prefer day-first (UAE/portal style) when day > 12, else assume day-month.
        day, mon = (a, b) if a > 12 else (a, b) if b <= 12 else (b, a)
        if 1 <= mon <= 12 and 1 <= day <= 31:
            return f"{year:04d}-{mon:02d}-{day:02d}"
    return None


def _ensure_update_case_fields(slots: Dict[str, Any], text: str) -> None:
    """Fill case_fields for update_case when the user already named the policy start date."""
    fields = slots.get("case_fields") if isinstance(slots.get("case_fields"), dict) else {}
    fields = dict(fields or {})
    date = slots.get("policy_start_date") or _parse_policy_start_date(text)
    if date and not fields.get("policyStartDate") and not fields.get("policyEffectiveDate"):
        # Portal case/update accepts both keys; send both so either path works.
        fields["policyStartDate"] = date
        fields["policyEffectiveDate"] = date
        slots["policy_start_date"] = date
    if fields:
        slots["case_fields"] = fields


# Writes that are scoped to one plan category / member set — never guess when several exist.
_CATEGORY_SCOPED_WRITES = frozenset(
    {
        "assign_variations",
        "remove_variations",
        "add_custom_variation",
        "apply_discount",
        "apply_raise",
        "assign_plan_to_category",
        "change_member_category",
    }
)
_MEMBER_SCOPED_WRITES = frozenset(
    {
        "assign_variations",
        "remove_variations",
        "add_custom_variation",
        "delete_members",
        "change_member_category",
        "submit_underwriting",
    }
)
_CATEGORY_LETTER = re.compile(
    r"(?i)\b(?:category|plan\s*category|cat\.?)\s*([A-Za-z]|\d+)\b|\b([A-Ca-c])\s*categor(?:y|ies)\b"
)


def _parse_plan_category_id(text: str) -> Optional[int]:
    """Map 'category A' / 'cat 2' / 'B category' → portal plan category id."""
    m = _CATEGORY_LETTER.search(text or "")
    if not m:
        return None
    token = (m.group(1) or m.group(2) or "").strip()
    if not token:
        return None
    if token.isdigit():
        return int(token)
    letter = token.upper()
    if "A" <= letter <= "Z" and len(letter) == 1:
        return ord(letter) - ord("A") + 1
    return None


def _ensure_plan_category_slot(slots: Dict[str, Any], text: str) -> None:
    if slots.get("plan_category_id") is not None:
        from app.agents.intake.portal_actions.slots import coerce_plan_category_id

        coerced = coerce_plan_category_id(slots.get("plan_category_id"))
        if coerced is not None:
            slots["plan_category_id"] = coerced
        return
    parsed = _parse_plan_category_id(text)
    if parsed is not None:
        slots["plan_category_id"] = parsed


_THIS_CATEGORY = re.compile(
    r"(?i)\b(?:this|that|same|the\s+same|current|said|above)\s+categor(?:y|ies)\b|"
    r"\bin\s+(?:this|that)\s+(?:one|cat(?:egory)?)\b|"
    r"\bfor\s+(?:this|that)\s+cat(?:egory)?\b"
)


def _last_plan_category_from_history(history: Optional[List[Dict[str, Any]]]) -> Optional[int]:
    """Most recently mentioned plan category A/B/C in the chat (user or agent)."""
    from app.agents.intake.portal_actions.slots import extract_plan_category

    for msg in reversed(history or []):
        t = str(msg.get("text") or "")
        if not t:
            continue
        cid = extract_plan_category(t) or _parse_plan_category_id(t)
        if cid is not None:
            return int(cid)
        # Agent summary: "1 assigned variation on category A"
        m = re.search(r"(?i)\bon\s+category\s+([A-Za-z]|\d+)\b", t)
        if m:
            parsed = _parse_plan_category_id(f"category {m.group(1)}")
            if parsed is not None:
                return parsed
    return None


def _refers_to_prior_category(text: str) -> bool:
    return bool(_THIS_CATEGORY.search(text or ""))


def _is_category_only_reply(text: str) -> bool:
    """True when the user only answered 'category A' / 'cat B' (slot fill for a pending ask)."""
    s = (text or "").strip()
    if not s or len(s) > 40:
        return False
    if _parse_plan_category_id(s) is None:
        return False
    # Reject if they also asked to do something else in the same short line.
    if re.search(
        r"(?i)\b(add|remove|assign|show|list|set|change|update|delete|create|send|download)\b",
        s,
    ):
        return False
    return True


def _is_members_only_reply(text: str) -> bool:
    s = (text or "").strip().lower()
    if not s or len(s) > 80:
        return False
    if re.search(r"(?i)^(all(\s+members)?|every\s+member|entire\s+census|\*|all\s+of\s+them)$", s):
        return True
    return False


def _fill_plan_category_from_context(
    slots: Dict[str, Any],
    text: str,
    history: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Use named category, else 'this category', else last category spoken about in chat."""
    _ensure_plan_category_slot(slots, text)
    if slots.get("plan_category_id") is not None:
        return
    if _refers_to_prior_category(text) or re.search(
        r"(?i)\badd\s+(?:one\s+more\s+)?variation\b|\banother\s+variation\b",
        text or "",
    ):
        prior = _last_plan_category_from_history(history)
        if prior is not None:
            slots["plan_category_id"] = prior


def _save_ask_pending(case: IntakeCase, action_id: str, slots: Dict[str, Any]) -> None:
    from app.agents.intake.portal_actions.executor import _save_pending

    turns = int(((case.details or {}).get("pending_action") or {}).get("clarifying_turns") or 0) + 1
    _save_pending(case, action_id, dict(slots or {}), turns)


def _industry_clarify(
    db: Session,
    case: IntakeCase,
    action_id: str,
    slots: Dict[str, Any],
    exc: Exception,
) -> Optional[Dict[str, Any]]:
    """Portal refused because the case has no industry → ask once, then resume the same action."""
    from app.agents.intake.portal_actions.handlers import INDUSTRY_REQUIRED_HINT

    msg = str(exc)
    if INDUSTRY_REQUIRED_HINT not in msg:
        return None
    keep = {k: v for k, v in (slots or {}).items() if not str(k).startswith("_")}
    _save_ask_pending(case, action_id, {**keep, "_awaiting": "industry"})
    db.commit()
    return {
        "text": msg.replace(f"[{INDUSTRY_REQUIRED_HINT}] ", "")
        + " Tell me the industry and I'll finish this for you.",
        "case_ref": case.case_ref,
        "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
        "meta": {"action_id": action_id, "outcome": "clarify", "awaiting_slots": True, "missing": ["industry"]},
    }


def _industry_from_reply(raw: str, routed: Dict[str, Any]) -> Optional[str]:
    """Industry answer from 'airlines' or 'set industry to airlines' (LLM case_fields or plain text)."""
    from app.agents.intake.portal_actions.handlers import resolve_industry_id

    for t in [routed] + list(routed.get("tasks") or []):
        cf = ((t or {}).get("slots") or {}).get("case_fields")
        if isinstance(cf, dict):
            for k in ("industry", "industry_name", "industryName", "industryID", "industry_id"):
                if cf.get(k):
                    return str(cf[k])
    text = re.sub(r"(?i)^\s*(?:set|change|update|make)?\s*(?:the\s+)?(?:client'?s?\s+)?industry\s*(?:to|is|=|:)?\s*", "", raw or "").strip(" .!")
    if text and len(text) <= 60 and resolve_industry_id(text) is not None:
        return text
    return None


def _clear_ask_pending(case: Optional[IntakeCase]) -> None:
    if case is None:
        return
    from app.agents.intake.portal_actions.executor import _clear_pending

    _clear_pending(case)


def _parse_bool_from_text(text: str, positive: str, negative: str) -> Optional[bool]:
    s = text or ""
    if re.search(positive, s, re.I):
        return True
    if re.search(negative, s, re.I):
        return False
    return None


def _ensure_custom_variation_slot(slots: Dict[str, Any], text: str) -> None:
    """Fill premium / % / reduction on custom_variation from plain wording when missing."""
    raw = slots.get("custom_variation")
    if not isinstance(raw, dict):
        raw = {}
    else:
        raw = dict(raw)

    # Coverage / description from common "USD 2,000,000" phrasing if only name is set.
    if not raw.get("coverage") and not raw.get("value") and not raw.get("description"):
        # Only an amount with its currency is coverage ("AED 5,000", "5,000 AED"). A bare number could be the
        # premium, and the case number (CS-170225-…) once became the variation's name.
        clean = re.sub(r"(?i)\bCS-\d{6}-[A-Z]\d+-V\d+\b", " ", text or "")
        m = re.search(
            r"(?i)\b((?:USD|AED|EUR|GBP)\s*[\d,]+(?:\.\d+)?(?:\s*(?:million|m)\b)?|[\d,]+(?:\.\d+)?\s*(?:USD|AED|EUR|GBP)\b)",
            clean,
        )
        if m:
            raw["coverage"] = m.group(1).strip()
            raw.setdefault("description", raw["coverage"])
            raw.setdefault("value", raw["coverage"])
    if not raw.get("name") and re.search(r"(?i)\bannual\s*limit\b", text or ""):
        raw["name"] = "Annual Limit"

    if raw.get("additionalPremium") is None and raw.get("premium") is None:
        m = re.search(
            r"(?i)(?:additional\s*premium|premium|rate)\s*(?:of|=|:)?\s*(-?\d+(?:\.\d+)?)\s*(%|percent)?",
            text or "",
        )
        if not m:
            m = re.search(r"(?i)(-?\d+(?:\.\d+)?)\s*(%|percent)\s*(?:additional\s*)?(?:premium|reduction|raise)?", text or "")
        if m:
            raw["additionalPremium"] = float(m.group(1))
            if m.group(2) and raw.get("isPercentage") is None and raw.get("is_percentage") is None:
                raw["isPercentage"] = True

    if raw.get("isPercentage") is None and raw.get("is_percentage") is None:
        pct = _parse_bool_from_text(
            text or "",
            r"\b(as\s+a\s+percentage|is\s+percentage|percentage\s*=\s*yes|%\s*premium)\b",
            r"\b(not\s+a\s+percentage|fixed\s+amount|absolute\s+premium|percentage\s*=\s*no)\b",
        )
        if pct is not None:
            raw["isPercentage"] = pct
        elif "%" in (text or "") and raw.get("additionalPremium") is not None:
            raw["isPercentage"] = True

    if raw.get("isReduction") is None and raw.get("is_reduction") is None:
        red = _parse_bool_from_text(
            text or "",
            r"\b(reduction|reduce|discount|decrease|is\s+reduction\s*=\s*yes)\b",
            r"\b(increase|raise|loading|is\s+reduction\s*=\s*no|not\s+a\s+reduction)\b",
        )
        if red is not None:
            raw["isReduction"] = red

    if raw:
        slots["custom_variation"] = raw


def _said_all_members(slots: Dict[str, Any], text: str) -> bool:
    names = slots.get("member_names")
    if isinstance(names, list) and any(str(n).strip().lower() in ("all", "all members", "*") for n in names):
        return True
    return bool(re.search(r"(?i)\ball\s+members\b|\bevery\s+member\b|\bentire\s+census\b", text or ""))


def _clarify_category_and_members(
    action_id: str,
    slots: Dict[str, Any],
    text: str,
    numeric_id: str,
    history: Optional[List[Dict[str, Any]]] = None,
) -> Optional[str]:
    """Ask before acting when the case has multiple categories/members and the user did not choose."""
    if action_id not in _CATEGORY_SCOPED_WRITES and action_id not in _MEMBER_SCOPED_WRITES:
        return None
    from app.agents.intake.portal_actions.handlers import (
        _overview_members,
        category_label,
        get_case_overview,
        overview_category_ids,
    )
    from app.agents.intake.portal_actions.slots import coerce_plan_category_id

    try:
        overview = get_case_overview(numeric_id)
    except Exception as exc:
        log.debug("clarify overview failed for %s: %s", numeric_id, exc)
        return None

    # Recover category from “this category” / prior chat before nagging (legacy path only: text is "" for the agent).
    if text or history:
        _fill_plan_category_from_context(slots, text, history)
    slots["plan_category_id"] = coerce_plan_category_id(slots.get("plan_category_id"))

    if action_id in _CATEGORY_SCOPED_WRITES and slots.get("plan_category_id") is None:
        cats = overview_category_ids(overview)
        if len(cats) > 1:
            labels = ", ".join(f"{category_label(c)} (id {c})" for c in cats)
            from app.agents.intake.portal_actions.handlers import offer_plan_categories

            offer_plan_categories(overview, cats, "Which plan category should this apply to?")
            return (
                f"This case has {len(cats)} plan categories ({labels}). "
                "Which category should I apply this change to? "
                "Say for example “category A” — I will not apply it to every category."
            )
        if len(cats) == 1:
            slots["plan_category_id"] = cats[0]

    # Portal Variations button applies to the whole category tab — don't re-ask for members
    # once the plan category is known (handlers already limit memberIDs to that category).
    if action_id in ("assign_variations", "remove_variations", "add_custom_variation"):
        if slots.get("plan_category_id") is not None and not slots.get("member_names"):
            slots["member_names"] = ["all"]
            return None

    if action_id in _MEMBER_SCOPED_WRITES and not slots.get("member_names") and not _said_all_members(slots, text):
        members = _overview_members(overview)
        if len(members) > 1:
            from app.agents.intake.portal_actions.handlers import offer_members

            offer_members(members, "Which member(s) should this apply to?")
            sample = []
            for row in members[:6]:
                name = str(row.get("fullName") or row.get("name") or row.get("memberName") or "").strip()
                if name:
                    sample.append(name)
            listed = ", ".join(sample) if sample else f"{len(members)} members"
            return (
                f"This case has multiple members ({listed}"
                f"{'…' if len(members) > 6 else ''}). "
                "Which member(s) should this apply to, or say “all members”?"
            )
    return None


def _heuristic_action(text: str) -> Optional[str]:
    s = (text or "").lower()
    # Readiness / compliance before the generic “offer letter” short-circuit
    if re.search(
        r"\b(offer\s*readiness|ready\s+to\s+(generate\s+)?offer|can\s+i\s+generate\s+(the\s+)?offer|"
        r"is\s+(the\s+)?offer(\s+letter)?\s+ready|offer(\s+letter)?\s+ready|why\s+can'?t\s+i\s+generate\s+(the\s+)?offer)\b",
        s,
    ):
        return "get_offer_readiness"
    # Raise premiums to clear DOH/DHA mins — must win over “check compliance”
    if re.search(
        r"\b(fix\s+(it|this)\b|"
        r"fix\b.{0,48}\b(compliance|premiums?|doh|dha|minimum)\b|"
        r"can\s+u(?:ou)?\s+fix\b|please\s+fix\b|"
        r"raise\b.{0,40}\b(doh|dha|minimum)\b|"
        r"clear\s+(the\s+)?compliance)\b",
        s,
    ) and not re.search(r"\bactivit(?:y|ies)|history|log\b", s):
        return "fix_compliance"
    if re.search(
        r"\b(compliance\s+issues?|check\s+compliance|minimum\s+premium|doh\s+min|below\s+minimum|"
        r"compliance\s+check|validate\s+compliance)\b",
        s,
    ) and not re.search(r"\bactivit(?:y|ies)|history|log\b", s) and not re.search(r"\bfix\b", s):
        return "get_compliance_issues"
    if re.search(r"\b(download|get|fetch)\b.{0,20}\btob\b|\btob\s+(file|pdf|download)\b|\btable\s+of\s+benefits\s+(file|pdf)\b", s):
        return "get_tob"
    if re.search(r"\bfemale\s+premium\s+floor\b|\bapply\s+female\s+floor\b", s):
        return "apply_female_premium_floor"
    if _wants_offer_letter(s):
        if _wants_send_offer_letter(s):
            return "send_offer_letter"
        return "get_offer_letter"
    # Case activity / history before vague status heuristics
    if re.search(
        r"\b(case\s+)?activit(?:y|ies)\b|\b(audit\s*log|change\s*log|timeline)\b|"
        r"\b(who|what)\s+changed\b|\bhistory\s+of\s+(this\s+)?case\b|\bcase\s+history\b|"
        r"\b(variation|compliance|loading|member|note|premium)\s+(activity|history|log)s?\b|"
        r"\bactivity\s+(related\s+to|about|for|only)\b",
        s,
    ):
        return "get_case_activity"
    if re.search(r"\b(all\s+)?versions?\b.{0,20}\b(case|of)\b|\bcase\s+versions?\b|\blist\s+(all\s+)?versions\b", s):
        return "get_case_versions"
    # Variation write + loading in one ask → prefer variation (companion loading is applied after).
    # Old order picked update_loading first and silently dropped "remove Alternative Medicine".
    if _is_variation_mutation(s):
        if re.search(r"\b(remove|delete|clear)\b", s):
            return "remove_variations"
        return "assign_variations"
    # Entity loadings (MaxHealth/Broker/TPA/DIC) — only when no variation write was asked
    if (
        _extract_loading_updates(s)
        or re.search(r"\b(update|change|set|edit|adjust)\b.{0,40}\b(loading|loadings)\b", s)
        or re.search(r"\b(loading|loadings)\b.{0,40}\b(update|change|set|edit|to\s+\d)", s)
        or (_mentions_entity_loading(s) and re.search(r"\b(update|change|set|edit|adjust|to)\b", s))
    ):
        return "update_loading"
    if re.search(
        r"\b(list|show|browse|what)\b.{0,40}\b(plan\s+)?variation(s)?\s+(catalog|available|options?|can\s+i\s+add)\b"
        r"|\b(available|catalog|all)\s+variations?\b|\bwhat\s+variations?\s+(can|are\s+available)\b"
        r"|\bvariations?\s+can\s+i\s+add\b",
        s,
    ):
        return "list_plan_variations"
    if re.search(r"\b(variation|variations)\b", s):
        return "list_assigned_variations"
    if re.search(r"\bconfirm\s+(the\s+)?maf\b|\bmaf\s+confirm\b|\bverify\s+(the\s+)?maf\b", s):
        return "confirm_maf"
    if re.search(r"\bsend\s+(the\s+)?maf\s+link\b|\bmaf\s+link\b", s):
        return "send_maf_link"
    if re.search(r"\b(create|add)\s+(a\s+)?(portal\s+)?task\b|\btask\s+for\s+(this\s+)?case\b", s):
        return "create_portal_task"
    if re.search(r"\b(list|show)\s+(portal\s+)?tasks?\b", s):
        return "list_portal_tasks"
    if re.search(r"\b(re-?analyze|remap|re-?map)\b.{0,30}\btob\b|\btob\b.{0,30}\b(re-?analyze|remap)\b", s):
        return "remap_tob"
    if re.search(
        r"\b(edit|update|change|revise|rewrite|set|amend)\b.{0,48}\btob\b"
        r"|\btob\b.{0,48}\b(edit|update|change|revise|rewrite|set|to\s+aed|limit|clause|wording)\b"
        r"|\bin\s+the\s+tob\b.{0,40}\b(set|change|update|replace)\b",
        s,
    ) and not re.search(r"\b(download|get|fetch|upload|remap|re-?analyze|attach)\b", s):
        # Explicit find/replace wording still maps to the simple patch action
        if re.search(r"\b(find|replace)\b.{0,20}\b(with|to)\b|\breplace\s+[“\"'].+[“\"']\s+with\b", s):
            return "patch_tob_text"
        return "edit_tob_nl"
    if re.search(r"\b(replace|change|patch)\b.{0,40}\btob\b|\btob\b.{0,40}\b(find|replace|text)\b", s):
        return "patch_tob_text"
    if re.search(r"\bcompare\s+(version|v\d)", s):
        return "compare_versions"
    # “TOB value for dental” means the value on the assigned variation, not the TOB PDF.
    if re.search(
        r"\b(tob|coverage|plan)\s+value\b|\bvalue\b.{0,30}\b(dental|optical|maternity|annual\s*limit|alternative|deductible)\b"
        r"|\b(dental|optical|maternity|annual\s*limit|alternative|deductible)\b.{0,40}\b(tob|value|coverage|limit)\b",
        s,
    ):
        return "list_assigned_variations"
    if re.search(r"\b(policy\s*start|start\s*date|effective\s*date)\b", s) and re.search(
        r"\b(update|change|set|to)\b", s
    ):
        return "update_case"
    if re.search(r"\b(list|show|get|what)\b.{0,24}\b(note|notes)\b|\b(note|notes)\s+on\s+(this\s+)?case\b", s):
        return "list_case_notes"
    if re.search(r"\b(add|leave)\b.{0,20}\bnote\b|\bnote\s*:", s):
        return "add_case_note"
    if re.search(r"\b(list|show|get)\b.{0,24}\bpayments?\b|\bpayments?\s+on\s+(this\s+)?case\b|\bpayment\s+status\b", s):
        return "list_payments"
    if re.search(r"\b(list|show|get)\b.{0,24}\b(documents?|document\s+library)\b|\bportal\s+documents?\b", s):
        return "list_case_documents"
    if re.search(
        r"\b(uw\s+summary|underwriting\s+summary|any\s+(medical\s+)?underwriting|list\s+(uw|underwriting))\b",
        s,
    ):
        if re.search(r"\blist\b", s):
            return "list_underwriting"
        return "get_underwriting_summary"
    if re.search(r"\b(show|list|get|know)\b.{0,24}\b(member|members|census)\b|\bmembers?\s+on\s+(this\s+)?case\b", s):
        return "show_members"
    if re.search(r"\b(show|list|get)\b.{0,24}\b(loading|loadings)\b|\bwhat\s+are\s+the\s+loadings\b", s):
        return "show_loadings"
    if re.search(r"\b(show|list|get)\b.{0,24}\b(tob|tobs|table of benefits)\b", s):
        return "show_tobs"
    # Member / census writes only when clearly mutating (reads already handled above)
    if re.search(r"\b(member|members|census)\b", s):
        if _WRITE_VERBS.search(s) and not _READ_VERBS.search(s):
            return "update_census"
        return "show_members"
    if re.search(r"\b(loading|loadings)\b", s):
        return "show_loadings"
    if re.search(r"\b(tob|tobs|table of benefits|benefit table)\b", s):
        return "show_tobs"
    if re.search(r"\b(status|overview|summar|premium|quotation)\b", s) and not _wants_offer_letter(s):
        return "case_status"
    return None


def _serialize_member(m: Dict[str, Any]) -> Dict[str, Any]:
    dob = m.get("dob")
    if hasattr(dob, "isoformat"):
        dob = dob.isoformat()[:10]
    elif dob:
        dob = str(dob)[:10]
    return {
        "full_name": m.get("full_name"),
        "relation": m.get("relation"),
        "dob": dob,
        "gender": m.get("gender"),
        "nationality": m.get("nationality"),
        "emirate": m.get("emirate"),
        "category": m.get("category"),
    }


def _relation_counts(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for m in rows:
        key = str(m.get("relation") or "Other").strip() or "Other"
        out[key] = out.get(key, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))


def _format_variations(
    rows: List[Dict[str, Any]],
    case_ref: str,
    *,
    plan_category: Optional[str] = None,
) -> str:
    lines = [r for r in rows if (r.get("kind") or "variation") not in ("base", "total")]
    scope = f" on category {plan_category}" if plan_category else ""
    if not lines:
        return f"No assigned variations{scope} on {case_ref}."
    cats = {}
    for r in lines:
        c = str(r.get("category") or "Other")
        cats[c] = cats.get(c, 0) + 1
    bits = ", ".join(f"{n} {k}" for k, n in list(cats.items())[:4])
    return (
        f"{len(lines)} assigned variation{'s' if len(lines) != 1 else ''}{scope} on {case_ref}"
        + (f" ({bits})." if bits else ".")
    )


def _filter_variations_for_ask(
    rows: List[Dict[str, Any]],
    text: str,
    slots: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """If the user named plan category A/B/C, keep only that category's variations."""
    from app.agents.intake.portal_actions.slots import coerce_plan_category_id, extract_plan_category

    cid = coerce_plan_category_id((slots or {}).get("plan_category_id"))
    if cid is None:
        cid = extract_plan_category(text or "")
    if cid is None:
        cid = _parse_plan_category_id(text or "")
    if cid is None:
        return rows, None
    letter = chr(ord("A") + int(cid) - 1) if 1 <= int(cid) <= 26 else str(cid)
    filtered = [
        r
        for r in rows
        if str(r.get("plan_category") or "").strip().upper() == letter
        or str(r.get("plan_category_id") or "") == str(cid)
    ]
    return filtered, letter


def _format_loadings(loadings: Optional[Dict[str, Any]], case_ref: str) -> str:
    """Entity loadings (MaxHealth / Broker / TPA / DIC) — not plan variations."""
    if not loadings or not loadings.get("rows"):
        return f"No loadings on {case_ref}."
    bits = []
    for row in loadings.get("rows") or []:
        label = row.get("label") or row.get("key") or "?"
        pct = row.get("percent_label") or (f"{row.get('percent')}%" if row.get("percent") is not None else None)
        if pct:
            bits.append(f"{label} {pct}")
    total_pct = loadings.get("total_percent_label") or (
        f"{loadings.get('total_percent')}%" if loadings.get("total_percent") is not None else None
    )
    total_amt = loadings.get("total_amount_label") or loadings.get("total_amount")
    head = f"Loadings on {case_ref}" + (f" ({', '.join(bits)})" if bits else "")
    if total_pct or total_amt:
        head += f" · total {total_pct or ''}{(' · ' + str(total_amt)) if total_amt else ''}".rstrip()
    return head + "."


def _format_members_summary(rows: List[Dict[str, Any]], case_ref: str) -> str:
    if not rows:
        return f"No members found on {case_ref} yet."
    counts = _relation_counts(rows)
    bits = ", ".join(f"{n} {k}" for k, n in list(counts.items())[:6])
    return f"Found {len(rows)} members on {case_ref}" + (f" ({bits})." if bits else ".")


def _format_tobs(rows: List[Dict[str, Any]], case_ref: str) -> str:
    if not rows:
        return f"No TOBs found on {case_ref}."
    return f"{len(rows)} TOB file{'s' if len(rows) != 1 else ''} on {case_ref}."


def _guess_detail_fields(text: str) -> List[str]:
    """Fallback field mapping when LLM is down — keeps policy start / issuance working."""
    s = (text or "").lower()
    found: List[str] = []
    checks = [
        (r"\b(policy\s*start|start\s*date|effective\s*date|policy\s*effective)\b", "policy_start_date"),
        (r"\b(issuance|issue\s*date|issued\s*on|date\s*of\s*issuance)\b", "issuance_date"),
        (r"\b(quotation\s*expir|quote\s*expir|expiry\s*date)\b", "quotation_expiry"),
        (r"\b(created\s*date|create\s*date|when\s*(was\s*)?(it\s*)?created)\b", "created_date"),
        (r"\b(broker\s*compan(?:y|ies)|brokerage)\b", "broker_company"),
        (r"\b(broker\s*email)\b", "broker_email"),
        (r"\b(broker\s*mobile|broker\s*phone)\b", "broker_mobile"),
        (r"\b(who\s+is\s+the\s+broker|broker\s*name|\bbroker\b)\b", "broker_name"),
        (r"\b(client\s*name|client\s*status)\b", "client_name"),
        (r"\b(product|plan\s*name)\b", "product"),
        (r"\b(network)\b", "network"),
        (r"\b(emirate|state)\b", "emirate"),
        (r"\b(currency)\b", "currency"),
        (r"\b(target\s*premium)\b", "target_premium"),
        (r"\b(premium\s*frequency)\b", "premium_frequency"),
        (r"\b(target\s*group)\b", "target_group"),
        (r"\b(all\s+case\s+details|case\s+details|case\s+info|full\s+details)\b", ""),
    ]
    for rx, key in checks:
        if re.search(rx, s):
            if key == "":
                return []  # full snapshot
            if key not in found:
                found.append(key)
    return found


def _wants(text: str) -> Dict[str, bool]:
    s = (text or "").lower()
    # Variations = plan benefit options. Loadings = MaxHealth/Broker/TPA/DIC %.
    want_var = bool(re.search(r"\b(variation|variations)\b", s)) or bool(
        re.search(r"\bpremium\s+breakdown\b", s)
    )
    want_load = bool(re.search(r"\b(loading|loadings)\b", s)) and not want_var
    # Legacy phrase “variation loadings” meant variations in our old copy
    if re.search(r"\bvariation\s+loadings?\b", s):
        want_var = True
        want_load = False
    want_mem = bool(re.search(r"\b(member|members|census)\b", s))
    want_tob = bool(re.search(r"\b(tob|tobs|table of benefits)\b", s))
    want_status = bool(re.search(r"\b(status|overview|summar|quotation|tell me about)\b", s))
    want_details = bool(_guess_detail_fields(text)) or bool(
        re.search(r"\b(all\s+case\s+details|case\s+details|case\s+info)\b", s)
    )
    # Bare “premium” without breakdown → status; breakdown already sets want_var
    if re.search(r"\bpremium\b", s) and not want_var and not want_load:
        want_status = True
    return {
        "var": want_var,
        "load": want_load,
        "mem": want_mem,
        "tob": want_tob,
        "status": want_status,
        "details": want_details,
    }


def _load_portal_bundle_for_ask(db: Session, case: IntakeCase, flags: Dict[str, bool]) -> Dict[str, Any]:
    """
    Live portal read for Ask Max. Skips rewriting hundreds of IntakeMember rows
    (that made large censuses feel stuck); only refreshes lightweight case details.
    """
    from app.integrations.portal_case_context import (
        fetch_portal_bundle,
        find_portal_row_by_case_number,
        resolve_numeric_id,
        _display_id,
    )

    numeric = resolve_numeric_id(case)
    if not numeric:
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

    include_tobs = flags.get("tob") or flags.get("status") or False
    include_variations = flags.get("var") or flags.get("status") or False
    # Field asks / overview only need the overview payload — skip heavy TOB/variation calls
    if flags.get("details") and not (flags.get("tob") or flags.get("var") or flags.get("status")):
        include_tobs = False
        include_variations = False
    bundle = fetch_portal_bundle(
        numeric, include_tobs=include_tobs, include_variations=include_variations
    )
    # Light-touch: store overview/tobs/variations/loadings for MaxAI, not every member row
    details = dict(case.details or {})
    prev = dict(details.get("portal_context") or {})
    details["portal_context"] = {
        "overview": bundle.get("overview"),
        "tobs": bundle.get("tobs") if include_tobs else (prev.get("tobs") or []),
        "variations": bundle.get("variations") if include_variations else (prev.get("variations") or []),
        "loadings": bundle.get("loadings") if (flags.get("load") or flags.get("status") or include_variations) else (prev.get("loadings") or None),
        "member_count": len(bundle.get("members") or []),
        "hydrated_at": datetime.utcnow().isoformat() + "Z",
    }
    sync = dict(details.get("portal_sync") or {})
    census = (bundle.get("overview") or {}).get("censusVolume")
    if census is not None:
        sync["census_volume"] = census
        details["portal_sync"] = sync
    ov = bundle.get("overview") or {}
    if ov.get("clientName") and not case.client_name:
        case.client_name = ov["clientName"]
    case.details = details
    db.flush()
    return bundle


def _tools_from_flags(flags: Dict[str, bool], has_fields: bool) -> List[str]:
    """Which portal reads this answer covered (shown as chips in the console)."""
    tools: List[str] = []
    if has_fields:
        tools.append("show_case_details")
    elif flags.get("status") or flags.get("details"):
        tools.append("case_overview")
    for key, tool in (
        ("var", "list_assigned_variations"),
        ("load", "show_loadings"),
        ("mem", "show_members"),
        ("tob", "show_tobs"),
    ):
        if flags.get(key):
            tools.append(tool)
    return tools


def _case_card(case_ref: str, ov: Dict[str, Any], member_count: Optional[int] = None) -> Dict[str, Any]:
    """Structured case snapshot for the console: key figures up top, the rest as label/value rows."""

    def val(*keys: str) -> Optional[str]:
        for key in keys:
            raw = ov.get(key)
            if raw is None:
                continue
            text = re.sub(r"\s+", " ", str(raw)).strip()
            if text and text != "—":
                return text
        return None

    def when(raw: Optional[str]) -> Optional[str]:
        """ISO timestamps from the portal → 15-Sep-2023 (other formats are left as the portal wrote them)."""
        if raw and re.match(r"^\d{4}-\d{2}-\d{2}(T|\s|$)", raw):
            try:
                return datetime.fromisoformat(raw[:10]).strftime("%d-%b-%Y")
            except ValueError:
                return raw
        return raw

    def money(raw: Optional[str]) -> Optional[str]:
        if raw is None:
            return None
        try:
            if float(str(raw).replace(",", "")) == 0:
                return None  # 0.00 means nothing has been quoted yet
        except ValueError:
            pass
        return raw

    members = ov.get("censusVolume") or member_count
    premium = money(val("totalPremium"))
    currency = val("currencyName")
    target = money(val("targetPremium"))
    highlights = [
        {
            "label": "Premium",
            "value": premium,
            "note": (currency or val("premiumFrequency"))
            if premium
            else ("Not quoted yet" + (f" · target {target}" if target else "")),
        },
        {"label": "Members", "value": str(members) if members else None, "note": None},
        {"label": "Policy start", "value": val("policyStartDate"), "note": None},
        {"label": "Issuance", "value": val("issuanceDate"), "note": None},
    ]
    detail_rows = [
        ("Product", val("productName")),
        ("Network", val("networkName")),
        ("Emirate", val("emirate")),
        ("Broker company", val("brokerCompanyName")),
        ("Broker", val("brokerName")),
        ("Broker email", val("brokerEmail")),
        ("Broker mobile", val("brokerMobile")),
        ("Created", when(val("createdDate"))),
        ("Quotation expiry", when(val("quotationExpiryDate"))),
        ("Premium frequency", val("premiumFrequency")),
        ("Target premium", money(val("targetPremium"))),
        ("Client status", val("clientStatusName")),
        ("Target group", val("targetGroup")),
    ]
    return {
        "ref": case_ref,
        "client": val("clientName"),
        "status": val("status"),
        "highlights": highlights,
        "details": [{"label": label, "value": value} for label, value in detail_rows if value],
    }


def _answer_from_portal_context(
    db: Session,
    case: IntakeCase,
    text: str,
    *,
    flags: Optional[Dict[str, bool]] = None,
    detail_fields: Optional[List[str]] = None,
    slots: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Portal read helper — returns structured UI payload (members/variations/loadings/TOBs/details)."""
    from app.integrations.portal_case_context import format_case_details, normalize_loadings

    # Never answer assign/remove asks with a read-only dump unless LLM already chose a read action
    if flags is None:
        if _is_mutation_ask(text):
            return None
        flags = _wants(text)
    if not any(flags.values()) and not detail_fields:
        return None

    try:
        bundle = _load_portal_bundle_for_ask(db, case, flags) or {}
        db.commit()
    except Exception as exc:
        db.rollback()
        return {
            "text": f"I found {case.case_ref}, but could not load live portal data: {exc}",
            "case_ref": case.case_ref,
            "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
            "meta": {"error": str(exc)},
        }

    members_raw = list(bundle.get("members") or [])
    if not members_raw and flags.get("mem"):
        members_raw = [
            {
                "full_name": m.full_name,
                "relation": m.relation,
                "dob": m.dob,
                "gender": m.gender,
                "nationality": m.nationality,
                "emirate": m.emirate,
                "category": m.category,
            }
            for m in (case.members or [])
        ]
    members = [_serialize_member(m) for m in members_raw]
    tobs = list(bundle.get("tobs") or [])
    variations = list(bundle.get("variations") or [])
    loadings = bundle.get("loadings")
    ov = bundle.get("overview") or {}
    if not loadings:
        loadings = normalize_loadings(ov.get("loadingInfo"))

    parts: List[str] = []
    payload: Dict[str, Any] = {
        "case_ref": case.case_ref,
        "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
        "meta": {"action_id": "portal_context"},
    }
    if flags.get("mem"):
        parts.append(_format_members_summary(members, case.case_ref))
        payload["members"] = members
        payload["member_summary"] = {"total": len(members), "by_relation": _relation_counts(members)}
        payload["actions"].append({"label": "Open members", "to": f"/intake/cases/{case.case_ref}?tab=members"})
    if flags.get("load"):
        parts.append(_format_loadings(loadings, case.case_ref))
        if loadings:
            payload["loadings"] = loadings
        payload["actions"].append({"label": "Open loadings", "to": f"/intake/cases/{case.case_ref}?tab=loadings"})
    if flags.get("var"):
        variations, plan_letter = _filter_variations_for_ask(variations, text, slots)
        parts.append(_format_variations(variations, case.case_ref, plan_category=plan_letter))
        payload["variations"] = variations
        if plan_letter:
            payload.setdefault("meta", {})["plan_category"] = plan_letter
        payload["actions"].append({"label": "Open variations", "to": f"/intake/cases/{case.case_ref}?tab=variations"})
    if flags.get("tob"):
        parts.append(_format_tobs(tobs, case.case_ref))
        payload["tobs"] = tobs
        payload["actions"].append({"label": "Open TOBs", "to": f"/intake/cases/{case.case_ref}?tab=tobs"})

    # Case field asks (policy start, issuance, broker, …) or enriched overview
    # Specific field asks ("policy start date") answer in a sentence; a snapshot ask (overview / status /
    # premium) becomes a structured card. Both can sit next to variations / members / TOBs / loadings.
    want_fields = bool(detail_fields)
    want_snapshot = bool(flags.get("status") or flags.get("details")) and not want_fields
    if want_fields or want_snapshot:
        formatted = format_case_details(
            ov,
            case_ref=case.case_ref,
            fields=list(detail_fields) if detail_fields else None,
        )
        payload["case_details"] = formatted.get("details") or {}
        if want_snapshot:
            card = _case_card(case.case_ref, ov, member_count=len(members_raw) or None)
            payload["case_card"] = card
            who = f" for {card['client']}" if card.get("client") else ""
            state = f" — {card['status']}" if card.get("status") else ""
            parts.insert(0, f"Here is {case.case_ref}{who}{state}.")
        else:
            parts.insert(0, formatted["text"])
        payload["overview"] = {
            k: ov.get(k)
            for k in (
                "clientName",
                "status",
                "policyStartDate",
                "issuanceDate",
                "productName",
                "networkName",
                "emirate",
                "brokerName",
                "brokerCompanyName",
                "totalPremium",
                "censusVolume",
                "quotationExpiryDate",
            )
            if ov.get(k) is not None
        }

    payload["text"] = "\n".join(parts) if parts else f"Loaded {case.case_ref} from Broker Portal."
    payload["meta"].update(
        {
            "members": len(members),
            "tobs": len(tobs),
            "variations": len([r for r in variations if (r.get("kind") or "variation") not in ("base", "total")]),
            "has_loadings": bool(loadings and loadings.get("rows")),
            "detail_fields": detail_fields,
            "tools": _tools_from_flags(flags, want_fields),
        }
    )
    return payload


def _resolve_case(db: Session, case_ref: Optional[str]) -> Optional[IntakeCase]:
    if not case_ref:
        return None
    from app.integrations.portal_case_context import ensure_intake_case

    key = case_ref.strip().upper()
    if key.startswith("CS") and not key.startswith("CS-"):
        key = "CS-" + key[2:]
    case = db.query(IntakeCase).filter(IntakeCase.case_ref == key).first()
    if case is None:
        case = db.query(IntakeCase).filter(IntakeCase.portal_case_id == key).first()
    if case is not None:
        return case
    try:
        return ensure_intake_case(db, key)
    except LookupError:
        return None


def _fetch_offer_letter_for_case(db: Session, case: IntakeCase) -> Dict[str, Any]:
    resolution = resolve_intake_case(db, case.case_ref, fallback=case)
    numeric = resolution.portal_numeric_id
    try:
        if not numeric or not str(numeric).isdigit():
            numeric, _ = resolve_portal_ids(str(resolution.portal_display_id or case.case_ref))
    except PortalActionError as exc:
        return {
            "text": str(exc),
            "case_ref": case.case_ref,
            "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
        }
    out = _fetch_offer_letter_link(case, str(numeric), db)
    db.commit()
    return out


_LATEST_CASE = re.compile(
    r"(?i)\b(latest|most\s+recent|newest|last|top)\s+(one\s+)?case\b"
    r"|\bwhich\s+(is\s+)?(the\s+)?(latest|most\s+recent|newest)\s+(one\s+)?case\b"
)


def _wants_latest_case(text: str) -> bool:
    """'latest / most recent / newest case' — means the top of the Broker Portal Active Cases list."""
    return bool(_LATEST_CASE.search(text or ""))


_PORTAL_CASE_STATUS = {
    "draft": 1,
    "offered": 2,
    "confirmed": 3,
    "lost": 4,
    "emailed": 5,
}


def _list_portal_cases(
    db: Optional[Session] = None,
    *,
    count: int = 5,
    client_name: Optional[str] = None,
    case_number: Optional[str] = None,
    status: Optional[str] = None,
    include_archived: bool = False,
    include_all_versions: bool = False,
) -> Dict[str, Any]:
    """
    List the signed-in user's cases from the Broker Portal Active Cases API (POST /api/case/gets),
    newest first — the exact list and order the portal shows for this login token (a broker only
    receives their own cases; an admin receives all portal cases).
    """
    from app.agents.intake.portal_actions.portal_api import acting_profile
    from app.integrations.portal_case_context import _creator
    from app.integrations.portal_case_sync import _display_id, _filter_payload
    from app.integrations.portal_session import acting_user

    size = max(1, min(int(count or 5), 50))
    payload = _filter_payload(1, size, include_archived=bool(include_archived))
    payload["includeAllVersions"] = bool(include_all_versions)
    if client_name and str(client_name).strip():
        payload["clientName"] = str(client_name).strip()
    if case_number and str(case_number).strip():
        payload["caseNumber"] = str(case_number).strip()
    if status and str(status).strip().lower() in _PORTAL_CASE_STATUS:
        payload["status"] = _PORTAL_CASE_STATUS[str(status).strip().lower()]

    try:
        creator = _creator()
        creator.ensure_auth()
        resp = creator.http.post(
            f"{creator.broker_base}/api/case/gets",
            headers=creator._headers(),
            json=payload,
        )
        body = creator._unwrap(resp, expect_success=True)
        data = body.get("data") if isinstance(body, dict) else body
        raw_items = (data.get("items") or data.get("Items") or []) if isinstance(data, dict) else []
        total = int((data.get("totalRecordCount") or data.get("TotalRecordCount") or 0) if isinstance(data, dict) else 0)
    except PortalPermissionError as exc:
        return {"ok": False, "error": str(exc), "cases": [], "total": 0}
    except Exception as exc:
        log.warning("portal cases lookup failed", exc_info=True)
        msg = str(exc) if "session" in str(exc).lower() or "expired" in str(exc).lower() else (
            "I couldn't reach the Broker Portal Active Cases list just now. Try again in a moment."
        )
        return {"ok": False, "error": msg, "cases": [], "total": 0}

    cases: List[Dict[str, Any]] = []
    for row in raw_items[:size]:
        if not isinstance(row, dict):
            continue
        ref = _display_id(row)
        if not ref:
            continue
        entry: Dict[str, Any] = {
            "case_ref": ref,
            "client": row.get("clientName") or None,
            "status": row.get("displayStatus") or row.get("status") or None,
            "members": row.get("censusVolume"),
            "total_premium": row.get("displayTotalPremium") or row.get("totalPremium") or None,
            "network": row.get("networkName") or None,
            "policy_start_date": str(row.get("policyStartDate") or "")[:10] or None,
            "issuance_date": row.get("displayIssuanceDate") or str(row.get("issuanceDate") or "")[:10] or None,
            "broker": row.get("brokerName") or None,
        }
        if row.get("brokerCompanyName"):
            entry["broker_company"] = row.get("brokerCompanyName")
        cases.append({k: v for k, v in entry.items() if v not in (None, "")})

    user = acting_user()
    prof = acting_profile()
    scope = (
        f"all portal cases (signed in as admin {prof.get('name') or user})"
        if prof.get("is_admin")
        else f"signed-in broker {prof.get('name') or user}" if user else "portal service account"
    )
    out: Dict[str, Any] = {
        "ok": True,
        "scoped_to": scope,
        "total_matching_cases": total,
        "returned": len(cases),
        "cases": cases,
    }
    # Also surface any Max intake submissions from this broker that are still awaiting info before portal creation.
    if db is not None and user and not prof.get("is_admin") and not case_number and not include_archived:
        pending_intake = (
            db.query(IntakeCase)
            .filter(IntakeCase.portal_case_id.is_(None), IntakeCase.broker_email == user.lower())
            .order_by(IntakeCase.id.desc())
            .limit(5)
            .all()
        )
        if pending_intake:
            out["intake_awaiting_portal_creation"] = [
                {"case_ref": c.case_ref, "client": c.client_name, "status": c.status}
                for c in pending_intake
            ]
    return out


def _latest_portal_case_ref() -> Tuple[Optional[str], Optional[str]]:
    """
    (display CS number, error text). The latest case is the first row of Broker Portal's
    Active Cases list — the same order the portal screen shows — not a case remembered in chat.
    """
    res = _list_portal_cases(count=5)
    if not res.get("ok"):
        return None, res.get("error") or "I couldn't reach the Broker Portal Active Cases list just now."
    for row in res.get("cases") or []:
        if row.get("case_ref"):
            return row["case_ref"], None
    return None, "You have no active cases on the Broker Portal right now."


def _answer_undo(
    db: Session,
    *,
    message: str,
    case_ref: Optional[str],
    requested_by: Optional[str],
) -> Dict[str, Any]:
    """'undo that' — reverse the most recent undoable Broker Portal change on the case in view."""
    from app.agents.intake.portal_actions.ledger import undo_last_for_case

    case = _resolve_case(db, case_ref) if case_ref else None
    if case is None:
        return {"text": "Which case should I undo the last change on? Open the case or give me its CS number.", "actions": []}
    try:
        out = undo_last_for_case(db, case, actor=_actor_for_ask(requested_by))
    except PortalActionError as exc:
        return {"text": str(exc), "case_ref": case.case_ref, "actions": [{"label": "Portal actions", "to": f"/intake/cases/{case.case_ref}?tab=runs"}]}
    db.commit()
    actions = [{"label": "Portal actions", "to": f"/intake/cases/{case.case_ref}?tab=runs"}]
    if out.get("outcome") == "undo_pending_approval":
        actions.insert(0, {"label": "Open review queue", "to": "/intake/review"})
    return {
        "text": out.get("text") or "The undo is queued for approval in the review queue.",
        "case_ref": case.case_ref,
        "actions": actions,
        "meta": {"action_id": "undo", "outcome": out.get("outcome"), "run_id": out.get("run_id")},
    }


def answer_ask_max(
    db: Session,
    *,
    message: str,
    case_ref: Optional[str] = None,
    requested_by: Optional[str] = None,
    history: Optional[List[Dict[str, Any]]] = None,
    on_progress: ProgressCb = None,
    file_paths: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Answer an Ask Max question and record it in the case audit trail when a case was involved."""
    # Max AI agent first: the model reads the conversation and picks the portal tools itself.
    # The legacy router below only runs when OpenAI is unreachable (or ASK_MAX_AGENT=0).
    from app.agents.intake.max_agent import AgentUnavailable, agent_enabled, run_agent

    if agent_enabled():
        try:
            result = run_agent(
                db,
                message=message,
                case_ref=case_ref,
                requested_by=requested_by,
                history=history,
                on_progress=on_progress,
                file_paths=file_paths,
            )
        except AgentUnavailable:
            # No keyword guessing in its place: a wrong guess could change the wrong thing.
            log.warning("max agent unavailable", exc_info=True)
            return {
                "text": "I can't reach my AI service right now, so I haven't done anything. Please try again in a "
                        "minute.",
                "actions": [],
                "meta": {"outcome": "unavailable"},
            }
        else:
            try:
                _audit_ask_max(db, message=message, result=result, requested_by=requested_by)
                db.commit()
            except Exception:
                db.rollback()
                log.warning("ask max audit failed", exc_info=True)
            _remember_turn(db, message, result)
            return result

    if (_UNDO_RE.search(message or "") or _PRONOUN_UNDO_RE.match(message or "")) and not _wants_latest_case(message):
        return _answer_undo(db, message=message, case_ref=case_ref, requested_by=requested_by)
    latest: Optional[str] = None
    if _wants_latest_case(message):
        # Ignore the case remembered in this chat / on screen: "latest" is a portal-wide question.
        latest, problem = _latest_portal_case_ref()
        if problem:
            return {"text": problem, "actions": []}
        case_ref, history = latest, None

    result = _answer_ask_max(
        db,
        message=message,
        case_ref=case_ref,
        requested_by=requested_by,
        history=history,
        forced_case_ref=latest,
        on_progress=on_progress,
        file_paths=file_paths,
    )
    if latest:
        result["text"] = f"Latest case on Broker Portal (top of Active Cases).\n{result.get('text') or ''}".rstrip()
    try:
        _audit_ask_max(db, message=message, result=result, requested_by=requested_by)
        db.commit()  # the API route does not commit on success, so persist the audit here
    except Exception:
        db.rollback()
        log.warning("ask max audit failed", exc_info=True)
    _remember_turn(db, message, result)
    return result


def _remember_turn(db: Session, message: str, result: Dict[str, Any]) -> None:
    """Carry this exchange into the signed-in broker's memory for later sessions."""
    from app.agents.intake import ask_memory
    from app.integrations.portal_session import acting_user

    user = acting_user()
    if not user:
        return
    try:
        fold_now = ask_memory.remember_turn(db, user, message, result)
        db.commit()
    except Exception:
        db.rollback()
        log.warning("ask max memory note failed", exc_info=True)
        return
    if fold_now:
        ask_memory.fold_async(user)


def _audit_ask_max(
    db: Session,
    *,
    message: str,
    result: Dict[str, Any],
    requested_by: Optional[str],
) -> None:
    ref = str(result.get("case_ref") or "").strip()
    if not ref:
        return
    case = _resolve_case(db, ref)
    if case is None:
        return
    meta = result.get("meta") or {}
    audit(
        db,
        "ask_max_asked",
        "case",
        case.case_ref,
        case_id=case.id,
        actor=f"user:{requested_by}" if requested_by else "user:ask_max",
        details={
            "message": (message or "").strip()[:300],
            "action_id": meta.get("action_id"),
            "outcome": meta.get("outcome") or ("answered" if meta.get("action_id") else None),
            "reply": str(result.get("text") or "")[:300],
        },
    )


_UNHANDLED_TEXT = (
    "I couldn't answer that from the data I can access, so nothing was changed. I've logged the question for the team to review."
)
_UNAVAILABLE_TEXT = (
    "I can't reach the language service right now, so I couldn't understand that question. Please try again in a moment."
)


def _search_cases_answer(db: Session, slots: Dict[str, Any]) -> Dict[str, Any]:
    """Counts and lists across the synced portal cases. The filters come from the model; the results come from the query."""
    from app.agents.intake.case_search import (
        SearchError,
        format_answer,
        parse_filters,
        refresh_from_live_portal,
        run_search,
        to_payload,
    )

    actions = [{"label": "Browse cases", "to": "/intake/cases"}, {"label": "What needs my attention?", "to": "/intake/review"}]
    try:
        filters = parse_filters(slots)
    except SearchError as exc:
        return {"text": str(exc), "actions": actions[:1], "meta": {"action_id": "search_cases", "outcome": "invalid"}}
    # Prefer a fresh portal page pull when the broker asks for “live” / “current” counts.
    live = bool(slots.get("live") or slots.get("refresh"))
    if live:
        refresh_from_live_portal(db, max_pages=5)
    result = run_search(db, filters)
    return {
        "text": format_answer(result),
        "actions": actions,
        "search": to_payload(result),
        "meta": {"action_id": "search_cases", "outcome": "answered", "count": result.total},
    }


def _change_status_answer(db: Session, case: IntakeCase) -> Dict[str, Any]:
    """
    After Max queued a portal write and the person approved (or asks whether it ran):
    report the review-item outcome and the latest portal run for THIS case — never the
    global intake review queue.
    """
    from app.agents.intake.portal_actions.catalog import get_action
    from app.agents.intake.portal_actions.ledger import verification_sentence
    from app.agents.models import PortalActionRun

    reviews = (
        db.query(ReviewItem)
        .filter(ReviewItem.case_id == case.id, ReviewItem.reason == ReviewReason.PORTAL_ACTION)
        .order_by(ReviewItem.id.desc())
        .limit(5)
        .all()
    )
    runs = (
        db.query(PortalActionRun)
        .filter(PortalActionRun.case_id == case.id)
        .order_by(PortalActionRun.id.desc())
        .limit(5)
        .all()
    )

    lines: List[str] = [f"Status for {case.case_ref}:"]
    open_portal = [r for r in reviews if r.status == ReviewStatus.OPEN]
    if open_portal:
        lines.append(
            f"• Still waiting for approval: {open_portal[0].summary or 'portal change'}."
        )
    elif reviews:
        latest = reviews[0]
        when = latest.resolved_at.strftime("%d %b %Y, %H:%M") + " UTC" if latest.resolved_at else "earlier"
        who = latest.resolved_by or "someone"
        if latest.status == ReviewStatus.APPROVED:
            lines.append(f"• Approval recorded ({who}, {when}).")
        elif latest.status == ReviewStatus.REJECTED:
            lines.append(f"• Rejected by {who} ({when}) — nothing was written to the Broker Portal.")
        else:
            lines.append(f"• Review status: {latest.status}.")

    if runs:
        run = runs[0]
        action = get_action(run.action_id)
        label = action.label if action else (run.action_id or "portal change")
        if run.status == "executed":
            check = verification_sentence(run)
            lines.append(f"• Latest portal write: “{label}” ran successfully.")
            if check:
                lines.append(f"  {check}")
            elif (run.verification or {}).get("verified") is True:
                lines.append("  Read-back confirmed the change on the Broker Portal.")
            elif (run.verification or {}).get("verified") is False:
                lines.append("  The portal accepted the write, but read-back could not confirm it yet.")
        elif run.status == "failed":
            lines.append(f"• Latest portal write: “{label}” failed — {run.error or 'see portal actions on the case'}.")
        elif run.status == "undone":
            lines.append(f"• Latest portal write: “{label}” was later undone.")
        else:
            lines.append(f"• Latest portal write: “{label}” is {run.status}.")
    elif not open_portal:
        lines.append("• No Broker Portal write has been recorded on this case yet.")
        if reviews and reviews[0].status == ReviewStatus.APPROVED:
            lines.append(
                "  The approval is on file, but the write may still be running or may have failed before a run was saved. Open Portal actions on the case to confirm."
            )

    # If the last planned/executed change was about variations, show what is assigned now.
    last_action = None
    if runs:
        last_action = runs[0].action_id
    elif reviews:
        last_action = (reviews[0].payload or {}).get("action_id")
    variations = None
    if last_action in ("assign_variations", "remove_variations", "list_assigned_variations"):
        try:
            from app.agents.intake.portal_actions.handlers import execute_list_assigned_variations
            from app.agents.intake.portal_actions.resolve_case import resolve_intake_case

            resolution = resolve_intake_case(db, case.case_ref, fallback=case)
            numeric = resolution.portal_numeric_id
            if numeric and str(numeric).isdigit():
                listed = execute_list_assigned_variations(str(numeric))
                variations = list(listed.get("variations") or [])
                lines.append(_format_variations(variations, case.case_ref))
        except Exception:
            log.warning("change-status variation list failed for %s", case.case_ref, exc_info=True)

    actions = [
        {"label": "Open case", "to": f"/intake/cases/{case.case_ref}"},
        {"label": "Portal actions", "to": f"/intake/cases/{case.case_ref}?tab=runs"},
    ]
    if open_portal:
        actions.insert(0, {"label": "Open review queue", "to": "/intake/review"})
    out: Dict[str, Any] = {
        "text": "\n".join(lines),
        "case_ref": case.case_ref,
        "actions": actions,
        "meta": {"action_id": "check_portal_change", "outcome": "answered"},
    }
    if variations is not None:
        out["variations"] = variations
        out["actions"].append({"label": "Open variations", "to": f"/intake/cases/{case.case_ref}?tab=variations"})
    if runs:
        out["meta"]["run_id"] = runs[0].id
        out["meta"]["run_status"] = runs[0].status
    return out


def _log_unhandled(db: Session, *, message: str, requested_by: Optional[str], reason: Optional[str]) -> None:
    audit(
        db,
        "ask_max_unhandled",
        "system",
        "ask_max",
        actor=_actor_for_ask(requested_by),
        details={"message": (message or "").strip()[:300], "llm_reason": str(reason or "")[:300]},
    )


def _run_llm_task_plan(
    db: Session,
    *,
    case: IntakeCase,
    tasks: List[Dict[str, Any]],
    text: str,
    raw: str,
    requested_by: Optional[str],
    routed: Dict[str, Any],
    on_progress: ProgressCb = None,
    history: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Execute the LLM's ordered task list piece-by-piece.

    Writes run in sequence (retargeting to a new version id when one is created).
    Reads are folded into one portal-context answer when possible.
    Returns None to fall through to the single-action path when the plan is not multi-step.
    """
    from app.agents.intake.portal_actions.catalog import get_action
    from app.agents.intake.portal_actions.executor import after_portal_action, precheck_action
    from app.agents.intake.portal_actions.handlers import PortalActionError, resolve_portal_ids
    from app.agents.intake.portal_actions.handlers_ext import format_result
    from app.agents.intake.portal_actions.ledger import run_write, verification_sentence

    if len(tasks) < 2:
        return None

    write_tasks: List[Dict[str, Any]] = []
    read_ids: List[str] = []
    file_fetch_tasks: List[Dict[str, Any]] = []
    for t in tasks:
        aid = str(t.get("action_id") or "")
        action = get_action(aid)
        if aid in _FILE_FETCH_ACTIONS or (action is None and aid == "get_offer_letter"):
            file_fetch_tasks.append(t)
            continue
        if action is None and is_virtual_read(aid):
            read_ids.append(aid)
            continue
        if action is None:
            continue
        if action.risk == "read" or is_virtual_read(aid):
            read_ids.append(aid)
        else:
            write_tasks.append(t)

    # File downloads (rate sheet, offer letter, census, …) must each run — never fold into overview.
    if not write_tasks and (file_fetch_tasks or read_ids):
        from app.agents.intake.portal_actions.handlers_ext import format_result
        from app.integrations.portal_case_context import resolve_numeric_id

        replies: List[str] = []
        actions: List[Dict[str, str]] = []
        meta_tasks: List[Dict[str, Any]] = []
        stored = resolve_numeric_id(case)
        try:
            if stored and str(stored).isdigit():
                numeric, display = str(stored), str(case.portal_case_id or case.case_ref)
            else:
                numeric, display = resolve_portal_ids(str(case.portal_case_id or case.case_ref))
        except PortalActionError as exc:
            return {
                "text": str(exc),
                "case_ref": case.case_ref,
                "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
                "meta": {"outcome": "failed", "tasks": [t.get("action_id") for t in tasks]},
            }

        plan_items = list(file_fetch_tasks) + [{"action_id": rid, "slots": {}} for rid in read_ids]
        for i, task in enumerate(plan_items):
            aid = str(task.get("action_id") or "")
            _emit(
                on_progress,
                {
                    "type": "plan_progress",
                    "index": i,
                    "status": "running",
                    "label": f"{_task_stage_label(aid)}…",
                },
            )
            _emit(on_progress, {"type": "status", "text": f"Working: {_task_stage_label(aid)}…"})
            try:
                if aid == "get_offer_letter":
                    offer_out = _fetch_offer_letter_for_case(db, case)
                    replies.append(str(offer_out.get("text") or "Offer letter ready."))
                    for a in offer_out.get("actions") or []:
                        if isinstance(a, dict) and a.get("to") and a not in actions:
                            actions.append(a)
                    meta_tasks.append({"action_id": aid, "outcome": "executed"})
                elif aid in _FILE_FETCH_ACTIONS:
                    result = _run_handler(aid, str(numeric), dict(task.get("slots") or {}))
                    after_portal_action(db, case, aid, str(numeric), result, actor="ask_max")
                    replies.append(format_result(aid, result))
                    for a in _file_fetch_actions_from_result(aid, result if isinstance(result, dict) else {}, case.case_ref):
                        if a not in actions:
                            actions.append(a)
                    meta_tasks.append({"action_id": aid, "outcome": "executed"})
                else:
                    # Card-style read (members / loadings / …) — collect and answer once below.
                    pass
                _emit(on_progress, {"type": "plan_progress", "index": i, "status": "done"})
            except PortalActionError as exc:
                replies.append(str(exc) if isinstance(exc, PortalPermissionError)
                               else f"I could not complete “{_task_stage_label(aid)}”: {exc}")
                meta_tasks.append({"action_id": aid, "outcome": "failed", "error": str(exc)})
                _emit(on_progress, {"type": "plan_progress", "index": i, "status": "failed"})

        if read_ids:
            _emit(on_progress, {"type": "status", "text": "Reading case from Broker Portal…"})
            flags = merge_read_flags(*[flags_for_read_action(a) for a in read_ids], _wants(text))
            card_out = _answer_from_portal_context(db, case, text, flags=flags)
            if card_out and card_out.get("text"):
                replies.append(str(card_out["text"]))
            for a in card_out.get("actions") or [] if card_out else []:
                if isinstance(a, dict) and a.get("to") and a not in actions:
                    actions.append(a)

        actions.append({"label": "Open case", "to": f"/intake/cases/{case.case_ref}"})
        db.commit()
        return {
            "text": "\n\n".join(r for r in replies if r) or "Done.",
            "case_ref": case.case_ref,
            "actions": actions,
            "meta": {
                "action_id": str((file_fetch_tasks[0] if file_fetch_tasks else tasks[0]).get("action_id")),
                "tasks": meta_tasks or [t.get("action_id") for t in tasks],
                "reason": routed.get("reason") or "llm_task_plan",
                "outcome": "executed",
            },
        }

    if not write_tasks:
        return None

    try:
        from app.integrations.portal_case_context import resolve_numeric_id

        slot_ref = str(
            (write_tasks[0].get("slots") or {}).get("case_ref_or_portal_id")
            or case.portal_case_id
            or case.case_ref
            or ""
        )
        stored = resolve_numeric_id(case)
        slot_norm = re.sub(r"\s+", "", slot_ref).upper()
        case_norm = re.sub(r"\s+", "", str(case.case_ref or "")).upper()
        portal_norm = re.sub(r"\s+", "", str(case.portal_case_id or "")).upper()
        # Versioned CS-…-Vn must resolve via portal (B111470 ≠ V3’s numeric id).
        wants_version = bool(re.search(r"(?i)-V\d+$", slot_norm))
        slot_points_elsewhere = bool(
            slot_ref
            and slot_norm not in {case_norm, portal_norm, str(stored or "")}
            and not (slot_ref.isdigit() and slot_ref == str(stored or ""))
        )
        if wants_version or slot_points_elsewhere or not (stored and str(stored).isdigit()):
            numeric, display = resolve_portal_ids(slot_ref or case.case_ref or "")
        else:
            numeric, display = str(stored), str(case.portal_case_id or case.case_ref or slot_ref)
    except PortalActionError as exc:
        return {
            "text": str(exc),
            "case_ref": case.case_ref,
            "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
            "meta": {"outcome": "failed", "tasks": [t.get("action_id") for t in tasks]},
        }

    # Propagate "another version" onto the FIRST write only. Later steps must run in-place on
    # that new draft — otherwise update_loading re-clones and can hang for minutes on Broker Portal.
    force_nv = any(bool((t.get("slots") or {}).get("force_new_version")) for t in write_tasks) or bool(
        re.search(
            r"(?i)\b(another|new|fresh)\s+version\b|\bsave\s+(as\s+)?(a\s+)?new\s+version\b|"
            r"\bcreate\s+(a\s+)?new\s+version\b",
            raw or text or "",
        )
    )
    if write_tasks:
        for t in write_tasks:
            t.setdefault("slots", {})
            for k in ("force_new_version", "save_as_new_version", "new_version"):
                t["slots"].pop(k, None)
        if force_nv:
            write_tasks[0]["slots"]["force_new_version"] = True

    replies: List[str] = []
    meta_tasks: List[Dict[str, Any]] = []
    working_case = case
    working_numeric = str(numeric)
    working_display = str(display)
    version_created_in_plan = False

    for idx, task in enumerate(write_tasks):
        aid = str(task.get("action_id") or "").strip()
        if not aid:
            continue  # cleared after a blocking failure (e.g. TOB upload)
        action = get_action(aid)
        try:
            plan_i = tasks.index(task)
        except ValueError:
            plan_i = idx
        if action is None:
            replies.append(f"Skipped unknown action “{aid}”.")
            _emit(on_progress, {"type": "plan_progress", "index": plan_i, "status": "failed", "label": f"Unknown: {aid}"})
            continue
        _emit(
            on_progress,
            {
                "type": "plan_progress",
                "index": plan_i,
                "status": "running",
                "label": f"{action.label}…",
            },
        )
        _emit(on_progress, {"type": "status", "text": f"Working: {action.label}…"})
        tslots = enrich_action_slots(aid, raw or text or "", dict(task.get("slots") or {}))
        _fill_plan_category_from_context(tslots, raw or text or "", history)
        tslots = enrich_action_slots(aid, raw or text or "", tslots)  # coerce A→1 after ensure
        # Category-scoped variation writes → all members in that category (portal tab behaviour).
        if aid in ("assign_variations", "remove_variations", "add_custom_variation"):
            if tslots.get("plan_category_id") is not None and not tslots.get("member_names"):
                tslots["member_names"] = ["all"]
        tslots["case_ref_or_portal_id"] = working_display
        # Never re-clone after we already created a version in this plan.
        if version_created_in_plan or idx > 0:
            for k in ("force_new_version", "save_as_new_version", "new_version"):
                tslots.pop(k, None)
            if version_created_in_plan:
                tslots["_assume_draft"] = True
        # Slot fill shared with single-path (variation names / loading from wording)
        if aid in ("assign_variations", "remove_variations"):
            if not tslots.get("variation_names"):
                names = _extract_variation_names(text)
                if names:
                    tslots["variation_names"] = names
        if aid == "update_loading":
            # Only the parts the user NAMED; the rest come from the live portal values read below.
            built = _extract_loading_updates(text) or None
            base = _current_loading_percents(working_case) if working_case is not None else {
                "maxMedical": 0.0, "broker": 0.0, "tpa": 0.0, "dic": 0.0,
            }
            # Live overview on a brand-new clone often hangs — only refresh when we did not just clone.
            if not tslots.get("_assume_draft"):
                try:
                    from app.agents.intake.portal_actions.handlers import get_case_overview

                    _emit(on_progress, {"type": "status", "text": f"Reading loadings on {working_display}…"})
                    ov_load = get_case_overview(str(working_numeric), timeout=20.0)
                    info = ov_load.get("loadingInfo") if isinstance(ov_load.get("loadingInfo"), dict) else {}
                    for key in ("maxMedical", "broker", "tpa", "dic"):
                        if info.get(key) is not None and info.get(key) != "":
                            try:
                                base[key] = float(info[key])
                            except (TypeError, ValueError):
                                pass
                except Exception:
                    pass
            loading = tslots.get("loading") if isinstance(tslots.get("loading"), dict) else {}
            if loading and routed.get("_preplanned"):
                built = None  # the agent already read the request; don't let keyword parsing override it
            for key in ("maxMedical", "broker", "tpa", "dic"):
                if loading.get(key) is not None and loading.get(key) != "":
                    try:
                        base[key] = float(loading[key])
                    except (TypeError, ValueError):
                        pass
            if built:
                base.update(built)
            tslots["loading"] = {
                "maxMedical": float(base.get("maxMedical") or 0),
                "broker": float(base.get("broker") or 0),
                "tpa": float(base.get("tpa") or 0),
                "dic": float(base.get("dic") or 0),
            }

        if aid == "confirm_case" and not tslots.get("documents"):
            # Confirming needs the documents: start the document request instead of a bare confirm.
            from app.agents.intake import confirmation as _confirmation

            try:
                redirect = _confirmation.start_from_request(db, working_case)
            except Exception as exc:
                print(f"DEBUG: confirmation redirect failed: {exc}")
                redirect = None
            if redirect:
                replies.append(redirect)
                _emit(on_progress, {"type": "plan_progress", "index": plan_i, "status": "done", "label": "Confirmation documents requested"})
                continue

        settings_cfg = _action_config(db, aid)
        mode = str(settings_cfg.get("mode") or "require_approval")
        if mode == "off":
            replies.append(f"“{action.label}” is turned off in Agent settings — skipped.")
            _emit(on_progress, {"type": "plan_progress", "index": plan_i, "status": "failed", "label": f"{action.label} (off)"})
            continue

        # Skip expensive precheck overview when we already know this is the fresh draft.
        precheck = None
        if not tslots.get("_assume_draft"):
            _emit(on_progress, {"type": "status", "text": f"Checking {working_display} on Broker Portal…"})
            precheck = precheck_action(
                aid, working_numeric, force_new_version=bool(tslots.get("force_new_version"))
            )
        if precheck and precheck.get("mode") == "blocked":
            replies.append(str(precheck.get("reason") or f"Cannot run {action.label}."))
            _emit(on_progress, {"type": "plan_progress", "index": plan_i, "status": "failed", "label": action.label})
            continue

        if mode != "auto" and action.risk != "read":
            # Queue each write for approval but still surface the full plan.
            from app.agents.intake.portal_actions.ledger import preview_lines
            from app.agents.intake.portal_actions.slots import summarize_planned_call

            plan_summary = summarize_planned_call(
                aid, tslots, {"display_id": working_display, "numeric_id": working_numeric}
            )
            preview = preview_lines(aid, working_numeric, tslots)
            if preview:
                plan_summary = f"{plan_summary} — " + "; ".join(preview)
            if precheck and precheck.get("mode") == "new_version":
                plan_summary = f"{precheck.get('note') or ''} {plan_summary}".strip()
            db.add(
                ReviewItem(
                    case_id=working_case.id,
                    message_id=None,
                    reason=ReviewReason.PORTAL_ACTION,
                    summary=plan_summary[:2000],
                    payload={
                        "action_id": aid,
                        "slots": tslots,
                        "portal_numeric_id": working_numeric,
                        "portal_display_id": working_display,
                        "intake_case_id": working_case.id,
                        "plan_summary": plan_summary,
                        "preview": preview,
                        "via": "ask_max",
                        "requested_by": requested_by,
                        "dry_run": True,
                        "task_index": idx,
                        "task_plan": [x.get("action_id") for x in write_tasks],
                    },
                    status=ReviewStatus.OPEN,
                )
            )
            replies.append(f"Queued for approval: {plan_summary}")
            meta_tasks.append({"action_id": aid, "outcome": "queued"})
            _emit(on_progress, {"type": "plan_progress", "index": plan_i, "status": "done", "label": f"Queued: {action.label}"})
            continue

        try:
            result, run = run_write(
                db,
                action_id=aid,
                numeric_id=working_numeric,
                display=working_display,
                slots=tslots,
                case=working_case,
                actor=_actor_for_ask(requested_by),
                channel="ask_max",
                summary=f"{action.label} on {working_display}",
            )
        except PortalActionError as exc:
            ask_industry = _industry_clarify(db, working_case, aid, tslots, exc)
            if ask_industry:
                _emit(on_progress, {"type": "plan_progress", "index": plan_i, "status": "failed", "label": f"{action.label} (needs industry)"})
                if replies:
                    ask_industry["text"] = "\n\n".join(replies + [ask_industry["text"]])
                return ask_industry
            replies.append(f"I could not complete “{action.label}”: {exc}")
            meta_tasks.append({"action_id": aid, "outcome": "failed", "error": str(exc)})
            _emit(on_progress, {"type": "plan_progress", "index": plan_i, "status": "failed", "label": action.label})
            # TOB upload failed → stop follow-on remap so we don't claim the case was updated.
            if aid == "upload_case_tobs":
                for j in range(idx + 1, len(write_tasks)):
                    skip = write_tasks[j]
                    skip_aid = str(skip.get("action_id") or "")
                    if skip_aid not in ("remap_tob", "save_tob", "edit_tob_nl", "patch_tob_text"):
                        continue
                    try:
                        skip_i = tasks.index(skip)
                    except ValueError:
                        skip_i = j
                    skip_label = _task_stage_label(skip_aid)
                    replies.append(f"Skipped “{skip_label}” because the TOB was not uploaded.")
                    meta_tasks.append({"action_id": skip_aid, "outcome": "skipped"})
                    _emit(
                        on_progress,
                        {"type": "plan_progress", "index": skip_i, "status": "failed", "label": f"Skipped: {skip_label}"},
                    )
                    skip["action_id"] = ""  # drop from remaining loop work
            continue

        reply = format_result(aid, result)
        if reply == "Done.":
            reply = f"Done — {action.label} on {working_display}."
        check = verification_sentence(run)
        if check:
            reply = f"{reply}\n{check}"
        replies.append(reply)
        meta_tasks.append({"action_id": aid, "outcome": "executed", "run_id": getattr(run, "id", None)})
        _emit(on_progress, {"type": "plan_progress", "index": plan_i, "status": "done", "label": action.label})

        # Retarget subsequent tasks onto a newly created version.
        nv = result.get("new_version") if isinstance(result, dict) else None
        edit_target = result.get("edit_target") if isinstance(result, dict) else None
        if isinstance(nv, dict) and nv.get("case_id"):
            working_numeric = str(nv["case_id"])
            working_display = str(nv.get("display_id") or working_numeric)
            version_created_in_plan = True
            _emit(
                on_progress,
                {
                    "type": "status",
                    "text": f"New version {working_display} ready — continuing next steps…",
                },
            )
        elif isinstance(edit_target, dict) and edit_target.get("case_id"):
            working_numeric = str(edit_target["case_id"])
            working_display = str(edit_target.get("display_id") or working_numeric)

        # Skip ensure_intake_case portal search mid-plan (Active Cases often lags after clone and can hang).
        if version_created_in_plan and isinstance(nv, dict):
            try:
                from app.agents.audit import audit as _audit

                _audit(
                    db,
                    "case_version_created",
                    "case",
                    working_display,
                    case_id=working_case.id if working_case else None,
                    actor="ask_max",
                    details={"action_id": aid, **nv},
                )
            except Exception:
                pass
        else:
            working_case = after_portal_action(
                db, working_case, aid, working_numeric, result, actor="ask_max"
            ) or working_case

    # Append any requested reads after writes
    if read_ids:
        _emit(on_progress, {"type": "status", "text": "Reading case from Broker Portal…"})
        for rid in read_ids:
            try:
                ri = next(i for i, t in enumerate(tasks) if str(t.get("action_id")) == rid)
            except StopIteration:
                ri = len(write_tasks)
            _emit(
                on_progress,
                {
                    "type": "plan_progress",
                    "index": ri,
                    "status": "running",
                    "label": f"{_task_stage_label(rid)}…",
                },
            )
        flags = merge_read_flags(*[flags_for_read_action(a) for a in read_ids], _wants(text))
        read_out = _answer_from_portal_context(db, working_case, text, flags=flags)
        if read_out and read_out.get("text"):
            replies.append(str(read_out["text"]))
        for rid in read_ids:
            try:
                ri = next(i for i, t in enumerate(tasks) if str(t.get("action_id")) == rid)
            except StopIteration:
                continue
            _emit(on_progress, {"type": "plan_progress", "index": ri, "status": "done"})

    _emit(on_progress, {"type": "status", "text": "Composing answer…"})
    db.commit()
    body = "\n\n".join(r for r in replies if r)
    return {
        "text": body or "I planned the steps but had nothing to report.",
        "case_ref": working_case.case_ref,
        "actions": [
            {"label": "Open case", "to": f"/intake/cases/{working_case.case_ref}"},
            {"label": "Review queue", "to": "/intake/review"},
            {"label": "Portal actions", "to": f"/intake/cases/{working_case.case_ref}?tab=runs"},
        ],
        "meta": {
            "action_id": write_tasks[0]["action_id"],
            "tasks": meta_tasks,
            "task_plan": [t.get("action_id") for t in tasks],
            "reason": routed.get("reason") or "llm_task_plan",
            "outcome": "multi_task",
            "portal_display_id": working_display,
        },
    }


def _queue_loading_write(
    db: Session,
    *,
    case: IntakeCase,
    numeric: str,
    display: str,
    loading: Dict[str, float],
    requested_by: Optional[str],
) -> str:
    """Send a companion loading change to the review queue. Returns the plan summary shown to the user."""
    from app.agents.intake.portal_actions.ledger import preview_lines
    from app.agents.intake.portal_actions.slots import summarize_planned_call

    load_slots = {
        "loading": loading,
        "case_ref_or_portal_id": display,
    }
    plan_summary = summarize_planned_call(
        "update_loading", load_slots, {"display_id": display, "numeric_id": numeric}
    )
    preview = preview_lines("update_loading", str(numeric), load_slots)
    if preview:
        plan_summary = f"{plan_summary} — " + "; ".join(preview)
    db.add(
        ReviewItem(
            case_id=case.id,
            message_id=None,
            reason=ReviewReason.PORTAL_ACTION,
            summary=plan_summary[:2000],
            payload={
                "action_id": "update_loading",
                "slots": load_slots,
                "portal_numeric_id": str(numeric),
                "portal_display_id": display,
                "intake_case_id": case.id,
                "plan_summary": plan_summary,
                "preview": preview,
                "via": "ask_max",
                "requested_by": requested_by,
                "dry_run": True,
                "companion_of": "variation_write",
            },
            status=ReviewStatus.OPEN,
        )
    )
    return plan_summary


def _looks_like_tob_path(path: str) -> bool:
    name = (path or "").replace("\\", "/").split("/")[-1].lower()
    if re.search(r"\btob\b|table.?of.?benefit|benefit.?schedul", name):
        return True
    if re.search(r"census|member", name):
        return False  # a census / member list is never a TOB
    return name.endswith((".pdf", ".png", ".jpg", ".jpeg", ".webp", ".xlsx", ".xls"))


def _looks_like_census_path(path: str) -> bool:
    name = (path or "").replace("\\", "/").split("/")[-1].lower()
    return bool(re.search(r"census|member", name)) or name.endswith((".xlsx", ".xls", ".csv"))


def _answer_ask_max(
    db: Session,
    *,
    message: str,
    case_ref: Optional[str] = None,
    requested_by: Optional[str] = None,
    history: Optional[List[Dict[str, Any]]] = None,
    forced_case_ref: Optional[str] = None,
    on_progress: ProgressCb = None,
    file_paths: Optional[List[str]] = None,
    preplanned: Optional[List[Dict[str, Any]]] = None,
    channel: str = "ask_max",
) -> Dict[str, Any]:
    """
    preplanned: tasks already chosen by the tool-calling agent (max_agent.py). When given, the
    LLM router, sticky pending action and follow-up replay are skipped; `message` is the agent's
    one-step instruction, so wording helpers only see that step.
    """

    def enrich_action_slots(aid: Optional[str], txt: str, sl: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        # The agent (OpenAI) fills every value itself; keyword parsers never touch its slots.
        if preplanned:
            return dict(sl or {})
        # Legacy keyword parsers fill gaps; they never overwrite what the agent understood (names, text, lists).
        base = dict(sl or {})
        out = _enrich_slots_from_text(aid, txt, base)
        if preplanned:
            for k in _AGENT_OWNED_SLOTS:
                if base.get(k) not in (None, "", [], {}):
                    out[k] = base[k]
        return out

    raw = (message or "").strip()
    staged_paths = [str(p).strip() for p in (file_paths or []) if str(p).strip()]
    if not raw and staged_paths:
        raw = "Use the attached file(s) on this case."
    if not raw:
        return {"text": "Ask me about a case — for example “list variations on CS-…”.", "actions": []}
    if preplanned:
        text, follow_ref = raw, None
    else:
        text, follow_ref = _merge_follow_up(raw, history)
    hinted = follow_ref or extract_case_ref(text) or (case_ref or "").strip() or None
    case = _resolve_case(db, hinted)

    # "I approved it — check status" must report THIS case's portal write, not the global review queue.
    if case is not None and not preplanned and _wants_change_status(raw):
        return _change_status_answer(db, case)

    # Every question: LLM plans ALL tasks first → then execute piece by piece.
    # Heuristics are FALLBACK only when the LLM is down or returns an empty plan — never override a valid plan.
    heuristic = None if preplanned else _heuristic_action(text)
    if preplanned:
        # The agent already decided what to do from the whole conversation — run exactly that.
        pending = None
        merged: Dict[str, Any] = {}
        for t in preplanned:
            merged.update({k: v for k, v in (t.get("slots") or {}).items() if v not in (None, "", [])})
        routed = {
            "_preplanned": True,
            "action_id": preplanned[0]["action_id"],
            "tasks": [dict(t) for t in preplanned],
            "slots": merged,
            "confidence": 1.0,
            "reason": "agent_tool_call",
        }
    else:
        _emit(on_progress, {"type": "status", "text": "Understanding your question…"})
        pending = _drop_sticky_pending(case, raw)
        prior_ask = _prior_user_intent(history)
        prior_h = _heuristic_action(prior_ask) if prior_ask else None
        if prior_h and heuristic and _is_clear_topic_switch(raw, prior_h):
            pending = None
        routed = understand_ask_max(
            text,
            pending=pending,
            known_case_ref=case.case_ref if case else hinted,
            known_portal_id=str(case.portal_case_id) if case and case.portal_case_id else None,
            max_chars=4000,
            history=history,
        )
    if routed.get("action_id") == "undo_last_change":
        return _answer_undo(db, message=raw, case_ref=(case.case_ref if case else hinted), requested_by=requested_by)
    # Resume the action the portal blocked for a missing industry ("airlines" / "set industry to airlines").
    if pending and (pending.get("slots") or {}).get("_awaiting") == "industry":
        industry = _industry_from_reply(raw, routed)
        if industry:
            pend_id = str(pending["action_id"])
            pend_slots = {k: v for k, v in (pending.get("slots") or {}).items() if k != "_awaiting"}
            if pend_id == "update_case":
                cf = dict(pend_slots.get("case_fields") or {})
                cf["industry"] = industry
                pend_slots["case_fields"] = cf
            else:
                pend_slots["industry"] = industry
            routed = {
                **routed,
                "action_id": pend_id,
                "slots": pend_slots,
                "tasks": [{"action_id": pend_id, "slots": pend_slots}],
                "reason": "pending_industry_fill",
            }
    llm_action = routed.get("action_id")
    llm_tasks = [t for t in (routed.get("tasks") or []) if isinstance(t, dict) and t.get("action_id")]
    unavailable = str(routed.get("reason") or "").startswith("understand_unavailable")
    action_id = None if unavailable else llm_action
    # Slot-only replies (“category A”, “all members”) must resume the pending write — never ask “what action?”.
    if (
        pending
        and pending.get("action_id")
        and (_is_category_only_reply(raw) or _is_members_only_reply(raw))
    ):
        from app.agents.intake.portal_actions.slots import merge_slots

        pend_id = str(pending["action_id"])
        pend_slots = dict(pending.get("slots") or {})
        if _is_category_only_reply(raw):
            cid = _parse_plan_category_id(raw)
            if cid is not None:
                pend_slots["plan_category_id"] = cid
        if _is_members_only_reply(raw):
            pend_slots["member_names"] = ["all"]
        action_id = pend_id
        llm_tasks = [{"action_id": pend_id, "slots": merge_slots(pend_slots, routed.get("slots") or {})}]
        routed = {**routed, "action_id": pend_id, "slots": llm_tasks[0]["slots"], "tasks": llm_tasks, "reason": "pending_slot_fill"}
    # Fallback only — do not replace a successful LLM task plan with a single heuristic action.
    if not action_id and not llm_tasks:
        action_id = heuristic
        if not action_id and not unavailable:
            detail_guess = _guess_detail_fields(text)
            flags_guess = _wants(text)
            if detail_guess:
                action_id = "show_case_details"
            elif flags_guess.get("load"):
                action_id = "show_loadings"
            elif flags_guess.get("var"):
                action_id = "list_assigned_variations"
            elif flags_guess.get("mem"):
                action_id = "show_members"
            elif flags_guess.get("tob"):
                action_id = "show_tobs"
            elif flags_guess.get("status"):
                action_id = "case_overview"
            elif _wants_offer_letter(text) and not _wants_send_offer_letter(text):
                action_id = "get_offer_letter"
    if action_id and not llm_tasks:
        llm_tasks = [{"action_id": action_id, "slots": dict(routed.get("slots") or {})}]
    if llm_tasks and not action_id:
        action_id = str(llm_tasks[0]["action_id"])

    # The agent already chose the action: just hand it the attached file(s), never re-route by file type.
    if staged_paths and preplanned:
        census_like = [p for p in staged_paths if _looks_like_census_path(p) and str(p).lower().endswith((".xlsx", ".xls", ".csv"))]
        from pathlib import Path as _P

        by_name = {_P(str(p)).name.lower(): p for p in staged_paths}
        for t in llm_tasks:
            ts = t.setdefault("slots", {})
            aid = str(t.get("action_id") or "")
            # The model only sees file NAMES: map any name it passed back to the real staged path.
            for fk in ("file_path", "census_file_path"):
                v = ts.get(fk)
                if isinstance(v, str) and v and not _P(v).is_file():
                    real = by_name.get(_P(v).name.lower())
                    if real:
                        ts[fk] = real
                    else:
                        ts.pop(fk, None)
            if isinstance(ts.get("file_paths"), list):
                fixed = [p if _P(str(p)).is_file() else by_name.get(_P(str(p)).name.lower()) for p in ts["file_paths"]]
                ts["file_paths"] = [p for p in fixed if p] or None
                if not ts["file_paths"]:
                    ts.pop("file_paths")
            if aid in ("renewal", "reupload_census", "update_census") and census_like:
                ts.setdefault("census_file_path", census_like[0])
            elif aid in ("upload_claim_report", "upload_claim_run_off", "upload_case_tobs", "upload_other_tobs",
                         "upload_case_note_attachment", "add_case_document") and not (ts.get("file_path") or ts.get("file_paths")):
                if len(staged_paths) == 1:
                    ts["file_path"] = staged_paths[0]
                else:
                    ts["file_paths"] = list(staged_paths)
        if llm_tasks:
            routed["slots"] = {**(routed.get("slots") or {}), **{
                k: v for k, v in llm_tasks[0]["slots"].items() if k in ("census_file_path", "file_path", "file_paths")
            }}
    # Attached Ask Max files (staged on disk) — prefer upload / remap on the open case over “new case”.
    if staged_paths and not preplanned:
        tob_paths = [p for p in staged_paths if _looks_like_tob_path(p)]
        census_paths = [p for p in staged_paths if _looks_like_census_path(p)]
        wants_tob_update = bool(
            re.search(
                r"(?i)\b(upload|attach|update|replace|remap|re-?analy[sz]e|add)\b.{0,40}\btob\b|"
                r"\btob\b.{0,40}\b(upload|attach|update|replace|remap)\b|"
                r"\btable of benefits?\b",
                raw or text or "",
            )
        )
        wants_new_case = bool(re.search(r"(?i)\b(new case|create (a )?case|start (a )?case)\b", raw or text or ""))
        # TOB attached + known case → upload/remap on that case (never force “new case”).
        if tob_paths and not wants_new_case:
            if case or hinted:
                action_id = "upload_case_tobs"
                base_slots = dict((llm_tasks[0].get("slots") if llm_tasks else {}) or {})
                remap_slots = dict(base_slots)
                # upload_case_tobs already binds Current TOB — remap must not upload again
                # (duplicate upload shows the same PDF twice under Current TOBs A + B).
                remap_slots["skip_tob_upload"] = True
                remap_slots["tob_already_uploaded"] = True
                llm_tasks = [
                    {"action_id": "upload_case_tobs", "slots": base_slots},
                    {"action_id": "remap_tob", "slots": remap_slots},
                ]
            elif wants_tob_update or not action_id or action_id in ("chat", "show_tobs", "list_case_tobs"):
                return {
                    "text": (
                        "I’ve got your TOB file. Which case should I update? Include a CS number "
                        "(for example CS-111226-B111470-V1), open the case first, or say “start a new case” "
                        "if this is a brand-new quote."
                    ),
                    "actions": [{"label": "Browse cases", "to": "/intake/cases"}],
                    "meta": {"outcome": "clarify", "awaiting_case": True, "files": [p.split('/')[-1].split('\\')[-1] for p in tob_paths]},
                }
        elif census_paths and not wants_new_case and (case or hinted) and (
            not action_id or action_id in ("chat", "show_members") or re.search(r"(?i)\bcensus\b", raw or text or "")
        ):
            action_id = "reupload_census"
            llm_tasks = [{"action_id": "reupload_census", "slots": {"census_file_path": census_paths[0]}}]

    # Surface the LLM plan to the UI as soon as we know the stages.
    plan_stages = _plan_stages_payload(llm_tasks) if llm_tasks else []
    if plan_stages:
        _emit(
            on_progress,
            {
                "type": "plan",
                "stages": plan_stages,
                "active": 0,
                "text": (
                    f"Plan: {len(plan_stages)} step{'s' if len(plan_stages) != 1 else ''}"
                    if len(plan_stages) > 1
                    else f"Plan: {plan_stages[0]['label']}"
                ),
            },
        )
        _emit(
            on_progress,
            {
                "type": "status",
                "text": (
                    f"Planned {len(plan_stages)} steps — starting…"
                    if len(plan_stages) > 1
                    else f"Working: {plan_stages[0]['label']}…"
                ),
            },
        )

    slots = dict(routed.get("slots") or {})
    if forced_case_ref:
        # "latest case" is resolved from the portal list; never let the LLM pick a different case number
        slots["case_ref_or_portal_id"] = forced_case_ref
    if hinted and not slots.get("case_ref_or_portal_id"):
        slots["case_ref_or_portal_id"] = hinted
    if case and not slots.get("case_ref_or_portal_id"):
        slots["case_ref_or_portal_id"] = case.case_ref
    if staged_paths:
        slots["file_paths"] = staged_paths
        slots["file_path"] = staged_paths[0]
        if action_id == "reupload_census" and not slots.get("census_file_path"):
            slots["census_file_path"] = next((p for p in staged_paths if _looks_like_census_path(p)), staged_paths[0])
        for t in llm_tasks:
            t.setdefault("slots", {})
            t["slots"].setdefault("file_paths", staged_paths)
            t["slots"].setdefault("file_path", staged_paths[0])
            if str(t.get("action_id")) == "reupload_census" and not t["slots"].get("census_file_path"):
                t["slots"]["census_file_path"] = slots.get("census_file_path")
    if action_id == "show_case_details" and not slots.get("detail_fields") and not preplanned:
        guessed = _guess_detail_fields(text)
        if guessed:
            slots["detail_fields"] = guessed
    if action_id == "get_case_activity" and not preplanned:
        # Fill topic/query from wording when the model omitted them (common on follow-ups).
        filt = _extract_activity_filter(raw) or _extract_activity_filter(text)
        if filt.get("activity_topic") and not slots.get("activity_topic"):
            slots["activity_topic"] = filt["activity_topic"]
        if filt.get("activity_query") and not slots.get("activity_query") and not slots.get("activity_topic"):
            slots["activity_query"] = filt["activity_query"]
    if action_id == "edit_tob_nl" and not slots.get("tob_instruction"):
        # Use the broker's full ask as the edit instruction when the model omitted the slot.
        slots["tob_instruction"] = (raw or text or "").strip()[:2000]
    if action_id == "edit_tob_nl" and slots.get("plan_category_id") in (None, "") and not preplanned:
        # Default to category A when the broker didn't name one (most individual cases).
        m_cat = re.search(r"\bcategor(?:y|ies)\s*([abc]|\d+)\b", (raw or text or ""), re.I)
        slots["plan_category_id"] = m_cat.group(1).upper() if m_cat else 1
    # Fill plain-English slots (USD, hot, 10% discount, BOR on, …) before any clarify loop.
    slots = enrich_action_slots(action_id, raw or text or "", slots)
    for t in llm_tasks:
        t.setdefault("slots", {})
        t["slots"] = enrich_action_slots(str(t.get("action_id") or ""), raw or text or "", t["slots"])

    # Compound downloads: "rate sheet and offer letter" must keep both tasks.
    # (Skipped when the agent already chose the actions: it reads the whole request itself.)
    if not preplanned and (llm_tasks or action_id in _FILE_FETCH_ACTIONS or _wants_offer_letter(raw or text or "") or _wants_detail_rate_sheet(
        raw or text or ""
    )):
        seed = llm_tasks or ([{"action_id": action_id, "slots": dict(slots)}] if action_id else [])
        expanded = _expand_file_fetch_tasks(raw or text or "", seed)
        if len(expanded) > len(seed) or (len(expanded) > 1 and len(llm_tasks) <= 1):
            llm_tasks = expanded
            action_id = str(llm_tasks[0].get("action_id") or action_id)
            plan_stages = _plan_stages_payload(llm_tasks)
            if plan_stages:
                _emit(
                    on_progress,
                    {
                        "type": "plan",
                        "stages": plan_stages,
                        "active": 0,
                        "text": f"Plan: {len(plan_stages)} downloads",
                    },
                )

    # Resolve case from LLM slot if we still don't have one
    if case is None and slots.get("case_ref_or_portal_id"):
        case = _resolve_case(db, str(slots["case_ref_or_portal_id"]))

    # Portfolio questions and conversation do not need a case: the numbers come from the search, the words from the model.
    if action_id == "search_cases":
        return _search_cases_answer(db, slots)
    if action_id == "chat":
        if routed.get("reply"):
            return {"text": routed["reply"], "actions": [], "meta": {"action_id": "chat", "outcome": "answered"}}
        _log_unhandled(db, message=raw, requested_by=requested_by, reason=routed.get("reason"))
        return {"text": _UNHANDLED_TEXT, "actions": [], "meta": {"action_id": "chat", "outcome": "unhandled"}}
    if action_id == "bulk_portal_action":
        from app.agents.intake.portal_actions.handlers_parity import run_bulk_cases
        from app.agents.intake.portal_actions.slots import extract_case_mentions

        refs = slots.get("case_refs") or extract_case_mentions(raw)
        if isinstance(refs, str):
            refs = [refs]
        bulk_id = str(slots.get("bulk_action_id") or slots.get("action") or "").strip()
        if not refs or not bulk_id:
            return {
                "text": "For a bulk change, give me the CS numbers and which action (for example update_loading).",
                "actions": [],
                "meta": {"action_id": "bulk_portal_action", "outcome": "clarify"},
            }
        out = run_bulk_cases(
            db,
            action_id=bulk_id,
            case_refs=list(refs),
            slots=slots,
            actor=_actor_for_ask(requested_by),
            channel="ask_max",
        )
        db.commit()
        return {
            "text": out.get("summary") or "Bulk run finished.",
            "actions": [{"label": "Browse cases", "to": "/intake/cases"}],
            "meta": {"action_id": "bulk_portal_action", "outcome": "executed", "results": out.get("results")},
        }

    needs_case = bool(action_id) and action_id not in {None}
    if action_id == "check_portal_change" and case is not None:
        return _change_status_answer(db, case)
    if needs_case and case is None:
        return {
            "text": routed.get("clarifying_question")
            or "Which case should I use? Include a CS number (for example CS-080926-R109750-V3), or open the case first and ask again.",
            "actions": [{"label": "Browse cases", "to": "/intake/cases"}],
            "meta": {
                "awaiting_case": True,
                "prior_intent": _prior_user_intent(history) or text,
                "action_id": action_id,
                "outcome": "clarify",  # nothing ran: must not be remembered as a done change
            },
        }

    # If the LLM listed only a variation write but the wording also asks for loadings / new version,
    # append those as extra tasks so nothing in the command is dropped.
    if case is not None and llm_tasks and not preplanned:
        aids = {str(t.get("action_id")) for t in llm_tasks}
        if aids & {"assign_variations", "remove_variations"} and "update_loading" not in aids:
            built_load = _build_loading_slot(text, case)
            if built_load:
                llm_tasks.append(
                    {
                        "action_id": "update_loading",
                        "slots": {
                            "case_ref_or_portal_id": slots.get("case_ref_or_portal_id"),
                            "loading": built_load,
                        },
                    }
                )
        if re.search(
            r"(?i)\b(another|new|fresh)\s+version\b|\bsave\s+(as\s+)?(a\s+)?new\s+version\b|"
            r"\bcreate\s+(a\s+)?new\s+version\b",
            raw or text or "",
        ):
            llm_tasks[0].setdefault("slots", {})["force_new_version"] = True
        for t in llm_tasks:
            t.setdefault("slots", {})
            if not t["slots"].get("case_ref_or_portal_id") and slots.get("case_ref_or_portal_id"):
                t["slots"]["case_ref_or_portal_id"] = slots["case_ref_or_portal_id"]
            if str(t.get("action_id")) == "change_currency" and slots.get("currency_id"):
                t["slots"].setdefault("currency_id", slots["currency_id"])

    # Multi-task LLM plan: run every write/read the model listed — nothing skipped.
    if case is not None and len(llm_tasks) > 1:
        plan_out = _run_llm_task_plan(
            db,
            case=case,
            tasks=llm_tasks,
            text=text,
            raw=raw,
            requested_by=requested_by,
            routed=routed,
            on_progress=on_progress,
            history=history,
        )
        if plan_out is not None:
            return plan_out

    # Single-task path — still mark plan progress so the loader advances.
    if plan_stages:
        _emit(
            on_progress,
            {
                "type": "plan_progress",
                "index": 0,
                "status": "running",
                "label": f"{plan_stages[0]['label']}…",
            },
        )

    # Offer letter view (never send unless action is send_offer_letter)
    # When the agent chose send_offer_letter (it showed the offer preview and the user confirmed), that is the
    # action: never downgrade it to "fetch the existing letter" because the reply lacked the word "send".
    if action_id == "get_offer_letter" or (
        action_id == "send_offer_letter" and not preplanned and not slots.get("offer_options")
        and _wants_offer_letter(text) and not _wants_send_offer_letter(text)
    ):
        return _fetch_offer_letter_for_case(db, case)  # type: ignore[arg-type]

    # What the broker's forwarded conversation / ID documents told us (local case data, no portal call)
    if action_id == "show_thread_context" and case is not None:
        from app.agents.intake.case_story import build_case_story

        story = build_case_story(case.case_ref, case.client_name, case.details or {}, len(case.members or []))
        return {
            "text": story
            or f"{case.case_ref} didn't come from a forwarded email thread and has no passport / Emirates ID documents on file yet.",
            "case_ref": case.case_ref,
            "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
            "meta": {"action_id": action_id, "reason": routed.get("reason")},
        }

    # Structured portal reads (cards in UI) + specific case field answers
    if is_virtual_read(action_id):
        read_flags = flags_for_read_action(action_id)
        if not any(read_flags.values()) and not preplanned:
            read_flags = _wants(text)
        elif not preplanned and not _is_mutation_ask(text):
            # One message can ask for several things ("the case, its premium and its variations"):
            # answer every read the LLM listed, plus anything the wording clearly asks for.
            extra_flags = [flags_for_read_action(a) for a in (routed.get("extra_actions") or [])]
            read_flags = merge_read_flags(read_flags, *extra_flags, _wants(text))
        detail_fields = slots.get("detail_fields") if isinstance(slots.get("detail_fields"), list) else None
        # Fill category from wording before the portal-context short-circuit (otherwise Cat A returns all cats).
        if not preplanned:
            _ensure_plan_category_slot(slots, text)
        slots = enrich_action_slots(action_id, raw or text or "", slots)
        out = _answer_from_portal_context(
            db,
            case,  # type: ignore[arg-type]
            "" if preplanned else text,
            flags=read_flags,
            detail_fields=detail_fields,
            slots=slots,
        )
        if out:
            out.setdefault("meta", {})["action_id"] = action_id
            out["meta"]["reason"] = routed.get("reason")
            return out

    # Slot fill for writes — prefer LLM; regex only fills empty gaps
    if action_id in ("assign_variations", "remove_variations"):
        llm_names = slots.get("variation_names")
        if not preplanned and (not isinstance(llm_names, list) or not [n for n in llm_names if str(n).strip()]):
            names = _extract_variation_names(text)
            if names:
                slots["variation_names"] = names
        if slots.get("variation_names"):
            slots.pop("custom_variation", None)
    if action_id == "update_loading":
        loading = slots.get("loading") if isinstance(slots.get("loading"), dict) else None
        built = None if preplanned else (_extract_loading_updates(text) or None)  # only the parts the user named
        base = _live_loading_base(case)
        if loading:
            for key in ("maxMedical", "broker", "tpa", "dic"):
                if loading.get(key) is not None and loading.get(key) != "":
                    try:
                        base[key] = float(loading[key])
                    except (TypeError, ValueError):
                        pass
        if built and not (preplanned and loading):  # the agent's own reading wins over the keyword parser
            base.update(built)
        slots["loading"] = {
            "maxMedical": float(base.get("maxMedical") or 0),
            "broker": float(base.get("broker") or 0),
            "tpa": float(base.get("tpa") or 0),
            "dic": float(base.get("dic") or 0),
        }

    # Same message can ask for a variation write AND a loading change. The model picks one action;
    # pick up the loading change from the wording so it is not silently dropped.
    companion_loading: Optional[Dict[str, float]] = None
    if action_id in ("assign_variations", "remove_variations") and not preplanned:  # agent calls update_loading itself
        companion_loading = _build_loading_slot(text, case)
    # Explicit "save as another / new version" → clone before applying (even if still Draft).
    # The agent passes force_new_version itself; wording never clones a case behind its back.
    if not preplanned and re.search(
        r"(?i)\b(another|new|fresh)\s+version\b|\bsave\s+(as\s+)?(a\s+)?new\s+version\b|"
        r"\bcreate\s+(a\s+)?new\s+version\b|\bregenerate\b|\bclone\b.{0,20}\b(case|version)\b",
        text or "",
    ):
        slots["force_new_version"] = True

    if not action_id:
        if case is not None and _is_case_number_reply(raw):
            prior = _prior_user_intent(history)
            probe = f"{prior} case status overview" if prior else "case status overview members"
            fast = _answer_from_portal_context(
                db, case, probe, flags={"var": False, "load": False, "mem": True, "tob": False, "status": True}
            )
            if fast:
                return fast
        actions = [
            {"label": "Browse cases", "to": "/intake/cases"},
            {"label": "What needs my attention?", "to": "/intake/review"},
        ]
        meta = {"reason": routed.get("reason"), "confidence": routed.get("confidence")}
        if routed.get("clarifying_question"):
            return {"text": routed["clarifying_question"], "actions": actions, "meta": {**meta, "outcome": "clarify"}}
        if unavailable:
            return {"text": _UNAVAILABLE_TEXT, "actions": actions, "meta": {**meta, "outcome": "unavailable"}}
        _log_unhandled(db, message=raw, requested_by=requested_by, reason=routed.get("reason"))
        return {"text": _UNHANDLED_TEXT, "actions": actions, "meta": {**meta, "outcome": "unhandled"}}

    action = get_action(action_id)
    if action is None:
        return {"text": f"I don't know how to run “{action_id}”.", "actions": []}

    # Ensure we have a case shell for writes / pending
    if case is None and slots.get("case_ref_or_portal_id"):
        case = _resolve_case(db, str(slots["case_ref_or_portal_id"]))
    if case is None:
        return {
            "text": clarifying_prompt(action, ["case_ref_or_portal_id"], slots),
            "actions": [{"label": "Browse cases", "to": "/intake/cases"}],
            "meta": {"awaiting_case": True, "prior_intent": text, "action_id": action_id},
        }

    if action_id == "confirm_case" and not slots.get("documents"):
        # Confirming needs the documents: start the document request instead of a bare confirm.
        from app.agents.intake import confirmation as _confirmation

        try:
            redirect = _confirmation.start_from_request(db, case)
        except Exception as exc:
            print(f"DEBUG: confirmation redirect failed: {exc}")
            redirect = None
        if redirect:
            return {
                "text": redirect,
                "case_ref": case.case_ref,
                "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
                "meta": {"action_id": action_id, "outcome": "confirmation_documents"},
            }

    settings_cfg = _action_config(db, action_id)
    mode = str(settings_cfg.get("mode") or "require_approval")
    allow_key = "allow_email" if channel == "email" else "allow_ask_max"
    if mode == "off" or not settings_cfg.get(allow_key, True):
        return {
            "text": f"“{action.label}” is turned off for Ask Max in agent settings.",
            "actions": [{"label": "Agent settings", "to": "/intake/settings"}],
            "case_ref": case.case_ref,
        }

    # Actions that need the census file: use the latest uploaded census already in this case's Documents.
    if action_id == "renewal":
        # Refuse early (before asking for dates / census) when the portal would not allow a renewal at all.
        try:
            from app.integrations.portal_case_context import resolve_numeric_id as _rn

            _nid = _rn(case) or resolve_portal_ids(str(case.portal_case_id or case.case_ref))[0]
            _pre = precheck_action("renewal", str(_nid))
        except Exception:
            _pre = None
        if _pre and _pre.get("mode") == "blocked":
            return {
                "text": _pre["reason"],
                "case_ref": case.case_ref,
                "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
                "meta": {"action_id": action_id, "outcome": "refused", "status": _pre.get("status_name")},
            }

    if action_id in ("renewal", "reupload_census", "update_census") and not slots.get("census_file_path"):
        from pathlib import Path

        latest_census = None
        for att in sorted(case.attachments or [], key=lambda a: a.id or 0, reverse=True):
            if att.doc_type == "census" and att.storage_path and Path(att.storage_path).is_file() \
                    and not str(att.extraction_status or "").startswith("generated"):
                latest_census = att
                break
        attached_now = [p for p in (slots.get("file_paths") or []) if _looks_like_census_path(str(p))]
        portal_census = None
        if action_id == "renewal" and not attached_now and latest_census is None:
            # Not in Max's documents: the portal may still hold the case's census.
            try:
                from app.agents.intake.portal_actions.handlers_parity import portal_census_info
                from app.integrations.portal_case_context import resolve_numeric_id as _rn2

                _cnid = _rn2(case) or resolve_portal_ids(str(case.portal_case_id or case.case_ref))[0]
                portal_census = portal_census_info(str(_cnid))
            except Exception:
                portal_census = None
        if attached_now:
            slots["census_file_path"] = attached_now[0]
        elif action_id == "renewal" and (
            not slots.get("use_existing_census") or (latest_census is None and portal_census is None)
        ):
            # A renewal needs the RENEWAL census: never reuse the census already on the case without asking.
            if latest_census is not None:
                q = (
                    f"For the renewal I need the renewal census. This case already has “{latest_census.filename}”"
                    f"{(' (added ' + latest_census.created_at.strftime('%d %b %Y') + ')') if getattr(latest_census, 'created_at', None) else ''}. "
                    "Should I use that one, or will you attach the renewal census?"
                )
            elif portal_census is not None:
                q = (
                    f"For the renewal I need the renewal census. The portal has “{portal_census['fileName']}” on this "
                    "case. Should I use that one, or will you attach the renewal census?"
                )
            else:
                q = "For the renewal I need the renewal census Excel. There is none on this case, so please attach it here (or email it to me) and I'll carry on."
            slots.pop("use_existing_census", None)
            _save_ask_pending(case, action_id, slots)
            db.commit()
            return {
                "text": q,
                "case_ref": case.case_ref,
                "actions": [{"label": "Open case documents", "to": f"/intake/cases/{case.case_ref}?tab=documents"}],
                "meta": {"action_id": action_id, "outcome": "clarify", "awaiting_slots": True, "missing": ["census_file"]},
            }
        elif latest_census is not None:
            slots["census_file_path"] = latest_census.storage_path
        elif portal_census is not None:
            from app.agents.intake.portal_actions.handlers_parity import download_portal_census

            got = download_portal_census(str(_cnid))
            if not got:
                return {
                    "text": f"I couldn't download “{portal_census['fileName']}” from the portal. Please attach the renewal census and I'll carry on.",
                    "case_ref": case.case_ref,
                    "actions": [],
                    "meta": {"action_id": action_id, "outcome": "clarify", "awaiting_slots": True, "missing": ["census_file"]},
                }
            slots["census_file_path"] = got

    _FILE_UPLOAD_ACTIONS = frozenset({
        "upload_claim_report", "upload_claim_run_off", "upload_case_tobs", "upload_other_tobs",
        "upload_case_note_attachment", "add_case_document",
    })
    if action_id in _FILE_UPLOAD_ACTIONS and not slots.get("file_path") and not slots.get("file_paths"):
        from pathlib import Path

        paths: list = []
        for att in sorted(case.attachments or [], key=lambda a: a.id or 0, reverse=True):
            if not att.storage_path or not Path(att.storage_path).is_file():
                continue
            ext = Path(att.storage_path).suffix.lower()
            if ext not in (".pdf", ".xlsx", ".xls", ".doc", ".docx"):
                continue
            paths.append(att.storage_path)
            if action_id in ("upload_case_note_attachment", "add_case_document"):
                break
        if len(paths) == 1:
            slots["file_path"] = paths[0]
        elif paths:
            slots["file_paths"] = paths

    if action_id == "update_case" and not preplanned:
        _ensure_update_case_fields(slots, text)
    if not preplanned:
        _ensure_plan_category_slot(slots, text)
    # Second pass after category / case-field helpers — never ask for what the user already said.
    slots = enrich_action_slots(action_id, raw or text or "", slots)
    if action_id == "add_custom_variation":
        if not preplanned:
            _ensure_custom_variation_slot(slots, text)
        from app.agents.intake.portal_actions.handlers import custom_variation_missing

        cv_gaps = custom_variation_missing(slots.get("custom_variation"))
        if cv_gaps:
            # One question at a time: the user answers it, then Max asks for the next missing detail.
            if cv_gaps[0].startswith("“"):
                q = cv_gaps[0] + "."  # their answer was not usable: say why and ask again
            else:
                q = f"What is {cv_gaps[0]}?" if not cv_gaps[0].startswith("whether") else f"Tell me {cv_gaps[0]}."
            _save_ask_pending(case, action_id, slots)
            db.commit()
            return {
                "text": q,
                "case_ref": case.case_ref,
                "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
                "meta": {"action_id": action_id, "missing": cv_gaps, "outcome": "clarify", "awaiting_slots": True},
            }

    # Conversational continuity: “this category” / last cat A/B/C from chat history.
    if not preplanned:
        _fill_plan_category_from_context(slots, raw or text or "", history)

    # An answer of the wrong kind ("xyz" for a premium, "next month" for a date) is asked for again.
    from app.agents.intake.portal_actions.value_checks import check_slots, drop_slot

    bad = check_slots(slots)
    if bad:
        bad_path, why = bad[0]
        drop_slot(slots, bad_path)
        _save_ask_pending(case, action_id, slots)
        db.commit()
        return {
            "text": why,
            "case_ref": case.case_ref,
            "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
            "meta": {"action_id": action_id, "missing": [bad_path], "outcome": "clarify", "awaiting_slots": True},
        }

    missing = missing_required(action, slots)
    if missing:
        _save_ask_pending(case, action_id, slots)
        db.commit()
        return {
            "text": clarifying_prompt(action, missing, slots),
            "case_ref": case.case_ref,
            "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
            "meta": {"action_id": action_id, "missing": missing, "outcome": "clarify", "awaiting_slots": True},
        }

    resolution = resolve_intake_case(db, str(slots.get("case_ref_or_portal_id") or case.case_ref), fallback=case)
    from app.integrations.portal_case_context import resolve_numeric_id

    numeric = resolution.portal_numeric_id or resolve_numeric_id(case)
    display = resolution.portal_display_id or case.portal_case_id or case.case_ref
    try:
        if not numeric or not str(numeric).isdigit():
            numeric, display = resolve_portal_ids(str(display or case.case_ref))
        elif display and not str(display).isdigit() and "CS" in str(display).upper():
            # Keep stored numeric; refresh display from portal when possible (non-fatal).
            try:
                _n, disp = resolve_portal_ids(str(numeric))
                numeric = _n or numeric
                display = disp or display
            except PortalActionError:
                pass
    except PortalActionError as exc:
        return {"text": str(exc), "case_ref": case.case_ref, "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}]}

    clarify = _clarify_category_and_members(
        action_id, slots, "" if preplanned else text, str(numeric), None if preplanned else history
    )
    if clarify:
        _save_ask_pending(case, action_id, slots)
        db.commit()
        return {
            "text": clarify,
            "case_ref": case.case_ref,
            "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
            "meta": {"action_id": action_id, "outcome": "clarify", "awaiting_slots": True},
        }

    # Draft-only edits (variations / loading): refuse early, or flag that a new version will be made.
    precheck = (
        precheck_action(
            action_id,
            str(numeric),
            force_new_version=bool(slots.get("force_new_version")),
        )
        if action.risk != "read"
        else None
    )
    if precheck and precheck.get("mode") == "blocked":
        return {
            "text": precheck["reason"],
            "case_ref": case.case_ref,
            "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
            "meta": {"action_id": action_id, "outcome": "refused", "status": precheck.get("status_name")},
        }
    redirect_note = ""
    if precheck and precheck.get("redirect"):
        # The family already has an open Draft version: work there instead of cloning yet another version.
        moved = precheck["redirect"]
        numeric, display = moved["case_id"], moved["display_id"]
        slots["case_ref_or_portal_id"] = display
        redirect_note = precheck.get("note") or ""
        try:
            from app.integrations.portal_case_context import ensure_intake_case

            case = ensure_intake_case(db, str(display)) or case
        except Exception:
            pass

    # Read actions → run immediately in Ask Max
    if action.risk == "read" or mode == "auto":
        from app.agents.intake.portal_actions.ledger import run_write, verification_sentence

        run = None
        try:
            if action.risk == "read":
                result = _run_handler(action_id, str(numeric), slots)
            else:
                # Auto writes run without a confirmation step (settings rule) but are ledgered and read back.
                result, run = run_write(
                    db,
                    action_id=action_id,
                    numeric_id=str(numeric),
                    display=display,
                    slots=slots,
                    case=case,
                    actor=_actor_for_ask(requested_by),
                    channel=channel,
                    summary=f"{action.label} on {display}",
                )
        except PortalActionError as exc:
            ask_industry = _industry_clarify(db, case, action_id, slots, exc)
            if ask_industry:
                return ask_industry
            text = f"I could not complete “{action.label}”: {exc}"
            if redirect_note:
                text = f"{redirect_note}\n{text}"
            actions = [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}]
            if companion_loading:
                load_plan = _queue_loading_write(
                    db,
                    case=case,
                    numeric=str(numeric),
                    display=str(display),
                    loading=companion_loading,
                    requested_by=requested_by,
                )
                db.commit()
                text += (
                    f"\nI still prepared the loading change for approval ({load_plan}). "
                    "Approve it in the review queue."
                )
                actions.insert(0, {"label": "Open review queue", "to": "/intake/review"})
            return {"text": text, "case_ref": case.case_ref, "actions": actions, "meta": {"action_id": action_id, "outcome": "failed"}}
        from app.agents.intake.portal_actions.handlers_ext import format_result

        reply = format_result(action_id, result)
        if reply == "Done." and action.risk != "read":
            reply = f"Done — {action.label} on {display}."
        check = verification_sentence(run)
        if check:
            reply = f"{reply}\n{check}"
        # Companion loading after a successful auto variation write
        if companion_loading and action.risk != "read":
            try:
                load_result, load_run = run_write(
                    db,
                    action_id="update_loading",
                    numeric_id=str(numeric),
                    display=display,
                    slots={"loading": companion_loading, "case_ref_or_portal_id": display},
                    case=case,
                    actor=_actor_for_ask(requested_by),
                    channel=channel,
                    summary=f"Update loadings % on {display}",
                )
                load_reply = format_result("update_loading", load_result)
                if load_reply == "Done.":
                    load_reply = f"Done — Update loadings % on {display}."
                load_check = verification_sentence(load_run)
                reply = f"{reply}\n{load_reply}" + (f"\n{load_check}" if load_check else "")
            except PortalPermissionError as exc:
                reply = f"{reply}\n{exc}"
            except PortalActionError as exc:
                load_plan = _queue_loading_write(
                    db,
                    case=case,
                    numeric=str(numeric),
                    display=str(display),
                    loading=companion_loading,
                    requested_by=requested_by,
                )
                reply = (
                    f"{reply}\nI could not apply the loading change automatically ({exc}). "
                    f"I sent it for approval instead ({load_plan})."
                )
        effective = after_portal_action(db, case, action_id, str(numeric), result, actor="ask_max") or case
        _clear_ask_pending(case)
        out: Dict[str, Any] = {
            "text": reply,
            "case_ref": case.case_ref,
            "actions": [{"label": "Open case", "to": f"/intake/cases/{case.case_ref}"}],
            "meta": {"action_id": action_id},
        }
        if run is not None:
            out["meta"]["run_id"] = run.id
            out["meta"]["verified"] = (run.verification or {}).get("verified")
            if run.undo:
                out["meta"]["undoable"] = True
                out["text"] += f"\nYou can ask me to undo this ({(run.undo or {}).get('label')})."
            out["actions"].append({"label": "Portal actions", "to": f"/intake/cases/{case.case_ref}?tab=runs"})
        file_info = result.get("file") if isinstance(result, dict) else None
        if file_info:
            out["actions"] = [
                {"label": f"Open {file_info.get('filename')}", "to": file_info.get("url")},
                {"label": "Open in Documents", "to": f"/intake/cases/{case.case_ref}?tab=documents"},
                *out["actions"],
            ]
            out["meta"]["file"] = {"filename": file_info.get("filename"), "url": file_info.get("url")}
        note = version_sentence(result)
        if note:
            nv = result["new_version"]
            out["text"] = f"{reply} {note}"
            out["case_ref"] = effective.case_ref
            out["new_version"] = nv
            out["actions"] = [
                {"label": f"Open {nv.get('display_id')}", "to": f"/intake/cases/{effective.case_ref}"},
                {"label": f"Open {nv.get('from_display_id')}", "to": f"/intake/cases/{case.case_ref}"},
            ]
            out["meta"]["new_version"] = nv
        if action_id == "list_assigned_variations":
            vars_ = list(result.get("variations") or [])
            vars_, plan_letter = _filter_variations_for_ask(vars_, "" if preplanned else text, slots)
            out["text"] = _format_variations(vars_, display or case.case_ref, plan_category=plan_letter)
            out["variations"] = vars_
            if plan_letter:
                out.setdefault("meta", {})["plan_category"] = plan_letter
            out["actions"].append({"label": "Open variations", "to": f"/intake/cases/{case.case_ref}?tab=variations"})
        if action_id == "send_offer_letter":
            gen = (result.get("generated") or {}) if isinstance(result, dict) else {}
            data = gen.get("data") if isinstance(gen, dict) else {}
            if not isinstance(data, dict):
                data = gen if isinstance(gen, dict) else {}
            file_url = (
                (data or {}).get("fileUrl")
                or (data or {}).get("FileUrl")
                or (data or {}).get("url")
                or ""
            )
            opts = (result.get("options") if isinstance(result, dict) else None) or {}
            out["text"] = (
                f"Offer generated for {display}. The portal is building the offer letter and emailing it"
                + (" (not to the broker, as you chose)" if opts.get("do_not_email_broker") else "")
                + "; it can take several minutes. The case is now locked for changes, and the letter will be in "
                "the case's Documents tab."
            )
            if file_url:
                out["actions"] = [
                    {"label": "Open offer letter PDF", "to": str(file_url)},
                    {"label": "Open in Documents", "to": f"/intake/cases/{case.case_ref}?tab=documents"},
                    {"label": "Open case", "to": f"/intake/cases/{case.case_ref}"},
                ]
                out["offer_letter"] = {"file_url": file_url}
        if action_id == "clone_version" and isinstance(result, dict):
            # The conversation moves to the new version: the next change is meant for it, not the old one.
            try:
                from app.agents.intake.portal_actions.handlers import _new_case_id
                from app.integrations.portal_case_context import ensure_intake_case

                new_nid, new_disp = resolve_portal_ids(str(_new_case_id(result)))
                new_case = ensure_intake_case(db, str(new_disp))
                out["text"] = (
                    f"Created new version {new_disp} from {display}. {new_disp} is a Draft, so it can be edited; "
                    f"{display} is now Emailed and archived. I'll make your next changes on {new_disp}."
                )
                out["case_ref"] = new_case.case_ref
                out["actions"] = [{"label": f"Open {new_disp}", "to": f"/intake/cases/{new_case.case_ref}"}]
                out["meta"]["new_version"] = {"case_id": new_nid, "display_id": new_disp, "from_display_id": display}
            except Exception:
                log.debug("clone_version: could not follow the new version", exc_info=True)
        if redirect_note:
            out["text"] = f"{redirect_note}\n{out['text']}"
            out["case_ref"] = case.case_ref
        db.commit()
        return out

    # Writes → review queue (no email)
    from app.agents.intake.portal_actions.slots import summarize_planned_call

    plan_summary = summarize_planned_call(action_id, slots, {"display_id": display, "numeric_id": numeric})
    if precheck and precheck.get("mode") == "new_version":
        plan_summary = f"{plan_summary} — {precheck['note']}"
    elif redirect_note:
        plan_summary = f"{plan_summary} — {redirect_note}"
    from app.agents.intake.portal_actions.ledger import preview_lines

    preview = preview_lines(action_id, str(numeric), slots)
    if preview:
        plan_summary = f"{plan_summary} — " + "; ".join(preview)
    db.add(
        ReviewItem(
            case_id=case.id,
            message_id=None,
            reason=ReviewReason.PORTAL_ACTION,
            summary=plan_summary[:2000],
            payload={
                "action_id": action_id,
                "slots": slots,
                "portal_numeric_id": str(numeric),
                "portal_display_id": display,
                "intake_case_id": case.id,
                "plan_summary": plan_summary,
                "preview": preview,
                "via": "ask_max",
                "requested_by": requested_by,
                "dry_run": True,
            },
            status=ReviewStatus.OPEN,
        )
    )
    companion_note = ""
    if companion_loading:
        load_plan = _queue_loading_write(
            db,
            case=case,
            numeric=str(numeric),
            display=str(display),
            loading=companion_loading,
            requested_by=requested_by,
        )
        companion_note = f" I also prepared the loading change ({load_plan})."
    _clear_ask_pending(case)
    db.commit()
    return {
        "text": (
            f"I've prepared “{action.label}” for {display} and sent it for approval ({plan_summary})."
            f"{companion_note} Approve in the review queue to run on the Broker Portal."
        ),
        "case_ref": case.case_ref,
        "actions": [
            {"label": "Open review queue", "to": "/intake/review"},
            {"label": "Open case", "to": f"/intake/cases/{case.case_ref}"},
        ],
        "meta": {"action_id": action_id, "outcome": "pending_approval"},
    }
