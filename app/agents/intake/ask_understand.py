"""
Ask Max NL understanding — LLM first for every question.

The model interprets the user's ask into action_id + slots; Ask Max then
calls the matching portal tool or read helper. Heuristics only fill gaps
when the LLM is unavailable.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Set

from app.agents.intake.portal_actions.catalog import ACTIONS, routable_action_ids
from app.agents.intake.portal_actions.slots import merge_slots, slots_from_text_hints
from app.integrations.portal_case_context import CASE_DETAIL_CATALOG


# Every portal action in the catalog is reachable from Ask Max (writes still go through the
# per-action mode: auto / require approval / off, and the Draft-only new-version rule).
_CATALOG_ACTIONS = set(routable_action_ids())

# Ask Max–only read intents (answered from portal context / offer letter helper)
_VIRTUAL_READS = {
    "search_cases",  # portfolio questions: count / list cases by status, broker or client (case_search.py)
    "check_portal_change",  # “did my change apply?” — ledger / verification status
    "chat",  # greetings, thanks, small talk, "what can you do" (reply written by the model, no data)
    "show_loadings",
    "show_members",
    "show_tobs",
    "get_offer_letter",
    "case_overview",
    "show_case_details",
    "show_thread_context",
}

# Ask Max–only non-read intents handled outside the portal catalog.
_VIRTUAL_ACTIONS = {
    "undo_last_change",  # reverse the most recent Broker Portal write made by Max on this case
}

_ALLOWED: Set[str] = _CATALOG_ACTIONS | _VIRTUAL_READS | _VIRTUAL_ACTIONS

# Reads that can be combined in one answer ("the case, its premium and its variations")
_COMBINABLE_READS = {
    "case_overview",
    "case_status",
    "get_quotation_summary",
    "show_case_details",
    "list_assigned_variations",
    "list_plan_variations",
    "show_loadings",
    "show_members",
    "show_tobs",
}

_BAD_VAR_NAMES = {
    "from this case",
    "this case",
    "that case",
    "the case",
    "it",
    "variation",
    "variations",
}

_DETAIL_FIELD_IDS = sorted(CASE_DETAIL_CATALOG.keys())


def _format_history(history: Optional[List[Dict[str, Any]]], limit: int = 8) -> str:
    """Recent turns so the planner can resolve 'it', 'that', 'this category', etc."""
    rows: List[str] = []
    for msg in (history or [])[-limit:]:
        role = "User" if str(msg.get("role") or "").lower() == "user" else "Max"
        body = " ".join(str(msg.get("text") or "").split())
        if not body:
            continue
        rows.append(f"{role}: {body[:400]}")
    if not rows:
        return ""
    return "Recent conversation (oldest first):\n" + "\n".join(rows) + "\n\n"


def _system_prompt() -> str:
    return f"""You are the planner for MaxHealth Ask Max / email agent.
The user may ask for SEVERAL independent portal tasks in ONE message. You MUST list EVERY task — never skip one.
Do NOT collapse multiple writes into a single action. The executor runs your tasks in order, piece by piece.

Return JSON only:
{_JSON_SHAPE}

Allowed action_id values (or null only if truly unclear):
{action_catalog_text()}

