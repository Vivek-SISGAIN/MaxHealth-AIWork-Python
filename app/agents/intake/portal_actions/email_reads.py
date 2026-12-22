"""
Answer read-only Broker Portal questions on email with the exact same intelligence as Ask Max:
loadings, assigned variations, members/census, TOBs, specific case fields (policy start, issuance,
broker, product, network, …), case overview, offer letter PDF, and forwarded thread / ID summary.

When the broker omits the case number, Max asks for it in the same thread and resumes automatically
when they reply (identical to the write-action clarifying flow).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.intake.ask_understand import (
    _VIRTUAL_READS,
    flags_for_read_action,
    is_virtual_read,
)
from app.agents.intake.portal_actions.executor import (
    ActionResult,
    _clear_pending,
    _queue_clarify,
    _save_pending,
)
from app.agents.models import InboundMessage, IntakeCase
from app.agents.settings_store import get_setting

EMAIL_READ_ACTIONS = set(_VIRTUAL_READS) | {
    "list_assigned_variations",
    "list_plan_variations",
    "case_status",
    "get_quotation_summary",
    # Same intelligence as Ask Max — brokers ask these by email too
    "get_compliance_issues",
    "get_offer_readiness",
    "get_case_activity",
    "get_case_versions",
    "compare_versions",
    "get_case_summary",
    "get_census",
    "get_rate_sheet",
    "get_detail_rate_sheet",
    "get_tob",
    "compare_tob",
    "get_renewal_offer",
    "list_case_notes",
    "list_underwriting",
    "get_underwriting_summary",
    "get_matching_premium",
    "list_brokers",
    "get_claim_info",
    "edit_tob",
    "get_underwriting_detail",
    "list_case_documents",
    "list_payments",
    "get_members_by_category",
    "list_product_change_plans",
    "calculate_matching_premium",
    "preview_compliance",
    "list_document_types",
    "list_all_underwriting",
    "list_case_tobs",
    "get_tob_benefits_cache",
    "get_member_plan_benefits",
    "get_offer_letter",
    "download_underwriting_document",
    "list_portal_tasks",
    "search_cases",
    "check_portal_change",
}

_ACTION_LABELS = {
    "show_loadings": "loadings",
    "show_members": "member list",
    "show_tobs": "Table of Benefits (TOB) files",
    "show_case_details": "case details",
    "case_overview": "case overview",
    "case_status": "case status",
    "get_quotation_summary": "quotation summary",
    "list_assigned_variations": "assigned plan variations",
    "list_plan_variations": "plan variation catalog",
    "show_thread_context": "forwarded thread and ID summary",
    "get_offer_letter": "offer letter",
    "search_cases": "portfolio case search",
    "check_portal_change": "portal change status",
    "list_portal_tasks": "portal tasks",
    "compare_versions": "version comparison",
    "get_compliance_issues": "compliance issues",
    "get_offer_readiness": "offer letter readiness",
    "get_case_activity": "case activity",
    "get_case_versions": "case versions",
    "get_case_summary": "case premium summary",
    "get_census": "census file",
    "get_rate_sheet": "rate sheet",
    "get_detail_rate_sheet": "detailed rate sheet",
    "get_tob": "table of benefits",
    "compare_tob": "TOB comparison",
    "get_renewal_offer": "renewal offer",
    "list_case_notes": "case notes",
    "list_underwriting": "underwriting",
    "get_underwriting_summary": "underwriting summary",
    "get_matching_premium": "matching premium",
    "list_brokers": "brokers",
    "get_claim_info": "claim info",
    "edit_tob": "editable TOB",
    "get_underwriting_detail": "underwriting detail",
    "list_case_documents": "portal documents",
    "list_payments": "payments",
    "get_members_by_category": "members by category",
    "list_product_change_plans": "product change plans",
    "calculate_matching_premium": "matching premium calculation",
    "preview_compliance": "compliance preview",
    "list_document_types": "document categories",
    "list_all_underwriting": "underwriting queue",
    "list_case_tobs": "case TOB files",
    "get_tob_benefits_cache": "TOB benefits cache",
    "get_member_plan_benefits": "member plan benefits",
    "download_underwriting_document": "underwriting document",
}


def is_email_read_action(action_id: Optional[str]) -> bool:
    return bool(action_id and (action_id in EMAIL_READ_ACTIONS or is_virtual_read(action_id)))


def format_email_read_reply(action_id: str, case_ref: str, payload: Dict[str, Any]) -> str:
    """Turn Ask Max's structured read payload into a clean, complete email reply (no UI cards)."""
    sections: List[str] = []
    headline = (payload.get("text") or "").strip()
    if headline:
        sections.append(headline)

    # Loadings breakdown
    loadings = payload.get("loadings")
    if isinstance(loadings, dict) and loadings.get("rows"):
        lines = []
        for row in loadings["rows"]:
            label = row.get("label") or row.get("key") or "Loading"
            pct = row.get("percent_label") or (f"{row.get('percent')}%" if row.get("percent") is not None else "—")
            amt = row.get("amount_label")
            lines.append(f"- {label}: {pct}" + (f" ({amt})" if amt else ""))
        total_pct = loadings.get("total_percent_label")
        total_amt = loadings.get("total_amount_label")
        if total_pct or total_amt:
            lines.append(f"- Total loading: {total_pct or '—'}" + (f" ({total_amt})" if total_amt else ""))
        if loadings.get("net_premium_label"):
            lines.append(f"- Net premium: {loadings['net_premium_label']}")
        sections.append("\n".join(lines))

    # Variations breakdown
    variations = payload.get("variations")
    if isinstance(variations, list) and variations:
        var_lines = [r for r in variations if (r.get("kind") or "variation") not in ("base", "total")]
        total_row = next((r for r in variations if r.get("kind") == "total"), None)
        lines = []
        for v in var_lines[:40]:
            name = v.get("name") or v.get("description") or "Variation"
            bits = [b for b in (v.get("category"), v.get("tob_value"), v.get("rate_label"), v.get("amount_label")) if b]
            lines.append(f"- {name}" + (f" — {' · '.join(str(b) for b in bits)}" if bits else ""))
        if len(var_lines) > 40:
            lines.append(f"- … and {len(var_lines) - 40} more variations")
        if total_row and (total_row.get("amount_label") or total_row.get("amount") is not None):
            lines.append(f"- Total variation impact: {total_row.get('amount_label') or total_row.get('amount')}")
        if lines:
            sections.append("\n".join(lines))

    # Members list
    members = payload.get("members")
    if isinstance(members, list) and members:
        lines = []
        for idx, m in enumerate(members[:50], 1):
            name = m.get("full_name") or "Unnamed member"
            bits = [b for b in (m.get("relation"), m.get("dob"), m.get("gender"), m.get("nationality"), m.get("category")) if b]
            lines.append(f"{idx}. {name}" + (f" ({', '.join(str(b) for b in bits)})" if bits else ""))
        if len(members) > 50:
            lines.append(f"… and {len(members) - 50} more members.")
        sections.append("\n".join(lines))

    # TOB list
    tobs = payload.get("tobs")
    if isinstance(tobs, list) and tobs:
        lines = []
        for t in tobs[:20]:
            name = t.get("name") or "Table of Benefits"
            meta = " · ".join(str(x) for x in (t.get("category"), t.get("insurer"), t.get("product")) if x)
            line = f"- {name}" + (f" ({meta})" if meta else "")
            if t.get("url"):
                line += f"\n  {t['url']}"
            lines.append(line)
        sections.append("\n".join(lines))

    return "\n\n".join(s for s in sections if s).strip() or f"Checked {case_ref} in the Broker Portal."


