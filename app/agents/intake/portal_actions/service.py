"""Entry point used by email pipeline and Ask Max import."""
from __future__ import annotations

from typing import Any, List, Optional

from sqlalchemy.orm import Session

from app.agents.intake.ask_understand import understand_ask_max
from app.agents.intake.envelope import IntakeEnvelope
from app.agents.intake.portal_actions.email_reads import handle_email_read, is_email_read_action
from app.agents.intake.portal_actions.executor import ActionResult, gate_and_run
from app.agents.intake.portal_actions.router import route_intent
from app.agents.models import CaseStatus, Channel, EmailClassification, InboundMessage, IntakeCase
from app.agents.settings_store import get_setting


def _email_history(db: Session, case: Optional[IntakeCase], message: InboundMessage, limit: int = 8) -> List[dict]:
    """Earlier emails on this case (broker ↔ Max), oldest first, as chat turns for the agent."""
    if case is None:
        return []
    import html as html_mod
    import re

    from app.agents.models import OutboundRequest

    turns: List[tuple] = []
    inbound = (
        db.query(InboundMessage)
        .filter(InboundMessage.case_id == case.id, InboundMessage.id != message.id)
        .order_by(InboundMessage.id.desc())
        .limit(limit)
        .all()
    )
    for m in inbound:
        body = (m.body_text or "").strip()
        # Keep the sender's own note, not the quoted chain below it.
        body = re.split(r"\n(?:On .{5,120}wrote:|-{2,} ?Original Message|From: )", body, maxsplit=1)[0]
        turns.append((m.received_at or m.created_at, "user", body[:1500]))
    outbound = (
        db.query(OutboundRequest)
        .filter(OutboundRequest.case_id == case.id)
        .order_by(OutboundRequest.id.desc())
        .limit(limit)
        .all()
    )
    for r in outbound:
        text = re.sub(r"<[^>]+>", " ", r.body or "")
        text = re.sub(r"\s+", " ", html_mod.unescape(text)).strip()
        turns.append((r.created_at, "agent", text[:1500]))
    turns = [t for t in turns if t[2]]
    turns.sort(key=lambda t: (t[0] is None, t[0]))
    return [{"role": role, "text": text, "case_ref": case.case_ref} for _, role, text in turns[-limit:]]


def _run_email_agent(
    db: Session,
    *,
    case: Optional[IntakeCase],
    message: InboundMessage,
    text: str,
    sender: Optional[str],
    file_paths: Optional[List[str]] = None,
) -> Optional[dict]:
    from app.agents.intake.max_agent import AgentUnavailable, agent_enabled, run_agent

    files = [p for p in (file_paths or []) if p]
    ask = (text or "").strip() or ("(The broker sent attachment(s) with no message text.)" if files else "")
    if not agent_enabled() or not ask:
        return None
    try:
        return run_agent(
            db,
            message=ask,
            case_ref=case.case_ref if case else None,
            requested_by=sender,
            history=_email_history(db, case, message),
            file_paths=files,
            channel="email",
        )
    except AgentUnavailable:
        return None
    except Exception as exc:  # never lose an email: fall back to the legacy router
        print(f"DEBUG: email agent failed, using legacy router: {exc}")
        db.rollback()
        return None


