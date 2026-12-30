"""End-to-end pipeline tests (email + portal) with the LLM email analysis replaced by fixtures."""
from datetime import date, timedelta

import pytest

from app.agents.intake import pipeline
from app.agents.intake.envelope import AttachmentInput
from app.agents.intake.review import resolve_review
from app.agents.models import (
    AgentJob,
    AuditLog,
    CaseStatus,
    InboundMessage,
    IntakeAttachment,
    IntakeCase,
    MessageStatus,
    OutboundRequest,
    RequestStatus,
    RequestType,
    ReviewItem,
    ReviewReason,
    ReviewStatus,
)
from app.agents.queue import JobType
from app.agents.settings_store import set_setting
from app.agents.storage import save_bytes

from .conftest import FAMILY, email_envelope, members


@pytest.fixture
def llm_email(monkeypatch):
    """Set what the email analysis 'LLM' returns for the next message(s)."""
    state = {"result": {"classification": "new_case", "confidence": 0.95, "reason": "quote request", "members": []}}

    def fake(envelope, matched_case_ref, max_chars, case_members=None):
        state["case_members"] = [m.full_name for m in case_members or []]
        return dict(state["result"])

    monkeypatch.setattr(pipeline, "analyse_email", fake)
    return state


def auto_mode(db):
    set_setting(db, "auto_create_case", True, "test")
    set_setting(db, "auto_send", True, "test")
    set_setting(db, "auto_send_conversation", True, "test")


def open_reviews(db, reason=None):
    query = db.query(ReviewItem).filter(ReviewItem.status == ReviewStatus.OPEN)
    if reason:
        query = query.filter(ReviewItem.reason == reason)
    return query.all()


# ---- email: new cases ------------------------------------------------------


def test_shadow_mode_complete_email_waits_for_case_approval(db, llm_email, portal):
    llm_email["result"]["members"] = members(*FAMILY)
    llm_email["result"]["client_name"] = "Ahmed Khan"

    outcome = pipeline.process_envelope(db, email_envelope())

    case = db.query(IntakeCase).one()
    assert outcome.outcome == "pending_case_approval"
    assert case.case_ref == "MH-000001"
    assert case.status == CaseStatus.READY_FOR_MAF
    assert case.portal_case_id is None and portal.created == []
    assert len(case.members) == 3
    assert [r.reason for r in open_reviews(db)] == [ReviewReason.CASE_CREATION]

    # Reviewer approves -> case pushed to the portal, MAF link drafted (auto_send still off)
    result = resolve_review(db, open_reviews(db)[0].id, "approve", "underwriter@maxhealth.ae")
    assert result["portal_case_id"] == "STUB-MH-000001"
    assert len(portal.created) == 1 and len(portal.created[0]["members"]) == 3
    assert case.status == CaseStatus.MAF_SENT
    maf_request = db.query(OutboundRequest).filter_by(request_type=RequestType.MAF_LINK).one()
    assert maf_request.status == RequestStatus.PENDING_REVIEW
    assert "token=" in maf_request.items[0]
    assert [r.reason for r in open_reviews(db)] == [ReviewReason.DRAFT_MESSAGE]


def test_auto_mode_creates_case_and_queues_maf_link(db, llm_email, portal):
    auto_mode(db)
    llm_email["result"]["members"] = members(*FAMILY)

    outcome = pipeline.process_envelope(db, email_envelope())

    case = db.query(IntakeCase).one()
    assert outcome.outcome == "maf_link_sent"
    assert case.portal_case_id == "STUB-MH-000001"
    assert case.status == CaseStatus.MAF_SENT
    request = db.query(OutboundRequest).one()
    assert request.status == RequestStatus.QUEUED
    assert "[MH-000001]" in request.subject
    # No client email known yet, so the link goes to the broker as a reply in their thread
    assert request.to_email == "broker@alpha-brokers.ae"
    assert request.reply_to_graph_message_id == "graph-<m1@broker.ae>"
    assert db.query(AgentJob).filter_by(job_type=JobType.SEND_OUTBOUND).count() == 1
    assert open_reviews(db) == []


def test_missing_dob_requests_info_then_follow_up_completes(db, llm_email, portal):
    auto_mode(db)
    llm_email["result"]["members"] = members(("Ahmed Khan", date(1985, 3, 14)), ("Sara Khan", None))

    first = pipeline.process_envelope(db, email_envelope())
    case = db.query(IntakeCase).one()
    assert first.outcome == "awaiting_info"
    assert case.status == CaseStatus.AWAITING_INFO
    assert case.portal_case_id is None  # no case in the portal without name + DOB for everyone
    request = db.query(OutboundRequest).one()
    assert request.request_type == RequestType.MISSING_INFO
    assert request.items == ["Date of birth for Sara Khan"]
    assert request.reply_to_graph_message_id == "graph-<m1@broker.ae>"  # reply in the broker's thread

    # Broker replies in the same thread (different conversation id, matched by In-Reply-To) with the full list
    llm_email["result"] = {"classification": "follow_up", "confidence": 0.9, "reason": "dob provided", "members": members(*FAMILY)}
    second = pipeline.process_envelope(
        db, email_envelope(message_id="<m2@broker.ae>", conversation_id="conv-other", in_reply_to="<m1@broker.ae>", subject="RE: something else")
    )
    assert second.outcome == "maf_link_sent"
    assert second.case_ref == case.case_ref
    assert db.query(IntakeCase).count() == 1
    assert db.get(InboundMessage, second.message_id).match_method == "reply_headers"
    assert case.portal_case_id == "STUB-MH-000001"
    assert len(case.members) == 3
    assert request.status == RequestStatus.CANCELLED  # queued but never sent -> dropped