{planning_rules_text()}"""


def action_catalog_text(with_inputs: bool = False) -> str:
    """One line per action Ask Max can run: `- id: label — description` (+ its slot names for the agent)."""
    lines = []
    for aid in sorted(_CATALOG_ACTIONS):
        a = ACTIONS.get(aid)
        if a:
            line = f"- {a.id}: {a.label} — {a.description}"
            if with_inputs:
                need = [x for x in a.required_slots if x != "case_ref_or_portal_id"]
                bits = []
                if need:
                    bits.append("slots: " + ", ".join(need))
                if a.optional_slots:
                    bits.append("optional: " + ", ".join(a.optional_slots))
                if bits:
                    line += " [" + "; ".join(bits) + "]"
            lines.append(line)
    for aid, desc in (
        ("show_loadings", "Show MaxHealth/Broker/TPA/DIC loading percentages (read)"),
        ("show_members", "Show census / member list (read)"),
        ("show_tobs", "Show table of benefits files (read)"),
        ("get_offer_letter", "View/download offer letter PDF — do NOT email (read)"),
        ("case_overview", "Short case snapshot including key dates/premium/members (read)"),
        (
            "show_thread_context",
            "What the broker's forwarded email conversation said (summary, what the broker asked, client's current insurer/budget/"
            "phone, documents in the thread) and which passports / Emirates IDs were read and matched (read)",
        ),
        (
            "show_case_details",
            "Answer specific case field(s) from Broker Portal "
            f"(detail_fields one of: {', '.join(_DETAIL_FIELD_IDS)})",
        ),
    ):
        lines.append(f"- {aid}: {desc}")
    lines.append(
        "- search_cases: Count or list Broker Portal cases across the whole portfolio, filtered by status, broker name "
        "or client name. Slots: metric ('count' or 'list'); statuses (any of Emailed, Draft, Confirmed, Lost; omit for "
        "all cases); broker_contains; client_contains; limit (1-25). Use for any question about many cases that is not "
        "about one case."
    )
    lines.append(
        "- chat: Greeting, thanks, small talk, or a question about what you can do. Put a short, friendly answer in "
        "'reply'. The reply must not mention case numbers, counts or any portal facts."
    )
    lines.append(
        "- undo_last_change: Reverse the change Max just made on this case. Use when the user refers back to the "
        "previous change with a pronoun or 'that': 'undo that', 'remove it', 'take it off', 'revert it', "
        "'delete what you added', 'go back', 'I didn't want that'. Never re-run the previous action for these."
    )
    return "\n".join(lines)


_JSON_SHAPE = """{
  "tasks": [
    {
      "action_id": string,
      "slots": {
        "case_ref_or_portal_id": string|null,
        "variation_names": string[]|null,
        "loading": {"maxMedical": number|null, "broker": number|null, "tpa": number|null, "dic": number|null}|null,
        "force_new_version": boolean|null,
        "member_names": string[]|null,
        "plan_category_id": number|null,
        "is_send_to_broker": boolean|null,
        "detail_fields": string[]|null,
        "status": string|number|null,
        "lost_reason": string|null,
        "currency_id": number|string|null,
        "bor_enabled": boolean|null,
        "product_id": number|null,
        "case_fields": object|null,
        "case_first_version_id": number|null,
        "case_second_version_id": number|null,
        "custom_variation": object|null,
        "member": object|null,
        "discount": number|null,
        "raise": number|null,
        "note_text": string|null,
        "note_id": number|null,
        "remarks": string|null,
        "tpa": string|null,
        "send_email": boolean|null,
        "policy_start_date": string|null,
        "claim_info": object|null,
        "plan_id": number|null,
        "broker_name": string|null,
        "agent_name": string|null,
        "matching_premium": number|null,
        "activity_topic": string|null,
        "activity_query": string|null,
        "tob_instruction": string|null,
        "limit": number|null
      }
    }
  ],
  "action_id": string|null,
  "extra_actions": string[],
  "confidence": number,
  "slots": object,
  "clarifying_question": string|null,
  "reply": string|null,
  "reason": string
}"""


def planning_rules_text() -> str:
    """Domain rules for mapping broker wording to actions and slots (shared with the tool-calling agent)."""
    return f"""Allowed detail_fields values: {", ".join(_DETAIL_FIELD_IDS)}

CRITICAL planning rules:
- Put EVERY requested work item in "tasks" in the order the user would expect (writes that create a new
  version first when they asked for a new version; then other writes; reads can be interleaved or last).
- Never drop a requested item. If they ask for loadings + remove a variation + new version, that is THREE
  intents: force_new_version on the first write, remove_variations, update_loading — or clone_version then
  the two writes. Prefer: first write with force_new_version=true, then remaining writes on the same case
  (executor retargets to the new version id).