def handle_portal_intent(
    db: Session,
    *,
    case: Optional[IntakeCase],
    message: InboundMessage,
    envelope: IntakeEnvelope,
    cfg: Any,
    body_details: Optional[dict] = None,
    has_new_census: bool = False,
    has_tob: bool = False,
    channel: str = "email",
    census_file_path: Optional[str] = None,
    tob_paths: Optional[List[str]] = None,
) -> Optional[ActionResult]:
    """
    Detect Broker Portal intents (assign variation, clone, status, …).

    Returns ActionResult when handled (clarify / approve / execute / disabled).
    Returns None when intake create/advance should continue as usual.
    """
    if envelope.channel != Channel.EMAIL and channel == "email":
        return None

    # Fresh quote materials → leave to create-case pipeline. Files for a case that is already on the portal
    # ("update the TOB on CS-…", "here is the new census") go to Max, who decides; if it isn't a portal
    # request the agent says so and the pipeline carries on.
    on_portal = bool(case and case.portal_case_id)
    if (has_tob and not on_portal) or (has_new_census and not on_portal):
        pending = (case.details or {}).get("pending_action") if case else None
        if not pending:
            return None

    # Matched only because the same member list was sent again: a repeat quote request, not an instruction.
    if message.match_method == "census_fingerprint":
        return None

    text = (envelope.latest_text or envelope.body_text or message.body_text or "").strip()
    # A forwarded client thread is evidence, not an instruction: only the broker's own note can ask for an action.
    if getattr(envelope, "is_forward", False) and text.startswith("(The broker forwarded an email thread"):
        return None
    pending = (case.details or {}).get("pending_action") if case else None
    classification = message.classification

    should_route = bool(pending) or ((has_tob or has_new_census) and on_portal) or classification in (
        EmailClassification.QUERY,
        EmailClassification.FOLLOW_UP,
        EmailClassification.ENQUIRY,
    )
    if not should_route:
        return None

    # Max AI agent (same brain as Ask Max): reads the email thread, does the portal work end to end,
    # asks the broker for anything missing, and replies by email. Legacy routing below is the fallback.
    agent_out = _run_email_agent(db, case=case, message=message, text=text, sender=envelope.sender_email,
                                 file_paths=[census_file_path, *(tob_paths or [])])
    if agent_out is not None:
        meta = agent_out.get("meta") or {}
        if meta.get("outcome") == "no_portal_action":
            return None  # not a portal request: the intake pipeline carries on as usual
        if case is None:
            from app.agents.intake.pipeline import _create_local_case

            case = _create_local_case(db, envelope, body_details or {}, message, CaseStatus.ENQUIRY)
            message.case_id = case.id
            message.match_method = message.match_method or "portal_action"
        from app.agents.intake.portal_actions.executor import _queue_clarify

        reply = str(agent_out.get("text") or "").strip() or "Done."
        _queue_clarify(db, case, message, cfg, reply)
        outcome = {
            "clarify": "portal_action_clarify",
            "needs_confirmation": "portal_action_clarify",
            "pending_approval": "portal_action_queued",
            "undo_pending_approval": "portal_action_queued",
            "failed": "portal_action_failed",
            "refused": "portal_action_disabled",
        }.get(str(meta.get("outcome") or ""), "portal_action_agent")
        return ActionResult(True, outcome, {"agent": True, **meta}, case=case, reply_text=reply)

    if text or census_file_path or tob_paths:
        # The agent could not answer (AI service down or an error). No keyword router in its place: a wrong
        # guess could change the wrong case. A colleague picks the email up from the review queue.
        if case is None:
            from app.agents.intake.pipeline import _create_local_case

            case = _create_local_case(db, envelope, body_details or {}, message, CaseStatus.ENQUIRY)
            message.case_id = case.id
            message.match_method = message.match_method or "portal_action"
        from app.agents.models import ReviewItem, ReviewReason, ReviewStatus

        db.add(ReviewItem(
            case_id=case.id,
            reason=ReviewReason.HUMAN_HANDOFF,
            summary=f"Max couldn't process this email (AI service unavailable). Please handle it: {(text or '(attachments only)')[:300]}",
            payload={"message_id": message.id, "sender": envelope.sender_email, "agent_unavailable": True},
            status=ReviewStatus.OPEN,
        ))
        return ActionResult(True, "portal_action_handoff", {"agent": False, "agent_unavailable": True}, case=case,
                            reply_text=None)

    # Legacy router below runs only for an email with no text of its own (attachments only).
    # Email parity with Ask Max: undo last portal write
    try:
        from app.agents.intake.ask_max import _UNDO_RE, _answer_undo

        if _UNDO_RE.search(text or ""):
            if case is None:
                from app.agents.intake.pipeline import _create_local_case

                case = _create_local_case(db, envelope, body_details or {}, message, CaseStatus.ENQUIRY)
                message.case_id = case.id
            out = _answer_undo(
                db,
                message=text,
                case_ref=case.case_ref if case else None,
                requested_by=envelope.sender_email,
            )
            reply = str(out.get("text") or "Undo processed.")
            from app.agents.intake.portal_actions.executor import _queue_clarify

            _queue_clarify(db, case, message, cfg, reply)
            return ActionResult(
                True,
                "portal_action_undone" if out.get("meta", {}).get("outcome") != "undo_pending_approval" else "portal_action_queued",
                {"action_id": "undo", **(out.get("meta") or {})},
                case=case,
                reply_text=reply,
            )
    except Exception as exc:
        print(f"DEBUG: email undo failed: {exc}")

    auto_thread = bool(get_setting(db, "auto_resolve_case_from_thread"))
    known_portal = case.portal_case_id if (case and auto_thread) else None
    known_ref = case.case_ref if case else None
    max_chars = int(getattr(cfg, "max_llm_input_chars", 8000) or 8000)

    # Drop sticky pending when the broker changed subject mid-thread.
    try:
        from app.agents.intake.ask_max import _is_clear_topic_switch

        if (
            isinstance(pending, dict)
            and pending.get("action_id")
            and _is_clear_topic_switch(text, str(pending.get("action_id")))
        ):
            from app.agents.intake.portal_actions.executor import _clear_pending

            if case is not None:
                _clear_pending(case)
            pending = None
    except Exception:
        pass

    pending_action_id = pending.get("action_id") if isinstance(pending, dict) else None

    # Same as Ask Max: LLM plans EVERY task first (tasks[]). Heuristics / write-router are fallback only.
    routed = understand_ask_max(
        text,
        pending=pending,
        known_case_ref=known_ref,
        known_portal_id=str(known_portal) if known_portal else None,
        max_chars=min(max_chars, 4000),
    )
    llm_tasks = [t for t in (routed.get("tasks") or []) if isinstance(t, dict) and t.get("action_id")]
    action_id = routed.get("action_id")
    unavailable = str(routed.get("reason") or "").startswith("understand_unavailable")

    if (not action_id and not llm_tasks) or unavailable:
        # Fallback write router when understander is down / empty — never replace a valid LLM plan.
        write_routed = route_intent(
            text,
            pending=pending,
            known_case_ref=known_ref,
            known_portal_id=str(known_portal) if known_portal else None,
            max_chars=max_chars,
        )
        if write_routed.get("action_id"):
            routed = write_routed
            action_id = write_routed.get("action_id")
            llm_tasks = [{"action_id": action_id, "slots": dict(write_routed.get("slots") or {})}]

    # Sticky pending must not keep "check compliance" when the broker says "fix it".
    if action_id == "get_compliance_issues":
        try:
            from app.agents.intake.ask_max import _heuristic_action

            if _heuristic_action(text) == "fix_compliance":
                action_id = "fix_compliance"
                routed = {**routed, "action_id": action_id, "confidence": max(float(routed.get("confidence") or 0), 0.95)}
                llm_tasks = [{"action_id": action_id, "slots": dict(routed.get("slots") or {})}]
        except Exception:
            pass

    if action_id and not llm_tasks:
        llm_tasks = [{"action_id": action_id, "slots": dict(routed.get("slots") or {})}]
    if llm_tasks and not action_id:
        action_id = str(llm_tasks[0]["action_id"])

    if not action_id:
        return None

    # Require reasonable confidence on fresh read intents so casual greetings stay conversational.
    if is_email_read_action(action_id) and not is_email_read_action(pending_action_id) and len(llm_tasks) <= 1:
        if float(routed.get("confidence") or 0) < 0.6:
            return None

    # Ensure we have an intake case shell to hang pending/clarify on.
    if case is None:
        from app.agents.intake.pipeline import _create_local_case

        case = _create_local_case(db, envelope, body_details or {}, message, CaseStatus.ENQUIRY)
        message.case_id = case.id
        message.match_method = message.match_method or "portal_action"

    slots = dict(routed.get("slots") or {})
    if census_file_path and not slots.get("census_file_path"):
        slots["census_file_path"] = census_file_path
    if action_id == "edit_tob_nl" and not slots.get("tob_instruction"):
        slots["tob_instruction"] = text[:2000]
    if action_id == "edit_tob_nl" and slots.get("plan_category_id") in (None, ""):
        import re as _re

        m_cat = _re.search(r"\bcategor(?:y|ies)\s*([abc]|\d+)\b", text or "", _re.I)
        slots["plan_category_id"] = m_cat.group(1).upper() if m_cat else 1

    # Multi-task plan from LLM — execute every piece (writes + reads); do not skip any listed task.
    if case is not None and len(llm_tasks) > 1:
        from app.agents.intake.ask_max import _run_llm_task_plan
        from app.agents.intake.portal_actions.executor import _queue_clarify

        for t in llm_tasks:
            t.setdefault("slots", {})
            if not t["slots"].get("case_ref_or_portal_id"):
                t["slots"]["case_ref_or_portal_id"] = (
                    slots.get("case_ref_or_portal_id") or known_ref or case.case_ref
                )
            if census_file_path and not t["slots"].get("census_file_path"):
                t["slots"]["census_file_path"] = census_file_path

        plan_out = _run_llm_task_plan(
            db,
            case=case,
            tasks=llm_tasks,
            text=text,
            raw=text,
            requested_by=envelope.sender_email,
            routed=routed,
        )
        if plan_out is not None:
            reply = str(plan_out.get("text") or "I planned the steps for your email.")
            _queue_clarify(db, case, message, cfg, reply)
            return ActionResult(
                True,
                "portal_action_multi_task",
                {
                    "action_id": action_id,
                    "tasks": (plan_out.get("meta") or {}).get("tasks"),
                    "task_plan": (plan_out.get("meta") or {}).get("task_plan"),
                    **(plan_out.get("meta") or {}),
                },
                case=case,
                reply_text=reply,
            )

    if is_email_read_action(action_id):
        return handle_email_read(
            db,
            action_id=action_id,
            slots=slots,
            text=text,
            case=case,
            message=message,
            cfg=cfg,
            clarifying_question=routed.get("clarifying_question"),
        )

    return gate_and_run(
        db,
        action_id=action_id,
        slots=slots,
        case=case,
        message=message,
        cfg=cfg,
        channel=channel,
        confidence=float(routed.get("confidence") or 0),
    )
