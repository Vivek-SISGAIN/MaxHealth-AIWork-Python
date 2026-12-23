"""
Job queue on the agent Postgres (SELECT ... FOR UPDATE SKIP LOCKED), so no Redis is needed.

Webhooks and API calls only enqueue; the worker does the slow work (Graph downloads, Textract, LLM),
which keeps the API inside its request timeouts.
"""
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents.models import AgentJob, JobStatus

STALE_LOCK_MINUTES = 30


class JobType:
    PROCESS_EMAIL = "process_email"
    PROCESS_PORTAL_SUBMISSION = "process_portal_submission"
    REPROCESS_ENVELOPE = "reprocess_envelope"  # after a human resolves a review item
    SEND_OUTBOUND = "send_outbound"
    SEND_REMINDERS = "send_reminders"
    DELTA_POLL_MAILBOX = "delta_poll_mailbox"
    RENEW_GRAPH_SUBSCRIPTION = "renew_graph_subscription"
    SYNC_PORTAL_CASES = "sync_portal_cases"  # pull recent Active Cases into intake for MaxAI
    UPSERT_PORTAL_ROWS = "upsert_portal_rows"  # upsert a page of Active Cases rows
    PORTAL_WATCH = "portal_watch"  # flag stalled portal cases (Emailed / Draft) into the review queue
    WATCH_OFFER_LETTERS = "watch_offer_letters"  # newest Drafts with an offer letter (UAT emailed) -> document collection
    IMPORT_OUTLOOK_PUSH = "import_outlook_push"  # new mail in a user's connected inbox -> Max
    RENEW_OUTLOOK_PUSH = "renew_outlook_push"  # keep per-user Graph subscriptions alive


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def enqueue(
    db: Session,
    job_type: str,
    payload: Optional[Dict[str, Any]] = None,
    dedupe_key: Optional[str] = None,
    run_after: Optional[datetime] = None,
    max_attempts: int = 5,
) -> Optional[AgentJob]:
    """Add a job. Returns None when a job with the same dedupe_key already exists."""
    if dedupe_key and db.query(AgentJob.id).filter(AgentJob.dedupe_key == dedupe_key).first():
        return None
    job = AgentJob(
        job_type=job_type,
        payload=payload or {},
        status=JobStatus.QUEUED,
        dedupe_key=dedupe_key,
        run_after=run_after or utcnow(),
        max_attempts=max_attempts,
        attempts=0,
    )
    try:
        with db.begin_nested():
            db.add(job)
    except IntegrityError:
        return None
    return job


def claim_next(db: Session, worker_id: str) -> Optional[AgentJob]:
    now = utcnow()
    job = (
        db.query(AgentJob)
        .filter(AgentJob.status == JobStatus.QUEUED, or_(AgentJob.run_after.is_(None), AgentJob.run_after <= now))
        .order_by(AgentJob.run_after, AgentJob.id)
        .with_for_update(skip_locked=True)
        .first()
    )
    if job is None:
        return None
    job.status = JobStatus.RUNNING
    job.attempts = (job.attempts or 0) + 1
    job.locked_at = now
    job.locked_by = worker_id
    return job


def mark_done(job: AgentJob) -> None:
    job.status = JobStatus.DONE
    job.finished_at = utcnow()
    job.last_error = None


def mark_failed(job: AgentJob, error: str) -> None:
    """Retry with exponential backoff (1, 2, 4, 8... minutes) until max_attempts."""
    job.last_error = (error or "")[:4000]
    job.locked_at = None
    job.locked_by = None
    if (job.attempts or 0) >= (job.max_attempts or 1):
        job.status = JobStatus.FAILED
        job.finished_at = utcnow()
    else:
        job.status = JobStatus.QUEUED
        job.run_after = utcnow() + timedelta(minutes=2 ** max((job.attempts or 1) - 1, 0))


def requeue_stale(db: Session) -> int:
    """Jobs left RUNNING by a crashed worker go back to the queue."""
    cutoff = utcnow() - timedelta(minutes=STALE_LOCK_MINUTES)
    stale = (
        db.query(AgentJob)
        .filter(AgentJob.status == JobStatus.RUNNING, AgentJob.locked_at < cutoff)
        .with_for_update(skip_locked=True)
        .all()
    )
    for job in stale:
        job.status = JobStatus.QUEUED
        job.locked_at = None
        job.locked_by = None
        job.run_after = utcnow()
    return len(stale)