- "tasks" is REQUIRED whenever there is any actionable ask. For a single ask, tasks has one entry.
- Also set top-level action_id = tasks[0].action_id and slots = merge of all task slots (for older callers).
- extra_actions: additional READ ids only when combining reads into one answer (optional if already in tasks).
- Do NOT invent case numbers or variation names.
- variation_names = option title OR category label (e.g. "Alternative Medicine", "Deductible / Excess on Consultation").
  Never filler like "from this case", "this case", "it", "variation".
- Example — "change broker loading to 20% and remove alternative medicine and save in another version":
  tasks=[
    {{"action_id":"remove_variations","slots":{{"variation_names":["Alternative Medicine"],"force_new_version":true}}}},
    {{"action_id":"update_loading","slots":{{"loading":{{"broker":20}}}}}}
  ]
- Example — "show members and loadings":
  tasks=[{{"action_id":"show_members","slots":{{}}}},{{"action_id":"show_loadings","slots":{{}}}}]
  (or action_id=show_members, extra_actions=["show_loadings"])
- Writes (one task each):
  - "remove alternative medicine" → remove_variations, variation_names=["Alternative Medicine"]
  - "set broker loading to 20%" → update_loading, loading.broker=20
  - "add Maternity" → assign_variations, variation_names=["Maternity"]
  - "add Annual Limit in this category" / "add one more variation in this category, annual limit"
      → assign_variations with variation_names=["Annual Limit"]; set plan_category_id when they named
      A/B/C; if they said "this/that/same category", still assign_variations (executor resolves category
      from chat). Prefer plan_category_id 1/2/3 not the letter.
  - "send / email offer letter" → send_offer_letter
  - "save / create another version" alone → clone_version; with other edits → force_new_version on first write
- Reads (never confuse with writes):
  - "show/list loadings" → show_loadings (NOT update_loading)
  - "show/list variations" / "variations for cat A" → list_assigned_variations (plan_category_id when named)
  - "which variations are available / can I add / show the options" → list_plan_variations
  - "show/list members / census" → show_members
  - "show TOBs / table of benefits" → show_tobs
  - "give me / show / get / download offer letter" → get_offer_letter (NOT send)
  - "status / overview / tell me about this case" → case_overview or case_status
  - "quotation summary" → get_quotation_summary; "premium totals" → get_case_summary
  - "what did the broker forward / summarise the thread / what does the client want / what was in the email / which
    documents came with it / are the passports or Emirates IDs read / ID expiry" → show_thread_context
  - Specific portal fields → show_case_details with detail_fields:
      "policy start date" / "effective date" → ["policy_start_date"]
      "issuance date" / "issue date" → ["issuance_date"]
      "quotation expiry" → ["quotation_expiry"]
      "who is the broker" / "broker company" → ["broker_name"] or ["broker_company"]
      "what product / network / emirate" → ["product"] / ["network"] / ["emirate"]
      "all case details" / "case info" → show_case_details with detail_fields null (full snapshot)
