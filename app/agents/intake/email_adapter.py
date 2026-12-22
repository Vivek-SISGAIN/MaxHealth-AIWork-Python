"""
Email channel adapter: turns a Microsoft Graph message into an IntakeEnvelope, and keeps the
mailbox feed alive (delta polling as a backup to the webhook, subscription renewal).
"""
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.agents.intake.envelope import AttachmentInput, IntakeEnvelope
from app.agents.queue import JobType, enqueue
from app.agents.settings_store import get_state, set_state
from app.agents.storage import save_bytes
from app.config import settings
from app.integrations.graph_mail import GraphMailClient, iter_header

_MESSAGE_ID_RE = re.compile(r"<[^<>\s]+>")


def _address(entry: Optional[Dict[str, Any]]) -> Optional[str]:
    if not entry:
        return None
    email = (entry.get("emailAddress") or {}).get("address")
    return email.strip().lower() if email else None


def _parse_datetime(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def envelope_from_graph(message: Dict[str, Any], attachments: List[AttachmentInput]) -> IntakeEnvelope:
    """Pure conversion so it can be tested with stored Graph JSON fixtures."""
    sender = message.get("from") or {}
    in_reply_to = next(iter_header(message, "In-Reply-To"), None)
    references_raw = " ".join(iter_header(message, "References"))
    references = _MESSAGE_ID_RE.findall(references_raw)
    if in_reply_to:
        found = _MESSAGE_ID_RE.findall(in_reply_to)
        in_reply_to = found[0] if found else in_reply_to.strip()

    body = (message.get("body") or {}).get("content") or ""
    unique_body = (message.get("uniqueBody") or {}).get("content") or ""
    sender_email = _address(sender)

    return IntakeEnvelope(
        channel="email",
        source_message_id=message.get("internetMessageId") or message["id"],
        graph_message_id=message.get("id"),
        conversation_id=message.get("conversationId"),
        in_reply_to=in_reply_to,
        references=references,
        sender_email=sender_email,
        sender_name=(sender.get("emailAddress") or {}).get("name"),
        to=[a for a in (_address(r) for r in message.get("toRecipients") or []) if a],
        cc=[a for a in (_address(r) for r in message.get("ccRecipients") or []) if a],
        subject=message.get("subject") or "",
        body_text=body.strip(),
        latest_text=(unique_body or body).strip(),
        received_at=_parse_datetime(message.get("receivedDateTime")),
        broker_email=sender_email,
        broker_name=(sender.get("emailAddress") or {}).get("name"),
        attachments=attachments,
    )


def save_message_attachments(client: GraphMailClient, message: Dict[str, Any]) -> List[AttachmentInput]:
    saved: List[AttachmentInput] = []
    if message.get("hasAttachments"):
        for att in client.list_attachments(message["id"]):
            meta = save_bytes(att["content"], att["name"])
            saved.append(AttachmentInput(content_type=att.get("content_type"), **meta))
    return saved


def fetch_envelope(client: GraphMailClient, graph_message_id: str) -> IntakeEnvelope:
    message = client.get_message(graph_message_id)
    return envelope_from_graph(message, save_message_attachments(client, message))


def is_own_message(envelope: IntakeEnvelope) -> bool:
    """Messages sent by the agent mailbox itself (e.g. our replies copied back) are skipped."""
    mailbox = (settings.AGENT_MAILBOX or "").lower()
    return bool(mailbox) and (envelope.sender_email or "").lower() == mailbox


def poll_mailbox_delta(db: Session) -> int:
    """Backup to the webhook: enqueue every new inbox message since the last delta link."""
    client = GraphMailClient()
    delta_link = get_state(db, "graph_delta_link")
    # A shared mailbox already holds unrelated mail: the first sync starts from now, not from history.
    ids, next_link = client.delta_messages(delta_link, initial_since=datetime.now(timezone.utc))
    queued = 0
    for message_id in ids:
        if enqueue(db, JobType.PROCESS_EMAIL, {"graph_message_id": message_id}, dedupe_key=f"email:{message_id}"):
            queued += 1
    if next_link:
        set_state(db, "graph_delta_link", next_link)
    if queued:
        print(f"DEBUG: mailbox delta poll queued {queued} new email(s)")
    return queued


def ensure_subscription(db: Session) -> Optional[str]:
    """Renew the Graph change-notification subscription, creating it when missing or expired."""
    if not settings.GRAPH_WEBHOOK_URL or not settings.GRAPH_CLIENT_STATE:
        print("DEBUG: GRAPH_WEBHOOK_URL / GRAPH_CLIENT_STATE not set - relying on delta polling only")
        return None
    client = GraphMailClient()
    subscription_id = get_state(db, "graph_subscription_id")
    if subscription_id:
        try:
            client.renew_subscription(subscription_id)
            return subscription_id
        except Exception as exc:
            print(f"DEBUG: Graph subscription renew failed ({exc}); creating a new one")
    created = client.create_subscription(settings.GRAPH_WEBHOOK_URL, settings.GRAPH_CLIENT_STATE)
    set_state(db, "graph_subscription_id", created.get("id"))
    return created.get("id")
