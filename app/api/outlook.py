"""
/api/v1/outlook/* — per-user Outlook connection, mailbox reading, sending and Graph push.

Same paths and response shapes the portal used on the operations backend, so the frontend only
changes its base URL. The caller identifies the user with x-user-id (portal login email) and the
X-Intake-Key header, like every other intake API call. The Graph webhook is public by design:
Microsoft calls it, and each notification is checked against our clientState secret.
"""
from __future__ import annotations

import base64
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.intake import agent_db, require_intake_key
from app.integrations import outlook_user as ol

router = APIRouter()
secured = [Depends(require_intake_key)]


def _user(x_user_id: Optional[str]) -> str:
    return ol.normalize_user(x_user_id)


def _fail(exc: ol.OutlookError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content={"error": str(exc), "message": str(exc)})


class ExchangeBody(BaseModel):
    code: str
    redirect_uri: Optional[str] = None
    purpose: Optional[str] = "inbox"


class PurposeBody(BaseModel):
    purpose: Optional[str] = "inbox"


class SendBody(BaseModel):
    to: Any
    subject: str
    html: Optional[str] = None
    body: Optional[str] = None
    cc: Optional[List[str]] = None
    purpose: Optional[str] = "outbound"
    replyToMessageId: Optional[str] = None
    attachments: Optional[List[Dict[str, Any]]] = None


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


@router.get("/config", dependencies=secured)
def outlook_config():
    """What the AI backend can do with Outlook, so the UI can explain missing setup."""
    return {"configured": ol.configured(), "pushConfigured": ol.push_configured()}