- If the case number is already known in hints, copy it into slots.case_ref_or_portal_id.
- Questions about many cases ("how many active cases", "how many are in draft", "list the emailed cases", "cases for
  broker X", "show all cases") → search_cases with metric, statuses, broker_contains / client_contains. Open quotes =
  statuses ["Draft","Emailed"]. Never answer these from memory; the numbers come from the search.
  "active", "total", "all", "we have", "in the portal" are NOT statuses: when the user names no status, omit statuses
  (all cases). Only put a status in statuses when the user literally names it (draft, emailed, confirmed, lost).
- Topic switches: if the user was talking about one thing (offer letter, compliance, variations, …) and now asks
  something else (activity, notes, members, loadings, TOB, payments, UW, documents), ALWAYS switch action_id to the
  new topic. Keep the same case number. Never invent answers from the previous topic. Phrases like "instead",
  "actually", "forget that", "by the way", "now show" mean a new intent.
- Greetings, thanks, small talk, or "what can you do" → action_id "chat" and a short friendly reply in "reply". Do not
  put case numbers, counts or portal facts in the reply.
- A question you cannot map to any action above → action_id null and clarifying_question asking what they need.
- Premium totals / premium breakdown → get_case_summary (not case_overview). Case status / overview → case_overview.
- Underwriting: "is there any medical underwriting" / "UW summary" → get_underwriting_summary; "list UW requests" → list_underwriting.
- You can do EVERYTHING the Broker Portal case screen can do. Pick the specific action, never null, e.g.:
  - "add custom Annual Limit of USD 2,000,000" → add_custom_variation with custom_variation including
    name, coverage/description, additionalPremium, isPercentage, isReduction. Example:
    {{"name":"Annual Limit","coverage":"USD 2,000,000","description":"USD 2,000,000",
      "additionalPremium":5,"isPercentage":true,"isReduction":true}}
    Access is always Private and group Undefined — do not ask. Never omit additionalPremium /
    isPercentage / isReduction (those drive rate and amount on the premium breakdown).
  - "add a note: ..." → add_case_note (note_text); "show notes" → list_case_notes; "delete note 12" → delete_case_note
  - "who changed this / activity / history / show me case activity / activity log" → get_case_activity
    (NEVER get_offer_letter — activity means the portal change log, not the offer letter).
  - Filtered activity: still get_case_activity, and set activity_topic or activity_query:
      "activity related to variations only" / "variation activity" → activity_topic="variations"
      "compliance activity" / "minimum premium failures" → activity_topic="compliance"
      "loading changes" → activity_topic="loadings"
      "member / census activity" → activity_topic="members"
      "notes activity" → activity_topic="notes"
      "activity about dental" / "only MaxHealth Admin" → activity_query="dental" / "MaxHealth Admin"
    Never ignore a filter and dump the full unfiltered log.
  - "compliance issues / minimum premium / DOH min / why can't I generate offer" → get_compliance_issues
    (on MaxWell report as informational; still list the portal findings).
  - "fix it / fix compliance / can you fix it / raise to DOH minimum / clear compliance" → fix_compliance
    (apply category raises so member premiums meet DHA/DOH mins, then re-validate).
    NEVER map “fix it/this/compliance” to get_compliance_issues — that only re-checks.
  - "can I generate offer / offer readiness / is offer ready" → get_offer_readiness
  - "download TOB / get table of benefits file" → get_tob (NOT show_tobs unless they only want a list)
  - "apply female premium floor" → apply_female_premium_floor
  - "delete category B" → delete_member_category with plan_category_id
  - MaxWell / Individual focus: prefer these products; do NOT suggest send_email_to_review on MaxWell
    (portal hides Send for Review for MaxWell). Variations/custom variations are fine via Max AI (admin API).
  - "all versions of this case" → get_case_versions
  - "give me the census / rate sheet / detailed rate sheet / renewal offer" → get_census / get_rate_sheet / get_detail_rate_sheet / get_renewal_offer
  - Compound downloads in ONE message: "download detail rate sheet and offer letter" → tasks[
      get_detail_rate_sheet, get_offer_letter] (both — never drop the second file)
  - "premium and loading summary" → get_case_summary
  - "mark as lost (reason ...)" → mark_as_lost (lost_reason); "confirm this case / mark as sold" → confirm_case; "delete the case" → delete_case
  - "set deal status hot/warm/low" → set_case_status (status); "change currency to USD" / "update it to USD" → change_currency with currency_id="USD" (or AED/SAR — the code, not a numeric portal id)
  - "enable/disable BOR" → change_bor (bor_enabled); "move to active" → move_to_active; "regenerate / new version" → clone_version
  - "add member John Doe born 01/02/1990 male spouse" → add_member (member); "change Sara's DOB to ..." → update_member
    (member.match_name = who, other keys = new values); "delete member X" → delete_members (member_names)
  - "apply 10% discount / raise" → apply_discount / apply_raise (discount / raise number; plan_category_id if named)
  - When the case may have several plan categories (A/B/…) or several members, put plan_category_id and/or
    member_names when the user named them. If they did not, leave those slots null and set clarifying_question
    asking which category / which members (or “all members”) — never invent a category or apply to every category.
  - "reset premium" → reset_premium; "email the quotation" → send_quotation; "send for review" → send_email_to_review
  - "send payment link" → send_payment_link; "send to underwriting for X" → submit_underwriting (member_names)
  - "assign this case to broker X, agent Y" → assign_broker_agent; "which brokers" → list_brokers
  - "change product to ..." → update_product (product_id); "renew this case" → renewal
  - "set industry to airlines" / "client is a bank" → update_case with case_fields={{"industry":"Airline"}}
    (the industry NAME; the executor maps it to the portal industry id). Never put a name in industryID.
  - "update / change / set the policy start date to 8 December 2026" → update_case with
    case_fields={{"policyStartDate":"2026-12-08","policyEffectiveDate":"2026-12-08"}} (ISO yyyy-mm-dd).
    Also put the same date in slots.policy_start_date. Never leave case_fields empty when the date is in the message.
  - "what is the TOB value for dental / optical / annual limit on this plan" → list_assigned_variations
    (the TOB value column on assigned variations). Do NOT use show_tobs unless they ask for the TOB PDF/file.
  - "load/edit the TOB for category B" → edit_tob (plan_category_id); "save the TOB HTML …" → save_tob (tob_payload.content)
  - "UW detail for reference UW-…" → get_underwriting_detail (uw_reference); "download UW document 12" →
    download_underwriting_document (uw_reference + document_id); "respond to UW …" → respond_underwriting
  - "upload claim report / run-off / TOB PDF" → upload_claim_report / upload_claim_run_off / upload_case_tobs /
    upload_other_tobs (file_path from attachment); note with file → add_case_note or upload_case_note_attachment
  - "preview compliance for these members" → preview_compliance (compliance_preview_members)
  - "list portal documents" → list_case_documents; "add a library document" → add_case_document;
    "archive document 9" → archive_case_document (document_id)
  - "list payments for this case" → list_payments; "members in category A detail view" → get_members_by_category
    (view_type detail / ratesheet / simple)
  - "what plans if we change to product 42" → list_product_change_plans (product_id)
  - "calculate matching premium before applying" → calculate_matching_premium (optional matching_premium)
  - "document categories / document types" → list_document_types
  - "all underwriting requests / UW queue" → list_all_underwriting
  - "list TOBs on this case" → list_case_tobs; "TOB benefits cache for category B" → get_tob_benefits_cache;
    "save TOB benefits cache" → save_tob_benefits_cache
  - "plan benefits for this member DOB/gender/plan" → get_member_plan_benefits
  - "get / download offer letter" → get_offer_letter (view). Only "send/email offer letter" → send_offer_letter
  - "compliance issues including resolved" → get_compliance_issues with include_resolved=true
- Renewal ("renew this case", "renewal quotation") → renewal. Slots: policy_start_date and issuance_date (ISO
  yyyy-mm-dd), percentage (renewal premium change %, 0 = no change), use_existing_census=true only when the user
  agreed to reuse the census already on the case (otherwise they attach the renewal census), and optionally
  broker_company_name, account_handling_person_name, broker_mobile, broker_secondary_email when they give new ones.
- Writes are applied following the portal's rules: a Draft case is edited in place; a case already Emailed or Confirmed
  gets a NEW VERSION with the change. Do not refuse these yourself — choose the action; the executor enforces the rules.
"""


def understand_ask_max(
    text: str,
    *,
    known_case_ref: Optional[str] = None,
    known_portal_id: Optional[str] = None,
    pending: Optional[Dict[str, Any]] = None,
    max_chars: int = 4000,
    history: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """LLM understanding for every Ask Max question. On failure returns hint slots only."""
    from app.agents.llm import complete_json, truncate

    hints = slots_from_text_hints(text, (pending or {}).get("slots") if pending else None)
    if known_portal_id and not hints.get("case_ref_or_portal_id"):
        hints["case_ref_or_portal_id"] = known_portal_id
    elif known_case_ref and not hints.get("case_ref_or_portal_id"):
        hints["case_ref_or_portal_id"] = known_case_ref

    allowed = (set(routable_action_ids()) & _CATALOG_ACTIONS) | _VIRTUAL_READS | _VIRTUAL_ACTIONS
    convo = _format_history(history)
    if pending and pending.get("action_id"):
        user = (
            convo
            + f"Pending action: {pending.get('action_id')}\n"
            f"Already known slots: {pending.get('slots') or {}}\n"
            f"Known case_ref: {known_case_ref or '—'}\n"
            f"Known portal id: {known_portal_id or '—'}\n"
            f"Hint slots: {hints}\n"
            f"Latest message:\n{truncate(text, max_chars)}\n"
            "Fill missing slots for the pending action when the user is still on that same task "
            "(answering a clarifying question such as only “category A” / “all members” / a CS number, "
            "or saying fix it / yes for that topic). Keep the pending action_id and merge their answer "
            "into slots (e.g. plan_category_id=1 for category A). "
            "If they ask something NEW or change subject (activity, notes, members list, TOB files, "
            "offer letter, compliance, payments, UW, documents, loadings, …), set action_id to the NEW "
            "intent and ignore the pending action. Never invent facts from prior context."
        )
    else:
        user = (
            convo
            + f"Known case_ref: {known_case_ref or '—'}\n"
            f"Known portal id: {known_portal_id or '—'}\n"
            f"Hint slots: {hints}\n"
            f"Message:\n{truncate(text, max_chars)}\n"
            "Interpret the user's intent into action_id + slots. Resolve pronouns and references "
            "(it / that / this category / the same one) from the recent conversation above."
        )
    try:
        data = complete_json(_system_prompt(), user, temperature=0.0)
    except Exception as exc:
        return {
            "action_id": None,
            "confidence": 0.0,
            "slots": hints,
            "clarifying_question": None,
            "reason": f"understand_unavailable:{exc}",
        }

    def _clean_task_slots(raw_slots: Any) -> Dict[str, Any]:
        slots = merge_slots(hints, raw_slots if isinstance(raw_slots, dict) else {})
        names = slots.get("variation_names")
        if isinstance(names, str):
            slots["variation_names"] = [names]
        elif isinstance(names, list):
            cleaned: List[str] = []
            for n in names:
                s = str(n or "").strip()
                if s and s.lower() not in _BAD_VAR_NAMES:
                    cleaned.append(s)
            slots["variation_names"] = cleaned or None
        loading = slots.get("loading")
        if isinstance(loading, dict):
            norm: Dict[str, Any] = {}
            for key in ("maxMedical", "broker", "tpa", "dic"):
                if loading.get(key) is None or loading.get(key) == "":
                    continue
                try:
                    norm[key] = float(loading[key])
                except (TypeError, ValueError):
                    continue
            slots["loading"] = norm or None
        detail_fields = slots.get("detail_fields")
        if isinstance(detail_fields, str):
            detail_fields = [detail_fields]
        if isinstance(detail_fields, list):
            allowed_fields = set(CASE_DETAIL_CATALOG.keys())
            slots["detail_fields"] = [
                str(f).strip() for f in detail_fields if str(f).strip() in allowed_fields
            ] or None
        else:
            slots["detail_fields"] = None
        if slots.get("force_new_version") in (True, "true", "True", 1, "1"):
            slots["force_new_version"] = True
        return slots

    # Prefer explicit multi-task plan from the LLM.
    tasks: List[Dict[str, Any]] = []
    raw_tasks = data.get("tasks")
    if isinstance(raw_tasks, list):
        for item in raw_tasks:
            if not isinstance(item, dict):
                continue
            tid = item.get("action_id")
            if tid not in allowed:
                continue
            tasks.append({"action_id": tid, "slots": _clean_task_slots(item.get("slots") or {})})

    action_id = data.get("action_id")
    if action_id not in allowed:
        action_id = None
    if tasks and not action_id:
        action_id = tasks[0]["action_id"]
    if action_id and not tasks:
        tasks = [{"action_id": action_id, "slots": _clean_task_slots(data.get("slots") or {})}]

    # Topic switch: never revive sticky pending when the user moved to a new subject.
    # Heuristics are FALLBACK only when the LLM returned no plan — never override a valid LLM plan.
    switched = False
    try:
        from app.agents.intake.ask_max import _heuristic_action, _is_clear_topic_switch

        if pending and pending.get("action_id") and _is_clear_topic_switch(text, str(pending.get("action_id"))):
            switched = True
            pending = None
            if not tasks:
                h = _heuristic_action(text)
                if h and h in allowed:
                    action_id = h
                    tasks = [{"action_id": h, "slots": _clean_task_slots({})}]
    except Exception:
        switched = False

    if (
        pending
        and pending.get("action_id")
        and not tasks
        and action_id is None
        and "cancel" not in (text or "").lower()
        and not switched
    ):
        pend = pending["action_id"]
        if pend in allowed:
            action_id = pend
            tasks = [{"action_id": pend, "slots": _clean_task_slots(pending.get("slots") or {})}]

    slots = _clean_task_slots(data.get("slots") or {})
    if pending and not switched:
        slots = merge_slots(pending.get("slots") or {}, slots)
    # Merge every task's slots into top-level slots so companion fields are visible.
    for t in tasks:
        slots = merge_slots(slots, t.get("slots") or {})
    if tasks:
        # Keep per-task slots authoritative for that action; top-level is a union.
        action_id = tasks[0]["action_id"]

    extras_raw = data.get("extra_actions")
    if isinstance(extras_raw, str):
        extras_raw = [extras_raw]
    extra_actions: List[str] = []
    if isinstance(extras_raw, list):
        for item in extras_raw:
            aid = str(item or "").strip()
            if aid in allowed and aid != action_id and aid not in extra_actions:
                # Prefer putting extras into tasks when they are missing
                if not any(t["action_id"] == aid for t in tasks):
                    if aid in _COMBINABLE_READS or aid in _VIRTUAL_READS:
                        tasks.append({"action_id": aid, "slots": dict(slots)})
                    extra_actions.append(aid)

    return {
        "action_id": action_id,
        "tasks": tasks,
        "extra_actions": extra_actions,
        "confidence": float(data.get("confidence") or 0),
        "slots": slots,
        "clarifying_question": data.get("clarifying_question"),
        "reply": (str(data.get("reply")).strip() or None) if action_id == "chat" and data.get("reply") else None,
        "reason": data.get("reason") or "llm_task_plan",
    }


def flags_for_read_action(action_id: Optional[str]) -> Dict[str, bool]:
    """Map LLM read action → portal context flags."""
    empty = {"var": False, "load": False, "mem": False, "tob": False, "status": False, "details": False}
    if not action_id:
        return empty
    if action_id == "list_assigned_variations":
        return {**empty, "var": True}
    if action_id == "show_loadings":
        return {**empty, "load": True}
    if action_id == "show_members":
        return {**empty, "mem": True}
    if action_id == "show_tobs":
        return {**empty, "tob": True}
    if action_id in ("case_overview", "case_status", "get_quotation_summary"):
        return {**empty, "status": True}
    if action_id == "show_case_details":
        return {**empty, "details": True, "status": True}
    return empty


def merge_read_flags(*flag_sets: Dict[str, bool]) -> Dict[str, bool]:
    """Union of several read-flag dicts (one answer that covers every requested read)."""
    out = {"var": False, "load": False, "mem": False, "tob": False, "status": False, "details": False}
    for flags in flag_sets:
        for key in out:
            out[key] = out[key] or bool((flags or {}).get(key))
    return out


def is_virtual_read(action_id: Optional[str]) -> bool:
    return action_id in _VIRTUAL_READS or action_id in {
        "list_assigned_variations",
        "case_status",
    }  # get_quotation_summary runs its handler: the live premium lines (net, VAT, total, per member)
