"""
Intake agent worker. Run as its own process / container:

    python -m app.agents.worker

It claims jobs from the agent job table, runs them, and schedules the periodic jobs
(mailbox delta poll, reminders, Graph subscription renewal).
"""
import os
import signal
import socket
import time
import traceback
from datetime import timedelta
from typing import Any, Callable, Dict

from sqlalchemy.orm import Session

from app.agents.db import agent_session
from app.agents.models import AgentJob
from app.agents.queue import JobType, claim_next, enqueue, mark_done, mark_failed, requeue_stale, utcnow
from app.config import settings

DELTA_POLL_MINUTES = 5
REMINDER_MINUTES = 60
SUBSCRIPTION_RENEW_HOURS = 12
PORTAL_SYNC_MINUTES = 5
OFFER_WATCH_MINUTES = 2

_running = True


def _stop(*_args):
    global _running
    _running = False
    print("DEBUG: intake worker stopping after current job")


def _sync_portal_cases_job(db: Session, _payload: Dict[str, Any]) -> None:
    from app.integrations.broker_case_create import BrokerCaseCreateError
    from app.integrations.portal_case_context import sync_recent_portal_cases

    try:
        result = sync_recent_portal_cases(db, pages=2, page_size=200)
    except BrokerCaseCreateError as exc:
        print(f"WARNING: portal sync skipped, cannot sign in to the Broker Portal: {exc}")
        return
    print(f"DEBUG: portal sync job {result}")
    _tag_individual_cases_once(db)
    # Cases that just turned Emailed: work out the missing confirmation documents (nothing is emailed from here).
    try:
        from app.agents.intake import confirmation

        db.commit()
        analysed = confirmation.watch(db)
        if analysed:
            print(f"DEBUG: confirmation watch analysed {analysed} case(s)")
    except Exception as exc:
        db.rollback()
        print(f"DEBUG: confirmation watch failed: {exc}")
    # Who is who on the portal, so mail from brokers who never signed in to Max lands under the right broker.
    try:
        from app.integrations import broker_directory

        broker_directory.refresh(db)
        db.commit()
    except Exception as exc:
        db.rollback()
        print(f"DEBUG: broker directory refresh failed: {exc}")


def _watch_offer_letters_job(db: Session, _payload: Dict[str, Any]) -> None:
    """Newest Active Cases page, then a few Draft cases checked for an offer letter (UAT reverts emailed cases to Draft)."""
    from app.agents.intake import confirmation
    from app.integrations.broker_case_create import BrokerCaseCreateError, BrokerCaseCreator
    from app.integrations.portal_case_sync import fetch_portal_cases_page, lookup_for_rows, upsert_portal_case

    if not confirmation.enabled(db):
        return
    try:
        creator = BrokerCaseCreator()
        creator.ensure_auth()
        rows, _total = fetch_portal_cases_page(creator, page_no=1, page_size=25)
        index = lookup_for_rows(db, rows)
        for row in rows:
            if isinstance(row, dict):
                upsert_portal_case(db, row, index=index)
        db.commit()
    except BrokerCaseCreateError as exc:
        print(f"WARNING: offer-letter watch skipped, cannot sign in to the Broker Portal: {exc}")
        return
    except Exception as exc:
        db.rollback()
        print(f"WARNING: offer-letter watch could not refresh the newest cases: {exc}")
    found = confirmation.watch_recent_draft_offers(db, days=7, max_checks=3)
    if found:
        print(f"DEBUG: offer-letter watch added {found} case(s) to document collection")


_INDIVIDUAL_BACKFILL_STATE = "portal_individual_backfill_v1"


def _tag_individual_cases_once(db: Session) -> None:
    """Cases synced before the Individual filter carry no policy type: read every Individual case once to tag them."""
    from app.agents.settings_store import get_state, set_state
    from app.integrations.portal_case_context import upsert_portal_rows
    from app.integrations.portal_case_sync import fetch_portal_cases

    if get_state(db, _INDIVIDUAL_BACKFILL_STATE):
        return
    try:
        rows = fetch_portal_cases(page_size=200, individual_only=True)
        result = upsert_portal_rows(db, rows)
        set_state(db, _INDIVIDUAL_BACKFILL_STATE, {"rows": len(rows)})
        db.commit()
        print(f"DEBUG: tagged Individual cases from the Broker Portal: {result}")
    except Exception as exc:
        db.rollback()
        print(f"DEBUG: Individual case tagging failed (retried next sync): {exc}")


def _upsert_portal_rows_job(db: Session, payload: Dict[str, Any]) -> None:
    from app.integrations.portal_case_context import upsert_portal_rows

    rows = payload.get("rows") or []
    result = upsert_portal_rows(db, rows if isinstance(rows, list) else [])
    print(f"DEBUG: portal upsert page job {result}")


def _handlers() -> Dict[str, Callable[[Session, Dict[str, Any]], None]]:
    from app.agents.intake import email_adapter, pipeline
    from app.services import broker_comms

    return {
        JobType.PROCESS_EMAIL: pipeline.process_email_job,
        JobType.PROCESS_PORTAL_SUBMISSION: pipeline.process_portal_submission_job,
        JobType.REPROCESS_ENVELOPE: pipeline.reprocess_envelope_job,
        JobType.SEND_OUTBOUND: broker_comms.send_outbound_job,
        JobType.SEND_REMINDERS: lambda db, _p: _reminders_and_confirmations(db),
        JobType.DELTA_POLL_MAILBOX: lambda db, _p: email_adapter.poll_mailbox_delta(db),
        JobType.RENEW_GRAPH_SUBSCRIPTION: lambda db, _p: email_adapter.ensure_subscription(db),
        JobType.SYNC_PORTAL_CASES: _sync_portal_cases_job,
        JobType.UPSERT_PORTAL_ROWS: _upsert_portal_rows_job,
        JobType.PORTAL_WATCH: lambda db, _p: _portal_watch_job(db),
        JobType.WATCH_OFFER_LETTERS: _watch_offer_letters_job,
        JobType.IMPORT_OUTLOOK_PUSH: _import_outlook_push_job,
        JobType.RENEW_OUTLOOK_PUSH: _renew_outlook_push_job,
    }


