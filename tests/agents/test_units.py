"""Pure-logic tests: subject handling, envelopes, census reading, rules, dedupe keys, MAF pre-fill, MAF links."""
from datetime import date

import pytest

from app.agents.intake.dedupe import fingerprint, member_key, member_keys, overlap_ratio
from app.agents.intake.email_adapter import envelope_from_graph
from app.agents.intake.envelope import MemberInput
from app.agents.intake.portal_adapter import PortalSubmission, envelope_from_portal
from app.agents.intake.rules import check_minimum_data
from app.agents.intake.thread_matching import extract_case_refs, format_case_ref, normalize_subject, tag_subject
from app.agents.maf_link import InvalidMafToken, build_link, create_token, verify_token
from app.services.document_intelligence.census_extractor import members_from_rows, parse_dob
from app.services.document_intelligence.maf_extractor import build_prefill, compute_bmi

from .conftest import load_fixture


# ---- subjects / threading helpers ------------------------------------------


@pytest.mark.parametrize(
    "subject,expected",
    [
        ("RE: FW: [EXTERNAL] Individual quote - Ahmed Khan family", "individual quote - ahmed khan family"),
        ("Fwd: re:  Quote for Mr Ali [MH-000012]", "quote for mr ali"),
        ("AW: WG: Angebot", "angebot"),
        (None, ""),
    ],
)
def test_normalize_subject(subject, expected):
    assert normalize_subject(subject) == expected


def test_tag_subject_adds_case_ref_once():
    ref = format_case_ref(12, when=date(2026, 4, 19))
    assert ref == "CS-190426-A12-V1"
    tagged = tag_subject("RE: Quote", ref)
    assert tagged == "RE: Quote [CS-190426-A12-V1]"
    assert tag_subject(tagged, ref) == tagged


def test_extract_case_refs_from_subject_and_body():
    refs = extract_case_refs(
        "Documents for your review",
        "Please attach these to CS-160926-R110142-V7. Also see CS-160926-R110142-V7 again.",
    )
    assert refs == ["CS-160926-R110142-V7"]
    tagged = extract_case_refs("[CS-080926-R109750-V3] MAF attached", "")
    assert tagged[0] == "CS-080926-R109750-V3"


# ---- envelopes -------------------------------------------------------------


def test_envelope_from_graph_fixture():
    envelope = envelope_from_graph(load_fixture("graph_message_new_case.json"), [])
    assert envelope.channel == "email"
    assert envelope.source_message_id == "<CAF7x1@mail.alpha-brokers.ae>"
    assert envelope.conversation_id == "AAQkAGI2conv001"
    assert envelope.sender_email == "priya.nair@alpha-brokers.ae"
    assert envelope.broker_email == "priya.nair@alpha-brokers.ae"
    assert envelope.in_reply_to == "<prev123@client.com>"
    assert envelope.references == ["<root001@client.com>", "<prev123@client.com>"]
    assert envelope.cc == ["ops@alpha-brokers.ae"]
    assert "Original Message" not in envelope.latest_text
    assert "Original Message" in envelope.body_text
    assert envelope.received_at.year == 2026


def test_envelope_from_portal():
    submission = PortalSubmission.model_validate(
        {
            "submission_id": "sub-1",
            "broker": {"id": "B7", "name": "Alpha", "email": "Ops@Alpha.ae"},
            "client": {"name": "Ahmed Khan", "email": "ahmed@example.com"},
            "plan_requested": "Enhanced",
            "members": [{"full_name": "Ahmed Khan", "dob": "1985-03-14"}],
        }
    )
    envelope = envelope_from_portal(submission, [])
    assert envelope.source_message_id == "portal:sub-1"
    assert envelope.broker_email == "ops@alpha.ae"
    assert envelope.members[0].dob == date(1985, 3, 14)
    assert envelope.members[0].confidence == 1.0


# ---- census ----------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        ("14/03/1985", date(1985, 3, 14)),
        ("1985-03-14", date(1985, 3, 14)),
        ("14-Mar-1985", date(1985, 3, 14)),
        ("31048", date(1985, 1, 1)),
        ("01/02/15", date(2015, 2, 1)),
        ("n/a", None),
        ("", None),
    ],
)
def test_parse_dob(value, expected):
    assert parse_dob(value) == expected


