"""
Per-user Outlook (Microsoft Graph, delegated OAuth) for the Max platform.

Replaces the operations backend's /outlook/* routes: each portal user connects their own
mailbox, once for reading ("inbox") and optionally once for sending ("outbound"). Tokens are
encrypted and kept in the agent DB (agent_settings), so every gunicorn worker and the intake
worker see the same connection.
"""
from __future__ import annotations

import base64
import hashlib
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.orm import Session

from app.agents.models import AgentSetting
from app.config import settings

GRAPH = "https://graph.microsoft.com/v1.0"
PURPOSES = ("inbox", "outbound")
_STATE = "state:outlook:"


class OutlookError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def configured() -> bool:
    return bool(settings.OUTLOOK_CLIENT_ID and settings.OUTLOOK_CLIENT_SECRET)


def push_configured() -> bool:
    return bool(settings.OUTLOOK_GRAPH_WEBHOOK_URL)


WEBHOOK_PATH = "/api/v1/outlook/graph/webhook"


def webhook_url() -> str:
    """OUTLOOK_GRAPH_WEBHOOK_URL; a bare host (e.g. the ngrok URL) gets the webhook path added."""
    from urllib.parse import urlsplit

    url = (settings.OUTLOOK_GRAPH_WEBHOOK_URL or "").strip().rstrip("/")
    return url + WEBHOOK_PATH if url and urlsplit(url).path in ("", "/") else url


def client_state() -> str:
    return settings.OUTLOOK_GRAPH_CLIENT_STATE or settings.INTAKE_API_KEY or "maxhealth-outlook-push"


def _token_url() -> str:
    return f"https://login.microsoftonline.com/{settings.OUTLOOK_TENANT_ID or 'common'}/oauth2/v2.0/token"


def allowed_redirect(requested: Optional[str]) -> str:
    allowed = {u.strip() for u in (settings.OUTLOOK_REDIRECT_URIS or "").split(",") if u.strip()}
    if settings.OUTLOOK_REDIRECT_URI:
        allowed.add(settings.OUTLOOK_REDIRECT_URI.strip())
    req = (requested or "").strip()
    if req and req in allowed:
        return req
    if settings.OUTLOOK_REDIRECT_URI:
        return settings.OUTLOOK_REDIRECT_URI.strip()
    raise OutlookError("This sign-in address is not allowed. Add it to OUTLOOK_REDIRECT_URIS on the AI backend.", 400)


def normalize_purpose(value: Any) -> str:
    return "outbound" if str(value or "").strip().lower() == "outbound" else "inbox"


def normalize_user(user_id: Optional[str]) -> str:
    return (user_id or "").strip().lower()


# ---------------------------------------------------------------------------
# Encrypted token store (agent_settings rows)
# ---------------------------------------------------------------------------


def _fernet() -> Fernet:
    secret = settings.OUTLOOK_TOKEN_KEY or settings.OUTLOOK_CLIENT_SECRET or settings.INTAKE_API_KEY or "maxhealth"
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))


def _uid(user_id: str) -> str:
    return hashlib.sha1(user_id.encode()).hexdigest()[:20]


def _key(kind: str, *parts: str) -> str:
    return _STATE + kind + ":" + ":".join(parts)


def _get(db: Session, key: str) -> Any:
    row = db.get(AgentSetting, key)
    return row.value if row is not None else None


def _put(db: Session, key: str, value: Any) -> None:
    row = db.get(AgentSetting, key)
    if row is None:
        row = AgentSetting(key=key)
        db.add(row)
    row.value = value
    row.updated_by = "outlook"
    db.flush()


def _delete(db: Session, key: str) -> bool:
    row = db.get(AgentSetting, key)
    if row is None:
        return False
    db.delete(row)
    db.flush()
    return True


def get_token(db: Session, user_id: str, purpose: str) -> Optional[Dict[str, Any]]:
    raw = _get(db, _key("tok", purpose, _uid(user_id)))
    if not raw or not isinstance(raw, dict):
        return None
    try:
        secret = _fernet().decrypt(str(raw.get("secret", "")).encode()).decode()
        access, refresh = secret.split("\n", 1)
    except (InvalidToken, ValueError):
        return None
    return {**{k: v for k, v in raw.items() if k != "secret"}, "accessToken": access, "refreshToken": refresh}