def handle_email_read(
    db: Session,
    *,
    action_id: str,
    slots: Dict[str, Any],
    text: str,
    case: IntakeCase,
    message: InboundMessage,
    cfg: Any,
    clarifying_question: Optional[str] = None,
) -> ActionResult:
    """Resolve the case (asking the broker if missing), pull live data, and queue/send the email reply."""
    from app.agents.intake.ask_max import (
        _answer_from_portal_context,
        _fetch_offer_letter_for_case,
        _resolve_case,
    )
    from app.agents.intake.case_story import build_case_story

    label = _ACTION_LABELS.get(action_id, "requested details")
    token = (slots.get("case_ref_or_portal_id") or "").strip() or None

    # Portfolio search does not need a single case — answer like Ask Max.
    if action_id == "search_cases":
        from app.agents.intake.ask_max import _search_cases_answer

        payload = _search_cases_answer(db, slots)
        reply_text = str(payload.get("text") or "No matching cases.")
        _clear_pending(case)
        _queue_clarify(db, case, message, cfg, reply_text)
        audit(
            db,
            "portal_read_answered",
            "case",
            case.case_ref,
            case_id=case.id,
            details={"action_id": action_id, "portfolio": True},
        )
        return ActionResult(True, "portal_read_answered", {"action_id": action_id}, case=case, reply_text=reply_text)

    # Resolve target case: explicit CS token first, else the thread's linked portal case.
    target: Optional[IntakeCase] = None
    if token:
        target = _resolve_case(db, token)
    elif case.portal_case_id or action_id == "show_thread_context":
        target = case

    if target is None:
        max_turns = int(get_setting(db, "max_clarifying_turns") or 3)
        pending = (case.details or {}).get("pending_action") or {}
        turns = int(pending.get("clarifying_turns") or 0) + 1
        if turns > max_turns:
            reply = (
                f"I still need the exact case number to look up the {label}. "
                "Please reply with the CS number (for example CS-080926-R109750-V3) whenever you're ready."
            )
            _clear_pending(case)
            _queue_clarify(db, case, message, cfg, reply)
            return ActionResult(True, "portal_action_abandoned", {"action_id": action_id, "missing": ["case_ref_or_portal_id"]}, case=case, reply_text=reply)

        if token:
            question = f"I could not find case {token} in the Broker Portal. Could you confirm the exact CS number so I can check the {label}?"
        else:
            question = clarifying_question or (
                f"Which case number (for example CS-080926-R109750-V3) should I check the {label} for?"
            )
        _save_pending(case, action_id, slots, turns)
        _queue_clarify(db, case, message, cfg, question)
        audit(
            db,
            "portal_action_clarify",
            "case",
            case.case_ref,
            case_id=case.id,
            details={"action_id": action_id, "missing": ["case_ref_or_portal_id"], "token": token, "turn": turns},
        )
        return ActionResult(
            True,
            "portal_action_clarify",
            {"action_id": action_id, "missing": ["case_ref_or_portal_id"], "question": question},
            case=case,
            reply_text=question,
        )

    _clear_pending(case)

    if action_id == "check_portal_change":
        from app.agents.intake.ask_max import _change_status_answer

        payload = _change_status_answer(db, target)
        reply_text = str(payload.get("text") or f"No portal change status for {target.case_ref}.")
        _queue_clarify(db, case, message, cfg, reply_text)
        audit(
            db,
            "portal_read_answered",
            "case",
            target.case_ref,
            case_id=case.id,
            details={"action_id": action_id, "target_case_ref": target.case_ref},
        )
        return ActionResult(True, "portal_read_answered", {"action_id": action_id}, case=case, reply_text=reply_text)

    # Produce the answer using the exact same helpers as Ask Max
    if action_id == "show_thread_context":
        story = build_case_story(target.case_ref, target.client_name, target.details or {}, len(target.members or []))
        reply_text = (
            story
            or f"{target.case_ref} did not come from a forwarded email thread and has no passport or Emirates ID documents on file yet."
        )
        payload: Dict[str, Any] = {"text": reply_text}
    elif action_id == "get_offer_letter":
        payload = _fetch_offer_letter_for_case(db, target)
        reply_text = (payload.get("text") or f"Offer letter for {target.case_ref}.").strip()
        offer = payload.get("offer_letter") or {}
        if offer.get("file_url"):
            reply_text += f"\n\nPortal link: {offer['file_url']}"
    elif action_id in EMAIL_READ_ACTIONS and action_id not in (
        "show_thread_context",
        "get_offer_letter",
        "show_loadings",
        "show_members",
        "show_tobs",
        "show_case_details",
        "case_overview",
        "case_status",
        "get_quotation_summary",
        "list_assigned_variations",
    ):
        # Catalog reads — same handlers as Ask Max (not the overview card dump)
        from app.agents.intake.portal_actions.handlers import PortalActionError, dispatch_action, resolve_portal_ids
        from app.agents.intake.portal_actions.handlers_ext import format_result

        try:
            numeric = str(target.portal_case_id or "").strip()
            if not numeric.isdigit():
                numeric, _ = resolve_portal_ids(target.case_ref)
            result = dispatch_action(action_id, str(numeric), slots)
            reply_text = format_result(action_id, result) if isinstance(result, dict) else str(result)
            if not (reply_text or "").strip():
                reply_text = (result.get("summary") if isinstance(result, dict) else None) or (
                    f"Checked {target.case_ref} in the Broker Portal."
                )
        except PortalActionError as exc:
            reply_text = str(exc)
        except Exception as exc:
            reply_text = f"I couldn't load {label} for {target.case_ref}: {exc}"
        payload = {"text": reply_text}
    else:
        read_flags = flags_for_read_action(action_id)
        detail_fields = slots.get("detail_fields") if isinstance(slots.get("detail_fields"), list) else None
        payload = _answer_from_portal_context(
            db,
            target,
            text,
            flags=read_flags,
            detail_fields=detail_fields,
        ) or {"text": f"Loaded {target.case_ref} from the Broker Portal."}
        reply_text = format_email_read_reply(action_id, target.case_ref, payload)

    _queue_clarify(db, case, message, cfg, reply_text)
    audit(
        db,
        "portal_read_answered",
        "case",
        target.case_ref,
        case_id=case.id,
        details={"action_id": action_id, "target_case_ref": target.case_ref},
    )
    return ActionResult(
        True,
        "portal_read_answered",
        {"action_id": action_id, "target_case_ref": target.case_ref},
        case=case,
        reply_text=reply_text,
    )