def test_members_from_rows_finds_header_below_title():
    rows = [
        ["Census for Ahmed Khan family", None, None, None],
        [None, None, None, None],
        ["S.No", "Member Name", "Date of Birth", "Gender", "Relationship"],
        [1, "Ahmed Khan", "14/03/1985", "M", "Principal"],
        [2, "Sara Khan", "02/07/1988", "F", "Spouse"],
        [3, "Omar Khan", "", "M", "Child"],
        [None, None, None, None, None],
    ]
    result = members_from_rows(rows)
    assert [m.full_name for m in result] == ["Ahmed Khan", "Sara Khan", "Omar Khan"]
    assert result[0].dob == date(1985, 3, 14)
    assert result[0].gender == "Male"
    assert result[1].relation == "Spouse"
    assert result[2].dob is None and result[2].confidence < 0.9


def test_members_from_rows_first_and_last_name_columns():
    rows = [["First Name", "Last Name", "DOB"], ["Ahmed", "Khan", "14/03/1985"]]
    result = members_from_rows(rows)
    assert result[0].full_name == "Ahmed Khan"


def test_members_from_rows_without_dob_header_returns_none():
    assert members_from_rows([["Name", "Plan"], ["Ahmed", "Enhanced"]]) is None


# ---- minimum data ----------------------------------------------------------


def test_minimum_data_complete():
    result = check_minimum_data([MemberInput(full_name="Ahmed Khan", dob=date(1985, 3, 14))], ["full_name", "dob"])
    assert result.complete and result.missing_items == []


def test_minimum_data_lists_each_missing_item():
    result = check_minimum_data(
        [MemberInput(full_name="Ahmed Khan"), MemberInput(dob=date(2015, 1, 20))],
        ["full_name", "dob"],
    )
    assert not result.complete
    assert result.missing_items == ["Date of birth for Ahmed Khan", "Full name for member 2"]


def test_minimum_data_flags_impossible_dob():
    result = check_minimum_data([MemberInput(full_name="A B", dob=date(2099, 1, 1))], ["full_name", "dob"], today=date(2026, 11, 4))
    assert not result.complete
    assert "looks incorrect" in result.missing_items[0]


def test_minimum_data_no_members():
    result = check_minimum_data([], ["full_name", "dob"])
    assert not result.complete and "census" in result.missing_items[0].lower()


# ---- dedupe keys -----------------------------------------------------------


def test_member_key_ignores_order_case_and_punctuation():
    a = member_key(MemberInput(full_name="Mohammed  Al-Ali", dob=date(1985, 1, 12)))
    b = member_key(MemberInput(full_name="AL ALI, mohammed", dob=date(1985, 1, 12)))
    assert a == b == "al ali mohammed|1985-01-12"
    assert member_key(MemberInput(full_name="No Dob")) is None


def test_cover_sheet_and_census_are_one_member_by_name_and_dob():
    from app.agents.intake.member_identity import merge_member_sources, nationalities_match
    from app.services.document_intelligence.cover_sheet import extract_cover_sheet

    text = (
        "Pacific Prime: Medical Insurance Client Coverage Details\n"
        "Start Date:\n2026-11-26\n"
        "Title First / Middle / Last DOB Nationality Relationship\n"
        "1 Mrs Elena / Durin 1966-07-03 Italian Self\n"
        "Address (Mail): Dubai, UAE\n"
        "E-mail Address: elena.durin@outlook.com\n"
        "Plan Name: MaxWell DHA - Mednet\n"
        "Plan: Prestige, Silver Premium\n"
    )
    cover = extract_cover_sheet(text=text, filename="Elena Cover sheet.pdf")
    assert cover["policy_effective_date"] == "2026-11-26"
    assert cover["client_name"] == "Elena Durin"
    assert len(cover["members"]) == 1
    census = MemberInput(
        full_name="Elena Durin", dob=date(1966, 7, 3), gender="Female",
        relation="Applicant", nationality="ITALY", emirate="Dubai",
    )
    body = MemberInput(full_name="Elena Durin", dob=date(1966, 7, 3), relation="principal")
    merged = merge_member_sources(cover["members"], [census], [body])
    assert len(merged) == 1
    assert merged[0].full_name == "Elena Durin"
    assert merged[0].dob == date(1966, 7, 3)
    assert merged[0].nationality == "Italy"
    assert merged[0].emirate == "Dubai"
    assert nationalities_match("Italian", "ITALY")