def test_reply_with_only_the_missing_dob_keeps_the_other_members(db, llm_email, portal):
    auto_mode(db)
    llm_email["result"]["members"] = members(("Ahmed Khan", date(1985, 3, 14)), ("Sara Khan", None), ("Omar Khan", date(2015, 1, 20)))
    pipeline.process_envelope(db, email_envelope())
    case = db.query(IntakeCase).one()
    assert case.status == CaseStatus.AWAITING_INFO

    # "Sara's DOB is 02/07/1988" -- only the answered person comes back, by first name, plus a stray name without a DOB
    llm_email["result"] = {
        "classification": "follow_up",
        "confidence": 0.9,
        "reason": "dob provided",
        "members": members(("Sara", date(1988, 7, 2)), ("John Smith", None)),
    }
    second = pipeline.process_envelope(db, email_envelope(message_id="<m2@broker.ae>", in_reply_to="<m1@broker.ae>"))

    assert llm_email["case_members"] == ["Ahmed Khan", "Sara Khan", "Omar Khan"]  # the AI sees who is on the case
    assert sorted(m.full_name for m in case.members) == ["Ahmed Khan", "Omar Khan", "Sara Khan"]
    assert next(m for m in case.members if m.full_name == "Sara Khan").dob == date(1988, 7, 2)
    assert second.outcome == "maf_link_sent"
    assert case.portal_case_id == "STUB-MH-000001"
    merged = db.query(AuditLog).filter_by(action="members_updated").order_by(AuditLog.id.desc()).first().details
    assert merged["mode"] == "merged" and merged["unmatched"] == ["John Smith"]


def test_same_items_missing_twice_does_not_resend(db, llm_email):
    auto_mode(db)
    llm_email["result"]["members"] = members(("Ahmed Khan", None))
    pipeline.process_envelope(db, email_envelope())
    llm_email["result"] = {"classification": "follow_up", "confidence": 0.9, "reason": "chaser", "members": []}
    pipeline.process_envelope(db, email_envelope(message_id="<m2@broker.ae>"))  # same conversation id
    assert db.query(OutboundRequest).count() == 1


def test_case_tag_in_subject_matches_case(db, llm_email):
    auto_mode(db)
    llm_email["result"]["members"] = members(("Ahmed Khan", None))
    pipeline.process_envelope(db, email_envelope())
    llm_email["result"] = {"classification": "follow_up", "confidence": 0.9, "reason": "x", "members": []}
    outcome = pipeline.process_envelope(
        db, email_envelope(message_id="<m9@other.ae>", sender="other@broker.ae", conversation_id="conv-9", subject="Re: Quote [MH-000001]")
    )
    assert outcome.case_ref == "MH-000001"
    assert db.get(InboundMessage, outcome.message_id).match_method == "case_tag"


def test_same_census_from_other_sender_attaches_to_existing_case(db, llm_email, portal):
    auto_mode(db)
    llm_email["result"]["members"] = members(*FAMILY)
    first = pipeline.process_envelope(db, email_envelope())
    assert first.case_ref == "MH-000001"

    llm_email["result"]["members"] = members(*reversed(FAMILY))
    outcome = pipeline.process_envelope(
        db, email_envelope(message_id="<x1@second-broker.ae>", sender="sales@second-broker.ae", conversation_id="conv-2", subject="New individual quote")
    )
    assert outcome.case_ref == "MH-000001"
    assert db.query(IntakeCase).count() == 1
    assert not open_reviews(db, ReviewReason.DUPLICATE_CENSUS)
    message = db.get(InboundMessage, outcome.message_id)
    assert message.match_method == "census_fingerprint"
    assert message.case_id == db.query(IntakeCase).filter_by(case_ref="MH-000001").one().id
    assert message.status == MessageStatus.PROCESSED


def test_duplicate_message_is_processed_once(db, llm_email):
    llm_email["result"]["members"] = members(*FAMILY)
    pipeline.process_envelope(db, email_envelope())
    again = pipeline.process_envelope(db, email_envelope())
    assert again.outcome == "duplicate_message"
    assert db.query(IntakeCase).count() == 1