@router.post("/exchange-token", dependencies=secured)
def exchange_token(payload: ExchangeBody, x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    user, purpose = _user(x_user_id), ol.normalize_purpose(payload.purpose)
    if not user:
        return JSONResponse(status_code=401, content={"error": "Sign in before connecting Outlook."})
    try:
        token = ol.exchange_code(db, user, payload.code, payload.redirect_uri, purpose)
    except ol.OutlookError as exc:
        return _fail(exc)
    db.commit()
    label = "Outbound" if purpose == "outbound" else "Inbox"
    return {
        "success": True,
        "userId": user,
        "purpose": purpose,
        "mailbox": token.get("mailbox"),
        "message": f"{label} Outlook connected as {token['mailbox']}" if token.get("mailbox") else f"Outlook connected for {user}",
    }


@router.get("/connection-status", dependencies=secured)
def connection_status(purpose: str = "inbox", x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    user, purpose = _user(x_user_id), ol.normalize_purpose(purpose)
    if not user:
        return {"connected": False, "userId": None, "purpose": purpose, "message": "Log in to connect your Outlook account"}
    token = ol.get_token(db, user, purpose)
    outbound = ol.get_token(db, user, "outbound") if purpose == "inbox" else None
    base = {"userId": user, "purpose": purpose, "outboundConnected": bool(outbound),
            "outboundMailbox": (outbound or {}).get("mailbox")}
    if not token:
        return {**base, "connected": False, "mailbox": None, "message": f"Outlook {purpose} not connected for {user}"}
    import time

    expired = time.time() * 1000 >= int(token["expiresAt"]) - 60_000
    return {
        **base,
        "connected": True,
        "mailbox": token.get("mailbox"),
        "expiresAt": token["expiresAt"],
        "isExpired": expired,
        "message": f"Outlook {purpose} is connected as {token['mailbox']}" if token.get("mailbox")
        else ("Token expired but can be refreshed" if expired else "Outlook is connected"),
    }


@router.post("/disconnect", dependencies=secured)
def disconnect(payload: PurposeBody, x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    user, purpose = _user(x_user_id), ol.normalize_purpose(payload.purpose)
    if not user:
        return {"success": False, "message": "Log in before disconnecting Outlook"}
    if purpose == "inbox":
        ol.remove_subscription(db, user)
    removed = ol.remove_token(db, user, purpose)
    db.commit()
    return {"success": True, "userId": user, "purpose": purpose,
            "message": f"Outlook {purpose} disconnected for {user}" if removed else f"No Outlook {purpose} connection found for {user}"}


# ---------------------------------------------------------------------------
# Mailbox
# ---------------------------------------------------------------------------


@router.get("/inbox", dependencies=secured)
def inbox(top: int = Query(default=30, ge=1, le=100), skip: int = Query(default=0, ge=0), q: Optional[str] = None,
          x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    try:
        token, _ = ol.access_token(db, _user(x_user_id), "inbox")
        db.commit()
        params: Dict[str, Any] = {"$top": top, "$select": "id,subject,from,receivedDateTime,isRead,hasAttachments,bodyPreview,conversationId,internetMessageId"}
        if q:
            params["$search"] = f'"{q}"'  # Graph does not allow $orderby or $skip with $search
        else:
            params.update({"$skip": skip, "$orderby": "receivedDateTime desc"})
        data = ol.graph(token, "GET", "/me/mailFolders/inbox/messages", params=params,
                        headers={"ConsistencyLevel": "eventual"} if q else None)
    except ol.OutlookError as exc:
        return _fail(exc)
    return [ol.message_summary(m) for m in data.get("value", [])]


@router.get("/message/{message_id}", dependencies=secured)
def message(message_id: str, x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    try:
        token, _ = ol.access_token(db, _user(x_user_id), "inbox")
        db.commit()
        data = ol.graph(token, "GET", f"/me/messages/{quote(message_id, safe='')}")
    except ol.OutlookError as exc:
        return _fail(exc)
    body = data.get("body") or {}
    return {**ol.message_summary(data), "body": body.get("content") or "", "bodyType": body.get("contentType") or "text"}


@router.get("/thread/{message_id}", dependencies=secured)
def thread(message_id: str, x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    try:
        token, _ = ol.access_token(db, _user(x_user_id), "inbox")
        db.commit()
        root = ol.graph(token, "GET", f"/me/messages/{quote(message_id, safe='')}")
        conv = root.get("conversationId")
        if not conv:
            return {"rootMessage": root, "messages": [root]}
        conv_q = str(conv).replace("'", "''")
        data = ol.graph(token, "GET", "/me/messages", params={
            "$filter": f"conversationId eq '{conv_q}'", "$top": 50,
            "$select": "id,subject,bodyPreview,body,from,toRecipients,conversationId,internetMessageId,receivedDateTime,isRead"})
    except ol.OutlookError as exc:
        return _fail(exc)
    messages = sorted(data.get("value", []), key=lambda m: m.get("receivedDateTime") or "")
    return {"rootMessage": root, "messages": messages}


@router.post("/message/{message_id}/read", dependencies=secured)
def mark_read(message_id: str, x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    try:
        token, _ = ol.access_token(db, _user(x_user_id), "inbox")
        db.commit()
        ol.graph(token, "PATCH", f"/me/messages/{quote(message_id, safe='')}", json={"isRead": True})
    except ol.OutlookError as exc:
        return _fail(exc)
    return {"success": True}


@router.get("/attachments/{message_id}", dependencies=secured)
def attachments(message_id: str, x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    try:
        token, _ = ol.access_token(db, _user(x_user_id), "inbox")
        db.commit()
        data = ol.graph(token, "GET", f"/me/messages/{quote(message_id, safe='')}/attachments",
                        params={"$select": "id,name,size,contentType"})
    except ol.OutlookError as exc:
        return _fail(exc)
    mid = quote(message_id, safe="")
    return [
        {"id": a.get("id"), "name": a.get("name"), "size": a.get("size"), "contentType": a.get("contentType"),
         "downloadUrl": f"/api/v1/outlook/attachments/{mid}/{quote(str(a.get('id')), safe='')}/download"}
        for a in data.get("value", [])
    ]


@router.get("/attachments/{message_id}/{attachment_id}/download", dependencies=secured)
def download_attachment(message_id: str, attachment_id: str, x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    try:
        token, _ = ol.access_token(db, _user(x_user_id), "inbox")
        db.commit()
        path = f"/me/messages/{quote(message_id, safe='')}/attachments/{quote(attachment_id, safe='')}"
        meta = ol.graph(token, "GET", path)
        name = (meta.get("name") or "attachment").replace('"', "_")
        ctype = meta.get("contentType") or "application/octet-stream"
        if meta.get("contentBytes"):
            content = base64.b64decode(meta["contentBytes"])
        else:
            content = ol.graph(token, "GET", f"{path}/$value", raw=True).content
    except ol.OutlookError as exc:
        return _fail(exc)
    return Response(content=content, media_type=ctype, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/send", dependencies=secured)
def send(payload: SendBody, x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    """Send (or reply in-thread) as the signed-in user from their connected mailbox."""
    to = payload.to if isinstance(payload.to, list) else [t for t in str(payload.to or "").replace(";", ",").split(",")]
    try:
        from app.agents.settings_store import OutboundRecipientBlocked, assert_outbound_recipients_allowed

        cc = payload.cc if isinstance(getattr(payload, "cc", None), list) else []
        assert_outbound_recipients_allowed(db, [str(t) for t in to] + [str(t) for t in cc])
        result = ol.send_mail(db, _user(x_user_id), [str(t) for t in to], payload.subject, payload.html or payload.body or "",
                              purpose=ol.normalize_purpose(payload.purpose), reply_to_message_id=payload.replyToMessageId,
                              attachments=payload.attachments, cc=payload.cc)
    except OutboundRecipientBlocked as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ol.OutlookError as exc:
        return _fail(exc)
    db.commit()
    return result


# ---------------------------------------------------------------------------
# Graph push: new inbox mail goes straight to Max
# ---------------------------------------------------------------------------


@router.post("/intake-push/enable", dependencies=secured)
def push_enable(x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    user = _user(x_user_id)
    if not user:
        return JSONResponse(status_code=401, content={"ok": False, "error": "Log in before enabling Graph push"})
    if not ol.push_configured():
        return JSONResponse(status_code=400, content={"ok": False, "pushConfigured": False,
                            "error": "OUTLOOK_GRAPH_WEBHOOK_URL is not set on the AI backend. Use a public HTTPS URL ending in /api/v1/outlook/graph/webhook."})
    try:
        result = ol.ensure_subscription(db, user)
    except ol.OutlookError as exc:
        return JSONResponse(status_code=exc.status, content={"ok": False, "error": str(exc)})
    db.commit()
    token = ol.get_token(db, user, "inbox") or {}
    return {"ok": result.get("ok"), "pushConfigured": True, "subscribed": bool(result.get("subscriptionId")),
            "subscriptionId": result.get("subscriptionId"), "error": result.get("error"), "mailbox": token.get("mailbox")}


@router.get("/intake-push/status", dependencies=secured)
def push_status(x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    user = _user(x_user_id)
    rec = ol.get_subscription(db, user) if user else None
    return {"pushConfigured": ol.push_configured(), "subscribed": bool(rec), "userId": user or None,
            "subscriptionId": (rec or {}).get("subscriptionId"), "expiration": (rec or {}).get("expiration")}


@router.post("/intake-push/disable", dependencies=secured)
def push_disable(x_user_id: Optional[str] = Header(default=None), db: Session = Depends(agent_db)):
    user = _user(x_user_id)
    if not user:
        return JSONResponse(status_code=401, content={"ok": False, "error": "Log in first"})
    ol.remove_subscription(db, user)
    db.commit()
    return {"ok": True}


@router.post("/graph/webhook")
async def graph_webhook(request: Request, validationToken: Optional[str] = None, db: Session = Depends(agent_db)):
    """Microsoft Graph change notifications. Validates the subscription handshake, then queues each new message."""
    if validationToken:
        return PlainTextResponse(validationToken)
    from app.agents.queue import JobType, enqueue

    try:
        payload = await request.json()
    except Exception:
        payload = {}
    accepted = 0
    for n in payload.get("value") or []:
        if str(n.get("clientState") or "") != ol.client_state():
            continue
        sub_id = str(n.get("subscriptionId") or "")
        message_id = (n.get("resourceData") or {}).get("id") or str(n.get("resource") or "").split("/")[-1]
        user = ol.user_for_subscription(db, sub_id) if sub_id else None
        if not (user and message_id):
            continue
        enqueue(db, JobType.IMPORT_OUTLOOK_PUSH, {"user_id": user, "message_id": message_id},
                dedupe_key=f"outlook_push:{message_id}"[:500], max_attempts=3)
        accepted += 1
    db.commit()
    return JSONResponse(status_code=202, content={"accepted": accepted})