def test_cover_sheet_member_is_not_duplicated_by_a_misread_maf_name():
    from app.agents.intake.member_identity import enrich_members, same_person

    cover = MemberInput(
        full_name="Brooke Sophia Lapenna",
        dob=date(2003, 4, 7),
        gender="Female",
        relation="Self",
        nationality="British",
        confidence=0.95,
    )
    maf = MemberInput(
        full_name="Broone Lapenna",
        dob=date(2003, 4, 7),
        gender="Female",
        nationality="United Kingdom",
        confidence=0.75,
    )
    assert same_person(cover, maf)
    merged = enrich_members([cover], [maf])
    assert len(merged) == 1
    assert merged[0].full_name == "Brooke Sophia Lapenna"
    assert merged[0].relation == "Self"
    assert merged[0].dob == date(2003, 4, 7)
    assert merged[0].nationality == "United Kingdom"


def test_cover_sheet_does_not_gain_an_extra_member_from_the_maf():
    from app.agents.intake.member_identity import enrich_members

    cover = MemberInput(full_name="Brooke Sophia Lapenna", dob=date(2003, 4, 7), relation="Self")
    stranger = MemberInput(full_name="Other Person", dob=date(1990, 1, 1), relation="Self")
    merged = enrich_members([cover], [stranger])
    assert len(merged) == 1
    assert merged[0].full_name == "Brooke Sophia Lapenna"


def test_same_dob_different_people_stay_separate():
    from app.agents.intake.member_identity import same_person

    assert not same_person(
        MemberInput(full_name="Sara Khan", dob=date(2010, 1, 1)),
        MemberInput(full_name="Omar Khan", dob=date(2010, 1, 1)),
    )


def test_same_name_different_dob_stays_two_people():
    from app.agents.intake.member_identity import merge_member_sources

    merged = merge_member_sources([
        MemberInput(full_name="Elena Durin", dob=date(1966, 7, 3)),
        MemberInput(full_name="Elena Durin", dob=date(1990, 1, 1)),
    ])
    assert len(merged) == 2


def test_broker_of_record_signature_is_not_a_cover_sheet_member():
    from app.services.document_intelligence.classifier import classify_attachment
    from app.services.document_intelligence.cover_sheet import (
        extract_cover_sheet,
        looks_like_cover_sheet,
        members_from_cover_text,
    )

    bor = (
        "BROKER OF RECORD\n"
        "POLICY HOLDER NAME ELENA DURIN\n"
        "I agree that this service will be performed for no further fees or increased premium payment, "
        "and that the details of my coverage will not be affected.\n"
        "Signature: Clina Damin Date 19/11/2026\n"
    )
    filename = "1696981_Elena Durin_IM_2026_MaxHealth_BOR (1).pdf"
    assert not looks_like_cover_sheet(filename, bor)
    assert members_from_cover_text(bor) == []
    assert extract_cover_sheet(text=bor, filename=filename)["members"] == []
    classified = classify_attachment("bor.pdf", filename, text=bor)
    assert classified["doc_type"] == "other"


def test_cover_sheet_start_date_that_has_passed_blocks_portal_create():
    from datetime import date, timedelta

    from app.agents.intake.pipeline import portal_case_essentials_missing

    missing = portal_case_essentials_missing({
        "policy_effective_date": "2026-11-26",
        "policy_effective_date_source": "cover_sheet",
    })
    assert any("already passed" in item for item in missing)
    assert any("cover sheet" in item for item in missing)

    future = (date.today() + timedelta(days=14)).isoformat()
    assert portal_case_essentials_missing({
        "policy_effective_date": future,
        "policy_effective_date_source": "cover_sheet",
    }) == []


def test_broker_start_date_is_not_replaced_by_the_cover_sheet():
    from types import SimpleNamespace

    from app.agents.intake.pipeline import _apply_cover_sheet_details

    case = SimpleNamespace(
        details={"policy_effective_date": "2027-01-15", "policy_effective_date_source": "broker"},
        client_name="Elena Durin",
        client_email=None,
        plan_requested=None,
        emirate=None,
    )
    _apply_cover_sheet_details(case, SimpleNamespace(cover_details={"policy_effective_date": "2026-11-26"}))
    assert case.details["policy_effective_date"] == "2027-01-15"
    assert case.details["policy_effective_date_source"] == "broker"


