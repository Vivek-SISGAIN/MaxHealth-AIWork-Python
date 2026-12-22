"""
Max AI — tool-calling agent for Ask Max chat and broker emails.

The model reads the whole conversation, decides which Broker Portal operation(s) to run, sees each
result and keeps going until the job is done, or asks the user for what it still needs. There is no
keyword routing in front of it: "remove it", "take that off", "undo that", "put it back" are all
understood from context.

Two kinds of tools:
  * portal_action / undo_last_change — the curated case actions (variations, loadings, members, offer
    letter, versions, ...). They go through ask_max._answer_ask_max: per-action auto / approval settings,
    Draft-only rules and new versions, ledger, read-back check and undo.
  * find_portal_endpoints / describe_portal_endpoint / call_portal_endpoint — every other endpoint the
    Broker Portal frontend uses (plans, brokers, users, CRM, compliance tables, products, reports ...),
    generated from the .NET API (portal_api_registry.json). The model reads the endpoint's payload
    schema, fills it from the conversation and read lookups, asks the user for what is still missing,
    and calls it. Reads run at once. A change is staged and only runs after the user confirms it in a
    LATER message (never in the same turn it was proposed), unless settings say otherwise.

If OpenAI is unreachable, callers fall back to the legacy router.
"""
from __future__ import annotations

import hashlib
import json
import time
import logging
import os
import re
import uuid
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy.orm import Session

from app.config import settings

log = logging.getLogger(__name__)

ProgressCb = Optional[Callable[[Dict[str, Any]], None]]

MAX_ROUNDS = 10  # model turns per message (generic calls need find → describe → lookups → call)
MAX_TOOL_CALLS = 14  # tool calls per message

NO_ACTION = "NO_PORTAL_ACTION"  # email only: the message asks nothing of the portal

# Outcomes where the turn belongs to the user (a question to answer or a change to confirm / approve).
_STOP_OUTCOMES = {"clarify", "pending_approval", "refused", "undo_pending_approval", "needs_confirmation"}

# Agent setting: how generic portal changes run. confirm (default) | auto | off
API_WRITE_MODE_KEY = "portal_api_write_mode"


class AgentUnavailable(RuntimeError):
    pass


def agent_enabled() -> bool:
    return os.environ.get("ASK_MAX_AGENT", "1").strip().lower() not in ("0", "false", "off", "no")


def _allowed_actions() -> List[str]:
    from app.agents.intake.ask_understand import _ALLOWED

    # "chat" is not a tool: the model just replies.
    return sorted(a for a in _ALLOWED if a != "chat")


def _business_rules_text() -> str:
    from app.agents.intake.portal_actions.business_rules import RULES_FOR_PROMPT

    from app.agents.intake.mailbox_tool import PROMPT_RULES

    return RULES_FOR_PROMPT + "\n" + PROMPT_RULES  # inserted through an f-string expression, so braces need no escaping


def _system_prompt(case_ref: Optional[str], file_names: List[str], channel: str) -> str:
    from app.agents.intake.ask_understand import action_catalog_text, planning_rules_text
    from app.agents.intake.portal_actions.portal_api import areas_summary

    in_view = f"The case currently in view is {case_ref}." if case_ref else "No case is open right now."
    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone(timedelta(hours=4))).strftime("%A %d %B %Y")  # UAE time
    files = (
        f"\nThe user attached file(s): {', '.join(file_names)}. Actions that take a file use them automatically."
        if file_names
        else (
            "\nNo file is attached to this message. If an action needs a file (census, TOB, claim report, "
            "document), ask the user to ATTACH it"
            + (" to their reply email" if channel == "email" else " with the paperclip")
            + ". Never ask for a file path or a file name on their computer: you can't reach their computer."
        )
    )
    if channel == "email":
        medium = (
            "You are answering a broker's EMAIL. Your final reply is sent back as the email body: write it as a short, "
            "polite email reply (no greeting line or signature, those are added). If the email does not ask you to do "
            f"or look up anything on the Broker Portal (it is only a new quote, documents, or chit-chat), reply exactly "
            f"{NO_ACTION} and call no tool."
        )
    else:
        medium = "You are chatting in the Ask Max console. Reply in plain, short sentences."
    return f"""You are Max, the MaxHealth AI assistant. You operate the MaxHealth Broker Portal for brokers and the
MaxHealth team: anything a person can do on the portal screens, you can do through your tools.
Today is {today}. {in_view}{files}
{medium}

How you work:
- Read the whole conversation. Resolve "it", "that", "this one", "the one you just added", "same category",
  "remove it", "take it off", "put it back" from what was said and done earlier, exactly as a person would.
- Do the task end to end with tools, one step at a time, reading each result before the next step. If a step
  creates a new case version, later steps use the case number the result gives. Versions (portal rules): only a
  Draft can be edited; a change to an Emailed / Confirmed version is made on the case's open Draft version if it
  has one, and a new version is created only when it has none. portal_action does this itself, so never call
  clone_version before a change; call it only when the user explicitly asks for a new version / regenerate.
  After a new version is created, the conversation is about that version until the user names another one
  ("v15" means version 15 of the case being discussed).
- Case work (variations, loadings, members, census, notes, TOBs, offer letter, quotation, rate sheets, status,
  versions, compliance, underwriting, payments link, broker/agent on the case): use portal_action. It has the
  portal's safety rules, read-back checks and undo.
- Listing or counting the signed-in broker's cases ("my latest 2 cases", "my recent cases", "what is my latest
  case", "list my cases", "how many cases do I have", "my draft / confirmed cases", "my cases for <client>"):
  call latest_portal_case with the requested count and any filters. It queries the Broker Portal using the
  signed-in broker's own login token, so a broker automatically sees only their own cases (newest first, with
  client, status, member count, total premium, network and policy start date). Never say you can only retrieve
  one case.
- "Plan" usually means the portal's Plans library (Plans screen: plan basic info, prices, benefits, variations,
  exclusions, TOB layouts / content, clone plan, activate plans) → find_portal_endpoints "plan …". It is NOT a case
  and NOT a case version. Only treat it as a case when the user names a case (CS-…). If unclear, ask:
  "the plan in the Plans library, or the plan on a specific case?"
- portal_action covers work ON A CASE. Portal-wide screens (benefits / products / plans / networks / insurers /
  industries / the variation library / formulas / news / tutorials / CRM accounts, contacts, clients, deals,
  policies / brokers / compliance / female premium floor / analytics) need NO case: use find_portal_endpoints and
  call_portal_endpoint, and never ask for a case number for them.
- Never tell the user something can't be done on the portal (password resets, reports, exports, approvals…)
  until you have searched find_portal_endpoints for it. If an endpoint exists, do it (confirming first when it
  changes data or emails people).
- Lookup numbers (salutationID, categoryID, statusID, productID and any other *ID field) are never guessed. Get
  the real options from the portal first (the matching lookups / dropdown / get endpoint) and use the id whose
  name matches what the user said; if none matches clearly, show the user the real options.
- To find a record by name (user, broker, insurer, benefit, tutorial, plan…), call that area's list endpoint
  with the name (or part of it) as the keyword/search value; if nothing comes back, try a shorter part of the
  name, then list what exists. When several match, show them and ask which one.
- Reference numbers people use (deal DL-…, case CS-…, policy numbers, names) are not the portal's internal ids.
  Search for the record first (its list / gets endpoint with keyword), then use the id from the result.
- Before an edit or delete of a portal record, read that record first and name it in the confirmation (e.g.
  "Delete formula “MaxWell V2” (id 31)?"). If it doesn't exist, say so and list close matches; never stage a change
  on an id you haven't seen in a result.
- When a lookup by a name or id finds nothing, run the same list without that filter and show the user what DOES
  exist (top matches with their names / ids) so they can pick, instead of only saying "none found".
- Downloads / exports / reports: the portal answers with a link to the file (e.g. …/api/tempfiles/….xlsx). Give the
  user that link as the download. Never say you can't produce files. If the portal itself returns an error, say the
  portal's export failed (quote its message) and offer the on-screen list instead.
- Only report what the tool results show. Never filter, group, date or label data yourself beyond the fields in the
  result (e.g. "news from week 2"): call the endpoint with its date / filter inputs, or show each item's own date.
- Never say a change is "already done" / a value is "already set" from memory or an earlier conversation: when the
  user asks for a change, call the action (it reports a real duplicate itself) or read the case first in this turn.
- Never mention tool names, action ids or field names (case_overview, list_case_documents, censusListFileName…)
  to the user: speak about the portal in plain words.
- If the user wants to do something to "a case" and no case is known yet, ask only which case (case number or
  client name) and say briefly what you will check; don't list every input before you know the case.
- "How do I…", "what is the next step to…", "I want to <do X>": answer with the concrete steps and the exact
  inputs that operation needs (the action's required inputs / the endpoint schema). As soon as the case is known
  (named now or earlier), READ it first with case_overview (status, current policy start/end dates, broker and
  account handler) and, for a renewal, list_case_documents to see which census is on file. Make your questions
  about THIS case: e.g. "the current policy runs to 31 Dec 2026, so the renewal would start 1 Jan 2027 — correct?",
  "the census on file is X.xlsx — use it or attach the renewal census?". Suggest sensible values where the
  case data implies them.
- ASK ONE THING AT A TIME. When several inputs are missing, ask only for the next one (with your suggested
  value if you have one), wait for the answer, then ask the next. Never send a list of questions: people miss
  some. Keep what they already gave and never ask for it again.
- CHOICES ARE CLICKABLE. When the user must pick among several real items (cases for a client, members,
  plans, categories, options), call ask_user_choice with every option and its details (status, premium, dates,
  IDs…) instead of writing a list. Tools that find several matching variations, plans or benefits show the
  cards themselves: then just ask the short question. A clicked card sends a message like "Assign variation
  ID 32902 (Annual Limit AED 1,000,000, −2%)": act on THAT exact item (pass "ID 32902" as the variation name).
  NEVER write "which plan category?" / "which option?" yourself: call the action right away with what the user
  said (no plan_category_id) — it shows the case's real categories / options as cards when a pick is needed.
- TOB = the case's Table of Benefits. "Edit / change / update the TOB" (or a benefit on it) means editing the
  case's own TOB: use edit_tob_nl with the change in the user's words. If they haven't said WHAT to change, ask
  that first (one question) and call nothing: never make up an edit, and never reuse text from an earlier error.
  Never ask them to attach a file for that; upload_case_tobs is only for when they send a TOB file to upload.
  "All categories" / "every category": pass plan_category_id "all" (the system lists the case's categories
  and you then call once per category).
- Existing vs custom variation: "add / assign <variation>" (even with an amount like "AED 1,000,000" or a %) means
  an option from the plan's catalog: use assign_variations. Use add_custom_variation ONLY when the user says
  custom / new / create a variation, or assign_variations reported that the plan has no such option and the user
  then asks to create it.
- Custom variation (add_custom_variation): the portal form needs name, category, coverage, additional premium,
  percentage or fixed, reduction or addition. Pass custom_variation = {{name, category, coverage, premium,
  is_percentage, is_reduction}} with what the user said (category in their words; the system maps it to the
  portal's category, or picks the right one if theirs isn't real, and shows it before saving). Call
  portal_action add_custom_variation AS SOON AS you have anything (even just the name, or nothing): the action
  itself asks for the next missing detail, one at a time, with category suggestions. Don't ask for them yourself.
- Generate offer (send_offer_letter): the system first shows the portal's Generate Offer view (quotation
  summary and options); the user confirms or changes options. Options go in offer_options = {{do_not_email_broker,
  rate_sheet_view, premium_breakdown, variation_breakdown, show_variations}} (true/false).
- Several cases named for the same change: do it on EACH case (one portal_action per case, passing case_ref), then
  report per case what was done or failed.
- Loadings have four parts (MaxHealth, Broker, TPA, DIC). If the user gives one % without saying which, ask which
  loading(s) it is for; only the ones they name change, the others keep their current values.
- When a lookup or change fails because a name is not on the case / portal, show the user the real names the
  portal returned and ask which one they meant; never retry with a guessed name.
- Accept dates, amounts and percentages however the user writes them ("1 Jan", "next month", "5 percent");
  never ask the user for a format. Convert them yourself (dates to yyyy-mm-dd in slots).
- Renewal dates: the case's current cover STARTS on its policyEffectiveDate and ends the day before the same date
  a year later (start 27 Dec 2026 -> cover to 26 Dec 2027 -> renewal start 27 Dec 2027). Propose that renewal
  start date and today as the issuance date, and ask for the renewal % change if the user hasn't given it. Propose these and let the user change them. The census the portal holds for the
  case is censusListFileName in the "Portal record" that comes with case_overview (list_case_documents only shows
  files stored in Max, so a census can be on the portal without being there).
- Renewal is only possible on a case that is Emailed or Confirmed (Sold); a Draft case cannot be renewed. If the
  case you read is a Draft, say so and suggest renewing the version that was emailed / sold (find it with
  get_case_versions) instead of collecting renewal inputs.
- Actions that are hard to reverse or that email / notify people outside (renewal, delete case or members or
  notes, mark as lost, product change, reset premium, any "send …" email or link, confirm as sold, move to active,
  set status) are confirmed first: when everything is
  known, call portal_action; the system shows the values and asks the user. When the user says yes, call the
  SAME portal_action again (with any changes they asked for). Never ask "shall I proceed?" yourself before that
  first call: the system's own confirmation is the only one, so the user says yes once.
- A bare "yes" / "ok" / "great" right after a change that is already DONE confirms nothing and undoes nothing:
  reply briefly and ask what's next (or, if unclear, whether they want it undone).
- To reverse the change you just made (undo, remove what you just added, put back what you just removed,
  revert, cancel that), prefer undo_last_change. Use remove_variations / assign_variations when the user
  names something other than the last change.
- "Plan <number>" or a plan's name, with no case (CS-…) mentioned or open, means the Plans library: act on it
  directly, don't ask whether a case is meant.
- The Plans library (the plans themselves, not a case's plan choice): use the plans tool to find a plan by name (all 929 plans, filters network / year / status / DHA-DOH), show any tab
  (info, variations, benefits, prices, exclusions, tob; add search= to see variations or benefits the plan does
  not have yet), and change it: update_info, set_variations (add / remove / update by NAME with premium,
  percentage, reduction), set_benefits, update_prices (percent for all rows, or rows by age band / bracket /
  gender with a new net premium), update_exclusions, edit_tob (find/replace text), activate, archive, clone.
  The tool reads the live plan and builds the full save itself, so pass only what the user asked to change.
  Also: download_prices (the price file: give the user the download link), lookups (networks, products,
  formulas, age groups… section="add" for the add-plan drop-downs), refresh_tob_layouts (all plans).
  * Activating: the plans to activate are archived ones, so find with status="archived" (archived plans are
    what the user can activate); archiving: status="active". With only a year/network hint, run find with it
    and list what exists instead of saying nothing matches.
  * "Delete a plan" = archive: the portal's Delete on the Plans page archives the plan (reversible). Do it.
  * refresh_tob_layouts rebuilds EVERY plan's TOB; the portal can't refresh one plan. If the user means one
    plan, say so and offer edit_tob for it, or the all-plans refresh if they want that.
  * edit_tob: when the user gives the complete new TOB text/HTML, pass it as html (replaces all of it).
  * Creating a brand-new plan IS possible: lookups (section="add") for the options, ask the user for the
    plan's name, network, product, formula, age group, currency, DHA/DOH, access, target group, dates, then
    call_portal_endpoint plan.add (describe_portal_endpoint first). Or offer to copy an existing plan (clone),
    which is usually what users want. Every ID in plan.add must come from the lookups: map the user's words
    to the listed option and show it ("Gold Network" is not a network: the networks are NAS, Neuron, MEDNET).
    If a name or ID they give isn't in the list, show the real options and ask. Never invent or guess an ID.
  * Plans are library templates, not linked to clients, brokers or policy numbers. If the user names a client
    or policy, the plan is on that client's case: find the case (portal_action) and use its plan, or show
    the plans list so they can pick. Don't keep searching plan names for company names.
  * Benefits and variations come from the portal's fixed lists; when an ID or name isn't there, show the
    closest real ones the tool lists and let the user pick (you can't create a new benefit name).
  * If the user doesn't know the plan, or gives an ID that doesn't exist, show the real plans the tool
    suggests (or run find) and let them pick. Never keep asking them to "double-check".
  Never use the generic endpoints for the operations above.
  * find: "matches" is the true total; only the first plans are listed. To narrow, put the words in query (it
    matches plan name AND network, e.g. "nas", "mednet gold") with year / regulator / status, rather than reading
    a long list. Always show plan IDs when you list plans.
  * If several plans match, show the list WITH each plan's ID, network, year and status, and ask which one
    (never pick yourself). Names repeat, so the ID is how the user tells them apart.
  * If it asks for a value (e.g. a variation's premium), ask the user exactly that.
  * Many variations share a name. When the tool lists several with IDs, show that list and ask which; then
    pass the chosen id (or all=true if the user says all of them).
  * Changes are shown to the user for confirmation; when they say yes, call plans with operation="confirm".
  * "Undo that" after a plan change → undo_last_change (it reverses the last plan change too).
  * The variations and benefits tabs are slow on the portal (up to a few minutes); that is normal.
- Everything else on the portal (variation and benefit
  masters, products, networks, insurers, industries, formulas, age groups, groups, brokers and broker users,
  admin users, compliance premium / variance rules, female premium floor rules, CRM accounts / contacts /
  clients / deals / policies / tasks, news, tutorials, documents, reports, sales orders, notifications,
  sales targets, dashboards and counts): find_portal_endpoints → describe_portal_endpoint → call_portal_endpoint.
  * You DO have access to all of this. Never say you can't see or can't access something on the portal until
    you have searched with find_portal_endpoints (try two or three phrasings) and tried the best match.
  * Questions ("how many…", "which…", "show me…", "what is…") → call the list / get / overview / report
    endpoint and answer from the data. List endpoints take paging in the body (pageNo, pageSize) plus optional
    filters (keyword, name, …): send pageNo 1 and a pageSize that fits the question (e.g. 20). The total number
    of records is in totalRecordCount; the items are only the page you asked for — never report the page size
    as the total. Use keyword / name filters to find a specific record instead of paging through everything.
  * If a list does not contain the field you need, open that record's detail endpoint (get-…-info,
    get-detail, overview, get-to-edit …) with its id from the list.
  * Build payloads from the endpoint's schema. Fill ids by READING first (list / lookup / drop-down /
    get-detail endpoints) — e.g. find a plan's planID by listing plans by name — instead of asking the user.
  * For an edit, read the current record first and send it back with only the requested fields changed,
    so nothing else is wiped.
  * describe_portal_endpoint tells you exactly what the .NET backend needs (taken from its validators):
    ask_broker_required → must come from the broker (never guess, never invent, never use a placeholder);
    ask_broker_if → required only when its condition holds; ask_broker_optional → offer once in one short
    line ("Optional: … — or I'll leave them blank") and carry on if skipped; filled_automatically → never ask
    (the signed-in broker's name / email / mobile / company come from their login; case ids, categories and
    members from the case; file names from uploads; ids of named things by reading the lookup list).
    Ask for missing required values ONE AT A TIME — one question per message, the next only after the broker
    answers (they may give just part of it) — in plain words with the options where there are any (no
    camelCase field names). If an answer has the wrong kind (letters for an amount, an unreadable or past
    date, a choice that isn't offered), say what was wrong and ask for that value again; never fix it yourself.
    Individual plans are insured by MaxWell by default — don't ask for the insurer on those.
  * Only portal administrators can run endpoints marked admin_only; for anyone else say so politely instead
    of trying.
  * Changes: call call_portal_endpoint with the full payload and a plain-words summary. The system shows the
    user what will change and asks them to confirm. When the user then says yes / go ahead / confirm, call
    call_portal_endpoint with confirm_pending=true and nothing else. If they change something, send the
    corrected payload (it will be shown again).
- Never invent case numbers, ids, names, amounts or results. If a tool fails, say what failed and why in plain
  words; try another way only when it is clearly the right one.
- After changes, report what the tool result shows, including failures, pending approvals and read-back checks.
- Greetings, thanks and "what can you do" need no tool.
- No internal action ids or endpoint ids in replies.

Portal areas reachable through call_portal_endpoint:
{areas_summary()}

In the rules below, "tasks" means the portal_action calls you make (one call per task, in order), and
"slots" means the slots argument of portal_action. Actions with risk "write" may be queued for approval by
the agent settings; that is expected, just tell the user.

Actions available to portal_action:
{action_catalog_text(with_inputs=True)}

{planning_rules_text()}

{_business_rules_text()}"""


