"""
Smoke tests for the Broker Portal agent features added in the write-ledger / undo / bulk / watch / health work.

Everything runs against the throwaway SQLite database from conftest. The portal is faked: the write handler,
the case snapshot and the batch resolver are replaced with an in-memory portal state, so no portal, OpenAI or
Graph call is made. The LLM routing eval (app/agents/intake/routing_eval.py) is NOT part of this file because
it needs a live model.

Run inside the API container:
    docker compose run --rm -v ./tests:/app/tests maxhealth-ai sh -c "pip install -q pytest && python -m pytest tests/agents/test_portal_agent_smoke.py -q"
"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.agents.intake import ask_max as ask_max_module
from app.agents.intake import portal_gap_watch, portal_watch
from app.agents.intake.portal_actions import executor, handlers, handlers_ext, ledger
from app.agents.intake.portal_actions.handlers import PortalActionError
from app.agents.models import AuditLog, Channel, IntakeCase, PortalActionRun, ReviewItem
from app.agents.settings_store import set_setting


# --------------------------------------------------------------------------------------
# Fake portal state and patched portal boundary
# --------------------------------------------------------------------------------------


@pytest.fixture
def portal_state(monkeypatch):
    state = {
        "loadings": {"maxMedical": 15.0, "broker": 15.0, "tpa": 3.6, "dic": 3.75},
        "members": ["Ann Lee", "Bob Ray", "Cy Doe"],
        "status_id": 1,
        "status_name": "Draft",
        "total": 1000.0,
        "break_loading": False,
        "fail_next": False,
        "mode": "auto",
    }

    def snapshot(_nid):
        return {
            "status_id": state["status_id"],
            "status_name": state["status_name"],
            "member_count": len(state["members"]),
            "member_names": list(state["members"]),
            "loadings": dict(state["loadings"]),
            "total_premium": state["total"],
        }

    def run_handler(action_id, _nid, slots):
        if state["fail_next"]:
            raise PortalActionError("portal said no (test)")
        if action_id == "update_loading":
            state["loadings"].update({k: float(v) for k, v in slots["loading"].items()})
            if state["break_loading"]:
                state["loadings"]["broker"] = 99.0
        if action_id == "add_member":
            state["members"].append(slots["member"]["name"])
        if action_id == "delete_members":
            state["members"] = [m for m in state["members"] if m not in slots["member_names"]]
        return {"ok": True, "action": action_id}

    monkeypatch.setattr(ledger, "snapshot_case", snapshot)
    monkeypatch.setattr(ledger, "_is_stub", lambda: False)
    monkeypatch.setattr(executor, "_run_handler", run_handler)
    monkeypatch.setattr(
        executor,
        "_action_config",
        lambda _db, _aid: {"mode": state["mode"], "allow_ask_max": True, "allow_email": True},
    )
    monkeypatch.setattr(executor, "precheck_action", lambda _a, _n: None)
    monkeypatch.setattr(ledger, "preview_lines", lambda _a, _n, _s: ["Loadings: Broker 15% → 20%"])
    handlers._health_events.clear()
    yield state
    handlers._health_events.clear()


@pytest.fixture
def case(db):
    row = IntakeCase(
        case_ref="CS-TEST-1",
        portal_case_id="CS-TEST-1",
        channel=Channel.PORTAL,
        status="received",
        details={},
    )
    db.add(row)
    db.flush()
    return row


@pytest.fixture
def resolve_batch(monkeypatch, db):
    def resolve(session, ref):
        found = session.query(IntakeCase).filter(IntakeCase.case_ref == ref).first()
        return (found, "123", ref)

    monkeypatch.setattr(ledger, "_resolve_for_batch", resolve)


LOADING_20 = {"loading": {"maxMedical": 15, "broker": 20, "tpa": 3.6, "dic": 3.75}}


# --------------------------------------------------------------------------------------
# Write ledger, verification, undo
# --------------------------------------------------------------------------------------


def test_auto_write_is_verified_gets_undo_and_skips_review_queue(db, case, portal_state):
    before_reviews = db.query(ReviewItem).count()
    _, run = ledger.run_write(
        db, action_id="update_loading", numeric_id="123", display="CS-TEST-1",
        slots=LOADING_20, case=case, actor="user:t", channel="ask_max",
    )
    assert run.status == "executed"
    assert run.verification["verified"] is True
    assert run.undo["action_id"] == "update_loading"
    assert run.undo["slots"]["loading"]["broker"] == 15.0
    # auto means no confirmation: nothing was queued for review
    assert db.query(ReviewItem).count() == before_reviews


def test_undo_restores_state_and_a_second_undo_is_refused(db, case, portal_state):
    _, run = ledger.run_write(
        db, action_id="update_loading", numeric_id="123", display="CS-TEST-1",
        slots=LOADING_20, case=case, actor="user:t", channel="ask_max",
    )
    out = ledger.request_undo(db, run.id, actor="user:t")
    assert out["outcome"] == "undone"
    assert portal_state["loadings"]["broker"] == 15.0
    assert db.get(PortalActionRun, run.id).status == "undone"
    assert db.get(PortalActionRun, out["undo_run_id"]).undo_of_run_id == run.id
    with pytest.raises(PortalActionError):
        ledger.request_undo(db, run.id, actor="user:t")


def test_undo_of_an_undo_creates_no_redo(db, case, portal_state):
    _, run = ledger.run_write(
        db, action_id="update_loading", numeric_id="123", display="CS-TEST-1",
        slots=LOADING_20, case=case, actor="user:t", channel="ask_max",
    )
    out = ledger.request_undo(db, run.id, actor="user:t")
    undo_run = db.get(PortalActionRun, out["undo_run_id"])
    assert undo_run.undo is None


def test_portal_mismatch_is_reported_as_unverified(db, case, portal_state):
    portal_state["break_loading"] = True
    _, run = ledger.run_write(
        db, action_id="update_loading", numeric_id="123", display="CS-TEST-1",
        slots=LOADING_20, case=case, actor="user:t", channel="ask_max",
    )
    assert run.verification["verified"] is False
    assert "does not match" in run.verification["text"]


def test_add_member_verified_by_count_and_undo_deletes_that_member(db, case, portal_state):
    _, run = ledger.run_write(
        db, action_id="add_member", numeric_id="123", display="CS-TEST-1",
        slots={"member": {"name": "Dee Fox", "dob": "01/02/1990", "relation": "spouse"}},
        case=case, actor="user:t", channel="email",
    )
    assert run.verification["verified"] is True
    assert run.undo["action_id"] == "delete_members"
    assert run.undo["slots"]["member_names"] == ["Dee Fox"]


def test_delete_members_is_verified_by_absence_and_has_no_undo(db, case, portal_state):
    portal_state["members"].append("Dee Fox")
    _, run = ledger.run_write(
        db, action_id="delete_members", numeric_id="123", display="CS-TEST-1",
        slots={"member_names": ["Dee Fox"]}, case=case, actor="user:t", channel="ask_max",
    )
    assert run.verification["verified"] is True
    assert run.undo is None


def test_remove_variations_undo_assigns_back_and_unverifiable_change_says_accepted(db, case, portal_state):
    _, run = ledger.run_write(
        db, action_id="remove_variations", numeric_id="123", display="CS-TEST-1",
        slots={"variation_names": ["Maternity"]}, case=case, actor="user:t", channel="ask_max",
    )
    assert run.undo["action_id"] == "assign_variations"
    assert run.undo["slots"]["variation_names"] == ["Maternity"]
    assert run.verification["verified"] is None
    assert "Accepted" in run.verification["text"]


def test_failed_write_is_recorded_in_ledger_and_reraised(db, case, portal_state):
    portal_state["fail_next"] = True
    with pytest.raises(PortalActionError):
        ledger.run_write(
            db, action_id="apply_discount", numeric_id="123", display="CS-TEST-1",
            slots={"discount": 5}, case=case, actor="user:t", channel="ask_max",
        )
    failed = (
        db.query(PortalActionRun)
        .filter(PortalActionRun.status == "failed", PortalActionRun.action_id == "apply_discount")
        .first()
    )
    assert failed is not None and "test" in (failed.error or "")


def test_approval_mode_undo_is_queued_not_run(db, case, portal_state):
    _, run = ledger.run_write(
        db, action_id="update_loading", numeric_id="123", display="CS-TEST-1",
        slots=LOADING_20, case=case, actor="user:t", channel="ask_max",
    )
    portal_state["mode"] = "require_approval"
    out = ledger.request_undo(db, run.id, actor="user:t")
    assert out["outcome"] == "undo_pending_approval"
    review = db.get(ReviewItem, out["review_id"])
    assert review.payload["undo_of_run_id"] == run.id
    assert review.payload["action_id"] == "update_loading"
    assert portal_state["loadings"]["broker"] == 20.0  # not reverted yet


def test_undo_that_reverses_latest_undoable_change(db, case, portal_state):
    _, run = ledger.run_write(
        db, action_id="update_loading", numeric_id="123", display="CS-TEST-1",
        slots=LOADING_20, case=case, actor="user:t", channel="ask_max",
    )
    out = ledger.undo_last_for_case(db, case, actor="user:t")
    assert out["outcome"] == "undone"
    assert out["run_id"] == run.id


# --------------------------------------------------------------------------------------
# Bulk changes
# --------------------------------------------------------------------------------------


def test_approving_a_queued_undo_runs_it(db, case, portal_state):
    from app.agents.intake.review import resolve_review

    _, run = ledger.run_write(
        db, action_id="update_loading", numeric_id="123", display="CS-TEST-1",
        slots=LOADING_20, case=case, actor="user:t", channel="ask_max",
    )
    portal_state["mode"] = "require_approval"
    queued = ledger.request_undo(db, run.id, actor="user:t")
    assert portal_state["loadings"]["broker"] == 20.0
    resolve_review(db, queued["review_id"], "approve", resolved_by="reviewer@maxhealth.ae")
    assert portal_state["loadings"]["broker"] == 15.0
    assert db.get(PortalActionRun, run.id).status == "undone"


def test_approving_a_queued_bulk_change_writes_it(db, case, portal_state, resolve_batch):
    from app.agents.intake.review import resolve_review

    portal_state["mode"] = "require_approval"
    queued = ledger.run_bulk(
        db, action_id="update_loading",
        slots={"loading": {"maxMedical": 15, "broker": 21, "tpa": 3.6, "dic": 3.75}},
        case_refs=["CS-TEST-1"], actor="user:t", dry_run=False,
    )
    assert portal_state["loadings"]["broker"] == 15.0
    resolve_review(db, queued["rows"][0]["review_id"], "approve", resolved_by="reviewer@maxhealth.ae")
    assert portal_state["loadings"]["broker"] == 21.0


def test_bulk_dry_run_previews_and_writes_nothing(db, case, portal_state, resolve_batch):
    before = db.query(PortalActionRun).count()
    dry = ledger.run_bulk(
        db, action_id="update_loading", slots=LOADING_20,
        case_refs=["CS-TEST-1", "CS-TEST-1"], actor="user:t", dry_run=True,
    )
    assert len(dry["rows"]) == 1
    assert dry["rows"][0]["status"] == "preview"
    assert db.query(PortalActionRun).count() == before
    assert portal_state["loadings"]["broker"] == 15.0


def test_bulk_auto_run_writes_and_ledgers_each_case(db, case, portal_state, resolve_batch):
    before = db.query(PortalActionRun).count()
    live = ledger.run_bulk(
        db, action_id="update_loading", slots=LOADING_20,
        case_refs=["CS-TEST-1"], actor="user:t", dry_run=False,
    )
    assert live["rows"][0]["status"] == "executed"
    assert db.query(PortalActionRun).count() == before + 1


def test_bulk_approval_mode_queues_review_items(db, case, portal_state, resolve_batch):
    portal_state["mode"] = "require_approval"
    queued = ledger.run_bulk(
        db, action_id="update_loading",
        slots={"loading": {"maxMedical": 15, "broker": 21, "tpa": 3.6, "dic": 3.75}},
        case_refs=["CS-TEST-1"], actor="user:t", dry_run=False,
    )
    assert queued["rows"][0]["status"] == "pending_approval"
    assert queued["rows"][0].get("review_id")


def test_bulk_refuses_read_actions(db, case, portal_state, resolve_batch):
    with pytest.raises(PortalActionError):
        ledger.run_bulk(db, action_id="list_brokers", slots={}, case_refs=["CS-TEST-1"], actor="u", dry_run=True)


# --------------------------------------------------------------------------------------
# Ask Max: undo by chat
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phrase,expected",
    [
        ("undo that", True),
        ("I want to undo the loading change", True),
        ("please revert the last change", True),
        ("revert it", True),
        ("show loadings on CS-1", False),
        ("set broker loading to 20%", False),
    ],
)
def test_undo_phrase_detection(phrase, expected):
    assert bool(ask_max_module._UNDO_RE.search(phrase)) == expected


def test_chat_undo_reverses_change_and_second_undo_has_nothing_to_do(db, case, portal_state):
    ledger.run_write(
        db, action_id="update_loading", numeric_id="123", display="CS-TEST-1",
        slots={"loading": {"maxMedical": 15, "broker": 22, "tpa": 3.6, "dic": 3.75}},
        case=case, actor="user:smoke", channel="ask_max",
    )
    assert portal_state["loadings"]["broker"] == 22.0

    first = ask_max_module.answer_ask_max(db, message="undo that", case_ref="CS-TEST-1", requested_by="smoke")
    assert portal_state["loadings"]["broker"] == 15.0
    assert "Undone" in first["text"]

    second = ask_max_module.answer_ask_max(db, message="undo that", case_ref="CS-TEST-1", requested_by="smoke")
    text = second["text"].lower()
    assert "no recent change" in text or "can't be undone" in text or "already" in text


# --------------------------------------------------------------------------------------
# Proactive portal watch
# --------------------------------------------------------------------------------------


def _stale_emailed(db, ref, days_old):
    row = IntakeCase(
        case_ref=ref,
        portal_case_id=ref,
        channel=Channel.PORTAL,
        status="received",
        details={"portal_sync": {"display_status": "Emailed"}},
        created_at=datetime.now(timezone.utc) - timedelta(days=days_old),
    )
    db.add(row)
    db.flush()
    return row


def test_watch_flags_stale_emailed_once(db):
    _stale_emailed(db, "CS-WATCH-1", days_old=30)
    later = datetime.now(timezone.utc) + timedelta(days=8)
    first = portal_watch.run_portal_watch(db, now=later)
    assert first["raised"] == 1
    second = portal_watch.run_portal_watch(db, now=later)
    assert second["raised"] == 0
    assert second["already_open"] == 1


def test_watch_ignores_recent_drafts_and_fresh_emails(db):
    db.add(IntakeCase(
        case_ref="CS-WATCH-DRAFT", portal_case_id="CS-WATCH-DRAFT", channel=Channel.PORTAL, status="received",
        details={"portal_sync": {"display_status": "Draft"}},
        created_at=datetime.now(timezone.utc) - timedelta(days=3),
    ))
    _stale_emailed(db, "CS-WATCH-FRESH", days_old=1)
    result = portal_watch.run_portal_watch(db)
    assert result["raised"] == 0


def test_watch_reaches_cases_beyond_the_old_5000_cap(db):
    # Regression: the job used to stop after 5,000 cases by id, so a stale case with a high id was never checked.
    filler = [
        {
            "case_ref": f"CS-FILL-{i}",
            "portal_case_id": f"CS-FILL-{i}",
            "channel": Channel.PORTAL,
            "status": "received",
            "details": {"portal_sync": {"display_status": "Lost"}},
        }
        for i in range(5005)
    ]
    db.bulk_insert_mappings(IntakeCase, filler)
    db.flush()
    _stale_emailed(db, "CS-WATCH-LAST", days_old=30)
    result = portal_watch.run_portal_watch(db, now=datetime.now(timezone.utc) + timedelta(days=8))
    assert result["checked"] >= 5006
    assert result["raised"] == 1


def test_gap_watch_raises_missing_maf_once_when_auto_send_disabled(db):
    set_setting(db, "send_maf_link_on_case_creation", False, updated_by="test")
    db.add(
        IntakeCase(
            case_ref="CS-GAP-MAF-1",
            portal_case_id="CS-GAP-MAF-1",
            channel=Channel.PORTAL,
            status="received",
            broker_email="broker@example.com",
            client_name="Gap Client",
            details={"synced_from_portal": True, "origin": "broker_portal", "portal_sync": {"display_status": "Draft"}},
        )
    )
    db.flush()
    first = portal_gap_watch.run_portal_gap_watch(db)
    assert first["checked"] >= 1
    assert first["reviews_raised"] >= 1
    second = portal_gap_watch.run_portal_gap_watch(db)
    assert second["reviews_raised"] == 0
    open_maf = (
        db.query(ReviewItem)
        .filter(ReviewItem.status == "open")
        .all()
    )
    assert any((r.payload or {}).get("kind") == "missing_maf" for r in open_maf)


# --------------------------------------------------------------------------------------
# Portal health and read retry
# --------------------------------------------------------------------------------------


def test_health_is_ok_on_healthy_traffic_and_degraded_after_repeated_500s():
    handlers.record_portal_response(200, "x")
    assert handlers.portal_health_summary()["status"] == "ok"
    for _ in range(3):
        handlers.record_portal_response(500, "matching-premium")
    summary = handlers.portal_health_summary()
    assert summary["status"] == "degraded"
    assert summary["server_errors"] >= 3


class _FakeResponse:
    status_code = 200
    ok = True
    text = "{}"
    content = b"{}"
    headers = {}

    def json(self):
        return {"data": {"ok": True}}


def test_portal_read_retries_once_on_connection_drop(monkeypatch):
    import requests

    calls = {"n": 0}

    class _Http:
        def get(self, *_a, **_k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise requests.ConnectionError("dropped")
            return _FakeResponse()

    class _Creator:
        broker_base = "http://portal.test"
        http = _Http()

        def ensure_auth(self):
            return None

    monkeypatch.setattr(handlers_ext, "_creator", lambda: _Creator())
    monkeypatch.setattr(handlers_ext, "_headers", lambda _c: {})
    result = handlers_ext._get("/api/x", "test read")
    assert calls["n"] == 2
    assert result == {"data": {"ok": True}}


def test_portal_read_gives_friendly_error_after_two_drops(monkeypatch):
    import requests

    class _Http:
        def get(self, *_a, **_k):
            raise requests.Timeout("slow")

    class _Creator:
        broker_base = "http://portal.test"
        http = _Http()

        def ensure_auth(self):
            return None

    monkeypatch.setattr(handlers_ext, "_creator", lambda: _Creator())
    monkeypatch.setattr(handlers_ext, "_headers", lambda _c: {})
    with pytest.raises(PortalActionError, match="did not respond"):
        handlers_ext._get("/api/x", "test read")


# --------------------------------------------------------------------------------------
# Review queue wording: people read these, so no Python reprs or raw keys
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key,value,expected",
    [
        ("discount", 5, "5"),
        ("bor_enabled", True, "Yes"),
        ("bor_enabled", False, "No"),
        ("loading", {"maxMedical": 15, "broker": 20, "tpa": 3.6, "dic": 3.75},
         "MaxHealth 15% · Broker 20% · TPA 3.6% · DIC 3.75%"),
        ("variation_names", ["Maternity", "Dental"], "Maternity, Dental"),
        ("member", {"name": "Ahmed Khan", "dob": "14/03/1985", "relation": "self"},
         "Ahmed Khan · Date of birth: 14/03/1985 · Relation: self"),
        ("discount", None, None),
        ("variation_names", [], None),
    ],
)
def test_slot_values_read_as_plain_text(key, value, expected):
    from app.agents.intake.portal_actions.slots import format_slot_value

    assert format_slot_value(key, value) == expected


def test_planned_call_summary_has_no_python_reprs():
    from app.agents.intake.portal_actions.slots import summarize_planned_call

    text = summarize_planned_call(
        "apply_discount",
        {"case_ref_or_portal_id": "CS-1", "discount": 5, "detail_fields": None},
        {"display_id": "CS-1"},
    )
    assert text == "Will run “Apply discount” on CS-1 (Discount: 5)."
    for leaked in ("=", "{", "}", "None", "True", "'"):
        assert leaked not in text


def test_undo_review_item_names_the_change_not_the_internal_id(db, case, portal_state):
    _, run = ledger.run_write(
        db, action_id="update_loading", numeric_id="123", display="CS-TEST-1",
        slots=LOADING_20, case=case, actor="user:t", channel="ask_max",
    )
    portal_state["mode"] = "require_approval"
    out = ledger.request_undo(db, run.id, actor="user:t")
    review = db.get(ReviewItem, out["review_id"])
    assert review.summary == "Undo: Update loadings % on CS-TEST-1"
    assert review.payload["plan_summary"] == "Undo: Update loadings % on CS-TEST-1"
    assert "update_loading" not in review.summary


# --------------------------------------------------------------------------------------
# Ask Max portfolio questions ("how many active cases"), answered from the synced portal list
# --------------------------------------------------------------------------------------


def _route_to(monkeypatch, routed):
    monkeypatch.setattr(ask_max_module, "understand_ask_max", lambda *_a, **_k: routed)


def _portal_case(db, ref, status, synced_at=None, client=None, broker=None):
    details = {"portal_sync": {"display_status": status}}
    if synced_at:
        details["portal_sync"]["synced_at"] = synced_at
    db.add(IntakeCase(
        case_ref=ref, portal_case_id=ref, channel=Channel.PORTAL, status="received", details=details,
        client_name=client, broker_name=broker,
    ))


def _seed_portfolio(db):
    _portal_case(db, "CS-P-1", "Emailed", "2026-12-02T08:30:00+00:00", client="Ahmed Khan", broker="Alpha Brokers")
    _portal_case(db, "CS-P-2", "Emailed", client="Sara Ali", broker="Gulf Insurance Brokers")
    _portal_case(db, "CS-P-3", "Draft", client="Omar Nasser", broker="Alpha Brokers")
    _portal_case(db, "CS-P-4", "Lost", client="Lina Haddad", broker="Alpha Brokers")
    db.flush()


def test_count_by_status_is_computed_from_the_sync_not_the_model(db, monkeypatch):
    _seed_portfolio(db)
    _route_to(monkeypatch, {"action_id": "search_cases", "slots": {"metric": "count", "statuses": ["Emailed"]}})
    out = ask_max_module.answer_ask_max(db, message="how many emailed cases")
    assert out["text"].startswith("2 cases match (status Emailed)")
    assert out["meta"] == {"action_id": "search_cases", "outcome": "answered", "count": 2}


def test_open_quotes_means_draft_plus_emailed_when_the_model_says_so(db, monkeypatch):
    _seed_portfolio(db)
    _route_to(monkeypatch, {"action_id": "search_cases", "slots": {"metric": "count", "statuses": ["Draft", "Emailed"]}})
    out = ask_max_module.answer_ask_max(db, message="how many open quotes")
    assert out["text"].startswith("3 cases match (status Draft or Emailed)")


def test_no_status_filter_counts_the_whole_portal_list(db, monkeypatch):
    _seed_portfolio(db)
    _route_to(monkeypatch, {"action_id": "search_cases", "slots": {"metric": "count"}})
    out = ask_max_module.answer_ask_max(db, message="how many total active cases we have")
    assert out["text"].startswith("4 cases match (any status)")


def test_broker_filter_matches_part_of_the_name(db, monkeypatch):
    _seed_portfolio(db)
    _route_to(monkeypatch, {"action_id": "search_cases", "slots": {"metric": "count", "broker_contains": "alpha"}})
    out = ask_max_module.answer_ask_max(db, message="how many cases for alpha brokers")
    assert out["text"].startswith("3 cases match (any status, broker contains “alpha”)")


def test_list_shows_the_matching_cases_with_their_details(db, monkeypatch):
    _seed_portfolio(db)
    _route_to(monkeypatch, {"action_id": "search_cases", "slots": {"metric": "list", "statuses": ["Emailed"], "limit": 5}})
    out = ask_max_module.answer_ask_max(db, message="list the emailed cases")
    lines = out["text"].splitlines()
    assert lines[0].startswith("2 of 2 cases match (status Emailed)")
    assert any("CS-P-1 — Ahmed Khan · Alpha Brokers · Emailed" in line for line in lines)
    assert any("CS-P-2 — Sara Ali · Gulf Insurance Brokers · Emailed" in line for line in lines)
    # The UI renders the same rows from the structured payload, not from the text
    assert out["search"]["metric"] == "list"
    assert out["search"]["total"] == 2 and out["search"]["shown"] == 2
    assert out["search"]["statuses"] == ["Emailed"]
    assert [row["ref"] for row in out["search"]["rows"]] == ["CS-P-2", "CS-P-1"]
    assert out["search"]["rows"][0] == {
        "ref": "CS-P-2", "client": "Sara Ali", "broker": "Gulf Insurance Brokers", "status": "Emailed",
    }


def test_unknown_status_is_refused_with_the_valid_list(db, monkeypatch):
    _seed_portfolio(db)
    _route_to(monkeypatch, {"action_id": "search_cases", "slots": {"metric": "count", "statuses": ["Pending"]}})
    out = ask_max_module.answer_ask_max(db, message="how many pending cases")
    assert out["meta"]["outcome"] == "invalid"
    assert "I don't recognise the status “Pending”" in out["text"]
    assert "Emailed, Draft, Confirmed, Lost" in out["text"]


def test_search_with_no_matches_says_so(db, monkeypatch):
    _seed_portfolio(db)
    _route_to(monkeypatch, {"action_id": "search_cases", "slots": {"metric": "count", "broker_contains": "nobody"}})
    out = ask_max_module.answer_ask_max(db, message="how many cases for nobody")
    assert out["text"].startswith("No cases match (any status, broker contains “nobody”)")


def test_percent_in_a_name_is_matched_literally(db, monkeypatch):
    _seed_portfolio(db)
    _route_to(monkeypatch, {"action_id": "search_cases", "slots": {"metric": "count", "client_contains": "%"}})
    out = ask_max_module.answer_ask_max(db, message="how many cases with % in the client name")
    assert out["text"].startswith("No cases match")


def test_nothing_synced_says_so_instead_of_guessing(db, monkeypatch):
    _route_to(monkeypatch, {"action_id": "search_cases", "slots": {"metric": "count"}})
    out = ask_max_module.answer_ask_max(db, message="how many active cases do we have")
    assert out["text"].startswith("No cases match (any status)")


def _router_says_no_action(monkeypatch):
    monkeypatch.setattr(
        ask_max_module,
        "understand_ask_max",
        lambda *_a, **_k: {"action_id": None, "reason": "No portal action matches this question.", "confidence": 0.9},
    )


def test_unmatched_question_gets_an_honest_answer_and_is_logged(db, monkeypatch):
    _router_says_no_action(monkeypatch)
    out = ask_max_module.answer_ask_max(db, message="what is the weather in dubai tomorrow")
    assert "I couldn't answer that" in out["text"]
    assert out["meta"]["outcome"] == "unhandled"
    logged = db.query(AuditLog).filter(AuditLog.action == "ask_max_unhandled").all()
    assert len(logged) == 1
    assert logged[0].details["message"] == "what is the weather in dubai tomorrow"


def test_chat_turn_returns_the_model_reply_without_numbers_or_logging(db, monkeypatch):
    _seed_portfolio(db)
    _route_to(monkeypatch, {"action_id": "chat", "reply": "Hello! What would you like to check on the portal?"})
    out = ask_max_module.answer_ask_max(db, message="hi")
    assert out["text"] == "Hello! What would you like to check on the portal?"
    assert out["meta"]["outcome"] == "answered"
    assert db.query(AuditLog).filter(AuditLog.action == "ask_max_unhandled").count() == 0


def test_chat_without_a_reply_is_logged_as_unhandled(db, monkeypatch):
    _route_to(monkeypatch, {"action_id": "chat", "reply": None})
    out = ask_max_module.answer_ask_max(db, message="hmm")
    assert out["meta"]["outcome"] == "unhandled"
    assert db.query(AuditLog).filter(AuditLog.action == "ask_max_unhandled").count() == 1


def test_clarifying_question_is_marked_as_clarify(db, monkeypatch):
    _route_to(monkeypatch, {"action_id": None, "clarifying_question": "Which status do you mean?", "reason": "ambiguous", "confidence": 0.4})
    out = ask_max_module.answer_ask_max(db, message="how many ambiguous")
    assert out["text"] == "Which status do you mean?"
    assert out["meta"]["outcome"] == "clarify"


def test_language_service_outage_is_reported_as_an_outage(db):
    # conftest disables the LLM, so routing reports "understand_unavailable"
    out = ask_max_module.answer_ask_max(db, message="what is the weather in dubai tomorrow")
    assert out["text"] == ask_max_module._UNAVAILABLE_TEXT
    assert out["meta"]["outcome"] == "unavailable"
    assert db.query(AuditLog).filter(AuditLog.action == "ask_max_unhandled").count() == 0


# --------------------------------------------------------------------------------------
# API endpoints (through the real FastAPI app; intake key is disabled in tests)
# --------------------------------------------------------------------------------------


@pytest.fixture
def api(db, portal_state, resolve_batch):
    from app.main import app

    with TestClient(app) as client:
        yield client


def test_api_portal_health_endpoint(api):
    response = api.get("/api/v1/intake/portal-health")
    assert response.status_code == 200
    assert "status" in response.json()


def test_api_lists_runs_undoes_and_records_feedback(api, db, case, portal_state):
    _, run = ledger.run_write(
        db, action_id="update_loading", numeric_id="123", display="CS-TEST-1",
        slots=LOADING_20, case=case, actor="user:t", channel="ask_max",
    )
    db.commit()

    listing = api.get("/api/v1/intake/cases/CS-TEST-1/portal-runs?limit=5")
    assert listing.status_code == 200
    assert any(r["id"] == run.id for r in listing.json()["runs"])

    undone = api.post(f"/api/v1/intake/portal-runs/{run.id}/undo", json={"requested_by": "smoke"})
    assert undone.status_code == 200
    assert portal_state["loadings"]["broker"] == 15.0

    feedback = api.post(
        "/api/v1/intake/ask/feedback",
        json={"message": "set broker loading 20", "chosen_action_id": "update_loading",
              "correct_action_id": "update_loading", "case_ref": "CS-TEST-1", "requested_by": "smoke"},
    )
    assert feedback.status_code == 200


def test_api_bulk_dry_run_returns_preview_without_writes(api, db, case, portal_state):
    db.commit()
    response = api.post(
        "/api/v1/intake/portal-actions/bulk",
        json={"action_id": "update_loading", "slots": LOADING_20, "case_refs": ["CS-TEST-1"],
              "dry_run": True, "requested_by": "smoke"},
    )
    assert response.status_code == 200
    assert portal_state["loadings"]["broker"] == 15.0

# --------------------------------------------------------------------------------------
# Variation matching: people name the category ("Deductible / Excess…"), not "USD 20"
# --------------------------------------------------------------------------------------


def test_match_variation_by_category_label_prefers_the_assigned_option():
    catalog = [
        {"variationID": 1, "variationName": "USD 10", "categoryName": "Deductible / Excess on Consultation", "isSelected": False},
        {"variationID": 2, "variationName": "USD 20", "categoryName": "Deductible / Excess on Consultation", "isSelected": True},
        {"variationID": 3, "variationName": "Remove Optical Benefit", "categoryName": "Optical - Frames & Contact Lenses", "isSelected": True},
    ]
    matched, unmatched = handlers.match_variations_by_name(
        catalog, ["Deductible/Excess on Consultation"], prefer_selected=True
    )
    assert unmatched == []
    assert matched == [{"variationID": 2, "description": "USD 20"}]


def test_match_variation_by_option_title_still_works():
    catalog = [
        {"variationID": 3, "variationName": "Remove Optical Benefit", "categoryName": "Optical - Frames & Contact Lenses", "isSelected": True},
    ]
    matched, unmatched = handlers.match_variations_by_name(catalog, ["Remove Optical Benefit"])
    assert unmatched == []
    assert matched[0]["variationID"] == 3


def test_compound_message_still_extracts_broker_loading_percent():
    updates = ask_max_module._extract_loading_updates(
        "just remove the deductible/excess on consultation variation and change broker loading to 20%"
    )
    assert updates == {"broker": 20.0}


# --------------------------------------------------------------------------------------
# Follow-up after approval: stay on the case, do not dump the global review queue
# --------------------------------------------------------------------------------------


def test_approved_it_check_status_is_detected():
    assert ask_max_module._wants_change_status("i have approved it, can u check status and let me know")
    assert ask_max_module._refers_to_prior_case("i have approved it, can u check status and let me know")


def test_change_status_reports_approval_and_portal_run(db, case):
    db.add(ReviewItem(
        case_id=case.id, reason="portal_action", summary="Will run Assign plan variations on CS-TEST-1",
        payload={"action_id": "assign_variations", "slots": {"variation_names": ["Annual Limit"]}},
        status="approved", resolved_by="user:smoke", resolved_at=datetime.now(timezone.utc),
    ))
    db.add(PortalActionRun(
        case_id=case.id, action_id="assign_variations", channel="ask_max", actor="user:smoke",
        portal_numeric_id="123", portal_display_id="CS-TEST-1",
        slots={"variation_names": ["Annual Limit"]}, status="executed",
        verification={"verified": True, "text": "Annual Limit is now on the case."},
        summary="Assign plan variations on CS-TEST-1",
    ))
    db.flush()
    out = ask_max_module._change_status_answer(db, case)
    assert out["meta"]["action_id"] == "check_portal_change"
    assert "Approval recorded" in out["text"]
    assert "ran successfully" in out["text"]
    assert "Annual Limit is now on the case." in out["text"]


def test_change_status_says_when_still_waiting(db, case):
    db.add(ReviewItem(
        case_id=case.id, reason="portal_action", summary="Will run Assign plan variations",
        payload={"action_id": "assign_variations"}, status="open",
    ))
    db.flush()
    out = ask_max_module._change_status_answer(db, case)
    assert "Still waiting for approval" in out["text"]


def test_follow_up_check_status_uses_case_from_history(db, case, monkeypatch):
    db.add(ReviewItem(
        case_id=case.id, reason="portal_action", summary="Will run Assign plan variations",
        payload={"action_id": "assign_variations"}, status="approved",
        resolved_by="user:smoke", resolved_at=datetime.now(timezone.utc),
    ))
    db.flush()
    monkeypatch.setattr(
        ask_max_module, "understand_ask_max",
        lambda *_a, **_k: {"action_id": None, "reason": "should not be used", "confidence": 0.0},
    )
    out = ask_max_module.answer_ask_max(
        db,
        message="i have approved it, can u check status and let me know",
        history=[
            {"role": "user", "text": "add annual limit variation in this case", "case_ref": "CS-TEST-1"},
            {"role": "agent", "text": "I've prepared Assign plan variations for CS-TEST-1 and sent it for approval.", "case_ref": "CS-TEST-1"},
        ],
    )
    assert out["meta"]["action_id"] == "check_portal_change"
    assert out["case_ref"] == "CS-TEST-1"
    assert "decision" not in out["text"].lower() or "Approval" in out["text"]
    assert "On hold" not in out["text"]


# --------------------------------------------------------------------------------------
# Assign must merge with existing variations (portal assign-variations replaces the list)
# --------------------------------------------------------------------------------------


def test_merge_assign_keeps_other_categories_and_replaces_same_category():
    catalog = [
        {"variationID": 1, "variationName": "USD 20", "categoryName": "Deductible / Excess on Consultation", "isSelected": True},
        {"variationID": 2, "variationName": "Not Covered", "categoryName": "Optical - Frames & Contact Lenses", "isSelected": True},
        {"variationID": 3, "variationName": "USD 5,000,000", "categoryName": "Annual Limit", "isSelected": False},
        {"variationID": 4, "variationName": "USD 2,000,000", "categoryName": "Annual Limit", "isSelected": True},
    ]
    existing = [
        {"variationID": 1, "description": "USD 20", "category": "Deductible / Excess on Consultation"},
        {"variationID": 2, "description": "Not Covered", "category": "Optical - Frames & Contact Lenses"},
        {"variationID": 4, "description": "USD 2,000,000", "category": "Annual Limit"},
    ]
    matched = [{"variationID": 3, "description": "USD 5,000,000"}]
    combined, kept = handlers._merge_assign_payload(matched, existing, catalog)
    ids = [row["variationID"] for row in combined]
    assert ids == [3, 1, 2]  # new Annual Limit first, old Annual Limit dropped, others kept
    assert [row["variationID"] for row in kept] == [1, 2]


def test_merge_assign_with_nothing_existing_sends_only_new():
    catalog = [{"variationID": 3, "variationName": "USD 5,000,000", "categoryName": "Annual Limit"}]
    combined, kept = handlers._merge_assign_payload(
        [{"variationID": 3, "description": "USD 5,000,000"}], [], catalog
    )
    assert combined == [{"variationID": 3, "description": "USD 5,000,000"}]
    assert kept == []


def test_parse_policy_start_date_from_plain_english():
    assert ask_max_module._parse_policy_start_date("change the policy start date to 8 december 2026") == "2026-12-08"
    assert ask_max_module._parse_policy_start_date("Policy Start Date to 18 december 2026") == "2026-12-18"
    assert ask_max_module._parse_policy_start_date("set effective date to 2026-12-08") == "2026-12-08"


def test_update_case_fills_case_fields_from_the_date_in_the_message():
    slots: dict = {}
    ask_max_module._ensure_update_case_fields(slots, "update the policy start date to 8 december 2026")
    assert slots["policy_start_date"] == "2026-12-08"
    assert slots["case_fields"]["policyStartDate"] == "2026-12-08"
    assert slots["case_fields"]["policyEffectiveDate"] == "2026-12-08"


def test_tob_value_for_dental_routes_to_variations_not_tob_files():
    assert ask_max_module._heuristic_action("what is the TOB value for dental") == "list_assigned_variations"
    assert ask_max_module._heuristic_action("dental value in current plan") == "list_assigned_variations"


def test_update_policy_start_routes_to_update_case():
    assert ask_max_module._heuristic_action("update the policy start date to 8 december 2026") == "update_case"
    assert ask_max_module._heuristic_action("change the policy start date to 8 december 2026") == "update_case"


def test_parse_plan_category_from_wording():
    assert ask_max_module._parse_plan_category_id("apply maternity on category A") == 1
    assert ask_max_module._parse_plan_category_id("remove dental for category B") == 2
    assert ask_max_module._parse_plan_category_id("cat 3 only") == 3
    assert ask_max_module._parse_plan_category_id("no category here") is None


def test_pick_members_and_plan_requires_category_when_multiple():
    overview = {
        "memberList": [
            {"id": 1, "fullName": "Ali", "planLevelCategory": 1, "planID": 10},
            {"id": 2, "fullName": "Sara", "planLevelCategory": 2, "planID": 10},
        ]
    }
    try:
        handlers.pick_members_and_plan(overview, None, None)
        assert False, "expected PortalActionError"
    except handlers.PortalActionError as exc:
        assert "plan categories" in str(exc).lower()
    members, plan_id, cat = handlers.pick_members_and_plan(overview, ["Ali"], 1)
    assert members == [1] and plan_id == 10 and cat == 1


def test_pick_members_and_plan_filters_to_named_category_only():
    """Assign/remove must not send Category B/C members when updating Category A."""
    overview = {
        "memberList": [
            {"id": 1, "fullName": "Ali", "planLevelCategory": 1, "planID": 10},
            {"id": 2, "fullName": "Sara", "planLevelCategory": 2, "planID": 20},
            {"id": 3, "fullName": "Omar", "planLevelCategory": 1, "planID": 10},
            {"id": 4, "fullName": "Noor", "planLevelCategory": 3, "planID": 30},
        ]
    }
    members, plan_id, cat = handlers.pick_members_and_plan(overview, None, 1)
    assert sorted(members) == [1, 3] and plan_id == 10 and cat == 1
    members_all, _, cat_b = handlers.pick_members_and_plan(overview, ["all"], 2)
    assert members_all == [2] and cat_b == 2
    try:
        handlers.pick_members_and_plan(overview, ["Sara"], 1)
        assert False, "expected PortalActionError — Sara is Category B"
    except handlers.PortalActionError as exc:
        assert "category a" in str(exc).lower() or "plan category" in str(exc).lower()


def test_pick_members_and_plan_autofills_single_category():
    overview = {
        "memberList": [
            {"id": 1, "fullName": "Ali", "planLevelCategory": 2, "planID": 99},
            {"id": 2, "fullName": "Sara", "planLevelCategory": 2, "planID": 99},
        ]
    }
    members, plan_id, cat = handlers.pick_members_and_plan(overview, None, None)
    assert sorted(members) == [1, 2] and plan_id == 99 and cat == 2


def test_normalize_custom_variation_requires_premium_flags_and_sets_private():
    assert handlers.custom_variation_missing({"name": "Annual Limit", "value": "USD 2,000,000"})
    out = handlers._normalize_custom_variation(
        {
            "name": "Annual Limit",
            "value": "USD 2,000,000",
            "additionalPremium": 5,
            "isPercentage": True,
            "isReduction": True,
        }
    )
    assert out["name"] == "Annual Limit"
    assert out["coverage"] == "USD 2,000,000"
    assert out["description"] == "USD 2,000,000"
    assert out["additionalPremium"] == 5
    assert out["isPercentage"] is True
    assert out["isReduction"] is True
    assert out["accessCategory"] == "Private"
    assert out["accessCategoryID"] == 1
    assert out["groupCategoryID"] == 0
    assert out["isCustom"] is True


def test_ensure_custom_variation_slot_parses_premium_wording():
    slots: dict = {"custom_variation": {"name": "Annual Limit", "coverage": "USD 4,000,000"}}
    ask_max_module._ensure_custom_variation_slot(
        slots, "add custom annual limit USD 4,000,000 with additional premium 3% as a reduction"
    )
    cv = slots["custom_variation"]
    assert cv["additionalPremium"] == 3.0
    assert cv["isPercentage"] is True
    assert cv["isReduction"] is True

