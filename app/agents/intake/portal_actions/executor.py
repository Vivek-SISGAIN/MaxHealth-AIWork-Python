"""Settings gate + execute / review / clarify for portal actions."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.intake.portal_actions.catalog import ACTIONS, get_action
from app.agents.intake.portal_actions.handlers import (
    VERSIONED_EDIT_ACTIONS,
    PortalActionError,
    dispatch_action,
    plan_versioned_edit,
    resolve_portal_ids,
    run_versioned_edit,
)
from app.integrations.broker_case_create import PortalPermissionError
from app.agents.intake.portal_actions.ledger import (
    forget_idempotency,
    mark_undone,
    preview_lines,
    run_write,
    verification_sentence,
)
from app.agents.intake.portal_actions.resolve_case import resolve_intake_case
from app.agents.intake.portal_actions.slots import clarifying_prompt, missing_required, summarize_planned_call
from app.agents.models import (
    InboundMessage,
    IntakeCase,
    PortalActionRun,
    ReviewItem,
    ReviewReason,
    ReviewStatus,
)
from app.agents.settings_store import get_setting


@dataclass
class ActionResult:
    handled: bool
    outcome: str
    details: Dict[str, Any] = field(default_factory=dict)
    case: Optional[IntakeCase] = None
    reply_text: Optional[str] = None


def _action_config(db: Session, action_id: str) -> Dict[str, Any]:
    stored = get_setting(db, "portal_actions") or {}
    defaults = ACTIONS[action_id] if action_id in ACTIONS else None
    base = {"mode": "require_approval", "allow_email": True, "allow_ask_max": True}
    if defaults and defaults.risk == "read":
        base["mode"] = "auto"
    cfg = dict(base)
    if isinstance(stored, dict) and isinstance(stored.get(action_id), dict):
        cfg.update(stored[action_id])
    return cfg


def _idempotency_key(action_id: str, case_key: str, slots: Dict[str, Any]) -> str:
    blob = json.dumps({"a": action_id, "c": case_key, "s": slots}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:40]


def _save_pending(case: IntakeCase, action_id: str, slots: Dict[str, Any], turns: int) -> None:
    details = dict(case.details or {})
    details["pending_action"] = {
        "action_id": action_id,
        "slots": slots,
        "clarifying_turns": turns,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    case.details = details


def _clear_pending(case: IntakeCase) -> None:
    details = dict(case.details or {})
    details.pop("pending_action", None)
    case.details = details


def _queue_clarify(
    db: Session,
    case: IntakeCase,
    message: InboundMessage,
    cfg: Any,
    text: str,
) -> None:
    from app.agents.intake.conversation import signature_html, text_to_html
    from app.agents.models import RequestType
    from app.services import broker_comms
    import html as html_mod

    body = f"{text_to_html(text)}<p>{signature_html(cfg.assistant_name)}<br/><small>Reference: {html_mod.escape(case.case_ref)}</small></p>"
    broker_comms.store_request(
        db,
        case,
        RequestType.CONVERSATION,
        [],
        to_email=message.sender_email,
        reply_to_graph_id=broker_comms._graph_id_from_message(message),
        subject=broker_comms.reply_subject(db, case, message),
        body=body,
        reminder_count=0,
        auto_send=bool(cfg.auto_send and cfg.auto_send_conversation),
    )


def _run_handler(action_id: str, numeric_id: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    from app.integrations.broker_portal_client import get_broker_portal_client

    client = get_broker_portal_client()
    # Stub mode: never hit Broker UAT; still exercise the action path end-to-end.
    if getattr(client, "mode", None) == "stub":
        return client.run_portal_action(action_id, numeric_id, slots)
    if action_id in VERSIONED_EDIT_ACTIONS:
        # Draft → edit in place; Emailed / Confirmed → new version first (never edit a sent quotation).
        return run_versioned_edit(action_id, numeric_id, slots)
    return dispatch_action(action_id, numeric_id, slots)


def precheck_action(
    action_id: str,
    numeric_id: str,
    *,
    force_new_version: bool = False,
) -> Optional[Dict[str, Any]]:
    """Read-only look before queuing/running: how a variation/loading edit would be applied (live portal only)."""
    if action_id not in VERSIONED_EDIT_ACTIONS and action_id not in ("send_offer_letter", "renewal"):
        return None
    from app.integrations.broker_portal_client import get_broker_portal_client

    if getattr(get_broker_portal_client(), "mode", None) == "stub":
        return None
    if action_id == "renewal":
        # Portal rule: the RENEWAL button only shows on Emailed or Sold (Confirmed) cases.
        from app.agents.intake.portal_actions.handlers import _STATUS_EMAILED, _STATUS_SOLD, get_case_overview

        try:
            ov = get_case_overview(numeric_id)
            status_id = int(ov.get("caseStatusID") or 0)
        except Exception:
            return None  # can't tell — the portal itself will refuse if not allowed
        if status_id not in (_STATUS_EMAILED, _STATUS_SOLD):
            name = str(ov.get("caseStatusName") or "not Emailed or Confirmed").strip()
            return {
                "mode": "blocked",
                "status_name": name,
                "reason": (
                    f"{ov.get('caseNumber') or 'This case'} is {name}, and the portal only allows a renewal on a case "
                    "that has been Emailed or Confirmed (Sold). Renew the version that was sent or sold instead."
                ),
            }
        return {"mode": "in_place"}
    from app.agents.intake.portal_actions.handlers import draft_redirect_sentence, open_draft_version

    redirect = None
    if not force_new_version:
        try:
            redirect = open_draft_version(str(numeric_id))
        except Exception:
            redirect = None
    if action_id == "send_offer_letter":
        from app.integrations.broker_offer_letter import assert_can_generate_offer_letter

        try:
            assert_can_generate_offer_letter(redirect["case_id"] if redirect else numeric_id)
        except RuntimeError as exc:
            return {"mode": "blocked", "reason": f"I can't generate the offer letter — {exc}.", "status_name": None}
        except Exception:
            return None
        if redirect:
            return {"mode": "in_place", "redirect": redirect, "note": draft_redirect_sentence(redirect)}
        return {"mode": "in_place"}
    try:
        plan = plan_versioned_edit(numeric_id, force_new_version=force_new_version)
    except PortalActionError:
        return None  # can't tell — the run itself re-checks and refuses safely
    if redirect and plan.get("mode") == "new_version":
        return {"mode": "in_place", "redirect": redirect, "note": draft_redirect_sentence(redirect),
                "status_name": "Draft", "display_id": redirect["display_id"]}
    return plan


def version_sentence(result: Optional[Dict[str, Any]]) -> str:
    if not isinstance(result, dict):
        return ""
    if result.get("used_draft") and not result.get("new_version"):
        from app.agents.intake.portal_actions.handlers import draft_redirect_sentence

        return draft_redirect_sentence(result["used_draft"])
    nv = result.get("new_version")
    if not nv:
        return ""
    return (
        f"{nv.get('from_display_id')} was already {nv.get('from_status')}, so I left it untouched and created a new "
        f"version, {nv.get('display_id')}, with your change applied."
    )


def after_portal_action(
    db: Session,
    case: Optional[IntakeCase],
    action_id: str,
    numeric_id: str,
    result: Optional[Dict[str, Any]],
    actor: str = "agent",
) -> Optional[IntakeCase]:
    """
    Bookkeeping after a successful live portal action. Returns the intake case the change now lives on
    (the new version when one was created, otherwise ``case``). Never raises.
    """
    target = case
    try:
        nv = (result or {}).get("new_version") if isinstance(result, dict) else None
        used = (result or {}).get("used_draft") if isinstance(result, dict) else None
        if used and not nv and used.get("display_id"):
            from app.integrations.portal_case_context import ensure_intake_case

            try:
                target = ensure_intake_case(db, str(used["display_id"]))
            except Exception:
                target = case
        if nv and nv.get("display_id"):
            from app.integrations.portal_case_context import ensure_intake_case

            try:
                target = ensure_intake_case(db, str(nv["display_id"]))
            except Exception:
                target = case  # list may lag behind the portal; the case still opens by its CS number later
            audit(
                db,
                "case_version_created",
                "case",
                nv.get("display_id"),
                case_id=case.id if case else None,
                actor=actor,
                details={"action_id": action_id, **nv},
            )
        if action_id == "send_offer_letter":
            from app.agents.case_documents import sync_portal_offer_letter

            if target is not None:
                sync_portal_offer_letter(db, target, str(numeric_id), force=True, actor=actor)
                try:
                    from app.agents.intake import confirmation

                    confirmation.maybe_start_after_offer(db, target)  # the case is Emailed now
                except Exception:
                    pass
        if action_id == "confirm_case" and target is not None:
            from app.agents.intake import confirmation

            confirmation.on_case_confirmed(db, target, result)
        file = (result or {}).get("file") if isinstance(result, dict) else None
        if file and case is not None:
            from app.agents.case_documents import attach_offer_letter, attach_portal_file

            if file.get("as_offer_letter"):
                attach_offer_letter(
                    db, case, filename=str(file.get("filename")), local_path=file.get("storage_path"),
                    file_url=file.get("url"), source="portal", actor=actor,
                )
            else:
                attach_portal_file(db, case, file, actor=actor)
    except Exception:
        pass
    return target


def execute_approved_payload(db: Session, payload: Dict[str, Any], resolved_by: str) -> Dict[str, Any]:
    """Called from review queue when a portal_action item is approved."""
    action_id = payload.get("action_id")
    slots = payload.get("slots") or {}
    numeric_id = str(payload.get("portal_numeric_id") or "")
    if not action_id or not numeric_id:
        raise PortalActionError("Review payload missing action_id or portal_numeric_id")
    case_id = payload.get("intake_case_id")
    case = db.get(IntakeCase, case_id) if case_id else None
    actor = f"user:{resolved_by}"
    undo_of = payload.get("undo_of_run_id")
    display = payload.get("portal_display_id") or numeric_id
    result, run = run_write(
        db,
        action_id=action_id,
        numeric_id=numeric_id,
        display=display,
        slots=slots,
        case=case,
        actor=actor,
        channel="undo" if undo_of else "review",
        undo_of_run_id=undo_of,
        summary=payload.get("plan_summary"),
    )
    if case:
        _clear_pending(case)
    if undo_of:
        original = db.get(PortalActionRun, int(undo_of))
        if original is not None and original.status != "undone":
            mark_undone(original, actor)
            forget_idempotency(case, original.action_id, original.portal_numeric_id, dict(original.slots or {}))
    after_portal_action(db, case, action_id, numeric_id, result, actor=actor)
    audit(
        db,
        "portal_action_executed",
        "case",
        case.case_ref if case else numeric_id,
        case_id=case.id if case else None,
        actor=actor,
        details={"action_id": action_id, "result": result, "via": "review_approval", "run_id": run.id},
    )
    return {
        "outcome": "portal_action_executed",
        "action_id": action_id,
        "result": result,
        "run_id": run.id,
        "verification": run.verification,
    }


def gate_and_run(
    db: Session,
    *,
    action_id: str,
    slots: Dict[str, Any],
    case: IntakeCase,
    message: InboundMessage,
    cfg: Any,
    channel: str = "email",
    confidence: float = 1.0,
) -> ActionResult:
    action = get_action(action_id)
    if action is None:
        return ActionResult(False, "ignored", {"reason": "unknown_action"})
    if action.pipeline_owned:
        # create_case / MAF / merge stay on the intake pipeline — not this executor.
        return ActionResult(False, "pipeline_owned", {"action_id": action_id})

    conf_threshold = float(get_setting(db, "portal_action_confidence_threshold") or 0.7)
    pending_now = (case.details or {}).get("pending_action") or {}
    continuing = pending_now.get("action_id") == action_id
    if confidence < conf_threshold and not continuing:
        # Low confidence on a fresh intent — do not act.
        return ActionResult(False, "low_confidence", {"confidence": confidence})

    settings_cfg = _action_config(db, action_id)
    mode = str(settings_cfg.get("mode") or "require_approval")
    allow = settings_cfg.get("allow_email", True) if channel == "email" else settings_cfg.get("allow_ask_max", True)
    if mode == "off" or not allow:
        reply = f"The action “{action.label}” is turned off in agent settings, so I cannot do that automatically."
        _queue_clarify(db, case, message, cfg, reply)
        return ActionResult(True, "portal_action_disabled", {"action_id": action_id}, case=case, reply_text=reply)

    missing = missing_required(action, slots)
    if missing:
        max_turns = int(get_setting(db, "max_clarifying_turns") or 3)
        pending = (case.details or {}).get("pending_action") or {}
        turns = int(pending.get("clarifying_turns") or 0) + 1
        if turns > max_turns:
            reply = (
                "I still do not have enough detail to run this on the Broker Portal safely. "
                "Please reply with the case number and the missing details, or ask a colleague to do it in the portal."
            )
            _clear_pending(case)
            _queue_clarify(db, case, message, cfg, reply)
            return ActionResult(True, "portal_action_abandoned", {"missing": missing}, case=case, reply_text=reply)

        question = clarifying_prompt(action, missing, slots)
        _save_pending(case, action_id, slots, turns)
        _queue_clarify(db, case, message, cfg, question)
        audit(
            db,
            "portal_action_clarify",
            "case",
            case.case_ref,
            case_id=case.id,
            details={"action_id": action_id, "missing": missing, "slots": slots, "turn": turns},
        )
        return ActionResult(True, "portal_action_clarify", {"missing": missing, "question": question}, case=case, reply_text=question)

    # Resolve portal ids — never invent.
    token = (
        slots.get("case_ref_or_portal_id")
        or slots.get("case_first_version_id")
        or (str(case.portal_case_id) if case and case.portal_case_id else None)
    )
    # compare_versions uses two version ids; still need a numeric for audit/idempotency.
    if action_id == "compare_versions" and slots.get("case_first_version_id"):
        token = str(slots.get("case_first_version_id"))
    resolution = resolve_intake_case(db, str(token) if token is not None else None, fallback=case)
    if resolution.ambiguous:
        names = ", ".join(
            f"{a.get('portal_case_id') or a.get('case_ref')} ({a.get('client') or 'client unknown'})"
            for a in resolution.ambiguous
        )
        question = f"I found more than one matching case ({names}). Which exact CS number should I use?"
        _save_pending(case, action_id, slots, int(((case.details or {}).get("pending_action") or {}).get("clarifying_turns") or 0) + 1)
        _queue_clarify(db, case, message, cfg, question)
        return ActionResult(True, "portal_action_clarify", {"ambiguous": resolution.ambiguous}, case=case, reply_text=question)

    if resolution.error and not (resolution.portal_numeric_id or resolution.portal_display_id):
        question = resolution.error
        _save_pending(case, action_id, slots, int(((case.details or {}).get("pending_action") or {}).get("clarifying_turns") or 0) + 1)
        _queue_clarify(db, case, message, cfg, question)
        return ActionResult(True, "portal_action_clarify", {"error": resolution.error}, case=case, reply_text=question)

    display = resolution.portal_display_id or token
    numeric = resolution.portal_numeric_id
    try:
        if not numeric or not str(numeric).isdigit():
            numeric, display = resolve_portal_ids(str(display or token))
    except PortalPermissionError as exc:
        _queue_clarify(db, case, message, cfg, str(exc))
        return ActionResult(True, "portal_action_denied", {"error": str(exc)}, case=case, reply_text=str(exc))
    except PortalActionError as exc:
        question = str(exc)
        _save_pending(case, action_id, slots, int(((case.details or {}).get("pending_action") or {}).get("clarifying_turns") or 0) + 1)
        _queue_clarify(db, case, message, cfg, question)
        return ActionResult(True, "portal_action_clarify", {"error": question}, case=case, reply_text=question)

    # A plain "confirm this case" needs the confirmation documents first: start that flow instead.
    if action_id == "confirm_case" and not slots.get("documents"):
        try:
            from app.agents.intake import confirmation

            target = resolution.case or case
            if message is not None and target is not None and confirmation.enabled(db) and not confirmation.auto_send(db):
                # Emailed "please confirm": analyse and flag the case for a person; no email goes out on its own.
                if confirmation.hold_for_person(db, target, message):
                    return ActionResult(True, "confirmation_awaiting_send", {}, case=case, reply_text=None)
            redirect = confirmation.start_from_request(db, target, message=message)
        except Exception as exc:
            print(f"DEBUG: confirmation redirect failed: {exc}")
            redirect = None
        if redirect:
            _queue_clarify(db, case, message, cfg, redirect)
            return ActionResult(True, "confirmation_started", {"reply": redirect}, case=case, reply_text=redirect)

    # Same category/member clarify as Ask Max (email was skipping this).
    try:
        from app.agents.intake.ask_max import _clarify_category_and_members

        clarify_scope = _clarify_category_and_members(
            action_id, slots, str(message.body_text or ""), str(numeric)
        )
    except Exception:
        clarify_scope = None
    if clarify_scope:
        _save_pending(
            case,
            action_id,
            slots,
            int(((case.details or {}).get("pending_action") or {}).get("clarifying_turns") or 0) + 1,
        )
        _queue_clarify(db, case, message, cfg, clarify_scope)
        return ActionResult(
            True,
            "portal_action_clarify",
            {"question": clarify_scope, "action_id": action_id},
            case=case,
            reply_text=clarify_scope,
        )

    resolved_meta = {"display_id": display, "numeric_id": numeric}
    plan_summary = summarize_planned_call(action_id, slots, resolved_meta)
    idem = _idempotency_key(action_id, str(numeric), slots)
    details = dict(case.details or {})
    done = details.get("portal_action_idempotency") or {}
    if done.get(idem):
        reply = f"That {action.label.lower()} was already applied for {display}. I will not run it again."
        _queue_clarify(db, case, message, cfg, reply)
        return ActionResult(True, "portal_action_duplicate", {"idempotency": idem}, case=case, reply_text=reply)

    # Draft-only edits: refuse early (nothing to approve) or say a new version will be created.
    base_plan_summary = plan_summary
    precheck = precheck_action(action_id, str(numeric))
    if precheck and precheck.get("mode") == "blocked":
        reply = precheck["reason"]
        _queue_clarify(db, case, message, cfg, reply)
        audit(
            db,
            "portal_action_refused",
            "case",
            case.case_ref,
            case_id=case.id,
            details={"action_id": action_id, "reason": reply, "status": precheck.get("status_name")},
        )
        return ActionResult(True, "portal_action_refused", {"reason": reply}, case=case, reply_text=reply)
    if precheck and precheck.get("mode") == "new_version":
        plan_summary = f"{plan_summary} — {precheck['note']}"

    if mode == "require_approval":
        # Approval shows what will change (read from the portal, nothing written yet).
        preview = preview_lines(action_id, str(numeric), slots)
        if preview:
            plan_summary = f"{plan_summary} — " + "; ".join(preview)
        db.add(
            ReviewItem(
                case_id=case.id,
                message_id=message.id,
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
                    "idempotency": idem,
                    "dry_run": True,
                },
                status=ReviewStatus.OPEN,
            )
        )
        _save_pending(case, action_id, slots, 0)
        reply = (
            f"I have prepared “{action.label}” for {display} and sent it for approval "
            f"({plan_summary}). I will run it on the Broker Portal once approved."
        )
        _queue_clarify(db, case, message, cfg, reply)
        audit(
            db,
            "portal_action_pending_approval",
            "case",
            case.case_ref,
            case_id=case.id,
            details={"action_id": action_id, "summary": plan_summary},
        )
        return ActionResult(True, "portal_action_pending_approval", {"summary": plan_summary}, case=case, reply_text=reply)

    # mode == auto: runs without a confirmation step (settings rule), but is still recorded and verified.
    try:
        result, run = run_write(
            db,
            action_id=action_id,
            numeric_id=str(numeric),
            display=display,
            slots=slots,
            case=case,
            actor=f"email:{message.sender_email or 'unknown'}",
            channel="email",
            summary=base_plan_summary,
        )
    except PortalActionError as exc:
        reply = str(exc) if isinstance(exc, PortalPermissionError) else f"I could not complete “{action.label}” on the portal: {exc}"
        _queue_clarify(db, case, message, cfg, reply)
        audit(
            db,
            "portal_action_failed",
            "case",
            case.case_ref,
            case_id=case.id,
            details={"action_id": action_id, "error": str(exc)},
        )
        return ActionResult(True, "portal_action_failed", {"error": str(exc)}, case=case, reply_text=reply)

    details = dict(case.details or {})
    done = dict(details.get("portal_action_idempotency") or {})
    done[idem] = datetime.now(timezone.utc).isoformat()
    details["portal_action_idempotency"] = done
    case.details = details
    _clear_pending(case)

    if action_id == "clone_version":
        reply = f"Created a new case version from {display}. New portal id: {result.get('new_case_id')}."
    else:
        from app.agents.intake.portal_actions.handlers_ext import format_result

        reply = format_result(action_id, result)
        if action.risk != "read" and reply == "Done.":
            reply = f"Done: {base_plan_summary}"
        file_url = (result.get("file") or {}).get("url") if isinstance(result, dict) else None
        if file_url:
            reply += f"\n\nDownload: {file_url}"
    new_version_note = version_sentence(result)
    if new_version_note:
        reply = f"{reply} {new_version_note}"
    check = verification_sentence(run)
    if check:
        reply = f"{reply}\n{check}"
    after_portal_action(db, case, action_id, str(numeric), result)

    _queue_clarify(db, case, message, cfg, reply)
    audit(
        db,
        "portal_action_executed",
        "case",
        case.case_ref,
        case_id=case.id,
        details={"action_id": action_id, "result": result, "via": "auto", "run_id": run.id},
    )
    return ActionResult(True, "portal_action_executed", {"result": result, "summary": plan_summary}, case=case, reply_text=reply)
