"""
Send agent replies as the broker who connected Outlook.

Uses this backend's own per-user Outlook connections (app/integrations/outlook_user.py, /api/v1/outlook);
there is no dependency on the operations backend. Graph /me/sendMail runs as the connected user,
not as a shared env mailbox.
"""
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.config import settings


class OpsOutlookSendError(RuntimeError):
    pass


def local_outlook_configured() -> bool:
    """True when this AI backend holds the users' Outlook connections itself (/api/v1/outlook)."""
    return bool(settings.OUTLOOK_CLIENT_ID and settings.OUTLOOK_CLIENT_SECRET)


def ops_send_configured() -> bool:
    return local_outlook_configured()


def send_as_user(
    user_id: str,
    to: List[str],
    subject: str,
    html_body: str,
    *,
    purpose: str = "outbound",
    reply_to_message_id: Optional[str] = None,
    attachments: Optional[List[Dict[str, Any]]] = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    if not local_outlook_configured():
        raise OpsOutlookSendError("Outlook is not configured (OUTLOOK_CLIENT_ID / OUTLOOK_CLIENT_SECRET)")
    if not user_id or not to:
        raise OpsOutlookSendError("user_id and to are required")

    from app.agents.db import agent_session
    from app.integrations.outlook_user import OutlookError, send_mail

    try:
        if db is not None:
            return send_mail(db, user_id, to, subject, html_body, purpose=purpose,
                             reply_to_message_id=reply_to_message_id, attachments=attachments)
        with agent_session() as sdb:
            return send_mail(sdb, user_id, to, subject, html_body, purpose=purpose,
                             reply_to_message_id=reply_to_message_id, attachments=attachments)
    except OutlookError as exc:
        raise OpsOutlookSendError(str(exc)) from exc