def save_token(db: Session, token: Dict[str, Any]) -> None:
    secret = _fernet().encrypt(f"{token['accessToken']}\n{token.get('refreshToken') or ''}".encode()).decode()
    public = {k: v for k, v in token.items() if k not in ("accessToken", "refreshToken")}
    _put(db, _key("tok", token["purpose"], _uid(token["userId"])), {**public, "secret": secret})


def remove_token(db: Session, user_id: str, purpose: str) -> bool:
    return _delete(db, _key("tok", purpose, _uid(user_id)))


# ---------------------------------------------------------------------------
# OAuth
# ---------------------------------------------------------------------------


def _token_request(form: Dict[str, str]) -> Dict[str, Any]:
    data = {
        "client_id": settings.OUTLOOK_CLIENT_ID or "",
        "client_secret": settings.OUTLOOK_CLIENT_SECRET or "",
        "scope": "https://graph.microsoft.com/.default offline_access",
        **form,
    }
    try:
        res = httpx.post(_token_url(), data=data, timeout=30)
    except httpx.HTTPError as exc:
        raise OutlookError(f"Microsoft sign-in is unreachable: {exc}", 502) from exc
    body = res.json() if res.content else {}
    if res.status_code >= 400:
        raise OutlookError(body.get("error_description") or body.get("error") or f"Microsoft token error ({res.status_code})", 400)
    return body


def _mailbox_for(access_token: str) -> Optional[str]:
    try:
        res = httpx.get(f"{GRAPH}/me?$select=mail,userPrincipalName", headers={"Authorization": f"Bearer {access_token}"}, timeout=20)
        if res.status_code < 400:
            me = res.json()
            return (me.get("mail") or me.get("userPrincipalName") or "").strip() or None
    except httpx.HTTPError:
        pass
    return None