def test_fingerprint_is_order_independent_and_overlap():
    first = member_keys([MemberInput(full_name="A One", dob=date(1990, 1, 1)), MemberInput(full_name="B Two", dob=date(1991, 1, 1))])
    second = list(reversed(first))
    assert fingerprint(first) == fingerprint(second)
    assert overlap_ratio({"a", "b", "c"}, {"a", "b"}) == 1.0
    assert overlap_ratio({"a", "b", "c", "d"}, {"a", "x", "y", "z"}) == 0.25


# ---- MAF pre-fill ----------------------------------------------------------


def _raw_member(**fields):
    return {"fields": {k: {"value": v, "confidence": 0.95} for k, v in fields.items()}, "declarations": []}


def test_compute_bmi():
    assert compute_bmi(175, 70) == 22.9
    assert compute_bmi(None, 70) is None
    assert compute_bmi(17.5, 70) is None


def test_build_prefill_bmi_units_and_maternity_section():
    raw = {
        "members": [
            _raw_member(**{"personal.full_name": "Sara Khan", "personal.dob": "1988-07-02", "personal.gender": "F", "physical.height_cm": "1.62 m", "physical.weight_kg": "60kg"}),
            _raw_member(**{"personal.full_name": "Ahmed Khan", "personal.dob": "14/03/1985", "personal.gender": "Male", "physical.height_cm": "5'9", "physical.weight_kg": "176 lbs"}),
        ]
    }
    prefill = build_prefill(raw, threshold=0.8, today=date(2026, 11, 4))
    sara, ahmed = prefill.members
    assert sara.fields["physical.height_cm"].value == 162.0
    assert sara.bmi == 22.9
    assert sara.sections["maternity"] is True
    assert "maternity.currently_pregnant" in sara.missing_required
    assert ahmed.fields["personal.dob"].value == "1985-03-14"
    assert ahmed.fields["physical.height_cm"].value == 175.3
    assert ahmed.fields["physical.weight_kg"].value == 79.8
    assert ahmed.sections["maternity"] is False
    assert "maternity.currently_pregnant" not in ahmed.missing_required


def test_build_prefill_flags_low_confidence_and_declarations():
    raw = {
        "members": [
            {
                "fields": {
                    "personal.full_name": {"value": "Ahmed Khan", "confidence": 0.5},
                    "personal.gender": {"value": "Male", "confidence": 0.99},
                },
                "declarations": [{"code": "D02", "answer": "yes", "details": "Type 2 diabetes since 2019", "confidence": 0.9}],
            }
        ]
    }
    prefill = build_prefill(raw, threshold=0.8, today=date(2026, 11, 4))
    member = prefill.members[0]
    assert member.fields["personal.full_name"].needs_review is True
    assert "members[0].personal.full_name" in prefill.low_confidence_fields
    assert prefill.any_declaration_yes is True
    d02 = next(d for d in member.declarations if d.code == "D02")
    assert d02.answer is True and d02.needs_review is False
    d01 = next(d for d in member.declarations if d.code == "D01")
    assert d01.answer is None and d01.needs_review is True
    assert "physical.height_cm" in member.missing_required


# ---- MAF link --------------------------------------------------------------


def test_maf_token_roundtrip_and_tamper():
    token, _ = create_token("MH-000001", "Client@Example.com")
    data = verify_token(token)
    assert data["case"] == "MH-000001" and data["to"] == "client@example.com"
    payload, sig = token.split(".")
    with pytest.raises(InvalidMafToken):
        verify_token(f"{payload}x.{sig}")


def test_maf_token_expired():
    token, _ = create_token("MH-000001", "a@b.c", ttl_hours=-1)
    with pytest.raises(InvalidMafToken):
        verify_token(token)


def test_build_link_contains_token():
    link, _ = build_link("MH-000002", "a@b.c")
    assert "token=" in link


