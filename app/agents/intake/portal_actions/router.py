"""LLM intent router: map email/Ask Max text → portal action + raw slots."""
from __future__ import annotations

from typing import Any, Dict, Optional

from app.agents.intake.portal_actions.catalog import ACTIONS, routable_action_ids
from app.agents.intake.portal_actions.slots import merge_slots, slots_from_text_hints


def _system_prompt() -> str:
    lines = []
    for aid in routable_action_ids():
        a = ACTIONS[aid]
        lines.append(f"- {a.id}: {a.label} — {a.description}")
    catalog = "\n".join(lines)
    return f"""You route Broker Portal operations for MaxHealth's intake agent.
Return JSON only:
{{
  "action_id": string|null,
  "confidence": number,
  "slots": {{
    "case_ref_or_portal_id": string|null,
    "variation_names": string[]|null,
    "member_names": string[]|null,
    "plan_category_id": number|null,
    "email_for_wish": boolean|null,
    "status": string|number|null,
    "lost_reason": string|null,
    "currency_id": number|null,
    "bor_enabled": boolean|null,
    "loading": object|null,
    "product_id": number|null,
    "case_fields": object|null,
    "case_first_version_id": number|null,
    "case_second_version_id": number|null,
    "custom_variation": object|null,
    "members": array|null,
    "member": object|null,
    "discount": number|object|null,
    "raise": number|object|null,
    "note_text": string|null,
    "remarks": string|null,
    "tpa": string|null,
    "send_email": boolean|null,
    "policy_start_date": string|null,
    "claim_info": object|null,
    "is_send_to_broker": boolean|null,
    "is_rate_sheet_view": boolean|null,
    "plan_id": number|null,
    "note_id": number|null,
    "broker_name": string|null,
    "agent_name": string|null,
    "matching_premium": number|null,
    "plan_assignments": array|null,
    "activity_topic": string|null,
    "activity_query": string|null,
    "is_renewal": boolean|null,
    "uw_reference": string|null,
    "document_id": number|null,
    "tob_payload": object|string|null,
    "file_path": string|null,
    "file_paths": string[]|null,
    "view_type": string|null,
    "compliance_preview_members": array|null,
    "document_title": string|null,
    "document_category_id": number|null,
    "member_responses": array|null,
    "matching_plans": array|null
  }},
  "clarifying_question": string|null,
  "reason": string
}}

Allowed action_id values (or null):
{catalog}

Rules:
- Never invent a case number, variation name, member name, or IDs. Use null and clarifying_question when missing.
- confidence < 0.6 → prefer action_id null or ask via clarifying_question.
- Do not choose create_case / attach_maf / merge_duplicate_census (intake pipeline owns those).
- Prefer the most specific write action matching the user request.
- variation_names = benefit labels only (e.g. "Alternative Medicine", "Maternity"). Never filler like "from this case", "this case", "it".
- "remove alternative medicine variation from this case" → remove_variations, variation_names=["Alternative Medicine"].
- "add Maternity variation" / "assign dental" → assign_variations with those names.
- "set broker loading to 20%" → update_loading with loading.broker=20.
- "show/list loadings" or "show variations" are reads — use list_assigned_variations for assigned ones; list_plan_variations for the full catalog; for loadings prefer action_id null.
- Browse catalog / "what variations can I add" → list_plan_variations. Confirm MAF → confirm_maf. Send MAF link → send_maf_link.
- Create task → create_portal_task. Re-analyze TOB → remap_tob.
- Edit TOB content in natural language (“set dental to AED 3000”, “rewrite maternity clause”) → edit_tob_nl.
- Exact find/replace only → patch_tob_text.
- Compare V1 vs V2 → compare_versions. Bulk change on many CS numbers → bulk_portal_action.
- "give me / show / get offer letter" → get_offer_letter. Only "send/email offer letter" → send_offer_letter.
- "document types/categories" → list_document_types; "all UW / underwriting queue" → list_all_underwriting;
  "list TOBs on case" → list_case_tobs; "TOB benefits cache" → get_tob_benefits_cache / save_tob_benefits_cache;
  "member plan benefits" → get_member_plan_benefits.
- Compliance: "check / show compliance issues / minimum premium / DOH min" → get_compliance_issues.
  "fix it / fix compliance / raise to DOH minimum / clear compliance" → fix_compliance
  (NEVER map fix-language to get_compliance_issues — that only re-checks).
- "offer readiness / can I generate offer / why can't I generate offer" → get_offer_readiness.
- "case activity / history / who changed" → get_case_activity (set activity_topic when filtered, e.g. compliance).
- Anything the Broker Portal case screen can do is available: notes (add_case_note / list_case_notes / delete_case_note),
  activity (get_case_activity), versions (get_case_versions), census / rate sheets (get_census / get_rate_sheet /
  get_detail_rate_sheet), confirm (confirm_case), lost (mark_as_lost; lost_reason = the note), members
  (add_member / update_member / delete_members: member = (name, dob DD/MM/YYYY, gender, relation, marital_status,
  nationality, emirate, salary); for update_member use member.match_name for who and the other keys for new values),
  discount / raise (discount / raise as a number, plan_category_id if named), broker assignment (assign_broker_agent).
- Edits to a case that is already Emailed or Confirmed are applied on a NEW VERSION automatically — just pick the action.
- TOB editor: "load/edit TOB for category B" → edit_tob; "save TOB with …" → save_tob (tob_payload.content).
- UW: "UW detail for UW-123" → get_underwriting_detail; "download UW doc 5" → download_underwriting_document;
  "respond to UW …" → respond_underwriting (remarks + member_responses).
- Uploads: claim report / run-off / TOB PDFs → upload_claim_report / upload_claim_run_off / upload_case_tobs /
  upload_other_tobs (file_path from attachment). Note attachment → upload_case_note_attachment or add_case_note with file.
- Documents library: list_case_documents / add_case_document / archive_case_document.
- list_payments, get_members_by_category (view_type), list_product_change_plans, calculate_matching_premium.
"""