def test_unrelated_and_low_confidence_emails(db, llm_email):
    llm_email["result"] = {"classification": "unrelated", "confidence": 0.97, "reason": "newsletter", "members": []}
    ignored = pipeline.process_envelope(db, email_envelope(message_id="<n1@news.com>", conversation_id="n1"))
    assert ignored.outcome == "ignored"

    llm_email["result"] = {"classification": "unrelated", "confidence": 0.5, "reason": "maybe spam", "members": []}
    unsure = pipeline.process_envelope(db, email_envelope(message_id="<u1@x.com>", conversation_id="u1"))
    assert unsure.outcome == "in_review"
    review = open_reviews(db, ReviewReason.LOW_CONFIDENCE_CLASSIFICATION)[0]
    assert review.payload["envelope"]["source_message_id"] == "<u1@x.com>"

    resolve_review(db, review.id, "approve", "ops", {"classification": "unrelated"})
    assert db.get(InboundMessage, review.message_id).status == MessageStatus.IGNORED

    # A person writing something unclear gets a conversation, not silence
    llm_email["result"] = {"classification": "new_case", "confidence": 0.4, "reason": "unclear", "members": []}
    vague = pipeline.process_envelope(db, email_envelope(message_id="<u2@x.com>", conversation_id="u2"))
    assert vague.outcome == "enquiry"
    assert db.query(OutboundRequest).filter_by(request_type=RequestType.CONVERSATION).count() == 1


# ---- email: conversation ----------------------------------------------------


@pytest.fixture
def assistant(monkeypatch):
    """What the assistant 'LLM' answers; other LLM calls (drafting) keep failing so the fixed wording is used."""
    state = {"reply": {"reply_needed": True, "reply": "Hi Ahmed,\n\nI'm Maya, MaxHealth's digital assistant. How can I help?", "sender_type": "client", "handoff": False}}

    def fake(system, user, **_kw):
        if "reply_needed" not in system:
            raise RuntimeError("LLM disabled in tests")
        state["system"], state["user"] = system, user
        return dict(state["reply"])

    monkeypatch.setattr("app.agents.llm.complete_json", fake)
    return state


def test_hi_starts_an_enquiry_and_the_assistant_drafts_a_reply(db, llm_email, assistant, portal, monkeypatch):
    from app.config import settings
    from app.services import broker_comms

    monkeypatch.setattr(settings, "DEMO_SIMULATE_EMAIL", True)
    llm_email["result"] = {"classification": "enquiry", "confidence": 0.9, "reason": "greeting", "members": []}
    outcome = pipeline.process_envelope(db, email_envelope(sender="ahmed@gmail.com", subject="Hello", body="hi there, Ahmed here"))

    case = db.query(IntakeCase).one()
    assert outcome.outcome == "enquiry" and case.status == CaseStatus.ENQUIRY
    reply = db.query(OutboundRequest).one()
    assert reply.request_type == RequestType.CONVERSATION
    assert reply.status == RequestStatus.PENDING_REVIEW  # shadow mode: chat replies wait for approval
    assert reply.to_email == "ahmed@gmail.com" and reply.subject == "RE: Hello [MH-000001]"
    assert "Maya" in reply.body and "AI assistant" in reply.body
    assert case.client_email == "ahmed@gmail.com"  # the assistant recognised a client writing for themselves
    assert "Introduce yourself: yes" in assistant["user"]
    draft = open_reviews(db, ReviewReason.DRAFT_MESSAGE)[0]
    assert draft.payload["request_id"] == reply.id

    assert resolve_review(db, draft.id, "approve", "ops")["outcome"] == "sent"
    assert reply.status == RequestStatus.SENT and reply.next_reminder_at is None  # no reminders for chat

    # The client then sends the family details in the same thread -> normal intake, case approval stays with a human
    llm_email["result"] = {"classification": "follow_up", "confidence": 0.9, "reason": "details", "members": members(*FAMILY)}
    second = pipeline.process_envelope(db, email_envelope(message_id="<m2@gmail.com>", sender="ahmed@gmail.com", subject="RE: Hello [MH-000001]"))
    assert second.case_ref == "MH-000001" and second.outcome == "pending_case_approval"
    assert case.status == CaseStatus.READY_FOR_MAF
    assert [r.reason for r in open_reviews(db)] == [ReviewReason.CASE_CREATION]
    assert "Introduce yourself: no" in assistant["user"] and "hi there, Ahmed here" in assistant["user"]  # history is passed
    assert db.query(OutboundRequest).filter_by(request_type=RequestType.CONVERSATION).count() == 2


def test_enquiry_with_partial_details_drafts_the_missing_info_request(db, llm_email, assistant):
    llm_email["result"] = {"classification": "enquiry", "confidence": 0.9, "reason": "greeting", "members": []}
    pipeline.process_envelope(db, email_envelope(body="hi, I need health insurance"))
    llm_email["result"] = {"classification": "follow_up", "confidence": 0.9, "reason": "details", "members": members(("Ahmed Khan", None))}
    outcome = pipeline.process_envelope(db, email_envelope(message_id="<m2@broker.ae>"))

    assert outcome.outcome == "awaiting_info"
    request = db.query(OutboundRequest).filter_by(request_type=RequestType.MISSING_INFO).one()
    assert request.status == RequestStatus.PENDING_REVIEW  # data requests still need approval in the pilot
    assert db.query(OutboundRequest).filter_by(request_type=RequestType.CONVERSATION).count() == 1  # only the first "hi"