def _reminders_and_confirmations(db: Session) -> None:
    from app.agents.intake import confirmation
    from app.services import broker_comms

    broker_comms.send_due_reminders(db)
    # Confirm-case automation: pick up decisions made by people, finalize ready cases, stop chasing closed ones.
    try:
        touched = confirmation.sweep(db)
        if touched:
            print(f"DEBUG: confirmation sweep touched {touched} case(s)")
    except Exception as exc:
        print(f"DEBUG: confirmation sweep failed: {exc}")


def _import_outlook_push_job(db: Session, payload: Dict[str, Any]) -> None:
    from app.integrations.outlook_user import import_pushed_message

    result = import_pushed_message(db, payload["user_id"], payload["message_id"])
    print(f"DEBUG: outlook push import {result}")


def _renew_outlook_push_job(db: Session, _payload: Dict[str, Any]) -> None:
    from app.integrations.outlook_user import push_configured, renew_all_subscriptions

    if push_configured():
        print(f"DEBUG: outlook push renew {renew_all_subscriptions(db)}")


def _portal_watch_job(db: Session) -> None:
    from app.agents.intake.portal_gap_watch import run_portal_gap_watch
    from app.agents.intake.portal_watch import run_portal_watch

    result = run_portal_watch(db)
    gaps = run_portal_gap_watch(db)
    print(f"DEBUG: portal watch {result}; gap watch {gaps}")


def _bucket(minutes: int) -> str:
    now = utcnow()
    return str(int(now.timestamp() // (minutes * 60)))


def schedule_periodic(db: Session) -> None:
    """Enqueue periodic jobs once per time bucket; dedupe_key makes this safe across workers."""
    if settings.AGENT_MAILBOX and settings.GRAPH_CLIENT_ID:
        enqueue(db, JobType.DELTA_POLL_MAILBOX, dedupe_key=f"delta_poll:{_bucket(DELTA_POLL_MINUTES)}", max_attempts=1)
        if settings.GRAPH_WEBHOOK_URL:
            enqueue(
                db,
                JobType.RENEW_GRAPH_SUBSCRIPTION,
                dedupe_key=f"renew_sub:{_bucket(SUBSCRIPTION_RENEW_HOURS * 60)}",
                max_attempts=3,
            )
    if settings.OUTLOOK_GRAPH_WEBHOOK_URL:
        enqueue(db, JobType.RENEW_OUTLOOK_PUSH, dedupe_key=f"outlook_push_renew:{_bucket(12 * 60)}", max_attempts=2)
    enqueue(db, JobType.SEND_REMINDERS, dedupe_key=f"reminders:{_bucket(REMINDER_MINUTES)}", max_attempts=1)
    # Keep MaxAI aware of newly created Broker Portal Active Cases
    enqueue(
        db,
        JobType.SYNC_PORTAL_CASES,
        dedupe_key=f"portal_sync:{_bucket(PORTAL_SYNC_MINUTES)}",
        max_attempts=2,
    )
    enqueue(db, JobType.WATCH_OFFER_LETTERS, dedupe_key=f"offer_watch:{_bucket(OFFER_WATCH_MINUTES)}", max_attempts=1)
    # Stalled-case watch: a few times a day, reads synced data only
    enqueue(db, JobType.PORTAL_WATCH, dedupe_key=f"portal_watch:{_bucket(6 * 60)}", max_attempts=2)


def run_one(worker_id: str, handlers: Dict[str, Callable]) -> bool:
    """Claim and run one job. Returns False when the queue is empty."""
    with agent_session() as db:
        job = claim_next(db, worker_id)
        if job is None:
            return False
        job_id, job_type, payload = job.id, job.job_type, dict(job.payload or {})

    print(f"DEBUG: intake worker running job {job_id} ({job_type})")
    try:
        handler = handlers.get(job_type)
        if handler is None:
            raise ValueError(f"No handler for job type '{job_type}'")
        with agent_session() as db:
            handler(db, payload)
        with agent_session() as db:
            mark_done(db.get(AgentJob, job_id))
    except Exception as exc:
        print(f"ERROR: intake job {job_id} ({job_type}) failed: {exc}")
        traceback.print_exc()
        with agent_session() as db:
            mark_failed(db.get(AgentJob, job_id), f"{exc}\n{traceback.format_exc()}")
    return True


def main() -> None:
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    handlers = _handlers()
    print(f"DEBUG: intake worker {worker_id} started (poll every {settings.AGENT_WORKER_POLL_SECONDS}s)")

    last_housekeeping = utcnow() - timedelta(minutes=10)
    while _running:
        try:
            if utcnow() - last_housekeeping >= timedelta(minutes=1):
                with agent_session() as db:
                    requeued = requeue_stale(db)
                    if requeued:
                        print(f"DEBUG: requeued {requeued} stale job(s)")
                    schedule_periodic(db)
                last_housekeeping = utcnow()
            if not run_one(worker_id, handlers):
                time.sleep(settings.AGENT_WORKER_POLL_SECONDS)
        except Exception as exc:
            print(f"ERROR: intake worker loop error: {exc}")
            traceback.print_exc()
            time.sleep(settings.AGENT_WORKER_POLL_SECONDS)


if __name__ == "__main__":
    main()
