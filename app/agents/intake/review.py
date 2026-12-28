"""
Human review queue: what happens when a reviewer approves or rejects an item.

Messages that need re-running (e.g. a reviewer sets the classification) are re-queued with the
stored envelope, so the reviewer's decision goes through the same pipeline and audit trail.
"""
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.models import (
    CaseStatus,
    EmailClassification,
    InboundMessage,
    IntakeCase,
    MessageStatus,
    ReviewItem,
    ReviewReason,
    ReviewStatus,
)
from app.agents.queue import JobType, enqueue


class ReviewError(ValueError):
    pass


class ReviewBlocked(ReviewError):
    """The case was updated, but the review must stay open so the decision can be retried."""


def _reprocess(db: Session, review: ReviewItem, options: Dict[str, Any]) -> Optional[int]:
    envelope = (review.payload or {}).get("envelope")
    if not envelope:
        raise ReviewError("This review item has no stored message to re-run")
    job = enqueue(
        db,
        JobType.REPROCESS_ENVELOPE,
        {"envelope": envelope, "options": options},
        dedupe_key=f"review:{review.id}:reprocess",
    )
    return job.id if job else None


def _continue_confirmation(db: Session, case: IntakeCase) -> Optional[str]:
    """Underwriting let a critical case proceed: bring the document checklist up to date now and confirm when ready."""
    from app.agents.intake import confirmation
    from app.agents.intake.pipeline import IntakeConfig
    from app.integrations.portal_session import acting_as

    if not confirmation.is_active(case):
        return None
    try:
        with acting_as(confirmation.acting_user(db, case)):
            block = confirmation.block_of(case)
            confirmation.refresh_from_case(db, case, block)
            confirmation.save_block(case, block)
            if block.get("stage") == confirmation.STAGE_COLLECTING and confirmation.ready(case):
                return confirmation.finalize(db, case, IntakeConfig.load(db), None)
    except Exception as exc:
        print(f"DEBUG: confirmation after critical approval failed for {case.case_ref}: {exc}")
    return None


def _stop_confirmation(db: Session, case: IntakeCase, resolved_by: str) -> None:
    """A declined critical case: stop asking for confirmation documents."""
    from app.agents.intake import confirmation
    from app.services import broker_comms

    if not confirmation.is_active(case) and confirmation.stage_of(case) != confirmation.STAGE_ANALYSED:
        return
    block = confirmation.block_of(case)
    block["stage"] = confirmation.STAGE_CLOSED
    confirmation._event(block, f"Declined by {resolved_by} after the underwriting review; stopped asking for documents")
    confirmation.save_block(case, block)
    broker_comms.close_requests(db, case.id, "confirmation_docs")


def _keep_review_open_if_case_not_created(case: Optional[IntakeCase], outcome: Optional[str]) -> None:
    """A failed or blocked create is not an approval. Leave the review open and tell the reviewer why."""
    if case is None or case.portal_case_id:
        return
    details = case.details or {}
    if outcome == "portal_create_failed":
        error = str(details.get("portal_push_error") or "").strip() or "The Broker Portal did not create the case."
        raise ReviewBlocked(error)
    if outcome == "portal_permission_denied":
        error = str(details.get("portal_push_error") or "").strip() or "The Broker Portal refused to create the case."
        raise ReviewBlocked(error)
    if outcome == "awaiting_info":
        from app.agents.intake.pipeline import portal_case_essentials_missing

        missing = portal_case_essentials_missing(details)
        detail = "; ".join(missing) if missing else "The case is still missing information the Broker Portal needs."
        raise ReviewBlocked(detail)
    if outcome == "critical_hold":
        raise ReviewBlocked("This case is critical and needs an underwriting decision before it can be created in the Broker Portal.")


def _ignore_message(db: Session, review: ReviewItem) -> None:
    if review.message_id:
        message = db.get(InboundMessage, review.message_id)
        if message:
            message.status = MessageStatus.IGNORED