def test_assistant_hands_off_with_a_holding_reply(db, llm_email, assistant):
    llm_email["result"] = {"classification": "query", "confidence": 0.9, "reason": "price", "members": []}
    assistant["reply"] = {"reply_needed": True, "reply": "Hi,\n\nA colleague will get back to you today.", "handoff": True, "handoff_reason": "asks for a discount"}
    outcome = pipeline.process_envelope(db, email_envelope(body="Can you give me a discount?"))

    review = open_reviews(db, ReviewReason.HUMAN_HANDOFF)[0]
    assert "discount" in review.summary and review.payload["envelope"]["latest_text"] == "Can you give me a discount?"
    assert outcome.details["assistant_reply"]["action"] == "handoff"
    assert db.query(OutboundRequest).one().status == RequestStatus.PENDING_REVIEW
    assert resolve_review(db, review.id, "approve", "ops")["outcome"] == "handled_by_colleague"


def test_thank_you_needs_no_reply(db, llm_email, assistant):
    llm_email["result"] = {"classification": "enquiry", "confidence": 0.9, "reason": "greeting", "members": []}
    pipeline.process_envelope(db, email_envelope())
    assistant["reply"] = {"reply_needed": False, "reply": ""}
    llm_email["result"] = {"classification": "follow_up", "confidence": 0.9, "reason": "thanks", "members": []}
    pipeline.process_envelope(db, email_envelope(message_id="<m2@broker.ae>", body="Thanks!"))
    assert db.query(OutboundRequest).count() == 1


def test_greeting_gets_a_friendly_reply_even_when_the_llm_is_down(db, llm_email):
    llm_email["result"] = {"classification": "enquiry", "confidence": 0.9, "reason": "greeting", "members": []}
    pipeline.process_envelope(db, email_envelope(body="hello"))
    reply = db.query(OutboundRequest).one()
    assert "I'm Maya" in reply.body and reply.status == RequestStatus.PENDING_REVIEW


def test_model_written_signoff_is_removed():
    from app.agents.intake.conversation import strip_signoff

    assert strip_signoff("Hi Sara,\n\nThanks.\n\nBest regards,\nMaya") == "Hi Sara,\n\nThanks."
    assert strip_signoff("Hi Sara,\n\nThanks.\nKind regards,\nMaya") == "Hi Sara,\n\nThanks."
    assert strip_signoff("Hi Sara,\n\nRegards to your family too.") == "Hi Sara,\n\nRegards to your family too."
    assert strip_signoff("Hi Sara,\n\nWe will look into it.") == "Hi Sara,\n\nWe will look into it."


def test_assistant_name_and_conversation_approval_are_settings(db, llm_email, assistant):
    set_setting(db, "assistant_name", "Noor", "test")
    set_setting(db, "auto_send_conversation", False, "test")
    llm_email["result"] = {"classification": "enquiry", "confidence": 0.9, "reason": "greeting", "members": []}
    pipeline.process_envelope(db, email_envelope(body="hi"))
    reply = db.query(OutboundRequest).one()
    assert reply.status == RequestStatus.PENDING_REVIEW and "Noor" in reply.body
    assert "You are Noor" in assistant["system"]
    assert [r.reason for r in open_reviews(db)] == [ReviewReason.DRAFT_MESSAGE]