def _store(db: Session, user_id: str, purpose: str, body: Dict[str, Any], previous: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    token = {
        "userId": user_id,
        "purpose": purpose,
        "accessToken": body["access_token"],
        "refreshToken": body.get("refresh_token") or (previous or {}).get("refreshToken") or "",
        "expiresAt": int(time.time() * 1000) + int(body.get("expires_in") or 3600) * 1000,
        "connectedAt": (previous or {}).get("connectedAt") or int(time.time() * 1000),
        "mailbox": (previous or {}).get("mailbox"),
    }
    token["mailbox"] = _mailbox_for(token["accessToken"]) or token["mailbox"]
    save_token(db, token)
    return token


def exchange_code(db: Session, user_id: str, code: str, redirect_uri: Optional[str], purpose: str) -> Dict[str, Any]:
    if not configured():
        raise OutlookError("Outlook is not configured on the AI backend (OUTLOOK_CLIENT_ID / OUTLOOK_CLIENT_SECRET).", 503)
    body = _token_request({"grant_type": "authorization_code", "code": code, "redirect_uri": allowed_redirect(redirect_uri)})
    return _store(db, user_id, purpose, body, get_token(db, user_id, purpose))


def access_token(db: Session, user_id: str, purpose: str = "inbox") -> Tuple[str, Dict[str, Any]]:
    """A valid access token for this user's mailbox, refreshing it when it is about to expire."""
    user_id = normalize_user(user_id)
    if not user_id:
        raise OutlookError("Sign in first so Max knows whose mailbox to use.", 401)
    token = get_token(db, user_id, purpose)
    if not token:
        raise OutlookError(f"Outlook {purpose} is not connected for {user_id}. Connect it in Integrations.", 400)
    if int(time.time() * 1000) < int(token["expiresAt"]) - 60_000:
        return token["accessToken"], token
    try:
        body = _token_request({"grant_type": "refresh_token", "refresh_token": token["refreshToken"]})
    except OutlookError as exc:
        remove_token(db, user_id, purpose)
        raise OutlookError(f"Outlook {purpose} sign-in expired for {user_id}. Please reconnect. ({exc})", 401) from exc
    token = _store(db, user_id, purpose, body, token)
    return token["accessToken"], token


# ---------------------------------------------------------------------------
# Graph helpers
# ---------------------------------------------------------------------------


def graph(token: str, method: str, path: str, *, json: Any = None, params: Optional[Dict[str, Any]] = None,
          headers: Optional[Dict[str, str]] = None, raw: bool = False) -> Any:
    url = path if path.startswith("http") else f"{GRAPH}{path}"
    try:
        res = httpx.request(method, url, json=json, params=params, timeout=60,
                            headers={"Authorization": f"Bearer {token}", **(headers or {})})
    except httpx.HTTPError as exc:
        raise OutlookError(f"Microsoft Graph is unreachable: {exc}", 502) from exc
    if res.status_code >= 400:
        try:
            msg = res.json().get("error", {}).get("message")
        except Exception:
            msg = res.text[:300]
        raise OutlookError(f"Graph {res.status_code}: {msg}", 404 if res.status_code == 404 else 502)
    if raw:
        return res
    return res.json() if res.content else {}


def message_summary(m: Dict[str, Any]) -> Dict[str, Any]:
    sender = (m.get("from") or {}).get("emailAddress") or {}
    return {
        "id": m.get("id"),
        "subject": m.get("subject") or "(no subject)",
        "from": sender.get("address") or "unknown",
        "fromName": sender.get("name") or "",
        "receivedDateTime": m.get("receivedDateTime"),
        "isRead": m.get("isRead"),
        "hasAttachments": m.get("hasAttachments"),
        "bodyPreview": m.get("bodyPreview") or "",
        "conversationId": m.get("conversationId"),
        "internetMessageId": m.get("internetMessageId"),
    }


def _file_attachments(items: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    from pathlib import Path

    packed = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        content = item.get("content_b64") or item.get("contentBytes")
        if not content:
            path = Path(str(item.get("path") or ""))
            if not path.is_file():
                continue
            content = base64.b64encode(path.read_bytes()).decode("ascii")
        packed.append({
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": str(item.get("filename") or item.get("name") or "attachment"),
            "contentType": str(item.get("content_type") or item.get("contentType") or "application/octet-stream"),
            "contentBytes": content,
            **({"isInline": True, "contentId": str(item["content_id"])} if item.get("content_id") else {}),
        })
    return packed


def send_mail(db: Session, user_id: str, to: List[str], subject: str, html: str, *, purpose: str = "outbound",
              reply_to_message_id: Optional[str] = None, attachments: Optional[List[Dict[str, Any]]] = None,
              cc: Optional[List[str]] = None) -> Dict[str, Any]:
    """Send as the user. A reply stays in the original thread (inbox mailbox owns that message id)."""
    user_id = normalize_user(user_id)
    to = [t.strip() for t in to if t and t.strip()]
    if not to or not subject:
        raise OutlookError("to and subject are required", 400)
    order = ["inbox", "outbound"] if reply_to_message_id or purpose == "inbox" else ["outbound", "inbox"]
    token, stored, last_error = "", None, ""
    for slot in order:
        try:
            token, stored = access_token(db, user_id, slot)
            purpose = slot
            break
        except OutlookError as exc:
            last_error = str(exc)
    if not token:
        print(f"DEBUG: outlook send has no mailbox for {user_id}: {last_error}")
        raise OutlookError(f"{user_id or 'This user'} has no connected Outlook mailbox. Connect Send (or Inbox) in Integrations.", 400)

    recipients = [{"emailAddress": {"address": a}} for a in to]
    cc_recipients = [{"emailAddress": {"address": a}} for a in (cc or []) if a]
    files = _file_attachments(attachments)
    mailbox = (stored or {}).get("mailbox")

    if reply_to_message_id:
        try:
            draft = graph(token, "POST", f"/me/messages/{reply_to_message_id}/createReply")
            patch: Dict[str, Any] = {"subject": subject, "body": {"contentType": "HTML", "content": html}, "toRecipients": recipients}
            if cc_recipients:
                patch["ccRecipients"] = cc_recipients
            graph(token, "PATCH", f"/me/messages/{draft['id']}", json=patch)
            for f in files:
                graph(token, "POST", f"/me/messages/{draft['id']}/attachments", json=f)
            graph(token, "POST", f"/me/messages/{draft['id']}/send")
            return {"success": True, "userId": user_id, "purpose": purpose, "mailbox": mailbox,
                    "repliedTo": reply_to_message_id, "message": f"Replied in thread as {mailbox or user_id}"}
        except OutlookError as exc:
            print(f"DEBUG: outlook createReply failed, sending new mail instead: {exc}")

    message: Dict[str, Any] = {"subject": subject, "body": {"contentType": "HTML", "content": html}, "toRecipients": recipients}
    if cc_recipients:
        message["ccRecipients"] = cc_recipients
    if files:
        message["attachments"] = files
    graph(token, "POST", "/me/sendMail", json={"message": message, "saveToSentItems": True})
    return {"success": True, "userId": user_id, "purpose": purpose, "mailbox": mailbox, "message": f"Sent as {mailbox or user_id}"}


# ---------------------------------------------------------------------------
# Graph push (new inbox mail -> Max intake)
# ---------------------------------------------------------------------------


def get_subscription(db: Session, user_id: str) -> Optional[Dict[str, Any]]:
    return _get(db, _key("sub", _uid(user_id)))


def user_for_subscription(db: Session, subscription_id: str) -> Optional[str]:
    return _get(db, _key("subid", subscription_id))


def _save_subscription(db: Session, rec: Dict[str, Any]) -> None:
    _put(db, _key("sub", _uid(rec["userId"])), rec)
    _put(db, _key("subid", rec["subscriptionId"]), rec["userId"])


def _clear_subscription(db: Session, user_id: str) -> None:
    rec = get_subscription(db, user_id)
    _delete(db, _key("sub", _uid(user_id)))
    if rec and rec.get("subscriptionId"):
        _delete(db, _key("subid", rec["subscriptionId"]))


def ensure_subscription(db: Session, user_id: str) -> Dict[str, Any]:
    """Create or renew the Graph subscription on this user's inbox."""
    if not push_configured():
        return {"ok": False, "push": False, "error": "OUTLOOK_GRAPH_WEBHOOK_URL is not set on the AI backend. Graph needs a public HTTPS URL ending in /api/v1/outlook/graph/webhook."}
    token, stored = access_token(db, user_id, "inbox")
    expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 2 * 24 * 3600))
    url = webhook_url()
    existing = get_subscription(db, user_id)
    if existing and existing.get("subscriptionId") and existing.get("notificationUrl") != url:
        # Renewing keeps the old notification URL: a changed URL needs a new subscription.
        try:
            graph(token, "DELETE", f"/subscriptions/{existing['subscriptionId']}")
        except OutlookError:
            pass
        _clear_subscription(db, user_id)
        existing = None
    if existing and existing.get("subscriptionId"):
        try:
            graph(token, "PATCH", f"/subscriptions/{existing['subscriptionId']}", json={"expirationDateTime": expires})
            _save_subscription(db, {**existing, "expiration": expires, "mailbox": stored.get("mailbox")})
            return {"ok": True, "push": True, "subscriptionId": existing["subscriptionId"]}
        except OutlookError:
            try:
                graph(token, "DELETE", f"/subscriptions/{existing['subscriptionId']}")
            except OutlookError:
                pass
            _clear_subscription(db, user_id)
    try:
        created = graph(token, "POST", "/subscriptions", json={
            "changeType": "created",
            "notificationUrl": url,
            "resource": "me/mailFolders('inbox')/messages",
            "expirationDateTime": expires,
            "clientState": client_state(),
        })
    except OutlookError as exc:
        return {"ok": False, "push": False, "error": str(exc)}
    _save_subscription(db, {"userId": user_id, "subscriptionId": created["id"], "notificationUrl": url,
                            "expiration": created.get("expirationDateTime") or expires, "mailbox": stored.get("mailbox")})
    return {"ok": True, "push": True, "subscriptionId": created["id"]}