def _critical_case(db, *, with_medical_report: bool):
    from app.agents.models import Channel, DocType, IntakeAttachment, IntakeCase, IntakeMember

    case = IntakeCase(
        case_ref="CS-291226-A1-V1",
        channel=Channel.EMAIL,
        status="on_hold",
        broker_email="broker@alpha-brokers.ae",
        broker_name="Anurag",
        client_name="Elena Durin",
        details={},
    )
    db.add(case)
    db.flush()
    db.add(IntakeMember(case_id=case.id, full_name="Elena Durin", relation="principal"))
    if with_medical_report:
        db.add(
            IntakeAttachment(
                case_id=case.id,
                filename="Elena Durin Medical Report.pdf",
                doc_type=DocType.MEDICAL_REPORT,
                storage_path="/tmp/elena-medical.pdf",
            )
        )
    db.flush()
    db.refresh(case)
    return case


class _CriticalCfg:
    manual_intervention_email = "uw@maxhealth.ae"
    auto_send = False
    assistant_name = "Max AI"


def test_critical_hold_does_not_reask_when_medical_report_is_already_on_the_case(db):
    from app.agents.intake.underwriting_thread import ASK_KEY
    from app.agents.models import OutboundRequest
    from app.services.broker_comms import request_manual_intervention

    case = _critical_case(db, with_medical_report=True)
    request_manual_intervention(db, case, ["Pre-existing condition: Elena Durin (B15)"], _CriticalCfg())
    db.flush()

    broker = (
        db.query(OutboundRequest)
        .filter(OutboundRequest.case_id == case.id, OutboundRequest.to_email == "broker@alpha-brokers.ae")
        .one()
    )
    internal = (
        db.query(OutboundRequest)
        .filter(OutboundRequest.case_id == case.id, OutboundRequest.to_email == "uw@maxhealth.ae")
        .one()
    )
    assert "please reply to this email with the supporting medical documents" not in broker.body.lower()
    assert "already sent" in broker.body.lower()
    assert "asked for the supporting medical" not in internal.body.lower()
    assert "already on the case" in internal.body.lower()
    assert not (case.details or {}).get(ASK_KEY, {}).get("open")


def _case_with_stale_maf_checklist(db, tmp_path, *, level="green", stage="analysed", missing=()):
    from app.agents.models import Channel, DocType, IntakeAttachment, IntakeCase

    case = IntakeCase(case_ref="CS-291226-B1-V1", channel=Channel.EMAIL, status="maf_received", details={})
    db.add(case)
    db.flush()
    path = tmp_path / "maf.pdf"
    path.write_bytes(b"%PDF-1.4")
    att = IntakeAttachment(case_id=case.id, filename="maf.pdf", doc_type=DocType.MAF, storage_path=str(path))
    db.add(att)
    db.flush()
    case.details = {
        "triage": {"level": level, "reasons": []},
        "maf_prefill": {"members": [{"fields": {}, "missing_required": list(missing)}]},
        "confirmation": {
            "stage": stage,
            "items": [{
                "key": "maf", "label": "Medical Application Form (MAF)", "doc_type": "maf", "required": True,
                "status": "review", "reason": "being checked by our team", "attachment_ids": [att.id],
            }],
        },
    }
    db.commit()
    return case, att.id


def test_confirming_the_maf_updates_a_checklist_built_earlier(db, tmp_path):
    from app.agents.intake.pipeline import confirm_maf

    case, att_id = _case_with_stale_maf_checklist(db, tmp_path)
    confirm_maf(db, case, "maf-attachment-auto")
    db.commit()
    db.refresh(case)
    block = case.details["confirmation"]
    assert block["stage"] == "analysed"
    assert block["items"][0]["status"] == "verified"
    assert block["items"][0]["reason"] == "completed and checked"
    assert block["items"][0]["attachment_ids"] == [att_id]


def test_confirming_a_critical_maf_keeps_it_in_review(db, tmp_path):
    from app.agents.intake.pipeline import confirm_maf

    case, _ = _case_with_stale_maf_checklist(db, tmp_path, level="critical")
    confirm_maf(db, case, "uw@maxhealth.ae")
    assert case.details["confirmation"]["items"][0]["status"] == "review"


def test_confirming_an_incomplete_maf_does_not_verify_it(db, tmp_path):
    from app.agents.intake.pipeline import confirm_maf

    case, _ = _case_with_stale_maf_checklist(db, tmp_path, missing=["personal.dob"])
    confirm_maf(db, case, "uw@maxhealth.ae")
    assert case.details["confirmation"]["items"][0]["status"] == "received"