def resolve_review(db: Session, review_id: int, action: str, resolved_by: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    from app.agents.intake.pipeline import IntakeConfig, ProcessOptions, advance_case
    from app.services import broker_comms

    data = data or {}
    review = db.get(ReviewItem, review_id)
    if review is None:
        raise ReviewError(f"Review item {review_id} not found")
    if review.status != ReviewStatus.OPEN:
        raise ReviewError(f"Review item {review_id} is already {review.status}")
    if action not in ("approve", "reject"):
        raise ReviewError("action must be 'approve' or 'reject'")

    result: Dict[str, Any] = {"review_id": review.id, "reason": review.reason, "action": action}
    approve = action == "approve"

    if review.reason == ReviewReason.CASE_CREATION:
        case = db.get(IntakeCase, review.case_id)
        if approve:
            result["outcome"] = advance_case(db, case, IntakeConfig.load(db), ProcessOptions(approved_by=resolved_by))
            result["portal_case_id"] = case.portal_case_id
            _keep_review_open_if_case_not_created(case, result["outcome"])
        else:
            case.status = CaseStatus.CLOSED
            result["outcome"] = "case_closed"

    elif review.reason == ReviewReason.DUPLICATE_CENSUS:
        if approve:
            options: Dict[str, Any] = {"skip_duplicate_check": True, "approved_by": resolved_by}
            if data.get("attach_to_case_ref"):
                options["forced_case_ref"] = data["attach_to_case_ref"]
                options["forced_classification"] = EmailClassification.FOLLOW_UP
            result["job_id"] = _reprocess(db, review, options)
            result["outcome"] = "requeued"
        else:
            _ignore_message(db, review)
            result["outcome"] = "ignored_as_repeat"

    elif review.reason in (ReviewReason.LOW_CONFIDENCE_CLASSIFICATION, ReviewReason.PROCESSING_ERROR, ReviewReason.QUERY_EMAIL):
        classification = data.get("classification")
        if approve and classification and classification != EmailClassification.UNRELATED:
            if classification not in EmailClassification.ALL:
                raise ReviewError(f"classification must be one of {EmailClassification.ALL}")
            options = {"forced_classification": classification, "approved_by": resolved_by}
            if data.get("case_ref"):
                options["forced_case_ref"] = data["case_ref"]
            result["job_id"] = _reprocess(db, review, options)
            result["outcome"] = "requeued"
        else:
            # Reject, "unrelated", or a query the reviewer answered personally
            _ignore_message(db, review)
            result["outcome"] = "closed"

    elif review.reason == ReviewReason.UNKNOWN_SENDER:
        if approve:
            options = {"approved_by": resolved_by}
            broker_email = str(data.get("broker_email") or "").strip().lower()
            if broker_email:
                from app.integrations import broker_directory
                from app.integrations.portal_session import known_user

                if not known_user(db, broker_email) and broker_directory.find(db, broker_email) is None:
                    raise ReviewError(f"{broker_email} is not a broker on the portal or a Max user.")
                options["assign_broker_email"] = broker_email
            classification = data.get("classification")
            if classification and classification in EmailClassification.ALL and classification != EmailClassification.UNRELATED:
                options["forced_classification"] = classification
            if data.get("case_ref"):
                options["forced_case_ref"] = data["case_ref"]
            result["job_id"] = _reprocess(db, review, options)
            result["outcome"] = "requeued"
        else:
            _ignore_message(db, review)
            result["outcome"] = "ignored_unknown_sender"

    elif review.reason == ReviewReason.DRAFT_MESSAGE:
        request_id = (review.payload or {}).get("request_id")
        if approve:
            _req, outcome = broker_comms.approve_request(
                db,
                request_id,
                resolved_by,
                subject=data.get("subject"),
                body_html=data.get("body"),
                keep_review_id=review.id,
            )
            result["outcome"] = outcome
            if _req and _req.to_email:
                result["to"] = _req.to_email
        else:
            broker_comms.cancel_request(db, request_id, f"rejected by {resolved_by}")
            result["outcome"] = "draft_discarded"

    elif review.reason == ReviewReason.NO_RESPONSE:
        if approve and data.get("close_case") and review.case_id:
            db.get(IntakeCase, review.case_id).status = CaseStatus.CLOSED
            result["outcome"] = "case_closed"
        else:
            result["outcome"] = "acknowledged"

    elif review.reason == ReviewReason.CRITICAL_CASE:
        case = db.get(IntakeCase, review.case_id, with_for_update=True, populate_existing=True)
        if approve:
            # Proceed despite the matched rules; the same rules will not hold this case again.
            triage = (review.payload or {}).get("triage") or {}
            details = dict(case.details or {})
            details["triage_override"] = {
                "by": resolved_by,
                "at": datetime.now(timezone.utc).isoformat(),
                "rule_ids": [r.get("rule_id") for r in triage.get("reasons") or []],
                "note": data.get("note"),
            }
            case.details = details
            result["outcome"] = advance_case(db, case, IntakeConfig.load(db), ProcessOptions(approved_by=resolved_by))
            result["portal_case_id"] = case.portal_case_id
            _keep_review_open_if_case_not_created(case, result["outcome"])
            confirmed = _continue_confirmation(db, case)
            if confirmed:
                result["confirmation"] = confirmed
        else:
            case.status = CaseStatus.CLOSED
            broker_comms.close_requests(db, case.id, "manual_intervention")
            _stop_confirmation(db, case, resolved_by)
            result["outcome"] = "case_declined"

    elif review.reason == ReviewReason.HUMAN_HANDOFF:
        result["outcome"] = "handled_by_colleague" if approve else "dismissed"

    elif review.reason == ReviewReason.PORTAL_ACTION:
        if approve:
            from app.agents.intake.portal_actions.executor import execute_approved_payload
            from app.agents.intake.portal_actions.handlers import PortalActionError

            try:
                executed = execute_approved_payload(db, review.payload or {}, resolved_by)
                result.update(executed)
            except PortalActionError as exc:
                raise ReviewError(str(exc)) from exc
        else:
            case = db.get(IntakeCase, review.case_id) if review.case_id else None
            if case:
                details = dict(case.details or {})
                details.pop("pending_action", None)
                case.details = details
            result["outcome"] = "portal_action_rejected"

    else:
        result["outcome"] = "acknowledged"

    review.status = ReviewStatus.APPROVED if approve else ReviewStatus.REJECTED
    review.resolution = {"action": action, **data}
    review.resolved_by = resolved_by
    review.resolved_at = datetime.now(timezone.utc)
    audit(
        db,
        "review_resolved",
        "review_item",
        review.id,
        case_id=review.case_id,
        actor=f"user:{resolved_by}",
        details={"reason": review.reason, "action": action, "data": data, "outcome": result.get("outcome")},
    )
    return result