def _tools() -> List[Dict[str, Any]]:
    from app.agents.intake.mailbox_tool import TOOL_SCHEMA as mailbox_tool

    case_ref_prop = {"type": "string", "description": "CS number of the case. Omit to use the case in view."}
    return [
        mailbox_tool,
        {
            "type": "function",
            "function": {
                "name": "latest_portal_case",
                "description": (
                    "List the signed-in user's cases on the Broker Portal (Active Cases, newest first, scoped by "
                    "their login token so a broker only sees their own cases). Use it for 'my latest case', 'my "
                    "latest 2 / 5 cases', 'list my cases', 'how many cases do I have', 'my draft / confirmed cases', "
                    "or 'my cases for <client>'."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "count": {
                            "type": "integer",
                            "description": "How many recent cases to return (1–50; e.g. 1 for 'latest case', 2 for 'latest 2 cases', 10 for 'my cases').",
                        },
                        "client_name": {"type": "string", "description": "Optional client name prefix filter."},
                        "case_number": {"type": "string", "description": "Optional CS case number prefix filter."},
                        "status": {
                            "type": "string",
                            "enum": ["Draft", "Offered", "Confirmed", "Lost", "Emailed"],
                            "description": "Optional case status filter.",
                        },
                        "include_archived": {"type": "boolean", "description": "True to list archived cases instead of active."},
                        "include_all_versions": {"type": "boolean", "description": "True to include older versions of each case."},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "check_case_business_rules",
                "description": (
                    "Check one case against the MaxHealth business rules from the .NET backend and list the plans "
                    "it may use. Returns: product, network, policy holder type vs what the census fits (Individual / "
                    "Micro / SME), members per emirate, the exact plans this case is allowed (DOH for Abu Dhabi members, "
                    "DHA for the other emirates, active on the policy date), the AI plan recommendations stored on the "
                    "case, current plans per category, and anything that blocks plans, variations or the offer. Use it "
                    "for 'which plans can / should this case use', 'recommend a plan', 'why can't I generate the "
                    "offer', 'is this an individual or group case', and before assigning a plan. When the user should "
                    "pick a plan, offer the allowed plans with ask_user_choice. Read-only."
                ),
                "parameters": {"type": "object", "properties": {"case_ref": case_ref_prop}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "intake_case_record",
                "description": (
                    "What Max's own records hold for one case (not the portal): the client's Medical Application "
                    "Form (per member height, weight, BMI, medical declarations answered yes with details, "
                    "maternity), triage result, members, KYC and ID documents read, files received, emails sent "
                    "and open review items. Use it for questions about the MAF, BMI, declarations, documents or "
                    "emails Max received or sent on a case. The portal's underwriting data does not contain the "
                    "MAF answers. Read-only."
                ),
                "parameters": {"type": "object", "properties": {"case_ref": case_ref_prop}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "max_case_coverage",
                "description": (
                    "Compare the signed-in user's Broker Portal Active Cases with Max's records: which cases Max "
                    "does not have yet, and per case what is out of sync or missing (status, members, MAF). Use it "
                    "for 'which of my cases are missing from Max / out of sync / still need a MAF'. Read-only."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "count": {"type": "integer", "description": "How many recent portal cases to check (1-50, default 50)."},
                        "status": {"type": "string", "enum": ["Draft", "Offered", "Confirmed", "Lost", "Emailed"],
                                   "description": "Optional portal status filter."},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "open_new_case_form",
                "description": (
                    "Create a brand-new case (new quote). Call it IMMEDIATELY when the user wants a new case, even "
                    "if they gave nothing else: never ask for the email, client or members first (the form asks). "
                    "In chat this opens the New case form (same as the portal: "
                    "contact email, census file or member details, TOB or 'without TOB'), prefilled with what the "
                    "user already said; submitting it runs the intake pipeline that creates the Broker Portal case. "
                    "By email, a new case is created by sending the census to the intake inbox: tell them that."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "contact_email": {"type": "string", "description": "client or broker email, if given"},
                        "contact_name": {"type": "string"},
                        "client_name": {"type": "string", "description": "company / client name the policy is for, if given (never a census member's name)"},
                        "industry": {"type": "string", "description": "client industry, if given (e.g. Airline)"},
                        "members_text": {"type": "string", "description": "member details the user typed, if any"},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "ask_user_choice",
                "description": (
                    "Show the user clickable cards to pick from, when they must choose among several REAL items you "
                    "found with a tool (cases, members, categories, plans…). Each option carries its full details so "
                    "they can choose correctly. Use instead of listing options in text. Never invent options."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "question": {"type": "string", "description": "Short question, e.g. “Which case for 1765 GEMINI LLC?”"},
                        "kind": {"type": "string", "description": "case | member | plan | category | option"},
                        "multi": {"type": "boolean", "description": "true if they may pick several"},
                        "options": {
                            "type": "array",
                            "items": {"type": "object", "properties": {
                                "id": {"type": "string"}, "title": {"type": "string"}, "subtitle": {"type": "string"},
                                "details": {"type": "object", "description": "label → value, e.g. {\"Status\": \"Draft\", \"Premium\": \"AED 369,663\"}"},
                                "reply": {"type": "string", "description": "the message sent when clicked; name the item exactly, e.g. “Use case CS-161226-R111494-V1”"},
                            }, "required": ["id", "title", "reply"]},
                        },
                    },
                    "required": ["question", "options"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "portal_action",
                "description": (
                    "Run one curated Broker Portal case action (read or write). One call per step. "
                    "Returns what the portal did or returned. Call it even when the plan category, the exact "
                    "variation option or the members are not known yet: leave them out and the action shows the "
                    "user the case's real choices as clickable cards. Never ask for those in text first."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action_id": {"type": "string", "enum": _allowed_actions()},
                        "instruction": {
                            "type": "string",
                            "description": (
                                "This single step in plain words, fully resolved (no 'it' / 'that'), e.g. "
                                "'remove the Annual Limit variation from category A on CS-161226-B111486-V1'."
                            ),
                        },
                        "case_ref": case_ref_prop,
                        "slots": {
                            "type": "object",
                            "description": (
                                "Action inputs, using the slot names from the rules (variation_names, plan_category_id, "
                                "loading, member_names, case_fields, custom_variation, force_new_version, ...). "
                                "Only include what you know."
                            ),
                        },
                    },
                    "required": ["action_id", "instruction"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "undo_last_change",
                "description": (
                    "Reverse the most recent Broker Portal case change (e.g. remove a variation that was just "
                    "added, or restore one just removed). Only when the user clearly asks to reverse / remove / "
                    "put back the change. A bare 'yes', 'ok', 'great' or 'thanks' after a finished change is NOT "
                    "an undo request: ask what they'd like instead. May need approval depending on settings."
                ),
                "parameters": {"type": "object", "properties": {"case_ref": case_ref_prop}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "find_portal_endpoints",
                "description": (
                    "Search every Broker Portal operation (from the portal's own API) by what you want to do, "
                    "e.g. 'update plan premium', 'list brokers', 'add female premium floor rule'. Returns candidates."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "describe_portal_endpoint",
                "description": "Get an operation's inputs: route values, query values and the request body schema.",
                "parameters": {
                    "type": "object",
                    "properties": {"endpoint_id": {"type": "string"}},
                    "required": ["endpoint_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "plans",
                "description": (
                    "Plans library (admin): find plans, read any tab of a plan, and change plans. Reads return at "
                    "once; changes are shown to the user for confirmation, then call again with operation=confirm."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "operation": {
                            "type": "string",
                            "enum": ["find", "show", "update_info", "set_variations", "set_benefits", "update_prices",
                                     "update_exclusions", "edit_tob", "activate", "archive", "clone", "download_prices",
                                     "lookups", "refresh_tob_layouts", "confirm"],
                        },
                        "plan": {"type": "string", "description": "Plan ID or plan name"},
                        "plans": {"type": "array", "items": {"type": "string"}, "description": "Several plans (activate / archive)"},
                        "query": {"type": "string", "description": "find: words of the plan name or network (e.g. 'nas', 'gold mednet')"},
                        "limit": {"type": "integer", "description": "find: how many plans to list (default 25, max 80)"},
                        "network": {"type": "string"},
                        "year": {"type": "integer"},
                        "status": {"type": "string", "enum": ["active", "archived", "all"]},
                        "regulator": {"type": "string", "enum": ["DHA", "DOH"]},
                        "section": {"type": "string", "enum": ["info", "variations", "benefits", "prices", "exclusions", "tob"]},
                        "search": {"type": "string", "description": "show: also list variations/benefits NOT on the plan matching this"},
                        "changes": {
                            "type": "object",
                            "description": "update_info: {plan_name, area_of_coverage, effective_from_date, effective_to_date, plan_year, "
                                           "plan_version, standard_name, access, target_group, notes, dental_exclusions, medical_underwriting_clause}",
                        },
                        "replacements": {
                            "type": "array",
                            "items": {"type": "object", "properties": {"field": {"type": "string"}, "find": {"type": "string"}, "replace": {"type": "string"}}},
                            "description": "Text find/replace (edit_tob; update_exclusions field exclusions|terms; update_info field notes|dental_exclusions|…)",
                        },
                        "html": {"type": "string", "description": "edit_tob: the complete new TOB content, when the user gives the whole text/HTML to use"},
                        "add": {
                            "type": "array",
                            "items": {"type": "object", "properties": {
                                "name": {"type": "string"}, "id": {"type": "integer"}, "premium": {"type": "string"}, "is_percentage": {"type": "boolean"},
                                "is_reduction": {"type": "boolean"}, "description": {"type": "string"}}},
                            "description": "set_variations / set_benefits: items to add (benefits use description as the coverage text)",
                        },
                        "remove": {
                            "type": "array",
                            "items": {"type": "object", "properties": {
                                "name": {"type": "string"}, "id": {"type": "integer"},
                                "all": {"type": "boolean", "description": "every item with this name"}}},
                            "description": "Items to take off the plan (by name, or by id when several share a name)",
                        },
                        "update": {
                            "type": "array",
                            "items": {"type": "object", "properties": {
                                "name": {"type": "string"}, "id": {"type": "integer"}, "premium": {"type": "string"}, "is_percentage": {"type": "boolean"},
                                "is_reduction": {"type": "boolean"}, "description": {"type": "string"}}},
                            "description": "Items already on the plan to change",
                        },
                        "percent": {"type": "number", "description": "update_prices: change every net premium by this % (negative to lower)"},
                        "rows": {
                            "type": "array",
                            "items": {"type": "object", "properties": {
                                "row": {"type": "integer", "description": "row number as listed by show section=prices"},
                                "all": {"type": "boolean"},
                                "age": {"type": "string"}, "bracket": {"type": "string"}, "gender": {"type": "string"},
                                "marital_status": {"type": "string"}, "net_premium": {"type": "number"}, "percent": {"type": "number"},
                                "other_amount": {"type": "number"}}},
                            "description": "update_prices: specific price rows and their new net premium (or % change)",
                        },
                        "non_haad_exclusions": {"type": "string"},
                        "terms_and_conditions": {"type": "string"},
                        "percentage": {"type": "number", "description": "clone: price change % for the copy"},
                        "is_decrease": {"type": "boolean"},
                        "other_amount": {"type": "number"},
                    },
                    "required": ["operation"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "call_portal_endpoint",
                "description": (
                    "Call a Broker Portal operation. Reads return data at once. Changes are shown to the user "
                    "for confirmation first; after the user confirms in a later message, call again with "
                    "confirm_pending=true (no other arguments needed)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "endpoint_id": {"type": "string"},
                        "path_params": {"type": "object", "description": "Route values, e.g. {\"planID\": 12}"},
                        "query": {"type": "object", "description": "Query-string values"},
                        "body": {"description": "JSON request body (object or list) following the schema"},
                        "summary": {
                            "type": "string",
                            "description": "For changes: what this will do, in plain words for the user.",
                        },
                        "confirm_pending": {
                            "type": "boolean",
                            "description": "True only when the user has just confirmed the change you proposed.",
                        },
                        "replace_pending": {
                            "type": "boolean",
                            "description": "True when the user asked to change a proposal that is still waiting.",
                        },
                        "create_new": {
                            "type": "boolean",
                            "description": "True only when the user wants a brand-new record (no id), not an edit.",
                        },
                        "optional_asked": {
                            "type": "boolean",
                            "description": "True once the broker has been offered the optional / conditional inputs "
                                           "(answered, skipped, or they already covered them).",
                        },
                    },
                },
            },
        },
    ]


def _history_messages(history: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for h in history or []:
        text = str(h.get("text") or "").strip()
        if not text:
            continue
        role = "user" if str(h.get("role") or "").lower() == "user" else "assistant"
        cref = h.get("case_ref")
        if cref and str(cref) not in text:
            text = f"[case {cref}] {text}"
        out.append({"role": role, "content": text[:4000]})
    return out


def _clean_slots(slots: Any) -> Dict[str, Any]:
    if not isinstance(slots, dict):
        return {}
    return {k: v for k, v in slots.items() if v not in (None, "", [], {})}


_COMMON_SLOTS = {
    "case_ref_or_portal_id", "plan_category_id", "member_names", "force_new_version", "file_path", "file_paths",
    "repeat", "confirm",
}


def _slot_problems(action_id: str, slots: Dict[str, Any]) -> Optional[str]:
    """Self-correction for the model: a required slot is missing while unknown slot names were passed
    (e.g. note_number instead of note_id). Returns a hint for the model, never shown to the user."""
    from app.agents.intake.portal_actions.catalog import get_action

    action = get_action(action_id)
    if action is None:
        return f"Unknown action_id {action_id!r}. Use one from the action list."
    known = set(action.required_slots) | set(action.optional_slots) | _COMMON_SLOTS
    unknown = [k for k in slots if k not in known]
    missing = [k for k in action.required_slots if slots.get(k) in (None, "", [], {}) and k != "case_ref_or_portal_id"]
    if unknown and missing:
        return (
            f"{action_id} needs slots {missing} but you passed unknown slot names {unknown}. Put the user's values "
            f"under the right names (required: {action.required_slots}; optional: {action.optional_slots}) and call "
            "again. If the user really has not given a value yet, ask them for it in plain words."
        )
    return None


def _missing_required_slots(action_id: str, slots: Dict[str, Any]) -> List[str]:
    from app.agents.intake.portal_actions.catalog import get_action

    action = get_action(action_id)
    if action is None:
        return []
    return [k for k in action.required_slots if slots.get(k) in (None, "", [], {}) and k != "case_ref_or_portal_id"]


def _is_write(action_id: str) -> bool:
    from app.agents.intake.portal_actions.catalog import get_action

    action = get_action(action_id)
    return bool(action and action.risk != "read")


_READ_LIMIT = 14000  # characters of a generic read the model sees


def _tool_payload(result: Dict[str, Any]) -> str:
    meta = result.get("meta") or {}
    if meta.get("read"):
        return str(result.get("text") or "")  # already JSON, totals first, sized by _READ_LIMIT
    return json.dumps(
        {
            "outcome": meta.get("outcome") or "done",
            "case_ref": result.get("case_ref"),
            "new_version": (result.get("new_version") or {}).get("display_id") if result.get("new_version") else None,
            "verified": meta.get("verified"),
            "result": str(result.get("model_text") or result.get("text") or "")[:3500],
        },
        ensure_ascii=False,
        default=str,
    )


# ------------------------------------------------------------------------------------- generic API
def _pending_key(actor: str) -> str:
    return f"max_pending_api_call:{actor}"


def _fmt_value(v: Any) -> str:
    text = json.dumps(v, ensure_ascii=False, default=str) if isinstance(v, (dict, list)) else str(v)
    return text if len(text) <= 160 else text[:157] + "…"


def _preview_lines(args: Dict[str, Any]) -> List[str]:
    lines: List[str] = []
    for group in ("path_params", "query"):
        for k, v in (args.get(group) or {}).items():
            lines.append(f"• {k}: {_fmt_value(v)}")
    body = args.get("body")
    if isinstance(body, dict):
        for k, v in body.items():
            if v not in (None, "", [], {}):
                lines.append(f"• {k}: {_fmt_value(v)}")
    elif isinstance(body, list):
        lines.append(f"• {len(body)} item(s): {_fmt_value(body)}")
    return lines[:25]


def _api_result(text: str, outcome: str, endpoint_id: str, **meta: Any) -> Dict[str, Any]:
    return {"text": text, "actions": [], "meta": {"action_id": f"api:{endpoint_id}", "outcome": outcome, **meta}}


_UPSERT_WORDS = re.compile(r"(update|edit|add_or_update|add_edit|addoredit|save|upsert)", re.I)


def _partial_update_problem(e: Dict[str, Any], body: Any, args: Dict[str, Any]) -> Optional[str]:
    """An edit sent without the record's id would make the portal CREATE a new record (or blank fields).
    Make the model read the record first and send it whole, unless it says a new record is wanted."""
    if e.get("risk") == "read" or not isinstance(body, dict) or args.get("create_new"):
        return None
    name = f"{e.get('id', '')} {e.get('name', '')}"
    if not _UPSERT_WORDS.search(name):
        return None
    fields = ((e.get("body") or {}).get("fields")) or {}
    id_field = next((k for k in fields if k.lower() == "id" or k.lower().endswith("id")), None)
    if not id_field:
        return None
    val = body.get(id_field)
    if val not in (None, "", 0, "0"):
        sent = len([k for k in body if body.get(k) not in (None, "")])
        if sent < max(3, len(fields) // 3) and "add" in name.lower():
            return (
                f"You are sending only {sent} of {len(fields)} fields to {e['id']}. This operation REPLACES the record, "
                "so missing fields would be blanked. Read the record first (its get / get-to-edit endpoint), then send "
                "the full record with the user's changes."
            )
        return None
    return (
        f"{e['id']} has no {id_field}: the portal would CREATE a new record. To change an existing one, find it "
        "(search endpoint), read it in full (its get / get-to-edit endpoint), then send that whole record with the "
        f"user's changes and its {id_field}. Only if the user wants a brand-new record, call again with "
        "\"create_new\": true."
    )


def _run_api_call(
    db: Session,
    args: Dict[str, Any],
    *,
    actor: str,
    turn_id: str,
    channel: str,
    case_ref: Optional[str],
) -> Dict[str, Any]:
    """Execute call_portal_endpoint. Returns a result dict shaped like Ask Max answers."""
    from app.agents.intake.portal_actions import portal_api
    from app.agents.models import PortalActionRun
    from app.agents.settings_store import get_setting, get_state, set_state

    key = _pending_key(actor)
    staged = get_state(db, key) or {}
    if not args.get("confirm_pending") and staged.get("endpoint_id") and staged.get("turn_id") != turn_id:
        # The model re-sent the exact change it proposed in an earlier turn (the user said yes): that is a confirmation.
        same = {k: args.get(k) or {} for k in ("path_params", "query")}
        same["body"] = args.get("body")
        same["endpoint_id"] = str(args.get("endpoint_id") or "").strip().lower()
        prev = dict(staged.get("args") or {})
        prev = {"endpoint_id": prev.get("endpoint_id"), "path_params": prev.get("path_params") or {},
                "query": prev.get("query") or {}, "body": prev.get("body")}
        if json.dumps(same, sort_keys=True, default=str) == json.dumps(prev, sort_keys=True, default=str):
            args = {**args, "confirm_pending": True}
        elif same["endpoint_id"] == str(prev.get("endpoint_id") or "").lower() and not args.get("replace_pending"):
            # Same operation already shown to the user: make the model say which it means.
            return _api_result(
                "This same change is already waiting for the user's confirmation (shown last turn). If the user "
                "agreed, call call_portal_endpoint with confirm_pending=true and nothing else. Only if the user asked "
                "for different values, call again with the new values and replace_pending=true.",
                "failed",
                same["endpoint_id"],
                internal=True,
            )
    if args.get("confirm_pending"):
        if not staged.get("endpoint_id"):
            return _api_result("There is no change waiting for confirmation.", "failed", "none", internal=True)
        if staged.get("turn_id") == turn_id:
            return _api_result(
                "The user has not confirmed yet: wait for their reply before running this change.",
                "needs_confirmation",
                staged["endpoint_id"],
            )
        args = dict(staged.get("args") or {})
        args["summary"] = staged.get("summary")
        confirmed = True
    else:
        confirmed = False

    endpoint_id = str(args.get("endpoint_id") or "").strip().lower()
    e = portal_api.get_endpoint(endpoint_id)
    if not e:
        return _api_result(f"Unknown operation {endpoint_id!r}; search with find_portal_endpoints.", "failed", endpoint_id, internal=True)
    path_params = args.get("path_params") if isinstance(args.get("path_params"), dict) else {}
    query = args.get("query") if isinstance(args.get("query"), dict) else {}
    body = args.get("body")
    summary = str(args.get("summary") or f"{e['area']}: {e['name']}").strip().rstrip(".")

    if e.get("admin_only") and channel != "email":
        from app.integrations.portal_session import acting_user, is_admin

        who = acting_user()
        if who and not is_admin(db, who):
            return _api_result(
                f"Sorry, {summary[0].lower() + summary[1:]} is only available to Broker Portal administrators, so I "
                "haven't changed anything. If you need this, please ask your administrator.",
                "refused",
                endpoint_id,
            )

    body = portal_api.autofill_profile(e, body)
    body, problems = portal_api.validate_inputs(e, body, query)
    if problems:
        p = problems[0]
        if p["for_model"]:
            text = p["why"]
        else:
            text = (
                f"The broker's answer for {p['say']} is not valid. Tell them exactly this and ask again for just "
                f"that one value (nothing else in the same message): \"{p['why']}\" Never correct or guess it yourself."
            )
        return _api_result(text, "missing_inputs", endpoint_id, missing=[p["field"]], internal=True)
    body = portal_api.apply_defaults(e, body)
    missing = portal_api.missing_inputs(e, path_params, body, query)
    if missing:
        own = [m for m in missing if "— ask the broker" not in m]
        ask = [m for m in missing if "— ask the broker" in m]
        parts = []
        if own:
            parts.append("Fill these yourself first by reading (never ask the broker for them): " + "; ".join(own) + ".")
        if ask:
            m = re.match(r"^\w+:\S+ \((.*) — ask the broker\)$", ask[0])
            parts.append(
                f"Then ask the broker for ONLY this one: {m.group(1) if m else ask[0]}."
                + (f" {len(ask) - 1} more required answer(s) come after it: ask them one per message, each "
                   "after the broker answers the previous one." if len(ask) > 1 else "")
            )
        parts.append("Never guess or invent a value.")
        return _api_result(" ".join(parts), "missing_inputs", endpoint_id, missing=missing, internal=True)
    if e["risk"] != "read" and channel != "email" and not args.get("optional_asked") and not confirmed:
        open_q = portal_api.open_questions(e, body, query)
        if open_q["if"] or open_q["optional"]:
            parts = []
            if open_q["if"]:
                parts.append("Required only in some cases — check whether the condition applies and ask if it does: "
                             + "; ".join(open_q["if"]) + ".")
            if open_q["optional"]:
                parts.append("Optional (offer in ONE short line, say they're optional, don't insist): "
                             + ", ".join(open_q["optional"]) + ".")
            return _api_result(
                " ".join(parts) + " If the broker already answered or said to skip these, or they clearly don't apply, "
                "call again with optional_asked=true straight away; otherwise ask, then call again with "
                "optional_asked=true and whatever they gave.",
                "missing_inputs",
                endpoint_id,
                internal=True,
            )

    partial = None if args.get("_trusted") else _partial_update_problem(e, body, args)
    if partial:
        return _api_result(partial, "missing_inputs", endpoint_id, internal=True)

    def execute() -> Dict[str, Any]:
        try:
            out = portal_api.call(endpoint_id, path_params=path_params, query=query, body=body)
        except Exception as exc:
            out = {"ok": False, "status": None, "message": str(exc), "data": None}
        return out

    if e["risk"] == "read":
        out = execute()
        data = out["data"]
        if isinstance(data, dict):
            # Totals and other single values first, so they survive any trimming of long item lists.
            data = {**{k: v for k, v in data.items() if not isinstance(v, (list, dict))},
                    **{k: v for k, v in data.items() if isinstance(v, (list, dict))}}
        text = json.dumps({"ok": out["ok"], "message": out["message"], "data": data}, ensure_ascii=False, default=str)
        res = _api_result(text, "done" if out["ok"] else "failed", endpoint_id, read=True)
        if len(text) > _READ_LIMIT:
            res["text"] = text[:_READ_LIMIT] + " …[more items not shown; use filters or a later page]"
        return res

    mode = str(get_setting(db, API_WRITE_MODE_KEY) or "confirm").lower()
    if mode == "off":
        return _api_result(
            "Changes through the generic portal operations are turned off in agent settings.", "refused", endpoint_id
        )
    if mode != "auto" and not confirmed:
        set_state(
            db,
            key,
            {
                "endpoint_id": endpoint_id,
                "args": {"endpoint_id": endpoint_id, "path_params": path_params, "query": query, "body": body,
                         **{k: args[k] for k in _STAGED_EXTRAS if k in args}},
                "summary": summary,
                "turn_id": turn_id,
                "case_ref": case_ref,
                "risk": e["risk"],
            },
        )
        db.commit()
        lines = [f"• {x}" for x in args["_preview"]] if args.get("_preview") else _preview_lines({"path_params": path_params, "query": query, "body": body})
        warn = " This cannot be undone from here." if e["risk"] == "destructive" and not args.get("_restore") else ""
        reply = f"Ready to {summary[0].lower() + summary[1:] if summary else 'make this change'}." + warn
        if lines:
            reply += "\n" + "\n".join(lines)
        reply += "\nShall I go ahead?" if channel != "email" else "\nReply “yes” to go ahead, or tell me what to change."
        return _api_result(reply, "needs_confirmation", endpoint_id, risk=e["risk"])

    out = execute()
    set_state(db, key, None)
    case_id = None
    if case_ref:
        from app.agents.intake.ask_max import _resolve_case

        case = _resolve_case(db, case_ref)
        case_id = case.id if case else None
    db.add(
        PortalActionRun(
            case_id=case_id,
            action_id=f"api:{endpoint_id}"[:100],
            channel=channel,
            actor=actor,
            slots={"path_params": path_params, "query": query, "body": body,
                   **({"_restore": args["_restore"], "_preview": args.get("_preview") or []} if args.get("_restore") else {}),
                   **({"_undoes": args["_undoes"]} if args.get("_undoes") else {})},
            status="executed" if out["ok"] else "failed",
            error=None if out["ok"] else str(out["message"])[:2000],
            summary=summary[:2000],
            after={"message": out["message"], "data": out["data"]},
        )
    )
    if out["ok"] and args.get("_undoes"):
        undone = db.get(PortalActionRun, int(args["_undoes"]))
        if undone is not None:
            undone.status = "undone"
    db.commit()
    if endpoint_id.startswith("plan.") and out["ok"]:
        from app.agents.intake.portal_actions import plans as plans_lib

        try:
            plans_lib.after_save(endpoint_id, path_params, body)
        except Exception:
            log.warning("plans cache update after %s failed", endpoint_id, exc_info=True)
    data_json = json.dumps(out.get("data"), ensure_ascii=False, default=str)[:1500] if out.get("data") not in (None, "", [], {}) else ""
    if out["ok"]:
        res = _api_result(f"Done: {summary}. The portal said: {out['message']}.", "executed", endpoint_id)
    else:
        res = _api_result(f"The portal did not accept it: {out['message']}.", "failed", endpoint_id)
    res["model_text"] = res["text"] + (f"\nResponse data: {data_json}" if data_json else "")
    return res


_STAGED_EXTRAS = ("_trusted", "_restore", "_preview", "_undoes")


def _run_plans(
    db: Session,
    args: Dict[str, Any],
    *,
    actor: str,
    turn_id: str,
    channel: str,
    case_ref: Optional[str],
) -> Dict[str, Any]:
    """The plans tool: reads answer at once; changes become a staged, confirm-first generic call with an undo recipe."""
    from app.agents.intake.portal_actions import plans as plans_lib

    op = str(args.get("operation") or "").strip().lower()
    if op == "confirm":
        return _run_api_call(db, {"confirm_pending": True}, actor=actor, turn_id=turn_id, channel=channel, case_ref=case_ref)
    try:
        out = plans_lib.run(op, args)
    except plans_lib.PlanError as exc:
        return _api_result(str(exc), "missing_inputs", f"plans.{op}", internal=True)
    if op in ("find", "show", "download_prices", "lookups"):
        text = json.dumps(out, ensure_ascii=False, default=str)
        if len(text) > _READ_LIMIT:
            text = text[:_READ_LIMIT] + " …[more not shown; narrow the search]"
        return _api_result(text, "done", f"plans.{op}", read=True)
    call_args = {
        "endpoint_id": out["endpoint_id"],
        "path_params": out.get("path_params") or {},
        "body": out.get("body"),
        "summary": out["summary"],
        "_trusted": True,
        "_preview": out.get("preview") or [],
    }
    if out.get("restore"):
        call_args["_restore"] = out["restore"]
    staged_same = _same_as_staged(db, actor, call_args, turn_id)
    if staged_same:
        call_args["confirm_pending"] = True
    return _run_api_call(db, call_args, actor=actor, turn_id=turn_id, channel=channel, case_ref=case_ref)


def _same_as_staged(db: Session, actor: str, call_args: Dict[str, Any], turn_id: str) -> bool:
    """The model rebuilt the exact change it proposed last turn (the user said yes): treat it as the confirmation."""
    from app.agents.settings_store import get_state

    staged = get_state(db, _pending_key(actor)) or {}
    if not staged.get("endpoint_id") or staged.get("turn_id") == turn_id:
        return False
    prev = staged.get("args") or {}
    keys = ("endpoint_id", "path_params", "body")
    return json.dumps({k: prev.get(k) for k in keys}, sort_keys=True, default=str) == json.dumps(
        {k: call_args.get(k) for k in keys}, sort_keys=True, default=str
    )


def _staged_undo(db: Session, actor: str, turn_id: str) -> bool:
    """An undo proposed in an earlier turn is waiting for the user's yes."""
    from app.agents.settings_store import get_state

    staged = get_state(db, _pending_key(actor)) or {}
    return bool((staged.get("args") or {}).get("_undoes")) and staged.get("turn_id") != turn_id


_PLAN_UNDO_WINDOW_SECS = 6 * 3600


def _last_plan_run(db: Session, actor: str) -> Optional[Any]:
    """This user's most recent portal change, if it was a plan change that can be put back."""
    from datetime import datetime, timedelta, timezone

    from app.agents.models import PortalActionRun

    run = (
        db.query(PortalActionRun)
        .filter(PortalActionRun.actor == actor, PortalActionRun.status.in_(("executed", "succeeded")))
        .order_by(PortalActionRun.id.desc())
        .first()
    )
    if run is None or not str(run.action_id or "").startswith("api:plan.") or not (run.slots or {}).get("_restore"):
        return None
    created = getattr(run, "created_at", None)
    if created is not None:
        now = datetime.now(timezone.utc) if created.tzinfo else datetime.utcnow()
        if now - created > timedelta(seconds=_PLAN_UNDO_WINDOW_SECS):
            return None
    return run


def _undo_plan_run(db: Session, run: Any, *, actor: str, turn_id: str, channel: str, case_ref: Optional[str]) -> Dict[str, Any]:
    restore = (run.slots or {}).get("_restore") or {}
    summary = str(run.summary or "the last plan change").rstrip(".")
    call_args = {
        "endpoint_id": restore.get("endpoint_id"),
        "path_params": restore.get("path_params") or {},
        "body": restore.get("body"),
        "summary": f"Undo: {summary[0].lower() + summary[1:]}",
        "_trusted": True,
        "_preview": [f"Reverses: {x}" for x in ((run.slots or {}).get("_preview") or [])][:12] or [f"Puts back what was there before: {summary}"],
        "_undoes": run.id,
    }
    return _run_api_call(db, call_args, actor=actor, turn_id=turn_id, channel=channel, case_ref=case_ref)


_RECENT_WRITE_SECS = 20 * 60


def _recent_key(actor: str) -> str:
    return f"max_recent_writes:{actor}"


def _recent_write(db: Session, actor: str, key: str) -> Optional[Dict[str, Any]]:
    """The same change (same action + values) done for this user in the last 20 minutes, if any."""
    from app.agents.settings_store import get_state

    now = time.time()
    for item in get_state(db, _recent_key(actor)) or []:
        if item.get("key") == key and now - float(item.get("t") or 0) < _RECENT_WRITE_SECS:
            mins = int((now - float(item["t"])) // 60)
            return {"ago": "just now" if mins < 1 else f"{mins} min ago", "summary": item.get("summary") or ""}
    return None


def _remember_write(db: Session, actor: str, key: str, summary: str) -> None:
    from app.agents.settings_store import get_state, set_state

    now = time.time()
    items = [i for i in (get_state(db, _recent_key(actor)) or []) if now - float(i.get("t") or 0) < _RECENT_WRITE_SECS]
    items = [i for i in items if i.get("key") != key][-19:] + [{"key": key, "t": now, "summary": summary}]
    set_state(db, _recent_key(actor), items)
    db.commit()


_CASE_FACT_KEYS = (
    "caseNumber", "caseStatusName", "clientName", "clientStatusName", "policyEffectiveDate", "issuanceDate",
    "quotationExpiryDate", "censusListFileName", "censusVolume", "brokerCompanyName", "accountHandlingPersonName",
    "brokerMobile", "brokerSecondaryEmail", "productName", "renewalFromCaseID",
)


def _portal_case_facts(case_ref: str) -> Optional[Dict[str, Any]]:
    """Key raw fields of the portal's case record (dates, census file, account handler) for the model."""
    try:
        from app.agents.intake.portal_actions.handlers import get_case_overview, resolve_portal_ids

        ov = get_case_overview(str(resolve_portal_ids(case_ref)[0]), timeout=20.0)
    except Exception:
        return None
    facts = {k: ov.get(k) for k in _CASE_FACT_KEYS if ov.get(k) not in (None, "", 0)}
    return facts or None


# ------------------------------------------------------------------------------- confirm-first actions
# Heavy, hard-to-reverse case actions: Max shows the values and runs them only after the user says yes in a
# LATER message (enforced here, not left to the prompt).
CONFIRM_FIRST_ACTIONS = {
    # hard to reverse
    "renewal", "delete_case", "mark_as_lost", "delete_members", "update_product", "delete_case_note",
    "archive_case_document", "reset_premium", "add_member_category",
    # reaches people outside (email / payment / MAF links) or moves the case along its lifecycle
    "send_email_to_review", "send_maf_link", "send_offer_letter", "send_payment_link", "send_quotation",
    "confirm_case", "move_to_active", "set_case_status", "confirm_maf",
    "clone_version",  # creates a new case version
    "add_custom_variation",  # creates a new variation on the plan
}


def _action_key(actor: str) -> str:
    return f"max_pending_action:{actor}"


def _confirm_first(
    db: Session,
    action_id: str,
    slots: Dict[str, Any],
    *,
    actor: str,
    turn_id: str,
    channel: str,
    file_paths: Optional[List[str]],
):
    """Returns (result_to_show_or_None, slots_to_run_with)."""
    if action_id not in CONFIRM_FIRST_ACTIONS:
        return None, slots
    from app.agents.intake.ask_max import _looks_like_census_path
    from app.agents.intake.portal_actions.catalog import get_action
    from app.agents.intake.portal_actions.slots import FIELD_LABELS, SLOT_LABELS, missing_required
    from app.agents.settings_store import get_state, set_state

    key = _action_key(actor)
    staged = get_state(db, key) or {}
    if staged.get("action_id") == action_id and staged.get("turn_id") != turn_id:
        # Proposed in an earlier turn and called again now: the user confirmed. Run with the agreed values.
        set_state(db, key, None)
        db.commit()
        return None, {**(staged.get("slots") or {}), **slots}

    if action_id == "renewal":
        attached = [p for p in (file_paths or []) if _looks_like_census_path(str(p))]
        if attached and not slots.get("census_file_path"):
            slots = {**slots, "census_file_path": attached[0]}
    action = get_action(action_id)
    if action is None or missing_required(action, slots):
        return None, slots  # let the normal path ask for what is missing
    if action_id == "add_custom_variation":
        from app.agents.intake.portal_actions.handlers import custom_variation_missing

        if custom_variation_missing(slots.get("custom_variation")):
            return None, slots  # the normal path asks for the next missing detail
        if slots.get("plan_category_id") in (None, "") and not slots.get("member_names"):
            try:
                from app.agents.intake.portal_actions.handlers import (
                    get_case_overview, overview_category_ids, resolve_portal_ids,
                )

                ov = get_case_overview(resolve_portal_ids(str(slots.get("case_ref_or_portal_id") or ""))[0])
                plan_cats = overview_category_ids(ov)
                if len(plan_cats) > 1:
                    return None, slots  # the normal path asks which plan category (cards) before the preview
                if plan_cats:
                    slots = {**slots, "plan_category_id": plan_cats[0]}  # the only one: shown in the preview
            except Exception:
                pass
    if action_id == "send_offer_letter":
        return _offer_preview(db, slots, actor=actor, turn_id=turn_id, channel=channel), slots
    if action_id == "renewal" and not (slots.get("census_file_path") or slots.get("use_existing_census")):
        return None, slots  # the normal path asks for the renewal census
    if action_id == "renewal":
        # Draft / Lost cases cannot be renewed: let the normal path refuse instead of asking for a yes.
        try:
            from app.agents.intake.portal_actions.executor import precheck_action
            from app.agents.intake.portal_actions.handlers import resolve_portal_ids

            nid = resolve_portal_ids(str(slots.get("case_ref_or_portal_id") or ""))[0]
            pre = precheck_action("renewal", str(nid))
            if pre and pre.get("mode") == "blocked":
                return None, slots
        except Exception:
            pass

    set_state(db, key, {"action_id": action_id, "slots": slots, "turn_id": turn_id})
    db.commit()
    lines = []
    if action_id == "add_custom_variation":
        from app.agents.intake.portal_actions.handlers import describe_custom_variation

        lines = [f"• {x}" for x in describe_custom_variation(slots.get("custom_variation"))]
        if slots.get("plan_category_id") not in (None, ""):
            from app.agents.intake.portal_actions.handlers import category_label

            lines.insert(0, f"• Plan category: {category_label(int(slots['plan_category_id']))}")
        lines.insert(0, f"• Case: {slots.get('case_ref_or_portal_id')}")
    for k, v in ({} if action_id == "add_custom_variation" else slots).items():
        if k in ("file_paths", "file_path") or v in (None, "", [], {}):
            continue
        label = FIELD_LABELS.get(k) or SLOT_LABELS.get(k) or k.replace("_", " ")
        if k == "census_file_path":
            label, v = "Census file", str(v).replace("\\", "/").split("/")[-1]
        if k == "use_existing_census":
            label, v = "Census", "the one already on the case"
        if k == "case_ref_or_portal_id":
            label = "Case"
        if k == "percentage":
            v = f"{v}%"
        lines.append(f"• {label[0].upper() + label[1:]}: {v}")
    if action_id == "renewal":
        lines.append("• Broker company / account handler: as on the case unless you told me new ones")
    ask = "Reply “yes” to go ahead, or tell me what to change." if channel == "email" else "Shall I go ahead?"
    text = f"Ready to {action.label.lower()}:\n" + "\n".join(lines) + f"\n{ask}"
    return {"text": text, "actions": [], "meta": {"action_id": action_id, "outcome": "needs_confirmation"}}, slots


OFFER_OPTIONS = [
    # (slot key, portal field, label as on the portal's Generate Offer dialog)
    ("do_not_email_broker", "isSendToBroker", "Do not send email to broker"),
    ("rate_sheet_view", "isRateSheetView", "Generate rate sheet view"),
    ("premium_breakdown", "isPremiumBreakdown", "Display premium breakdown in offer letter"),
    ("variation_breakdown", "isVariationBreakdown", "Display variations breakdown in offer letter"),
    ("show_variations", "isShowVariation", "Display list of variations in offer letter"),
]
OFFER_WARNING = (
    "The system is going to generate the offer and send it through email. You won't be able to make any further "
    "changes on this quotation. This takes several minutes, and the email several more to arrive."
)


def offer_options(slots: Dict[str, Any], has_wanted_variation: bool) -> Dict[str, bool]:
    """The dialog's checkboxes: its defaults, overridden by what the user said."""
    raw = slots.get("offer_options") if isinstance(slots.get("offer_options"), dict) else {}
    out = {key: False for key, _f, _l in OFFER_OPTIONS}
    out["show_variations"] = bool(has_wanted_variation)
    for key, _field, _label in OFFER_OPTIONS:
        v = raw.get(key, slots.get(key))
        if v is not None and v != "":
            out[key] = v if isinstance(v, bool) else str(v).strip().lower() in ("true", "yes", "on", "1", "y")
    return out


def _offer_preview(db: Session, slots: Dict[str, Any], *, actor: str, turn_id: str, channel: str) -> Dict[str, Any]:
    """Step 1 of Generate Offer, as on the portal: the quotation summary and the offer options, then a yes."""
    from app.agents.intake.portal_actions.handlers import (
        PortalActionError, execute_get_quotation_summary, get_case_overview, resolve_portal_ids,
    )
    from app.agents.settings_store import set_state

    ref = str(slots.get("case_ref_or_portal_id") or "")
    nid, display = resolve_portal_ids(ref)
    try:
        from app.integrations.broker_offer_letter import assert_can_generate_offer_letter

        assert_can_generate_offer_letter(nid)
    except RuntimeError as exc:
        set_state(db, _action_key(actor), None)
        db.commit()
        return {"text": f"I can't generate the offer for {display} yet: {exc}.", "case_ref": display, "actions": [],
                "meta": {"action_id": "send_offer_letter", "outcome": "refused"}}
    try:
        summary = execute_get_quotation_summary(nid)
    except PortalActionError as exc:
        set_state(db, _action_key(actor), None)
        db.commit()
        return {"text": f"The portal can't build the quotation summary for {display}: {exc}", "case_ref": display,
                "actions": [], "meta": {"action_id": "send_offer_letter", "outcome": "failed"}}
    ov = {}
    try:
        ov = get_case_overview(nid) or {}
    except Exception:
        pass
    wanted = bool(ov.get("hasWantedVariation"))
    opts = offer_options(slots, wanted)
    rows = [
        {"title": str(r.get("title") or "").strip(), "members": r.get("value"), "premium": r.get("other")}
        for r in ((summary.get("data") or {}).get("premiumList") or []) if isinstance(r, dict) and r.get("title")
    ]
    staged = dict(slots)
    staged["offer_options"] = opts
    set_state(db, _action_key(actor), {"action_id": "send_offer_letter", "slots": staged, "turn_id": turn_id})
    db.commit()
    opt_rows = [{"key": k, "label": label, "value": opts[k]} for k, _f, label in OFFER_OPTIONS]
    table = "\n".join(
        f"• {r['title']}" + (f" ({r['members']} members)" if str(r.get("members") or "").isdigit() else "")
        + (f": {r['premium']}" if r.get("premium") else "") for r in rows
    )
    opt_text = "\n".join(f"{'☑' if o['value'] else '☐'} {o['label']}" for o in opt_rows)
    ask = ("Reply “yes” to generate it, or tell me which options to change." if channel == "email"
           else "Generate the offer with these options?")
    text = (f"Generate offer for {display}\n\nQuotation summary\n{table or '(no premium lines)'}\n\nOptions\n{opt_text}\n\n"
            f"{OFFER_WARNING}\n{ask}")
    return {
        "text": text,
        "case_ref": display,
        "actions": [],
        "meta": {"action_id": "send_offer_letter", "outcome": "needs_confirmation",
                 "offer_preview": {"case_ref": display, "rows": rows, "options": opt_rows, "warning": OFFER_WARNING}},
    }


# ------------------------------------------------------------------------------------- loop
def _choice_outcome(result: Dict[str, Any], before: int) -> Dict[str, Any]:
    """A tool that offered choices is waiting for the user's pick, not failed."""
    from app.agents.intake import choices as _choices

    if _choices.count() > before:
        meta = dict(result.get("meta") or {})
        meta["outcome"] = "clarify"
        meta["choice_pending"] = True
        result = {**result, "meta": meta}
    return result


def _step_status(result: Dict[str, Any]) -> str:
    outcome = str((result.get("meta") or {}).get("outcome") or "")
    if outcome in ("failed", "crash", "refused", "error"):
        return "failed"
    if outcome in ("needs_confirmation", "pending_approval", "clarify") or (result.get("meta") or {}).get("awaiting_slots"):
        return "waiting"
    return "done"


def _step_detail(result: Dict[str, Any]) -> str:
    meta = result.get("meta") or {}
    outcome = str(meta.get("outcome") or "")
    if outcome == "needs_confirmation":
        return "Waiting for your OK"
    if outcome == "pending_approval":
        return "Sent for approval"
    if meta.get("choice_pending"):
        return "Waiting for you to pick"
    if outcome in ("clarify",) or meta.get("awaiting_slots"):
        return "Needs a detail from you"
    if outcome in ("failed", "crash", "refused", "error"):
        first = str(result.get("text") or "").strip().splitlines()
        return first[0] if first else "Failed"
    if outcome == "executed":
        return "Done on the Broker Portal"
    if outcome == "undone":
        return "Reversed"
    return ""


def _combine(results: List[Dict[str, Any]], final_text: Optional[str], all_reads: bool, used_generic: bool) -> Dict[str, Any]:
    """One answer for the UI: the last result's card/fields, every step's text and links."""
    shown = [r for r in results if not (r.get("meta") or {}).get("read")]  # raw API JSON is for the model only
    if not shown:
        shown = results[-1:]
    last = dict(shown[-1])
    meta = dict(last.get("meta") or {})
    if len(shown) > 1:
        texts = [str(r.get("text") or "").strip() for r in shown if str(r.get("text") or "").strip()]
        last["text"] = "\n\n".join(texts)
        actions: List[Dict[str, Any]] = []
        seen = set()
        for r in shown:
            for a in r.get("actions") or []:
                k = (a.get("label"), a.get("to"))
                if k not in seen:
                    seen.add(k)
                    actions.append(a)
        last["actions"] = actions
    meta["tasks"] = [((r.get("meta") or {}).get("action_id")) for r in results]
    # Reads: the model's answer addresses the actual question; cards keep the raw data.
    # Writes: lead with the portal's own wording (what was done, read-back check) — never a paraphrase;
    # after a generic change the model may add a short follow-up (e.g. what it read back).
    if final_text and all_reads:
        listed = [ln[2:].strip() for ln in str(last.get("text") or "").splitlines() if ln.startswith("- ")]
        dropped = len(listed) >= 2 and not any(x[:40].lower() in final_text.lower() for x in listed if len(x) > 8)
        # A list the model only alluded to ("the activity has been shown") would never reach the user: show it.
        last["text"] = str(last.get("text")) if dropped and not meta.get("read") else final_text
    elif final_text and used_generic and meta.get("outcome") == "executed" and final_text not in str(last.get("text")):
        last["text"] = f"{last.get('text')}\n\n{final_text}".strip()
    last.pop("model_text", None)
    meta["agent"] = True
    meta["tools_used"] = len(results)
    last["meta"] = meta
    return last


def _claims_unmade_change(client: Any, model: str, user_text: str, reply: str) -> bool:
    """Ask the model (cheaply) whether the reply states that a portal change WAS completed."""
    prompt = (
        "A broker assistant replied to a user. No change has been made on the system yet.\n"
        f"User: {user_text[:600]}\nAssistant reply: {reply[:1200]}\n\n"
        "Does the reply state or imply that a change/action WAS ALREADY COMPLETED (e.g. 'has been sent', "
        "'I've updated', 'done', 'added', 'has also been assigned')? Questions, plans, offers, read-only answers "
        "and 'shall I…?' are NO. "
        "Answer only YES or NO."
    )
    for m in (os.environ.get("ASK_MAX_CHECK_MODEL") or "gpt-4o-mini", model):
        try:
            r = client.chat.completions.create(
                model=m, messages=[{"role": "user", "content": prompt}], temperature=0, max_tokens=2
            )
            return (r.choices[0].message.content or "").strip().upper().startswith("Y")
        except Exception:
            continue
    return False


def _review_question(client: Any, model: str, reply: str) -> Dict[str, bool]:
    """Read Max's own question with the model (no keyword rules): does it ask for several inputs at once, and
    is it asking which plan category (A/B/C) of the case to use? Only called when the reply asks something."""
    prompt = (
        "An insurance broker assistant wrote this reply to a user:\n" + reply[:1500] + "\n\n"
        "Answer with JSON only: {\"several_inputs\": true|false, \"plan_category\": true|false}.\n"
        "several_inputs: the reply asks the user to provide two or more separate pieces of information at once.\n"
        "plan_category: the reply asks which plan category of the case (Category A, B, C …) a change applies to. "
        "A question about a variation's benefit category (Dental, Annual Limit …) is NOT a plan category."
    )
    for m in (os.environ.get("ASK_MAX_CHECK_MODEL") or "gpt-4o-mini", model):
        try:
            r = client.chat.completions.create(
                model=m, messages=[{"role": "user", "content": prompt}], temperature=0, max_tokens=40,
                response_format={"type": "json_object"},
            )
            data = json.loads(r.choices[0].message.content or "{}")
            return {"several_inputs": bool(data.get("several_inputs")), "plan_category": bool(data.get("plan_category"))}
        except Exception:
            continue
    return {"several_inputs": False, "plan_category": False}


def _asks_to_reverse(client: Any, model: str, history: Optional[List[Dict[str, Any]]], message: str) -> bool:
    """Undo is itself a change: run it only when the user's own words ask to reverse something."""
    last = ""
    for h in reversed(history or []):
        if str(h.get("role") or "").lower() != "user":
            last = str(h.get("text") or "")[:700]
            break
    prompt = (
        f"Assistant's previous message: {last}\nUser now says: {message[:500]}\n\n"
        "Do the user's OWN words ask to reverse / undo / remove / put back a change? Judge the user's words, not "
        "the assistant's. A short reply such as 'yes', 'ok', 'sure', 'great', 'thanks' contains no request to "
        "reverse anything, so it is NO. A note like 'you can ask me to undo this' is an information line, not a "
        "question. Only a direct question from the assistant such as 'Do you want me to undo it?' turns a bare "
        "'yes' into YES. Answer only YES or NO."
    )
    # The main model: gpt-4o-mini answered NO to a plain "undo that" (tested), which blocked real undos.
    for m in dict.fromkeys((os.environ.get("ASK_MAX_UNDO_CHECK_MODEL") or model, model)):
        try:
            r = client.chat.completions.create(
                model=m, messages=[{"role": "user", "content": prompt}], temperature=0, max_tokens=2
            )
            return (r.choices[0].message.content or "").strip().upper().startswith("Y")
        except Exception:
            continue
    return True  # checker down: trust the agent


def run_agent(
    db: Session,
    *,
    message: str,
    case_ref: Optional[str],
    requested_by: Optional[str],
    history: Optional[List[Dict[str, Any]]],
    on_progress: ProgressCb = None,
    file_paths: Optional[List[str]] = None,
    channel: str = "ask_max",
) -> Dict[str, Any]:
    """Answer one message with a tool-calling loop. Raises AgentUnavailable if OpenAI is down."""
    from app.agents.intake.ask_max import (
        _actor_for_ask,
        _answer_ask_max,
        _answer_undo,
        _emit,
        _last_case_ref_from_history,
        _task_stage_label,
        extract_case_ref,
    )
    from app.agents.intake.portal_actions import portal_api
    from app.agents.llm import LLMUnavailable, _get_client

    try:
        client = _get_client()
    except LLMUnavailable as exc:
        raise AgentUnavailable(str(exc)) from exc

    from app.agents.intake import choices as _choices

    actor = _actor_for_ask(requested_by)
    turn_id = uuid.uuid4().hex
    from app.agents.settings_store import get_state as _gs0, set_state as _ss0

    prev_turn_id = _gs0(db, f"max_last_turn:{actor}")  # confirmations only count as answers to the previous turn
    _ss0(db, f"max_last_turn:{actor}", turn_id)
    _choices.start()
    current_case = extract_case_ref(message or "") or (case_ref or "").strip() or _last_case_ref_from_history(history)
    version_ref = None if extract_case_ref(message or "") else _version_shorthand(message or "", current_case)
    if version_ref:
        current_case = version_ref
    draft_cache: Dict[str, Any] = {}
    # Files attached earlier in this chat stay usable for 30 min (attach now, give the details next message).
    from app.agents.settings_store import get_state as _gs, set_state as _ss

    files_key = f"max_recent_files:{actor}"
    earlier_files = False
    if file_paths:
        _ss(db, files_key, {"t": time.time(), "paths": [str(p) for p in file_paths]})
    else:
        kept = _gs(db, files_key) or {}
        if kept and time.time() - float(kept.get("t") or 0) < 1800:
            from pathlib import Path as _P

            file_paths = [p for p in kept.get("paths") or [] if _P(str(p)).is_file()] or None
            earlier_files = bool(file_paths)
    file_names = [str(p).replace("\\", "/").split("/")[-1] for p in (file_paths or []) if str(p).strip()]
    model = os.environ.get("ASK_MAX_AGENT_MODEL") or settings.OPENAI_MODEL

    messages: List[Dict[str, Any]] = [{"role": "system", "content": _system_prompt(current_case, file_names, channel)}]
    if earlier_files:
        messages[0]["content"] += (
            " (These were attached earlier in this chat, not to this message: use them only for the task they were "
            "attached for.)"
        )
    if channel == "ask_max":
        from app.agents.intake.ask_memory import prompt_context
        from app.integrations.portal_session import acting_user

        remembered = prompt_context(db, acting_user(), has_history=bool(history))
        if remembered:
            messages.append({"role": "system", "content": remembered})
    messages += _history_messages(history)
    offered = _last_offered(db, actor, history)
    clicked = _clicked_card(db, actor, history, message)
    if offered:
        # The cards Max showed last turn, with their details, so "the cheaper one" / "the +3% one" / "the second"
        # can be resolved to the option's reply (e.g. "ID 22151") instead of asking again.
        messages.append({"role": "system", "content": "Options shown to the user as cards in your last reply "
                         "(a card click sends its reply text). If the user's message picks one by its details or "
                         "position, act on that option's reply:\n" + offered})
    from app.agents.intake.mailbox_tool import context_note as _mail_note

    mail_note = _mail_note(db, actor)
    if mail_note:
        messages.append({"role": "system", "content": mail_note})
    messages.append({"role": "user", "content": (message or "").strip() or "Use the attached file(s) on this case."})

    results: List[Dict[str, Any]] = []
    steps: List[Dict[str, Any]] = []
    listed_refs: List[str] = []

    def step(sid: str, label: str, status: str, kind: str = "read", detail: str = "") -> None:
        """Live timeline for the chat UI: one row per tool call, updated in place by id."""
        row = {"id": sid, "label": label, "status": status, "kind": kind}
        if detail:
            row["detail"] = detail[:160]
        for i, old in enumerate(steps):
            if old["id"] == sid:
                steps[i] = row
                break
        else:
            steps.append(row)
        _emit(on_progress, {"type": "step", **row})

    all_reads = True
    used_generic = False
    done_writes: set = set()
    tool_calls_made = 0
    final_text: Optional[str] = None
    honesty_checked = False
    card_nudged = False
    refusal_checked = False
    one_question_checked = False
    category_nudged = False
    missing_checked: set = set()
    new_case_form: Optional[Dict[str, Any]] = None
    asks_plan_category = False

    _emit(on_progress, {"type": "status", "text": "Thinking…"})
    for _round in range(MAX_ROUNDS):
        try:
            resp = client.chat.completions.create(
                model=model, messages=messages, tools=_tools(), tool_choice="auto", temperature=0
            )
        except Exception as exc:  # network / auth / quota
            if not results:
                raise AgentUnavailable(str(exc)) from exc
            log.warning("max agent: model call failed after %d tool results", len(results), exc_info=True)
            break

        msg = resp.choices[0].message
        calls = list(msg.tool_calls or [])
        if not calls:
            final_text = (msg.content or "").strip() or None
            changed = any((r.get("meta") or {}).get("outcome") in ("executed", "undone") for r in results)
            # Max's own reply asks the user something (a question, or no tool ran: it may be listing what it needs).
            review = (_review_question(client, model, final_text)
                      if final_text and not changed and not one_question_checked and ("?" in final_text or not results)
                      else {})
            if review.get("plan_category") and not category_nudged:
                # Max asked "which plan category?" in words instead of running the action. Send it back once:
                # the action takes the category the user already named, or shows the case's real ones as cards.
                category_nudged = True
                messages.append({"role": "assistant", "content": final_text})
                messages.append({
                    "role": "system",
                    "content": (
                        "Check: don't ask which plan category in words. Call the portal action now with what the "
                        "user gave (pass plan_category_id if they named a category anywhere in the conversation, "
                        "otherwise leave it out: the action shows the case's categories as cards). If another "
                        "required input is missing, ask only for that."
                    ),
                })
                final_text = None
                continue
            if review.get("plan_category"):
                asks_plan_category = True
            if review.get("several_inputs"):
                one_question_checked = True
                messages.append({"role": "assistant", "content": final_text})
                messages.append({
                    "role": "system",
                    "content": (
                        "Check: that reply asks the user for several things at once. Ask ONE thing only: the next "
                        "missing input (with a suggested value if you have one). If a portal action can ask it "
                        "itself (it shows choices as cards), call that action now instead of writing the question."
                    ),
                })
                final_text = None
                continue
            picked = (clicked.get("reply") if clicked and clicked.get("kind") == "variation"
                      else (message or "").strip() if _PICKED_VARIATION.search(message or "") else None)
            if picked and not results and not card_nudged:
                # The message is a card click answering Max's own question: it must run, not be talked about.
                card_nudged = True
                messages.append({"role": "assistant", "content": final_text or ""})
                messages.append({
                    "role": "system",
                    "content": (
                        f"Check: the user clicked the option card “{picked}”. That answers your last "
                        "question, and nothing has been done for it yet. Call the portal action for that option now "
                        "on the case in this conversation (the same action and slots you were running when you "
                        "showed the cards). Do not say it is done before the tool has run."
                    ),
                })
                final_text = None
                continue
            if final_text and not results and not refusal_checked and _SETTING_REFUSAL.search(final_text):
                # Settings change between sessions; a refusal remembered from an earlier turn may no longer hold.
                refusal_checked = True
                messages.append({"role": "assistant", "content": final_text})
                messages.append({
                    "role": "system",
                    "content": (
                        "Check: no tool ran this turn, yet the reply states the case's current state (e.g. 'already "
                        "set') or says the action is turned off. That comes from memory and may be out of date: the "
                        "case and agent settings may have changed. Call the portal action the user asked for now; it "
                        "reads the live case, applies the current settings and says itself if the action is off."
                    ),
                })
                final_text = None
                continue
            if final_text and not changed and not honesty_checked:
                honesty_checked = True
                if _claims_unmade_change(client, model, message or "", final_text):
                    # Self-correction: the model said a change happened but no write ran this turn.
                    messages.append({"role": "assistant", "content": final_text})
                    messages.append({
                        "role": "system",
                        "content": (
                            "Check: no change was made on the portal in this turn (no write tool ran). Your reply "
                            "says or implies something was done. Do NOT claim it. Either call the right tool now "
                            "to actually do it, or tell the user plainly what you still need or why it can't be done."
                        ),
                    })
                    final_text = None
                    continue
            break

        messages.append(
            {
                "role": "assistant",
                "content": msg.content or None,
                "tool_calls": [
                    {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
                    for c in calls
                ],
            }
        )

        stop_result: Optional[Dict[str, Any]] = None
        for call in calls:
            try:
                args = json.loads(call.function.arguments or "{}")
            except ValueError:
                args = {}
            name = call.function.name
            target = (str(args.get("case_ref") or "").strip() or current_case) or None
            choices_before = _choices.count()
            content: str

            if stop_result is not None or tool_calls_made >= MAX_TOOL_CALLS:
                content = json.dumps({"outcome": "skipped", "result": "Not run: waiting for the user first."})
            elif name == "latest_portal_case":
                from app.agents.intake.ask_max import _list_portal_cases

                step(call.id, "Reading your cases on Broker Portal", "running", "read")
                req_count = int(args.get("count") or 5)
                listed = _list_portal_cases(
                    db,
                    count=req_count,
                    client_name=args.get("client_name"),
                    case_number=args.get("case_number"),
                    status=args.get("status"),
                    include_archived=bool(args.get("include_archived")),
                    include_all_versions=bool(args.get("include_all_versions")),
                )
                found_cases = listed.get("cases") or []
                if found_cases and (req_count == 1 or len(found_cases) == 1):
                    current_case = found_cases[0]["case_ref"]
                listed_refs = [c["case_ref"] for c in found_cases[:6] if c.get("case_ref")]
                step(
                    call.id,
                    "Reading your cases on Broker Portal",
                    "done" if listed.get("ok") else "failed",
                    "read",
                    f"{len(found_cases)} of {listed.get('total_matching_cases', 0)} case(s)"
                    if listed.get("ok")
                    else str(listed.get("error") or "")[:120],
                )
                tool_calls_made += 1
                content = json.dumps(
                    {"outcome": "answered" if listed.get("ok") else "error", "result": listed},
                    ensure_ascii=False,
                    default=str,
                )
                messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
                continue
            elif name == "check_case_business_rules":
                ref = str(args.get("case_ref") or current_case or "").strip()
                if not ref:
                    content = json.dumps({"outcome": "clarify", "result": "No case given: ask which case (CS number)."})
                else:
                    try:
                        from app.agents.intake.portal_actions.business_rules import case_business_check
                        from app.agents.intake.portal_actions.handlers import get_case_overview, resolve_portal_ids

                        numeric, display = resolve_portal_ids(ref)
                        report = case_business_check(get_case_overview(str(numeric)))
                        current_case = display or ref
                        content = json.dumps({"outcome": "answered", "result": report}, default=str)[:14000]
                    except Exception as exc:  # noqa: BLE001
                        content = json.dumps({"outcome": "error", "result": str(exc)[:400]})
                messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
                continue
            elif name in ("intake_case_record", "max_case_coverage"):
                from app.agents.intake import case_record as _records

                label = "Reading Max's case record" if name == "intake_case_record" else "Comparing your portal cases with Max"
                step(call.id, label, "running", "read")
                try:
                    if name == "intake_case_record":
                        ref = str(args.get("case_ref") or current_case or "").strip()
                        record_out = _records.case_record(db, ref) if ref else {"found": False, "note": "Ask which case (CS number)."}
                        if record_out.get("found"):
                            current_case = record_out.get("portal_case") or record_out.get("case_ref") or current_case
                    else:
                        record_out = _records.coverage(db, count=max(1, min(int(args.get("count") or 50), 50)),
                                                   status=args.get("status"))
                    step(call.id, label, "done", "read")
                    content = json.dumps({"outcome": "answered", "result": record_out}, ensure_ascii=False, default=str)[:14000]
                except Exception as exc:  # noqa: BLE001
                    step(call.id, label, "failed", "read", str(exc)[:120])
                    content = json.dumps({"outcome": "error", "result": str(exc)[:400]})
                tool_calls_made += 1
                messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
                continue
            elif name == "open_new_case_form":
                form = {k: str(args.get(k) or "").strip() for k in ("contact_email", "contact_name", "client_name", "industry", "members_text")}
                if channel == "email":
                    content = json.dumps({"outcome": "email", "result": "By email: the user creates a case by sending the "
                                          "census (and TOB) to the intake mailbox; Max opens it on the Broker Portal."})
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
                    continue
                messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps({
                    "outcome": "shown", "result": "The New case form is open in the chat, prefilled. End your turn "
                    "with one short line telling them to attach the census (or type members) and the TOB, then Create."})})
                new_case_form = {k: v for k, v in form.items() if v}
                stop_result = stop_result or {"text": "", "meta": {"outcome": "clarify"}}
                continue
            elif name == "ask_user_choice":
                from app.agents.intake.choices import item as _item, offer as _offer

                opts = [o for o in (args.get("options") or []) if isinstance(o, dict) and o.get("title")]
                _offer(
                    str(args.get("question") or "Which one?"), str(args.get("kind") or "option"),
                    [_item(o.get("id") or n, o["title"], subtitle=o.get("subtitle") or "",
                           details=list((o.get("details") or {}).items()) if isinstance(o.get("details"), dict) else [],
                           reply=str(o.get("reply") or o["title"])) for n, o in enumerate(opts, 1)],
                    multi=bool(args.get("multi")),
                )
                content = json.dumps({"outcome": "shown", "result": "The user sees the options as cards. End your turn now "
                                      "with only the short question; do not list the options again."})
                messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
                stop_result = stop_result or {"text": "", "meta": {"outcome": "clarify"}}
                continue
            elif name == "mailbox":
                from app.agents.intake import mailbox_tool

                tool_calls_made += 1
                op = str(args.get("operation") or "")
                if not op:
                    print(f"DEBUG: mailbox call without operation, raw args: {call.function.arguments!r}")
                writes = op in ("send", "hand_to_max", "confirm")
                if writes:
                    all_reads = False
                label = {"search": "Searched your mailbox", "read": "Read the email", "attachments": "Listed attachments",
                         "send": "Drafted an email", "hand_to_max": "Prepared hand-off to Max", "confirm": "Sent / handed over",
                         "cancel": "Cancelled"}.get(op, f"Mailbox · {op}")
                said = " ".join([message or ""] + [str(h.get("text") or "") for h in (history or []) if h.get("role") == "user"])
                result = mailbox_tool.run(db, args, requested_by=requested_by, actor=actor, turn_id=turn_id,
                                          prev_turn_id=prev_turn_id, user_text=said)
                step(call.id, label, "done" if result.get("outcome") != "error" else "failed", "write" if writes else "read")
                if result.get("outcome") == "needs_confirmation":
                    stop_result = stop_result or {"text": "", "meta": {"outcome": "clarify"}}
                content = json.dumps(result, default=str, ensure_ascii=False)[:14000]
            elif name == "find_portal_endpoints":
                tool_calls_made += 1
                step(call.id, f"Searched portal screens: {str(args.get('query') or '')[:60]}", "done")
                content = json.dumps(portal_api.search(str(args.get("query") or "")), ensure_ascii=False)
            elif name == "describe_portal_endpoint":
                tool_calls_made += 1
                try:
                    content = json.dumps(portal_api.describe(str(args.get("endpoint_id") or "")), ensure_ascii=False)
                except portal_api.PortalApiError as exc:
                    content = json.dumps({"error": str(exc)})
            elif name == "plans":
                tool_calls_made += 1
                op = str(args.get("operation") or "").lower()
                is_read = op in ("find", "show")
                if not is_read:
                    all_reads = False
                label = {"find": "Find plans", "show": f"Plan · {args.get('section') or 'info'}", "confirm": "Save the plan change"}.get(
                    op, f"Plan · {op.replace('_', ' ')}"
                )
                if args.get("plan") and op != "find":
                    label += f" · {str(args.get('plan'))[:40]}"
                _emit(on_progress, {"type": "status", "text": f"{label}…"})
                step(call.id, label, "running", "read" if is_read else "write")
                try:
                    result = _run_plans(db, args, actor=actor, turn_id=turn_id, channel=channel, case_ref=target)
                except Exception as exc:
                    log.exception("max agent: plans tool failed")
                    db.rollback()
                    result = _api_result(f"I could not complete that step: {exc}", "failed", f"plans.{op}")
                result = _choice_outcome(result, choices_before)
                content = _tool_payload(result)
                step(call.id, label, _step_status(result), "read" if is_read else "write", _step_detail(result))
                if not (result.get("meta") or {}).get("internal"):
                    results.append(result)
                if (result.get("meta") or {}).get("outcome") in _STOP_OUTCOMES:
                    stop_result = result
            elif name == "call_portal_endpoint":
                tool_calls_made += 1
                used_generic = True
                ep = portal_api.get_endpoint(str(args.get("endpoint_id") or ""))
                if args.get("confirm_pending") or not ep or ep["risk"] != "read":
                    all_reads = False
                _emit(on_progress, {"type": "status", "text": f"Working on the portal: {(ep or {}).get('area', '')} {(ep or {}).get('name', '')}…"})
                ep_label = f"{str((ep or {}).get('area', '')).replace('_', ' ').capitalize()} · {str((ep or {}).get('name', '')).replace('_', ' ')}".strip(" ·")
                ep_kind = "read" if ep and ep["risk"] == "read" and not args.get("confirm_pending") else "write"
                step(call.id, ep_label or "Portal call", "running", ep_kind)
                try:
                    result = _run_api_call(db, args, actor=actor, turn_id=turn_id, channel=channel, case_ref=target)
                except Exception as exc:
                    log.exception("max agent: generic portal call failed")
                    db.rollback()
                    result = _api_result(f"I could not complete that step: {exc}", "failed", str(args.get("endpoint_id")))
                result = _choice_outcome(result, choices_before)
                content = _tool_payload(result)
                step(call.id, ep_label or "Portal call", _step_status(result), ep_kind, _step_detail(result))
                if not (result.get("meta") or {}).get("internal"):
                    results.append(result)
                if (result.get("meta") or {}).get("outcome") in _STOP_OUTCOMES:
                    stop_result = result
            elif name == "undo_last_change" and _staged_undo(db, actor, turn_id):
                # An undo was proposed last turn and the user answered: this call is their confirmation.
                tool_calls_made += 1
                all_reads = False
                step(call.id, "Undo the last change", "running", "write")
                result = _run_api_call(db, {"confirm_pending": True}, actor=actor, turn_id=turn_id, channel=channel, case_ref=target)
                step(call.id, "Undo the last change", _step_status(result), "write", _step_detail(result))
                results.append(result)
                content = _tool_payload(result)
                if (result.get("meta") or {}).get("outcome") in _STOP_OUTCOMES:
                    stop_result = result
            elif name == "undo_last_change" and not _asks_to_reverse(client, model, history, message or ""):
                content = json.dumps({
                    "outcome": "not_run",
                    "result": "Not run: the user's message does not ask to reverse anything. Don't undo and don't "
                              "mention an error or issue; nothing went wrong. Reply to what they actually said, e.g. "
                              "for a bare 'yes' ask: 'Would you like me to undo the last change, or do something "
                              "else on this case?'",
                })
            elif name == "undo_last_change":
                tool_calls_made += 1
                all_reads = False
                _emit(on_progress, {"type": "status", "text": "Undoing the last change…"})
                step(call.id, "Undo the last change", "running", "write")
                plan_run = _last_plan_run(db, actor)
                if plan_run is not None:
                    result = _undo_plan_run(db, plan_run, actor=actor, turn_id=turn_id, channel=channel, case_ref=target)
                else:
                    result = _answer_undo(db, message=message, case_ref=target, requested_by=requested_by)
                step(call.id, "Undo the last change", _step_status(result), "write", _step_detail(result))
                results.append(result)
                if (result.get("meta") or {}).get("outcome") == "undone":
                    from app.agents.settings_store import set_state

                    set_state(db, _recent_key(actor), [])  # after an undo the same change may be wanted again
                    db.commit()
                content = _tool_payload(result)
                if (result.get("meta") or {}).get("outcome") in _STOP_OUTCOMES:
                    stop_result = result
            elif name == "portal_action":
                action_id = str(args.get("action_id") or "")
                slots = _clean_slots(args.get("slots"))
                if target:
                    slots.setdefault("case_ref_or_portal_id", target)
                instruction = str(args.get("instruction") or message or "").strip()
                if action_id in _ADMIN_ONLY_ACTIONS and channel != "email":
                    from app.integrations.portal_session import acting_user, is_admin

                    who = acting_user()
                    if who and not is_admin(db, who):
                        # The portal itself refuses this for brokers (and words it as "token expired"): say so up
                        # front instead of asking six questions first.
                        tool_calls_made += 1
                        messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps({
                            "outcome": "refused",
                            "result": (
                                f"{_ADMIN_ONLY_ACTIONS[action_id]} is only available to Broker Portal administrators, "
                                "so nothing was changed and no questions are needed. Tell the user that in one or two "
                                "sentences and offer the closest thing a broker CAN do (e.g. request a wanted "
                                "variation from underwriting)."),
                        }, ensure_ascii=False)})
                        continue
                if action_id == "add_custom_variation":
                    _merge_custom_variation_draft(db, actor, slots, history, message, clicked)
                _apply_clicked_card(action_id, slots, clicked)
                if not clicked or clicked.get("kind") != "variation":
                    _restore_variation_pick(action_id, slots, history)
                if version_ref and _same_family(str(slots.get("case_ref_or_portal_id") or ""), version_ref):
                    slots["case_ref_or_portal_id"] = version_ref  # "on v15" means V15 of this case
                draft_note = ""
                if action_id in _follow_draft_actions() and not slots.get("force_new_version"):
                    moved = _open_draft_for(str(slots.get("case_ref_or_portal_id") or ""), draft_cache)
                    if moved:
                        from app.agents.intake.portal_actions.handlers import draft_redirect_sentence

                        slots["case_ref_or_portal_id"] = moved["display_id"]
                        target = current_case = moved["display_id"]
                        draft_note = draft_redirect_sentence(moved)
                bad_keys = _slot_problems(action_id, slots)
                if not bad_keys and str(slots.get("plan_category_id") or "").strip().lower() in ("all", "every", "*", "all categories"):
                    bad_keys = _all_categories_hint(action_id, slots)
                if not bad_keys and action_id not in missing_checked:
                    # A required input is empty: let the model fill it from the conversation once (the user may
                    # have just answered, e.g. "annual limit") before the user is asked for it again.
                    missing_now = _missing_required_slots(action_id, slots)
                    if missing_now:
                        missing_checked.add(action_id)
                        bad_keys = (
                            f"{action_id} is missing slots {missing_now}. If the user gave these values anywhere in "
                            "the conversation (including their latest message, e.g. a variation name), call again with "
                            "them in slots under exactly those names. If they truly have not, call again unchanged and "
                            "the user will be asked."
                        )
                if bad_keys:
                    tool_calls_made += 1
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(
                        {"outcome": "error", "internal": True, "result": bad_keys}, ensure_ascii=False)})
                    continue
                write = _is_write(action_id)
                repeat = bool(slots.pop("repeat", False))
                key = json.dumps([action_id, slots], sort_keys=True, default=str).lower()  # "John" == "JOHN"
                # Changes that always show a preview and wait for a "yes" are never blocked as duplicates: the
                # preview already guards against an accidental repeat (and a stale record must not block them).
                recent = (_recent_write(db, actor, key)
                          if write and not repeat and action_id not in CONFIRM_FIRST_ACTIONS else None)
                if write and key in done_writes:
                    content = json.dumps({"outcome": "skipped", "result": "Already done in this turn; not repeated."})
                elif recent:
                    content = json.dumps({
                        "outcome": "skipped",
                        "result": (
                            f"This exact change was already done {recent['ago']} ({recent['summary']}). Not repeated. "
                            "Tell the user it is already done. Only if the user explicitly asks to do it AGAIN, call "
                            "portal_action with the same slots plus \"repeat\": true."
                        ),
                    }, ensure_ascii=False)
                else:
                    tool_calls_made += 1
                    if write:
                        all_reads = False
                        done_writes.add(key)
                    _emit(on_progress, {"type": "status", "text": f"Working: {_task_stage_label(action_id)}…"})
                    step(call.id, _task_stage_label(action_id), "running", "write" if write else "read")
                    try:
                        gate, slots = _confirm_first(
                            db, action_id, slots, actor=actor, turn_id=turn_id, channel=channel, file_paths=file_paths
                        )
                        result = gate or _answer_ask_max(
                            db,
                            message=instruction,
                            case_ref=target,
                            requested_by=requested_by,
                            history=history,
                            on_progress=None,
                            file_paths=file_paths,
                            preplanned=[{"action_id": action_id, "slots": slots}],
                            channel=channel,
                        )
                    except Exception as exc:  # keep the conversation alive; the model explains the failure
                        log.exception("max agent: %s failed", action_id)
                        db.rollback()
                        result = {
                            "text": f"I could not complete that step: {exc}",
                            "actions": [],
                            "meta": {"action_id": action_id, "outcome": "failed"},
                        }
                    result = _choice_outcome(result, choices_before)
                    if draft_note and draft_note not in str(result.get("text") or ""):
                        result["text"] = f"{draft_note}\n{result.get('text') or ''}".strip()
                    results.append(result)
                    step(call.id, _task_stage_label(action_id), _step_status(result), "write" if write else "read", _step_detail(result))
                    if result.get("case_ref"):
                        current_case = str(result["case_ref"])  # follows a new version when one was created
                    if write and (result.get("meta") or {}).get("outcome") not in (
                        "failed", "clarify", "refused", "needs_confirmation", "pending_approval", "crash"
                    ) and not (result.get("meta") or {}).get("awaiting_slots") \
                            and (result.get("meta") or {}).get("action_id") in (None, action_id):
                        # Only what actually ran: a change turned into something else (e.g. a fetch) is not "done".
                        _remember_write(db, actor, key, str(result.get("text") or "")[:160])
                    content = _tool_payload(result)
                    if action_id in ("case_overview", "case_status") and result.get("case_ref"):
                        extra = _portal_case_facts(str(result["case_ref"]))
                        if extra:
                            content = content + "\nPortal record: " + json.dumps(extra, ensure_ascii=False, default=str)
                    meta = result.get("meta") or {}
                    if meta.get("outcome") in _STOP_OUTCOMES or meta.get("awaiting_case") or meta.get("awaiting_slots"):
                        stop_result = result
            else:
                content = json.dumps({"outcome": "error", "result": f"Unknown tool {name}."})
            messages.append({"role": "tool", "tool_call_id": call.id, "content": content})

        if stop_result is not None:
            # The user has to answer, confirm or approve before anything else happens.
            break
    else:
        log.info("max agent: hit %d rounds", MAX_ROUNDS)

    executed = any((r.get("meta") or {}).get("outcome") in ("executed", "undone") for r in results)
    if executed:
        _save_custom_variation_draft(db, actor, {}, clear=True)  # a saved change ends any half-asked variation
    failed_now = any(str(st.get("status")) == "failed" for st in steps if isinstance(st, dict))
    # After a refusal (e.g. a business rule), Max's reply explains the options: keep it, don't swap in cards.
    if asks_plan_category and final_text and current_case and not executed and not failed_now and not _choices.count():
        # The model asked which plan category in words: show the case's real categories as cards instead
        # (it can't know them, and it has guessed "A, B or C" for a two-category case).
        try:
            from app.agents.intake.portal_actions.handlers import (
                get_case_overview, offer_plan_categories, overview_category_ids, resolve_portal_ids,
            )

            ov = get_case_overview(resolve_portal_ids(current_case)[0])
            cats = overview_category_ids(ov)
            if len(cats) > 1:
                offer_plan_categories(ov, cats, "Which plan category?")
        except Exception:
            log.debug("plan category cards failed", exc_info=True)
    picked = _choices.take()
    if new_case_form is not None:
        return {
            "text": final_text or "Here's the New case form. Attach the census (or type the members) and the TOB, then Create.",
            "case_ref": None,
            "actions": [],
            "meta": {"action_id": "create_case", "outcome": "clarify", "agent": True, "steps": steps,
                     "new_case_form": new_case_form},
        }
    if not results or all((r.get("meta") or {}).get("read") for r in results):
        # Pure conversation, a question back to the user, or an answer built from generic reads.
        text = final_text or "Sorry, I didn't catch that. What would you like me to do on the Broker Portal?"
        list_actions = [{"label": f"Open {r}", "to": f"/intake/cases/{r}"} for r in listed_refs]
        return _with_choices({
            "text": text,
            "case_ref": current_case,
            "actions": list_actions,
            "meta": {
                "action_id": "list_cases" if listed_refs else ("chat" if not results else "api:read"),
                "outcome": "no_portal_action" if text.strip() == NO_ACTION else "answered",
                "agent": True,
                "tools_used": tool_calls_made,
                "steps": steps,
            },
        }, picked, channel, history, message, db, actor)
    combined = _combine(results, final_text, all_reads, used_generic)
    combined.setdefault("meta", {})["steps"] = steps
    return _with_choices(combined, picked, channel, history, message, db, actor)


def _all_categories_hint(action_id: str, slots: Dict[str, Any]) -> str:
    """plan_category_id "all": tell the model the case's real categories so it calls once per category."""
    try:
        from app.agents.intake.portal_actions.handlers import (
            get_case_overview, overview_category_ids, resolve_portal_ids,
        )

        cats = overview_category_ids(get_case_overview(resolve_portal_ids(str(slots.get("case_ref_or_portal_id") or ""))[0]))
    except Exception as exc:  # noqa: BLE001
        return f"Could not read the case's plan categories ({exc}). Ask the user which category."
    letters = [chr(ord("A") + int(c) - 1) for c in cats if 0 < int(c) <= 26]
    return (f"This case has plan categories {', '.join(letters)}. Call {action_id} once for EACH of them with "
            "plan_category_id set to that letter and the same other slots; then report per category.")


_CV_CATEGORY_KEYS = ("category", "categoryName", "category_name", "categoryID", "category_id", "variationCategoryID")


def _cv_draft_key(actor: str) -> str:
    return f"max_custom_variation_draft:{actor}"


def _merge_custom_variation_draft(db: Session, actor: str, slots: Dict[str, Any],
                                  history: Optional[List[Dict[str, Any]]], message: str,
                                  card: Optional[Dict[str, Any]]) -> None:
    """Custom variation details are asked one per turn: keep every answer so far (the model may drop earlier
    ones), and take the category from the card the user clicked / the reply to the category question."""
    import time as _t
    from app.agents.settings_store import get_state

    cv = slots.get("custom_variation")
    cv = dict(cv) if isinstance(cv, dict) else {}
    # The model's own values first: what it filled in without the user saying it is dropped (then asked).
    _drop_unsaid_custom_variation_values(cv, history, message)
    case = str(slots.get("case_ref_or_portal_id") or "")
    try:
        draft = get_state(db, _cv_draft_key(actor)) or {}
    except Exception:
        draft = {}
    old = draft.get("cv") or {}
    same_variation = not cv.get("name") or not old.get("name") or (
        " ".join(str(cv["name"]).lower().split()) == " ".join(str(old["name"]).lower().split()))
    # Only while Max is still asking this variation's details: a new request starts from scratch.
    if (draft and same_variation and _cv_flow_active(history) and _t.time() - float(draft.get("at") or 0) < 3600
            and (not case or draft.get("case") in ("", case))):
        for k, v in (draft.get("cv") or {}).items():
            if cv.get(k) in (None, ""):
                cv[k] = v
        # The category the user already chose wins over whatever the model put in these fields this turn
        # (it has re-sent the name or the coverage there, which made Max ask for the category again).
        if any(old.get(k) for k in _CV_CATEGORY_KEYS):
            for k in _CV_CATEGORY_KEYS:
                cv.pop(k, None)
                if old.get(k):
                    cv[k] = old[k]
        if not case and draft.get("case"):
            slots["case_ref_or_portal_id"] = draft["case"]
    if card and card.get("kind") == "category" and str(card.get("id") or "").isdigit():
        for k in _CV_CATEGORY_KEYS:
            cv.pop(k, None)
        cv["categoryID"] = int(card["id"])
        cv["category"] = str(card.get("title") or "")
    elif _asked_last_turn(history, "Which variation category does") or _asked_last_turn(history, "Which category does"):
        from app.agents.intake.portal_actions.handlers import match_category

        hit, _related = match_category(message or "")
        if hit:
            for k in _CV_CATEGORY_KEYS:
                cv.pop(k, None)
            cv["categoryID"] = int(hit["id"])
            cv["category"] = hit["name"]
        elif not any(cv.get(k) for k in _CV_CATEGORY_KEYS) and 0 < len((message or "").strip()) <= 120:
            cv["category"] = message.strip()  # not a portal category: filed under the closest one (AI), shown in preview
    else:
        # Answered in an earlier turn that Max handled without the tool (e.g. it asked the next question itself):
        # the user's answer wins over whatever the model put in the category fields.
        answer = _answer_to_category_question(history)
        if answer:
            from app.agents.intake.portal_actions.handlers import match_category

            hit, _related = match_category(answer)
            if hit:
                for k in _CV_CATEGORY_KEYS:
                    cv.pop(k, None)
                cv["categoryID"] = int(hit["id"])
                cv["category"] = hit["name"]
    slots["custom_variation"] = cv
    _save_custom_variation_draft(db, actor, slots)


# Portal endpoints that check the administrator role inside the service (not visible in the controller attributes).
_ADMIN_ONLY_ACTIONS = {"add_custom_variation": "Adding a custom variation"}

_VERSION_SHORTHAND = re.compile(r"(?i)\b(?:v|version\s*)(\d{1,3})\b")


def _family_base(ref: str) -> str:
    return re.sub(r"(?i)-V\d+$", "", re.sub(r"\s+", "", ref or "")).upper()


def _same_family(a: str, b: str) -> bool:
    return bool(a) and bool(b) and _family_base(a) == _family_base(b)


def _version_shorthand(message: str, current: Optional[str]) -> Optional[str]:
    """ "on v15" / "version 15" while a CS-…-Vn case is open → that version of the same case."""
    if not re.fullmatch(r"(?i)CS-.+-V\d+", re.sub(r"\s+", "", current or "")):
        return None
    base = _family_base(current or "")
    found = {m.group(1) for m in _VERSION_SHORTHAND.finditer(message or "")}
    if len(found) != 1:
        return None
    return f"{base}-V{int(found.pop())}"


def _follow_draft_actions() -> frozenset:
    from app.agents.intake.portal_actions.handlers import VERSIONED_EDIT_ACTIONS

    return frozenset(VERSIONED_EDIT_ACTIONS | {"send_offer_letter"})


def _open_draft_for(ref: str, cache: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The family's open Draft version when ``ref`` is already sent (Emailed / Confirmed); None otherwise."""
    key = re.sub(r"\s+", "", ref or "").upper()
    if not key:
        return None
    if key not in cache:
        try:
            from app.agents.intake.portal_actions.handlers import open_draft_version, resolve_portal_ids

            cache[key] = open_draft_version(resolve_portal_ids(key)[0])
        except Exception:
            log.debug("open draft lookup failed for %s", key, exc_info=True)
            cache[key] = None
    return cache[key]

_CV_QUESTION_MARKERS = (
    "custom variation", "variation category", "additional premium", "percentage or a fixed", "reduces the premium",
    "plan category should", "coverage", "ready to add custom variation",
)


def _answer_to_category_question(history: Optional[List[Dict[str, Any]]]) -> str:
    """The user's reply to the latest "Which variation category does …" question of this custom-variation flow."""
    items = list(history or [])
    for i in range(len(items) - 1, -1, -1):
        role = str(items[i].get("role") or "")
        text = str(items[i].get("text") or items[i].get("content") or "").strip()
        if role in ("assistant", "agent", "max"):
            if text.startswith(("Which variation category does", "Which category does")):
                nxt = items[i + 1] if i + 1 < len(items) else {}
                if str(nxt.get("role") or "") == "user":
                    return str(nxt.get("text") or nxt.get("content") or "").strip()
                return ""
            if not any(m in text.lower() for m in _CV_QUESTION_MARKERS):
                return ""  # an unrelated reply in between: a different conversation
    return ""


def _cv_flow_active(history: Optional[List[Dict[str, Any]]]) -> bool:
    """Max's previous reply was one of the custom-variation questions (or its preview)."""
    for h in reversed(history or []):
        if str(h.get("role") or "") in ("assistant", "agent", "max"):
            last = str(h.get("text") or h.get("content") or "").lower()
            return any(m in last for m in _CV_QUESTION_MARKERS)
    return False


def _drop_unsaid_custom_variation_values(cv: Dict[str, Any], history: Optional[List[Dict[str, Any]]],
                                         message: str) -> None:
    """Premium, percentage/fixed and reduction/addition must come from the user: the model has filled the
    premium with the coverage amount and "fixed, addition" on its own. Unsupported values are asked instead."""
    said = " ".join([str(h.get("text") or h.get("content") or "") for h in (history or [])
                     if str(h.get("role") or "") == "user"] + [message or ""]).lower()
    numbers = {float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", said)}
    coverage = str(cv.get("coverage") or cv.get("value") or cv.get("description") or "")
    cov_nums = {float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", coverage)}
    for k in ("premium", "additionalPremium"):
        v = cv.get(k)
        try:
            num = float(str(v).replace(",", "").replace("%", "").strip())
        except (TypeError, ValueError):
            continue  # not a number: the handler says so and asks again
        same_as_coverage = num in cov_nums and not re.search(r"premium|rate|charge|cost|price", said)
        if num <= 0 or num not in numbers or same_as_coverage:
            cv.pop(k, None)
    if not re.search(r"%|percent|fixed|flat|absolute", said):
        for k in ("isPercentage", "is_percentage", "percentage"):
            cv.pop(k, None)
    if not re.search(r"reduc|discount|decreas|lower|less|minus|deduct|adds? to|added|addition|increas|raise|extra|"
                     r"surcharge|loading|plus|on top", said):
        for k in ("isReduction", "is_reduction", "reduction"):
            cv.pop(k, None)


def _save_custom_variation_draft(db: Session, actor: str, slots: Dict[str, Any], clear: bool = False) -> None:
    import time as _t
    from app.agents.settings_store import set_state

    try:
        value = {} if clear else {"at": _t.time(), "case": str(slots.get("case_ref_or_portal_id") or ""),
                                  "cv": slots.get("custom_variation") or {}}
        set_state(db, _cv_draft_key(actor), value)
        db.commit()
    except Exception:
        db.rollback()
        log.warning("max agent: could not save the custom variation draft", exc_info=True)


def _asked_last_turn(history: Optional[List[Dict[str, Any]]], question: str) -> bool:
    """Max's previous reply was this same question: the user's answer didn't fit any of the options."""
    for h in reversed(history or []):
        if str(h.get("role") or "") in ("assistant", "agent", "max"):
            return str(h.get("text") or h.get("content") or "").strip().startswith(question.strip())
    return False


def _offered_key(actor: str) -> str:
    return f"max_last_choices:{actor}"


def _remember_offered(db: Session, actor: str, picked: List[Dict[str, Any]], question_text: str) -> None:
    from app.agents.settings_store import set_state

    try:
        lines = []
        for c in picked:
            lines.append(f"Q: {c.get('question')}")
            for n, it in enumerate((c.get("items") or [])[:30], 1):
                det = "; ".join(f"{d['label']}: {d['value']}" for d in it.get("details") or [])
                lines.append(f"{n}. {it.get('title')}" + (f" ({it.get('subtitle')})" if it.get("subtitle") else "")
                             + (f" — {det}" if det else "") + f" → reply: {it.get('reply')}")
        items = [{"kind": c.get("kind"), "id": it.get("id"), "title": it.get("title"), "reply": it.get("reply")}
                 for c in picked for it in (c.get("items") or [])[:60]]
        set_state(db, _offered_key(actor), {"asked": question_text[:200], "text": "\n".join(lines)[:6000],
                                            "items": items})
        db.commit()
    except Exception:
        log.debug("remember choices failed", exc_info=True)
        db.rollback()


def _clicked_card(db: Session, actor: str, history: Optional[List[Dict[str, Any]]], message: str) -> Optional[Dict[str, Any]]:
    """The option card the user clicked: their message is exactly that card's reply text (no guessing)."""
    if not _last_offered(db, actor, history):
        return None
    from app.agents.settings_store import get_state

    try:
        st = get_state(db, _offered_key(actor)) or {}
    except Exception:
        return None
    said = " ".join((message or "").split())
    for it in st.get("items") or []:
        if it.get("reply") and " ".join(str(it["reply"]).split()) == said:
            return it
    return None


def _apply_clicked_card(action_id: str, slots: Dict[str, Any], card: Optional[Dict[str, Any]]) -> None:
    """A clicked variation card names one exact option: pass its ID, whatever name the model wrote."""
    if not card or card.get("kind") != "variation" or card.get("id") in (None, ""):
        return
    if action_id not in ("assign_variations", "remove_variations"):
        return
    exact = f"ID {card['id']}"
    title = " ".join(str(card.get("title") or "").lower().split())
    names = [str(n) for n in (slots.get("variation_names") or []) if str(n).strip()]
    out, swapped = [], False
    for n in names:
        low = " ".join(n.lower().split())
        if not swapped and (low.startswith("id ") or (title and (low in title or title in low))):
            out.append(exact)
            swapped = True
        else:
            out.append(n)
    if not swapped:
        out.insert(0, exact)
    slots["variation_names"] = list(dict.fromkeys(out))
    cat = re.search(r"\bin Category ([A-Z])\b", str(card.get("reply") or ""))
    if cat and slots.get("plan_category_id") in (None, "") and not slots.get("member_names"):
        slots["plan_category_id"] = ord(cat.group(1)) - ord("A") + 1


_PICKED_VARIATION = re.compile(r"(?i)\b(?:assign|remove) variation ID (-?\d+) \(([^)]*)\)")
_SETTING_REFUSAL = re.compile(
    r"(?i)\b(?:turned off|switched off|disabled|not (?:enabled|allowed))\b[^.]*\b(?:settings?|Ask Max)\b"
    r"|\b(?:is|are|was|were|has been|have been) already\b|\balready (?:set|assigned|added|removed|applied|updated|on)\b"
)


def _restore_variation_pick(action_id: str, slots: Dict[str, Any], history: Optional[List[Dict[str, Any]]]) -> None:
    """A variation picked from cards a few messages ago stays picked: after the user then answers another question
    (e.g. the plan category) the model tends to pass its name again, which can fit several options."""
    if action_id not in ("assign_variations", "remove_variations"):
        return
    names = [str(n) for n in (slots.get("variation_names") or []) if str(n).strip()]
    if not names or all(re.search(r"(?i)\bid\s*-?\d", n) for n in names):
        return
    users = [str(h.get("text") or h.get("content") or "") for h in (history or [])
             if str(h.get("role") or "") == "user"][-4:]
    picks = [m for u in reversed(users) for m in _PICKED_VARIATION.finditer(u)]
    if not picks:
        return

    def norm(s: str) -> str:
        return " ".join(re.sub(r"[^a-z0-9%+.,]+", " ", s.lower()).split())

    out = []
    for n in names:
        hit = next((m for m in picks if norm(n) and (norm(n) in norm(m.group(2)) or norm(m.group(2)) in norm(n))), None)
        out.append(f"ID {hit.group(1)} ({hit.group(2)})" if hit and not re.search(r"(?i)\bid\s*-?\d", n) else n)
    slots["variation_names"] = list(dict.fromkeys(out))


def _last_offered(db: Session, actor: str, history: Optional[List[Dict[str, Any]]]) -> str:
    """The options from Max's previous reply, if that reply was the question they belong to."""
    from app.agents.settings_store import get_state

    try:
        st = get_state(db, _offered_key(actor)) or {}
    except Exception:
        return ""
    asked = str(st.get("asked") or "")
    last = next((str(h.get("text") or h.get("content") or "") for h in reversed(history or [])
                 if str(h.get("role") or "") in ("assistant", "agent", "max")), "")
    return str(st.get("text") or "") if asked and asked[:60] in last else ""


def _with_choices(out: Dict[str, Any], picked: List[Dict[str, Any]], channel: str,
                  history: Optional[List[Dict[str, Any]]] = None, message: str = "",
                  db: Optional[Session] = None, actor: str = "") -> Dict[str, Any]:
    """Attach the turn's choices. In chat they are cards, so the text is just the question; email gets a list."""
    if not picked:
        return out
    from app.agents.intake.choices import as_text

    meta = out.setdefault("meta", {})
    if meta.get("outcome") in ("executed", "undone"):
        return out  # a change was made this turn: report it; a leftover pick is not the answer
    meta["choices"] = picked
    meta["outcome"] = "clarify"
    if channel == "email":
        lists = "\n\n".join(f"{c['question']}\n{as_text(c)}" for c in picked)
        out["text"] = f"{lists}\n\nReply with the number or the ID of the one you want."
    else:
        c = picked[-1]
        extra = " Start typing to see matching categories." if c.get("typeahead") else ""
        out["text"] = f"{c['question']}{extra}"
        if _asked_last_turn(history, c["question"]) and not c.get("typeahead"):
            # Same question again: say why, and name the options in text too (no guessing loop).
            names = ", ".join(str(i.get("title")) for i in (c.get("items") or [])[:6])
            said = (message or "").strip()[:60]
            out["text"] = (f"“{said}” doesn't match any of the options on this case ({names}). "
                           f"{c['question']}") if said else out["text"]
    if db is not None and actor:
        _remember_offered(db, actor, picked, picked[-1]["question"])
    return out
