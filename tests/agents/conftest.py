"""
Intake agent tests run on a throwaway SQLite file and never call OpenAI, Graph or the portal.

Run inside the API container (it has the .env the settings need):
    docker compose run --rm -v ./tests:/app/tests maxhealth-ai sh -c "pip install -q pytest && python -m pytest tests/agents -q"
"""
import json
from datetime import date
from pathlib import Path

import pytest

from app.agents import db as agent_db_module
from app.agents import llm as llm_module
from app.agents import models  # noqa: F401
from app.agents.db import AgentBase
from app.agents.intake.envelope import IntakeEnvelope, MemberInput
from app.config import settings
from app.integrations.broker_portal_client import StubBrokerPortalClient, set_broker_portal_client

FIXTURES = Path(__file__).parent / "fixtures"


class RecordingPortalClient(StubBrokerPortalClient):
    def __init__(self):
        self.created = []
        self.tasks = []

    def create_case(self, case):
        self.created.append(case)
        return super().create_case(case)

    def create_task(self, portal_case_id, title, items, assignee=None):
        self.tasks.append((portal_case_id, title, items))
        return "TASK-1"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_STORAGE_DIR", str(tmp_path / "files"))
    monkeypatch.setattr(settings, "MAF_LINK_SECRET", "test-secret")
    monkeypatch.setattr(settings, "AGENT_MAILBOX", "uw-agent@maxhealth.ae")
    monkeypatch.setattr(settings, "INTAKE_API_KEY", None)

    def _no_llm(*_args, **_kwargs):
        raise llm_module.LLMUnavailable("LLM disabled in tests")

    monkeypatch.setattr(llm_module, "complete_json", _no_llm)
    yield


@pytest.fixture
def portal():
    client = RecordingPortalClient()
    set_broker_portal_client(client)
    yield client
    set_broker_portal_client(None)


@pytest.fixture
def db(tmp_path, portal):
    engine = agent_db_module.configure(f"sqlite:///{tmp_path / 'agent.db'}")
    AgentBase.metadata.create_all(engine)
    with agent_db_module.agent_session() as session:
        yield session


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def email_envelope(
    message_id: str = "<m1@broker.ae>",
    sender: str = "broker@alpha-brokers.ae",
    subject: str = "Quotation request - Mr Ahmed Khan family",
    conversation_id: str = "conv-1",
    in_reply_to=None,
    body: str = "Please quote.",
    attachments=None,
) -> IntakeEnvelope:
    return IntakeEnvelope(
        channel="email",
        source_message_id=message_id,
        graph_message_id=f"graph-{message_id}",
        conversation_id=conversation_id,
        in_reply_to=in_reply_to,
        sender_email=sender,
        sender_name="Alpha Brokers",
        broker_email=sender,
        broker_name="Alpha Brokers",
        subject=subject,
        body_text=body,
        latest_text=body,
        attachments=attachments or [],
    )


def members(*rows) -> list:
    return [MemberInput(full_name=name, dob=dob) for name, dob in rows]


FAMILY = (("Ahmed Khan", date(1985, 3, 14)), ("Sara Khan", date(1988, 7, 2)), ("Omar Khan", date(2015, 1, 20)))
