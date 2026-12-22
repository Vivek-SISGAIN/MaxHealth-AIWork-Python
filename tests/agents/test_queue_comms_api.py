"""Job queue, outbound sending + reminders, and the HTTP API."""
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from app.agents import queue
from app.agents.intake import pipeline
from app.agents.models import (
    AgentJob,
    IntakeCase,
    JobStatus,
    OutboundRequest,
    RequestStatus,
    ReviewItem,
    ReviewReason,
    ReviewStatus,
)
from app.agents.settings_store import set_setting
from app.services import broker_comms

from .conftest import FAMILY, email_envelope, members


# ---- queue -----------------------------------------------------------------


def test_enqueue_dedupe_claim_and_backoff(db):
    job = queue.enqueue(db, queue.JobType.PROCESS_EMAIL, {"graph_message_id": "a"}, dedupe_key="email:a", max_attempts=2)
    assert job is not None
    assert queue.enqueue(db, queue.JobType.PROCESS_EMAIL, {"graph_message_id": "a"}, dedupe_key="email:a") is None

    claimed = queue.claim_next(db, "w1")
    assert claimed.id == job.id and claimed.status == JobStatus.RUNNING and claimed.attempts == 1
    assert queue.claim_next(db, "w2") is None

    queue.mark_failed(claimed, "boom")
    assert claimed.status == JobStatus.QUEUED
    assert claimed.run_after.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc)

    claimed.run_after = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.flush()
    again = queue.claim_next(db, "w1")
    queue.mark_failed(again, "boom again")
    assert again.status == JobStatus.FAILED


def test_requeue_stale(db):
    job = queue.enqueue(db, queue.JobType.SEND_REMINDERS)
    queue.claim_next(db, "w1")
    job.locked_at = datetime.now(timezone.utc) - timedelta(hours=2)
    db.flush()
    assert queue.requeue_stale(db) == 1
    assert job.status == JobStatus.QUEUED


# ---- sending + reminders ---------------------------------------------------


class FakeGraph:
    sent = []

    def __init__(self, *args, **kwargs):
        pass

    def reply_in_thread(self, message_id, subject, html_body, extra_to=None):
        FakeGraph.sent.append(("reply", message_id, subject))
        return "draft-1"

    def send_mail(self, to, subject, html_body, cc=None):
        FakeGraph.sent.append(("new", to, subject))


@pytest.fixture
def fake_graph(monkeypatch):
    FakeGraph.sent = []
    monkeypatch.setattr("app.integrations.graph_mail.GraphMailClient", FakeGraph)
    return FakeGraph


@pytest.fixture
def awaiting_case(db, monkeypatch):
    set_setting(db, "auto_create_case", True, "test")
    set_setting(db, "auto_send", True, "test")
    monkeypatch.setattr(
        pipeline,
        "analyse_email",
        lambda *a, **k: {"classification": "new_case", "confidence": 0.9, "reason": "", "members": members(("Ahmed Khan", None))},
    )
    pipeline.process_envelope(db, email_envelope())
    return db.query(IntakeCase).one()


def test_send_outbound_replies_in_thread_and_schedules_reminder(db, awaiting_case, fake_graph):
    request = db.query(OutboundRequest).one()
    broker_comms.send_outbound_job(db, {"request_id": request.id})
    assert fake_graph.sent == [("reply", "graph-<m1@broker.ae>", request.subject)]
    assert request.status == RequestStatus.SENT
    assert request.next_reminder_at is not None
    assert "Date of birth for Ahmed Khan" in request.body


def test_reminders_then_escalation(db, awaiting_case, fake_graph):
    set_setting(db, "max_reminders", 1, "test")
    first = db.query(OutboundRequest).one()
    broker_comms.send_outbound_job(db, {"request_id": first.id})

    first.next_reminder_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.flush()
    assert broker_comms.send_due_reminders(db) == 1
    reminder = db.query(OutboundRequest).filter(OutboundRequest.id != first.id).one()
    assert reminder.reminder_count == 1 and reminder.subject.startswith("Reminder:")
    assert reminder.items == first.items

    broker_comms.send_outbound_job(db, {"request_id": reminder.id})
    reminder.next_reminder_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.flush()
    broker_comms.send_due_reminders(db)
    escalation = db.query(ReviewItem).filter_by(reason=ReviewReason.NO_RESPONSE).one()
    assert escalation.status == ReviewStatus.OPEN
    assert db.query(OutboundRequest).count() == 2


def test_shadow_mode_draft_approval_with_edit(db, monkeypatch, fake_graph):
    from app.agents.intake.review import resolve_review

    monkeypatch.setattr(
        pipeline,
        "analyse_email",
        lambda *a, **k: {"classification": "new_case", "confidence": 0.9, "reason": "", "members": members(("Ahmed Khan", None))},
    )
    pipeline.process_envelope(db, email_envelope())
    draft_review = db.query(ReviewItem).filter_by(reason=ReviewReason.DRAFT_MESSAGE).one()
    request = db.query(OutboundRequest).one()
    assert request.status == RequestStatus.PENDING_REVIEW

    outcome = resolve_review(db, draft_review.id, "approve", "ops", {"body": "<p>Edited</p>"})
    assert outcome["outcome"] == "sent"
    assert request.status == RequestStatus.SENT and request.body == "<p>Edited</p>"


