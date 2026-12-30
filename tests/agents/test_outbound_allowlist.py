"""Outbound mail can be locked to internal suffixes such as .maxhealth.ae."""
from app.agents.models import Channel, IntakeCase, OutboundRequest, RequestStatus, RequestType
from app.agents.settings_store import outbound_recipient_allowed, set_setting
from app.services import broker_comms


class FakeGraph:
    sent = []
    uses_separate_outbound = False
    mailbox = "uw-agent@maxhealth.ae"

    def __init__(self, *args, **kwargs):
        pass

    @classmethod
    def for_outbound(cls):
        return cls()

    def reply_in_thread(self, message_id, subject, html_body, extra_to=None, attachments=None):
        FakeGraph.sent.append(("reply", message_id, subject))
        return "draft-1"

    def send_mail(self, to, subject, html_body, cc=None, attachments=None):
        FakeGraph.sent.append(("new", to, subject))


def _queued_request(db, to_email: str) -> OutboundRequest:
    case = IntakeCase(case_ref="MH-LOCK-1", channel=Channel.EMAIL, status="awaiting_info", broker_email=to_email)
    db.add(case)
    db.flush()
    request = OutboundRequest(
        case_id=case.id,
        channel=Channel.EMAIL,
        request_type=RequestType.CONVERSATION,
        items=[],
        to_email=to_email,
        subject="Lock test",
        body="<p>Hello</p>",
        status=RequestStatus.QUEUED,
    )
    db.add(request)
    db.flush()
    return request


def test_suffix_lock_allows_maxhealth_and_blocks_gmail(db):
    set_setting(db, "allow_outbound_to_outsiders", False, "test")
    set_setting(db, "outbound_allowed_email_suffixes", [".maxhealth.ae"], "test")

    assert outbound_recipient_allowed(db, "uw@maxhealth.ae")
    assert outbound_recipient_allowed(db, "UW@MaxHealth.AE")
    assert outbound_recipient_allowed(db, "ops@mail.maxhealth.ae")
    assert not outbound_recipient_allowed(db, "client@gmail.com")
    assert not outbound_recipient_allowed(db, "user@notmaxhealth.ae")
    assert not outbound_recipient_allowed(db, "user@maxhealth.ae.evil.com")


def test_locked_outbound_does_not_send_to_gmail(db, monkeypatch):
    FakeGraph.sent = []
    monkeypatch.setattr("app.integrations.graph_mail.GraphMailClient", FakeGraph)
    set_setting(db, "allow_outbound_to_outsiders", False, "test")
    request = _queued_request(db, "client@gmail.com")

    broker_comms.send_outbound_job(db, {"request_id": request.id})

    assert FakeGraph.sent == []
    assert request.status == RequestStatus.PENDING_REVIEW
    assert "blocked" in (request.error or "").lower()


def test_locked_outbound_still_sends_to_maxhealth(db, monkeypatch):
    FakeGraph.sent = []
    monkeypatch.setattr("app.integrations.graph_mail.GraphMailClient", FakeGraph)
    set_setting(db, "allow_outbound_to_outsiders", False, "test")
    request = _queued_request(db, "broker@maxhealth.ae")

    broker_comms.send_outbound_job(db, {"request_id": request.id})

    assert FakeGraph.sent
    assert request.status == RequestStatus.SENT