def test_ignored_sender_skips_llm(db, monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("LLM must not be called")

    monkeypatch.setattr(pipeline, "analyse_email", boom)
    outcome = pipeline.process_envelope(db, email_envelope(sender="no-reply@bank.com"))
    assert outcome.outcome == "ignored"


def test_csv_census_attachment_is_read_without_llm(db, llm_email, tmp_path):
    auto_mode(db)
    csv = "Member Name,Date of Birth,Gender\nAhmed Khan,14/03/1985,M\nSara Khan,02/07/1988,F\n"
    meta = save_bytes(csv.encode(), "census.csv")
    envelope = email_envelope(attachments=[AttachmentInput(content_type="text/csv", **meta)])

    outcome = pipeline.process_envelope(db, envelope)
    case = db.query(IntakeCase).one()
    assert outcome.details["doc_types"] == {"census.csv": "census"}
    assert sorted(m.full_name for m in case.members) == ["Ahmed Khan", "Sara Khan"]
    assert {m.source for m in case.members} == {"census"}
    assert case.attachments[0].doc_type == "census"
    assert db.query(AuditLog).filter_by(action="census_extracted").count() == 1


def test_maf_attachment_prefills_and_confirm_hands_off(db, llm_email, monkeypatch):
    auto_mode(db)
    llm_email["result"]["members"] = members(("Ahmed Khan", date(1985, 3, 14)))
    raw = {
        "members": [
            {
                "fields": {
                    "personal.full_name": {"value": "Ahmed Khan", "confidence": 0.98},
                    "personal.dob": {"value": "1985-03-14", "confidence": 0.97},
                    "personal.gender": {"value": "Male", "confidence": 0.99},
                    "personal.nationality": {"value": "Indian", "confidence": 0.95},
                    "personal.emirate_of_visa": {"value": "Dubai", "confidence": 0.95},
                    "physical.height_cm": {"value": 175, "confidence": 0.9},
                    "physical.weight_kg": {"value": 92, "confidence": 0.6},
                    "signature.signed": {"value": "yes", "confidence": 0.9},
                    "signature.date": {"value": "01/11/2026", "confidence": 0.9},
                },
                "declarations": [{"code": c, "answer": "no", "confidence": 0.95} for c in ["D01", "D02", "D03", "D04", "D05", "D06", "D07", "D08", "D09", "D10", "D11", "D12"]],
            }
        ]
    }
    monkeypatch.setattr("app.services.document_intelligence.text.extract_text", lambda path, max_chars=60000: "Medical Application Form ...")
    monkeypatch.setattr("app.services.document_intelligence.classifier.classify_attachment", lambda *a, **k: {"doc_type": "maf", "confidence": 0.95, "method": "test"})
    monkeypatch.setattr("app.agents.llm.complete_json", lambda system, user, **kw: raw)
    meta = save_bytes(b"%PDF-1.4 fake", "MAF Ahmed.pdf")

    outcome = pipeline.process_envelope(db, email_envelope(attachments=[AttachmentInput(content_type="application/pdf", **meta)]))
    case = db.query(IntakeCase).one()
    assert outcome.outcome == "maf_received"
    assert case.status == CaseStatus.MAF_RECEIVED
    prefill = case.details["maf_prefill"]
    assert prefill["members"][0]["bmi"] == 30.0
    assert "members[0].physical.weight_kg" in prefill["low_confidence_fields"]

    pipeline.confirm_maf(db, case, "uw@maxhealth.ae", {"members[0].physical.weight_kg": 90})
    assert case.status == CaseStatus.READY_FOR_UNDERWRITING


# ---- portal ----------------------------------------------------------------


def test_portal_submission_and_follow_up(db, portal):
    from app.agents.intake.portal_adapter import PortalSubmission, envelope_from_portal

    auto_mode(db)
    first = PortalSubmission.model_validate(
        {
            "submission_id": "s1",
            "portal_case_id": "P-77",
            "broker": {"id": "B1", "name": "Alpha", "email": "ops@alpha.ae"},
            "client": {"name": "Ahmed Khan"},
            "members": [{"full_name": "Ahmed Khan", "dob": "1985-03-14"}, {"full_name": "Omar Khan"}],
        }
    )
    outcome = pipeline.process_envelope(db, envelope_from_portal(first, []))
    case = db.query(IntakeCase).one()
    assert outcome.outcome == "awaiting_info"
    assert case.portal_case_id == "P-77"
    request = db.query(OutboundRequest).one()
    assert request.channel == "portal" and request.items == ["Date of birth for Omar Khan"]

    second = PortalSubmission.model_validate(
        {
            "submission_id": "s2",
            "case_ref": case.case_ref,
            "members": [{"full_name": "Ahmed Khan", "dob": "1985-03-14"}, {"full_name": "Omar Khan", "dob": "2015-01-20"}],
        }
    )
    outcome = pipeline.process_envelope(db, envelope_from_portal(second, []))
    assert outcome.case_ref == case.case_ref
    assert outcome.outcome == "maf_link_sent"
    assert portal.created == []  # the portal already owns this case (P-77)


def test_reprocess_requires_review_state(db, llm_email):
    llm_email["result"]["members"] = members(*FAMILY)
    envelope = email_envelope()
    pipeline.process_envelope(db, envelope)
    outcome = pipeline.process_envelope(db, envelope, pipeline.ProcessOptions(reprocess=True))
    assert outcome.outcome == "duplicate_message"


def _cover_sheet_bytes(start_date: str = "31/12/2026") -> bytes:
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text(
        (40, 50),
        "\n".join(
            [
                "Medical Insurance Client Coverage Details",
                f"Start Date: {start_date}",
                "1 Miss Brooke Sophia Lapenna 07/04/2003 British Self",
                "Address: Dubai",
                "Email: brookelapenna@icloud.com",
                "Plan Name: MaxWell DHA - Mednet",
                "Plan: Prestige Silver Premium",
            ]
        ),
        fontsize=11,
    )
    data = doc.tobytes()
    doc.close()
    return data


def test_repeat_cover_sheet_is_read_even_when_already_on_open_case(db, llm_email, monkeypatch):
    auto_mode(db)
    monkeypatch.setattr(pipeline, "_sender_is_broker", lambda *_args, **_kwargs: True)
    llm_email["result"] = {"classification": "new_case", "confidence": 0.95, "reason": "quote request", "members": []}
    meta = save_bytes(_cover_sheet_bytes(), "Cover Sheet Brooke Sophia Lapenna.pdf")
    attachment = AttachmentInput(content_type="application/pdf", **meta)

    first = pipeline.process_envelope(db, email_envelope(attachments=[attachment]))
    case = db.query(IntakeCase).one()
    assert first.case_ref == case.case_ref
    assert case.client_name == "Brooke Sophia Lapenna"
    assert case.members[0].source == "cover_sheet"
    assert case.members[0].nationality == "United Kingdom"
    original_ids = {a.id for a in case.attachments if a.filename.startswith("Cover Sheet")}

    llm_email["result"] = {"classification": "follow_up", "confidence": 0.95, "reason": "same documents", "members": []}
    again = pipeline.process_envelope(
        db,
        email_envelope(
            message_id="<m2@broker.ae>",
            conversation_id="conv-1",
            in_reply_to="<m1@broker.ae>",
            subject="Re: Quotation request - Mr Ahmed Khan family",
            body="Please use the same cover sheet again.",
            attachments=[attachment],
        ),
    )
    db.refresh(case)
    assert again.case_ref == case.case_ref
    cover_rows = [a for a in case.attachments if a.filename.startswith("Cover Sheet")]
    assert len(cover_rows) == 2
    assert original_ids <= {a.id for a in cover_rows}
    assert db.query(AuditLog).filter_by(action="cover_sheet_extracted").count() == 2
    assert case.client_name == "Brooke Sophia Lapenna"
    assert case.members[0].nationality == "United Kingdom"


def test_same_cover_sheet_on_new_case_keeps_the_open_case_file(db, llm_email, monkeypatch):
    auto_mode(db)
    monkeypatch.setattr(pipeline, "_sender_is_broker", lambda *_args, **_kwargs: True)
    set_setting(db, "duplicate_overlap_threshold", 1.01, "test")
    set_setting(db, "request_confirmation_documents", True, "test")
    llm_email["result"] = {"classification": "new_case", "confidence": 0.95, "reason": "quote request", "members": []}
    meta = save_bytes(_cover_sheet_bytes(), "Cover Sheet Brooke Sophia Lapenna.pdf")
    attachment = AttachmentInput(content_type="application/pdf", **meta)

    pipeline.process_envelope(db, email_envelope(attachments=[attachment]))
    first = db.query(IntakeCase).one()
    first_cover = next(a for a in first.attachments if a.filename.startswith("Cover Sheet"))
    details = dict(first.details or {})
    details["confirmation"] = {"stage": "analysed"}
    first.details = details
    db.flush()

    llm_email["result"] = {"classification": "new_case", "confidence": 0.95, "reason": "new mail", "members": []}
    outcome = pipeline.process_envelope(
        db,
        email_envelope(
            message_id="<new-thread@broker.ae>",
            conversation_id="conv-new",
            subject="want to create a new case for this client",
            body="want to create a new case for this client",
            attachments=[attachment],
        ),
    )
    db.refresh(first)
    db.refresh(first_cover)
    second = db.query(IntakeCase).filter(IntakeCase.case_ref == outcome.case_ref).one()
    message = db.get(InboundMessage, outcome.message_id)

    assert message.match_method == "member_mismatch_new_case"
    assert second.id != first.id
    assert first_cover.case_id == first.id
    assert second.client_name == "Brooke Sophia Lapenna"
    assert second.members[0].source == "cover_sheet"
    assert second.members[0].nationality == "United Kingdom"
    assert (second.details or {}).get("policy_effective_date") == "2026-12-31"
    assert any(a.filename.startswith("Cover Sheet") and a.id != first_cover.id for a in second.attachments)
    assert db.query(AuditLog).filter_by(action="cover_sheet_extracted").count() == 2


def test_start_date_reply_stays_on_same_case_when_demo_threshold_is_raised(db, llm_email, monkeypatch):
    auto_mode(db)
    monkeypatch.setattr(pipeline, "_sender_is_broker", lambda *_args, **_kwargs: True)
    set_setting(db, "duplicate_overlap_threshold", 1.01, "test")
    llm_email["result"] = {"classification": "new_case", "confidence": 0.95, "reason": "quote request", "members": []}
    meta = save_bytes(_cover_sheet_bytes(), "Cover Sheet Brooke Sophia Lapenna.pdf")
    attachment = AttachmentInput(content_type="application/pdf", **meta)

    first = pipeline.process_envelope(db, email_envelope(attachments=[attachment]))
    case = db.query(IntakeCase).one()
    assert first.case_ref == case.case_ref
    assert case.client_name == "Brooke Sophia Lapenna"
    assert case.members[0].nationality == "United Kingdom"

    llm_email["result"] = {
        "classification": "follow_up",
        "confidence": 0.95,
        "reason": "start date provided",
        "members": members(("Brooke Sophia Lapenna", date(2003, 4, 7))),
        "policy_effective_date": "2026-12-31",
    }
    outcome = pipeline.process_envelope(
        db,
        email_envelope(
            message_id="<start-date@broker.ae>",
            conversation_id="conv-1",
            in_reply_to="<m1@broker.ae>",
            subject=f"Re: Quotation request [{case.case_ref}]",
            body="kindly use the policy start date 31 dec 2026",
        ),
    )
    db.refresh(case)
    message = db.get(InboundMessage, outcome.message_id)

    assert outcome.case_ref == case.case_ref
    assert db.query(IntakeCase).count() == 1
    assert message.match_method == "case_tag"
    assert case.client_name == "Brooke Sophia Lapenna"
    assert case.members[0].nationality == "United Kingdom"
    assert (case.details or {}).get("policy_effective_date") == "2026-12-31"
    assert (case.details or {}).get("policy_effective_date_source") == "broker"


def _mark_analysed(case):
    details = dict(case.details or {})
    details["confirmation"] = {"stage": "analysed"}
    case.details = details


def test_second_same_docs_mail_opens_a_new_case_when_two_collecting_cases_exist(db, llm_email, monkeypatch):
    auto_mode(db)
    monkeypatch.setattr(pipeline, "_sender_is_broker", lambda *_args, **_kwargs: True)
    set_setting(db, "duplicate_overlap_threshold", 1.01, "test")
    set_setting(db, "request_confirmation_documents", True, "test")
    llm_email["result"] = {"classification": "new_case", "confidence": 0.95, "reason": "quote request", "members": []}
    meta = save_bytes(_cover_sheet_bytes(), "Cover Sheet Brooke Sophia Lapenna.pdf")
    attachment = AttachmentInput(content_type="application/pdf", **meta)

    pipeline.process_envelope(db, email_envelope(attachments=[attachment]))
    first = db.query(IntakeCase).one()
    _mark_analysed(first)
    db.flush()

    pipeline.process_envelope(
        db,
        email_envelope(
            message_id="<pack-2@broker.ae>",
            conversation_id="conv-pack-2",
            subject="client demo Brooke pack 2",
            body="want to create a new case for this client",
            attachments=[attachment],
        ),
    )
    second = db.query(IntakeCase).filter(IntakeCase.id != first.id).one()
    _mark_analysed(second)
    db.flush()

    llm_email["result"] = {"classification": "new_case", "confidence": 0.95, "reason": "new mail", "members": []}
    outcome = pipeline.process_envelope(
        db,
        email_envelope(
            message_id="<pack-3@broker.ae>",
            conversation_id="conv-pack-3",
            subject="client demo Brooke pack 3",
            body="want to create a new case for this client",
            attachments=[attachment],
        ),
    )
    third = db.query(IntakeCase).filter(IntakeCase.case_ref == outcome.case_ref).one()
    message = db.get(InboundMessage, outcome.message_id)

    assert outcome.outcome != "in_review"
    assert db.query(IntakeCase).count() == 3
    assert third.id not in {first.id, second.id}
    assert third.client_name == "Brooke Sophia Lapenna"
    assert third.members[0].source == "cover_sheet"
    assert third.members[0].nationality == "United Kingdom"
    assert message.classification == "new_case"
    assert not open_reviews(db, ReviewReason.QUERY_EMAIL)
    assert db.query(AuditLog).filter_by(action="new_case_ignored_collecting_ambiguity").count() == 1


def test_returning_mailbox_is_not_held_as_unknown_sender(db, llm_email, monkeypatch):
    auto_mode(db)
    monkeypatch.setattr("app.integrations.broker_directory.find", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("app.integrations.portal_session.known_user", lambda *_args, **_kwargs: False)
    set_setting(db, "duplicate_overlap_threshold", 1.01, "test")
    llm_email["result"] = {"classification": "new_case", "confidence": 0.95, "reason": "quote request", "members": []}
    prior = IntakeCase(
        channel="email",
        status=CaseStatus.CLOSED,
        broker_email="broker@alpha-brokers.ae",
        case_ref="MH-PRIOR",
        client_name="Prior Client",
    )
    db.add(prior)
    db.flush()
    meta = save_bytes(_cover_sheet_bytes(), "Cover Sheet Brooke Sophia Lapenna.pdf")
    attachment = AttachmentInput(content_type="application/pdf", **meta)

    outcome = pipeline.process_envelope(db, email_envelope(attachments=[attachment]))
    case = db.query(IntakeCase).filter(IntakeCase.case_ref == outcome.case_ref).one()

    assert not open_reviews(db, ReviewReason.UNKNOWN_SENDER)
    assert case.client_name == "Brooke Sophia Lapenna"
    assert case.members[0].nationality == "United Kingdom"


def test_follow_up_still_asks_when_collecting_cases_are_ambiguous(db, llm_email, monkeypatch):
    auto_mode(db)
    monkeypatch.setattr(pipeline, "_sender_is_broker", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("app.integrations.broker_directory.find", lambda *_args, **_kwargs: None)
    set_setting(db, "duplicate_overlap_threshold", 1.01, "test")
    set_setting(db, "request_confirmation_documents", True, "test")
    llm_email["result"] = {"classification": "new_case", "confidence": 0.95, "reason": "quote request", "members": []}
    meta = save_bytes(_cover_sheet_bytes(), "Cover Sheet Brooke Sophia Lapenna.pdf")
    attachment = AttachmentInput(content_type="application/pdf", **meta)

    pipeline.process_envelope(db, email_envelope(attachments=[attachment]))
    first = db.query(IntakeCase).one()
    _mark_analysed(first)
    db.flush()
    pipeline.process_envelope(
        db,
        email_envelope(
            message_id="<pack-2@broker.ae>",
            conversation_id="conv-pack-2",
            subject="client demo Brooke pack 2",
            body="want to create a new case for this client",
            attachments=[attachment],
        ),
    )
    second = db.query(IntakeCase).filter(IntakeCase.id != first.id).one()
    _mark_analysed(second)
    db.flush()

    llm_email["result"] = {"classification": "follow_up", "confidence": 0.95, "reason": "documents", "members": []}
    outcome = pipeline.process_envelope(
        db,
        email_envelope(
            message_id="<docs@broker.ae>",
            conversation_id="conv-docs",
            subject="please find the documents",
            body="please find the attached documents",
            attachments=[attachment],
        ),
    )

    assert outcome.outcome == "in_review"
    assert open_reviews(db, ReviewReason.QUERY_EMAIL)
    assert db.query(IntakeCase).count() == 2


def test_failed_portal_create_keeps_the_start_date_reply(db, llm_email, portal, monkeypatch):
    auto_mode(db)
    monkeypatch.setattr(pipeline, "_sender_is_broker", lambda *_args, **_kwargs: True)
    llm_email["result"] = {"classification": "new_case", "confidence": 0.95, "reason": "quote request", "members": []}
    meta = save_bytes(_cover_sheet_bytes("23/11/2026"), "Cover Sheet Brooke Sophia Lapenna.pdf")
    attachment = AttachmentInput(content_type="application/pdf", **meta)

    first = pipeline.process_envelope(db, email_envelope(attachments=[attachment]))
    case = db.query(IntakeCase).one()
    assert first.outcome == "awaiting_info"
    assert (case.details or {}).get("policy_effective_date") == "2026-11-23"
    assert case.portal_case_id is None

    def fail_create(_payload):
        raise RuntimeError(
            "Dear Broking Partner, we have detected multiple entries from your side for the same client."
        )

    portal.create_case = fail_create
    monkeypatch.setattr("app.agents.intake.portal_actions.handle_portal_intent", lambda *_args, **_kwargs: None)
    llm_email["result"] = {
        "classification": "follow_up",
        "confidence": 0.95,
        "reason": "start date provided",
        "members": [],
        "policy_effective_date": "2026-12-31",
    }
    outcome = pipeline.process_envelope(
        db,
        email_envelope(
            message_id="<start-date@broker.ae>",
            conversation_id="conv-1",
            in_reply_to="<m1@broker.ae>",
            subject=f"Re: Quotation request [{case.case_ref}]",
            body="kindly use the policy start date 31 dec 2026",
        ),
    )
    db.refresh(case)
    reply = db.get(InboundMessage, outcome.message_id)

    assert outcome.outcome == "portal_create_failed"
    assert outcome.case_ref == case.case_ref
    assert reply is not None and reply.case_id == case.id
    assert db.query(InboundMessage).filter(InboundMessage.case_id == case.id).count() == 2
    assert (case.details or {}).get("policy_effective_date") == "2026-12-31"
    assert (case.details or {}).get("policy_effective_date_source") == "broker"
    assert "multiple entries" in ((case.details or {}).get("portal_push_error") or "")
    assert case.status == CaseStatus.ON_HOLD
    assert case.portal_case_id is None
    assert open_reviews(db, ReviewReason.CASE_CREATION)


def test_critical_email_case_is_created_as_a_portal_draft(db, llm_email, portal, monkeypatch):
    auto_mode(db)
    monkeypatch.setattr(pipeline, "_sender_is_broker", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("app.integrations.broker_directory.find", lambda *_args, **_kwargs: None)
    set_setting(
        db,
        "triage_rules",
        [{"id": "age-1", "label": "Member older than 1", "enabled": True, "metric": "member_age", "op": "gt", "value": 1}],
        "test",
    )
    llm_email["result"] = {"classification": "new_case", "confidence": 0.95, "reason": "quote request", "members": []}
    meta = save_bytes(_cover_sheet_bytes(), "Cover Sheet Brooke Sophia Lapenna.pdf")
    attachment = AttachmentInput(content_type="application/pdf", **meta)

    outcome = pipeline.process_envelope(db, email_envelope(attachments=[attachment]))
    case = db.query(IntakeCase).one()

    assert outcome.outcome == "critical_hold"
    assert case.client_name == "Brooke Sophia Lapenna"
    assert case.portal_case_id == f"STUB-{case.case_ref}"
    assert len(portal.created) == 1
    assert case.status == CaseStatus.ON_HOLD
    assert (case.details or {}).get("triage", {}).get("level") == "critical"
    assert [r.reason for r in open_reviews(db)] == [ReviewReason.CRITICAL_CASE]
    assert db.query(OutboundRequest).filter_by(request_type=RequestType.OFFER_LETTER).count() == 0