def remove_subscription(db: Session, user_id: str) -> None:
    rec = get_subscription(db, user_id)
    if rec and rec.get("subscriptionId"):
        try:
            token, _ = access_token(db, user_id, "inbox")
            graph(token, "DELETE", f"/subscriptions/{rec['subscriptionId']}")
        except OutlookError:
            pass
    _clear_subscription(db, user_id)


def renew_all_subscriptions(db: Session) -> Dict[str, int]:
    """Worker job: keep every user's push subscription alive (Graph expires them after ~3 days)."""
    rows = db.query(AgentSetting).filter(AgentSetting.key.like(_key("sub", "%"))).all()
    renewed = failed = 0
    for row in rows:
        user_id = (row.value or {}).get("userId")
        if not user_id:
            continue
        try:
            renewed += 1 if ensure_subscription(db, user_id).get("ok") else 0
        except OutlookError as exc:
            failed += 1
            print(f"DEBUG: outlook push renew failed for {user_id}: {exc}")
    return {"renewed": renewed, "failed": failed}


def _html_to_text(html: str) -> str:
    from app.agents.intake.conversation import html_to_text

    return html_to_text(html or "")


def import_pushed_message(db: Session, user_id: str, message_id: str) -> Dict[str, Any]:
    """Hand one new inbox message to the intake pipeline (same path as /intake/email/import)."""
    from datetime import datetime, timezone

    from app.agents.intake.envelope import AttachmentInput, IntakeEnvelope
    from app.agents.intake.pipeline import process_envelope
    from app.agents.storage import save_bytes

    token, stored = access_token(db, user_id, "inbox")
    msg = graph(token, "GET", f"/me/messages/{message_id}", params={
        "$select": "id,subject,from,receivedDateTime,hasAttachments,body,conversationId,internetMessageId"})
    sender = ((msg.get("from") or {}).get("emailAddress") or {})
    from_email = (sender.get("address") or "").strip().lower()
    mailbox = (stored.get("mailbox") or "").lower()
    if not from_email or from_email == mailbox:
        return {"outcome": "skipped", "reason": "own or anonymous message"}
    body = msg.get("body") or {}
    text = _html_to_text(body.get("content")) if str(body.get("contentType", "")).lower() == "html" else str(body.get("content") or "")

    attachments = []
    if msg.get("hasAttachments"):
        from app.integrations.graph_mail import is_signature_image

        for a in graph(token, "GET", f"/me/messages/{message_id}/attachments").get("value", []):
            if a.get("@odata.type") != "#microsoft.graph.fileAttachment" or not a.get("contentBytes"):
                continue
            if is_signature_image(a):
                continue
            content = base64.b64decode(a["contentBytes"])
            attachments.append(AttachmentInput(content_type=a.get("contentType"), **save_bytes(content, a.get("name") or "attachment")))

    try:
        received = datetime.fromisoformat(str(msg.get("receivedDateTime")).replace("Z", "+00:00"))
    except ValueError:
        received = datetime.now(timezone.utc)
    graph_id = msg["id"]
    envelope = IntakeEnvelope(
        channel="email",
        source_message_id=f"outlook:{graph_id}",
        graph_message_id=graph_id,
        conversation_id=msg.get("conversationId") or f"outlook:{graph_id}",
        sender_email=from_email,
        sender_name=(sender.get("name") or "").strip() or None,
        to=[m for m in (stored.get("mailbox"), settings.AGENT_MAILBOX) if m][:1],
        subject=(msg.get("subject") or "").strip(),
        body_text=text,
        latest_text=text,
        received_at=received,
        broker_email=from_email,
        broker_name=(sender.get("name") or "").strip() or None,
        owner_user_id=user_id,
        attachments=attachments,
    )
    outcome = process_envelope(db, envelope)
    return {"outcome": outcome.outcome, "case_ref": outcome.case_ref}