def test_confirming_the_maf_leaves_a_closed_checklist_alone(db, tmp_path):
    from app.agents.intake.pipeline import confirm_maf

    case, _ = _case_with_stale_maf_checklist(db, tmp_path, stage="closed")
    confirm_maf(db, case, "uw@maxhealth.ae")
    assert case.details["confirmation"]["items"][0]["status"] == "review"


def test_case_view_shows_an_already_confirmed_maf_as_verified(db, tmp_path):
    from app.api.intake import _case_summary

    case, _ = _case_with_stale_maf_checklist(db, tmp_path)
    assert _case_summary(case)["confirmation"]["verified"] == 0
    case.details = {**case.details, "maf_confirmed_by": "maf-attachment-auto"}
    db.commit()
    view = _case_summary(case)["confirmation"]
    assert (view["verified"], view["required"], view["missing"]) == (1, 1, [])
    assert case.details["confirmation"]["items"][0]["status"] == "review"


def test_critical_hold_asks_for_medical_documents_only_when_they_are_missing(db):
    from app.agents.intake.underwriting_thread import ASK_KEY
    from app.agents.models import OutboundRequest
    from app.services.broker_comms import request_manual_intervention

    case = _critical_case(db, with_medical_report=False)
    request_manual_intervention(db, case, ["Pre-existing condition: Elena Durin (B15)"], _CriticalCfg())
    db.flush()

    broker = (
        db.query(OutboundRequest)
        .filter(OutboundRequest.case_id == case.id, OutboundRequest.to_email == "broker@alpha-brokers.ae")
        .one()
    )
    assert "supporting medical documents" in broker.body.lower()
    assert (case.details or {}).get(ASK_KEY, {}).get("open") is True


def test_green_case_emails_the_broker_to_confirm_and_does_not_confirm_the_portal(db):
    from app.agents.intake.confirmation import finalize
    from app.agents.models import Channel, IntakeCase, IntakeMember, OutboundRequest

    case = IntakeCase(
        case_ref="CS-301226-B9-V1",
        channel=Channel.PORTAL,
        status="ready_for_underwriting",
        broker_email="broker@alpha-brokers.ae",
        broker_name="Anurag",
        client_name="Elena Durin",
        plan_requested="MaxWell",
        emirate="Dubai",
        portal_case_id="B90001",
        details={
            "triage": {"level": "green", "reasons": []},
            "maf_confirmed_by": "maf-attachment-auto",
            "confirmation": {
                "stage": "collecting",
                "client_approved_at": "2026-12-30T00:00:00+00:00",
                "portal_case_number": "CS-301226-B90001-V1",
                "items": [
                    {"key": "maf", "label": "Medical Application Form (MAF)", "doc_type": "maf", "required": True, "status": "verified"},
                    {"key": "doc:201", "label": "Signed & Stamped Quote", "doc_type": "signed_quote", "required": False, "status": "missing"},
                ],
            },
        },
    )
    db.add(case)
    db.flush()
    db.add(IntakeMember(case_id=case.id, full_name="Elena Durin", relation="principal"))
    db.flush()
    db.refresh(case)

    outcome = finalize(db, case, _CriticalCfg())
    db.flush()
    assert outcome == "confirmation_awaiting_broker"
    assert case.details["confirmation"]["stage"] == "manual"
    assert case.details["confirmation"]["broker_confirm_kind"] == "green"
    mail = db.query(OutboundRequest).filter(OutboundRequest.case_id == case.id).one()
    assert "green" in mail.body.lower()
    assert "confirm the case yourself" in mail.body.lower()
    assert "Stamped Quote" in mail.body
    assert finalize(db, case, _CriticalCfg()) == "confirmation_awaiting_broker"
    assert db.query(OutboundRequest).filter(OutboundRequest.case_id == case.id).count() == 1


def test_maf_request_waits_until_the_client_has_accepted(db):
    from app.agents.intake.confirmation import client_approved, mark_client_approved
    from app.agents.models import Channel, IntakeCase

    case = IntakeCase(
        case_ref="CS-301226-B8-V1",
        channel=Channel.PORTAL,
        status="received",
        details={"confirmation": {"stage": "analysed", "awaiting_client_approval": True, "items": []}},
    )
    db.add(case)
    db.commit()
    assert client_approved(case) is False
    mark_client_approved(case, by="broker", note="Broker said the client accepted the offer")
    assert client_approved(case) is True
    assert case.details["confirmation"]["awaiting_client_approval"] is False