def route_intent(
    text: str,
    *,
    pending: Optional[Dict[str, Any]] = None,
    known_case_ref: Optional[str] = None,
    known_portal_id: Optional[str] = None,
    max_chars: int = 8000,
) -> Dict[str, Any]:
    from app.agents.llm import complete_json, truncate

    hints = slots_from_text_hints(text, (pending or {}).get("slots") if pending else None)
    if known_portal_id and not hints.get("case_ref_or_portal_id"):
        hints["case_ref_or_portal_id"] = known_portal_id
    elif known_case_ref and not hints.get("case_ref_or_portal_id"):
        hints["case_ref_or_portal_id"] = known_case_ref

    allowed = set(routable_action_ids())
    if pending and pending.get("action_id"):
        user = (
            f"Pending action: {pending.get('action_id')}\n"
            f"Already known slots: {pending.get('slots') or {}}\n"
            f"Hint slots from text: {hints}\n"
            f"Latest message:\n{truncate(text, max_chars)}\n"
            "Fill any missing slots from the latest message. Keep the same action_id unless the user clearly cancelled."
        )
    else:
        user = f"Hint slots from text: {hints}\nMessage:\n{truncate(text, max_chars)}"

    try:
        data = complete_json(_system_prompt(), user, temperature=0.0)
    except Exception as exc:
        print(f"DEBUG: portal action router unavailable: {exc}")
        return {
            "action_id": pending.get("action_id") if pending else None,
            "confidence": 0.0,
            "slots": hints,
            "clarifying_question": None,
            "reason": f"router_unavailable:{exc}",
        }

    action_id = data.get("action_id")
    if action_id not in allowed:
        action_id = None
    # Topic switch drops sticky pending (same rules as Ask Max).
    switched = False
    try:
        from app.agents.intake.ask_max import _is_clear_topic_switch

        if pending and pending.get("action_id") and _is_clear_topic_switch(text, str(pending.get("action_id"))):
            switched = True
            pending = None
    except Exception:
        switched = False

    if (
        pending
        and pending.get("action_id")
        and action_id is None
        and "cancel" not in (text or "").lower()
        and not switched
    ):
        action_id = pending["action_id"] if pending["action_id"] in allowed else None

    # Same sticky overrides as Ask Max — "fix it" must not stay on check-compliance / readiness.
    try:
        from app.agents.intake.ask_max import _heuristic_action, _is_clear_topic_switch, _topic_of_action

        heuristic = _heuristic_action(text)
    except Exception:
        heuristic = None
        _is_clear_topic_switch = None  # type: ignore
        _topic_of_action = None  # type: ignore
    _HEURISTIC_OVERRIDE = {
        "fix_compliance",
        "get_compliance_issues",
        "get_offer_readiness",
        "get_case_activity",
        "get_case_versions",
        "get_tob",
        "get_offer_letter",
        "apply_female_premium_floor",
        "show_members",
        "show_loadings",
        "list_case_notes",
        "list_payments",
        "list_case_documents",
        "list_underwriting",
        "get_underwriting_summary",
        "list_assigned_variations",
        "update_loading",
    }
    _WEAK_PRIOR = {
        None,
        "get_offer_letter",
        "send_offer_letter",
        "case_overview",
        "show_case_details",
        "case_status",
        "get_case_activity",
        "get_compliance_issues",
        "get_offer_readiness",
        "apply_raise",
    }
    if heuristic in allowed:
        if heuristic in _HEURISTIC_OVERRIDE and (
            heuristic == "fix_compliance" or action_id in _WEAK_PRIOR
        ):
            action_id = heuristic
        elif _topic_of_action and _is_clear_topic_switch and (
            action_id is None
            or (
                _topic_of_action(heuristic)
                and _topic_of_action(action_id)
                and _topic_of_action(heuristic) != _topic_of_action(action_id)
            )
            or _is_clear_topic_switch(text, action_id)
        ):
            action_id = heuristic

    slots = merge_slots(hints, data.get("slots") or {})
    if pending and not switched and not (
        heuristic == "fix_compliance"
        and pending.get("action_id") in ("get_compliance_issues", "get_offer_readiness", None)
    ):
        slots = merge_slots(pending.get("slots") or {}, slots)

    conf = data.get("confidence")
    if conf is None:
        conf = 0.95 if heuristic and action_id == heuristic else 0.0
    return {
        "action_id": action_id,
        "confidence": float(conf),
        "slots": slots,
        "clarifying_question": data.get("clarifying_question"),
        "reason": data.get("reason")
        or (f"heuristic:{heuristic}" if heuristic and action_id == heuristic else ""),
    }