# ---- API -------------------------------------------------------------------


@pytest.fixture
def client(db):
    from fastapi.testclient import TestClient

    from app.api import intake
    from app.main import app

    def override():
        yield db

    app.dependency_overrides[intake.agent_db] = override
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_graph_webhook_validation_and_client_state(client, db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "GRAPH_CLIENT_STATE", "s3cret")
    response = client.post("/api/v1/intake/graph/webhook?validationToken=abc%20123")
    assert response.status_code == 200 and response.text == "abc 123"

    body = {
        "value": [
            {"clientState": "s3cret", "resourceData": {"id": "MSG-1"}},
            {"clientState": "wrong", "resourceData": {"id": "MSG-2"}},
            {"clientState": "s3cret", "resourceData": {"id": "MSG-1"}},
        ]
    }
    response = client.post("/api/v1/intake/graph/webhook", json=body)
    assert response.status_code == 202 and response.json() == {"queued": 1}
    assert db.query(AgentJob).filter_by(job_type=queue.JobType.PROCESS_EMAIL).count() == 1


def test_portal_submission_sync_and_case_endpoints(client, db):
    set_setting(db, "auto_create_case", True, "test")
    db.commit()
    submission = {
        "submission_id": "s-100",
        "broker": {"id": "B1", "name": "Alpha", "email": "ops@alpha.ae"},
        "client": {"name": "Ahmed Khan", "email": "ahmed@example.com"},
        "members": [{"full_name": n, "dob": d.isoformat()} for n, d in FAMILY],
    }
    response = client.post(
        "/api/v1/intake/portal/submissions?sync=true",
        data={"submission": json.dumps(submission)},
        files=[("files", ("notes.txt", b"hello", "text/plain"))],
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["case_ref"] == "MH-000001" and body["outcome"] == "maf_link_sent"

    case = client.get("/api/v1/intake/cases/mh-000001").json()
    assert case["status"] == "maf_sent" and case["member_count"] == 3
    assert case["requests"][0]["type"] == "maf_link" and case["requests"][0]["to"] == "ahmed@example.com"
    assert any(h["action"] == "case_created" for h in case["history"])

    assert client.get("/api/v1/intake/cases/MH-000001/maf-prefill").status_code == 404
    assert client.get("/api/v1/intake/maf-template").json()["fields"]

    queued = client.post("/api/v1/intake/portal/submissions", data={"submission": json.dumps({**submission, "submission_id": "s-101"})})
    assert queued.status_code == 202
    duplicate = client.post("/api/v1/intake/portal/submissions", data={"submission": json.dumps({**submission, "submission_id": "s-101"})})
    assert duplicate.json()["queued"] is False


def test_review_queue_and_settings_endpoints(client, db, monkeypatch):
    monkeypatch.setattr(
        pipeline, "analyse_email", lambda *a, **k: {"classification": "query", "confidence": 0.9, "reason": "asks about network", "members": []}
    )
    pipeline.process_envelope(db, email_envelope())
    db.commit()

    # The assistant is offline in tests: holding reply to the sender, question handed to a colleague
    items = client.get("/api/v1/intake/review-queue").json()
    assert len(items) == 1 and items[0]["reason"] == "human_handoff"
    assert items[0]["message"]["subject"].startswith("Quotation request")
    resolved = client.post(f"/api/v1/intake/review-queue/{items[0]['id']}", json={"action": "reject", "resolved_by": "ops"})
    assert resolved.status_code == 200 and resolved.json()["outcome"] == "dismissed"
    assert client.get("/api/v1/intake/review-queue").json() == []

    settings_body = client.get("/api/v1/agent-settings").json()
    assert settings_body["auto_send"]["value"] is False
    updated = client.put("/api/v1/agent-settings", json={"updated_by": "admin", "values": {"classification_confidence_threshold": 0.9}})
    assert updated.json()["classification_confidence_threshold"]["value"] == 0.9
    bad = client.put("/api/v1/agent-settings", json={"updated_by": "admin", "values": {"auto_send": "yes"}})
    assert bad.status_code == 400


def test_intake_key_enforced(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "INTAKE_API_KEY", "k1")
    assert client.get("/api/v1/intake/cases").status_code == 401
    assert client.get("/api/v1/intake/cases", headers={"X-Intake-Key": "k1"}).status_code == 200


def test_maf_link_verify_endpoint(client):
    from app.agents.maf_link import create_token

    token, _ = create_token("MH-000005", "c@d.e")
    ok = client.get("/api/v1/intake/maf-link/verify", params={"token": token})
    assert ok.status_code == 200 and ok.json()["case_ref"] == "MH-000005"
    assert client.get("/api/v1/intake/maf-link/verify", params={"token": "bad.token"}).status_code == 401
