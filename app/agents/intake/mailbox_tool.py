"""
Max's `mailbox` tool: the signed-in user's own Outlook (connected in Integrations).

Reads (search, read, attachments) run at once. Anything that leaves the building or starts work
(send, hand_to_max) is staged first: the user sees a preview card and must confirm on a later
turn; only then does `confirm` run it. Max can never send mail in the same turn it drafted it.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.agents.settings_store import get_state, set_state
from app.integrations import outlook_user as ol

TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "mailbox",
        "description": (
            "The signed-in user's own Outlook mailbox (connected in Integrations). operation: "
            "'search' (query: words, a sender, a CS number; omit query for the newest mail), "
            "'read' (message_id: full email with body), 'attachments' (message_id), "
            "'send' (to, subject, body; reply_to_message_id to answer an email in its thread; cc optional), "
            "'hand_to_max' (message_id: give that email and its attachments to Max's intake, which creates or "
            "updates the case from it), 'confirm' (run the staged send / hand_to_max after the user said yes), "
            "'cancel'. send and hand_to_max only STAGE the action and show the user a preview: end your turn and "
            "wait; call confirm only when the user's NEXT message approves it. Never invent recipients or content "
            "the user did not ask for; write the email body yourself from what they asked."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "operation": {"type": "string", "enum": ["search", "read", "attachments", "send", "hand_to_max", "confirm", "cancel"]},
                "query": {"type": "string"},
                "message_id": {"type": "string"},
                "to": {"type": "array", "items": {"type": "string"}},
                "cc": {"type": "array", "items": {"type": "string"}},
                "subject": {"type": "string"},
                "body": {"type": "string", "description": "Plain text; paragraphs separated by blank lines."},
                "reply_to_message_id": {"type": "string"},
                "top": {"type": "integer"},
            },
            "required": ["operation"],
        },
    },
}

PROMPT_RULES = """- Email / Outlook (the mailbox tool = the user's own connected Outlook): "check my inbox", "find the email from …",
  "what did <broker> send about CS-…" → mailbox search (then read when the content matters). After a search, TELL
  them what you found (sender, subject, date, gist, attachments); do not ask "would you like me to read it?".
  "reply / email / write to …" → call mailbox send RIGHT AWAY with the full email you wrote (reply_to_message_id
  for a reply). NEVER type an email draft into your reply text and never ask "shall I send?" yourself: the send
  call shows the draft as a card with Send / Don't send. "Give / hand / pass that email to Max" → call mailbox
  hand_to_max with its id. When the user approves the card, call confirm; if they decline or change it, call
  cancel (or send again with the change). The email: greeting by name, the message, "Kind regards," and the
  user's own name (signed_in_as) — never a placeholder like [Your Name]. If the mailbox is not connected, tell
  them to connect it in Integrations."""


def _key(actor: str) -> str:
    return f"max_pending_mail:{actor}"


def _seen_key(actor: str) -> str:
    return f"max_mail_seen:{actor}"


def _remember(db: Session, actor: str, messages: List[Dict[str, Any]]) -> None:
    """Emails Max has shown this user, so later turns can reply to the right one (chat history is text only)."""
    seen = [m for m in (get_state(db, _seen_key(actor)) or []) if m.get("id") not in {x.get("id") for x in messages}]
    keep = [{k: m.get(k) for k in ("id", "subject", "from", "to", "receivedDateTime")} for m in messages]
    set_state(db, _seen_key(actor), (keep + seen)[:30])


def context_note(db: Session, actor: str) -> str:
    """Emails and drafts from earlier turns (chat history is text only), so Max uses real ids, never made-up ones."""
    seen = get_state(db, _seen_key(actor)) or []
    staged = get_state(db, _key(actor)) or {}
    if not seen and not staged:
        return ""
    lines = ["Mailbox context from earlier in this chat (use these exact message ids; never make one up):"]
    for m in seen[:10]:
        lines.append(f"- id {m.get('id')} | from {m.get('from')} | {m.get('subject')} | {m.get('receivedDateTime')}")
    if staged.get("kind") == "send":
        lines.append(f"Waiting for the user's OK: email to {', '.join(staged.get('to') or [])} — '{staged.get('subject')}'. "
                     "If they approve, call mailbox confirm; if they decline, call cancel.")
    elif staged.get("kind") == "hand_to_max":
        lines.append(f"Waiting for the user's OK: hand email {staged.get('message_id')} to Max. Approve → confirm; decline → cancel.")
    return "\n".join(lines)


def _known_addresses(db: Session, actor: str) -> set:
    out = set()
    for m in get_state(db, _seen_key(actor)) or []:
        out.add(str(m.get("from") or "").lower())
        out.update(str(t or "").lower() for t in m.get("to") or [])
    return out


def _me(db: Session, actor: str, token: str) -> Dict[str, str]:
    key = f"max_mail_me:{actor}"
    me = get_state(db, key)
    if not me:
        try:
            data = ol.graph(token, "GET", "/me", params={"$select": "displayName,mail,userPrincipalName"})
            me = {"name": data.get("displayName") or "", "email": data.get("mail") or data.get("userPrincipalName") or ""}
            set_state(db, key, me)
        except ol.OutlookError:
            me = {"name": "", "email": ""}
    return me


def _user_email(requested_by: Optional[str]) -> str:
    user = ol.normalize_user(requested_by)
    return user if "@" in user else ""


def _html_to_text(html: str) -> str:
    from app.agents.intake.conversation import html_to_text

    return html_to_text(html or "")


def _body_html(text: str) -> str:
    import html

    paras = [p.strip() for p in (text or "").split("\n\n") if p.strip()]
    return "".join(f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in paras)


def _summary(m: Dict[str, Any]) -> Dict[str, Any]:
    s = ol.message_summary(m)
    return {k: s[k] for k in ("id", "subject", "from", "fromName", "receivedDateTime", "isRead", "hasAttachments", "bodyPreview")}


def run(db: Session, args: Dict[str, Any], *, requested_by: Optional[str], actor: str, turn_id: str,
        prev_turn_id: Optional[str] = None, user_text: str = "") -> Dict[str, Any]:
    from app.agents.intake import choices as _choices

    op = str(args.get("operation") or "").lower()
    user = _user_email(requested_by)
    if not user:
        return {"outcome": "error", "result": "Mailbox needs a signed-in portal user (works in the Max chat, not by email)."}
    if not ol.configured():
        return {"outcome": "error", "result": "Outlook is not configured on the Max AI backend."}

    try:
        if op == "cancel":
            set_state(db, _key(actor), None)
            return {"outcome": "answered", "result": "Cancelled. Nothing was sent."}

        if op == "confirm":
            staged = get_state(db, _key(actor)) or {}
            if not staged:
                return {"outcome": "error", "result": "Nothing is waiting for confirmation."}
            if staged.get("turn_id") == turn_id:
                return {"outcome": "error", "result": "The user has not confirmed yet. End the turn and wait for their reply."}
            set_state(db, _key(actor), None)
            if not prev_turn_id or staged.get("turn_id") != prev_turn_id:
                # Only an answer to the preview itself counts: anything said in between drops it.
                return {"outcome": "error", "result": "That draft expired (the user moved on without approving it). "
                        "Nothing was sent. Draft it again if they still want it."}
            if staged["kind"] == "send":
                from app.agents.settings_store import OutboundRecipientBlocked, assert_outbound_recipients_allowed

                recipients = list(staged.get("to") or []) + list(staged.get("cc") or [])
                try:
                    assert_outbound_recipients_allowed(db, recipients)
                except OutboundRecipientBlocked as exc:
                    return {"outcome": "error", "result": str(exc)}
                res = ol.send_mail(db, user, staged["to"], staged["subject"], _body_html(staged["body"]),
                                   reply_to_message_id=staged.get("reply_to_message_id"), cc=staged.get("cc"))
                return {"outcome": "done", "result": res.get("message") or "Sent."}
            res = ol.import_pushed_message(db, user, staged["message_id"])
            return {"outcome": "done", "result": f"Handed to Max: {res}"}

        token, _stored = ol.access_token(db, user, "inbox")

        if op == "search":
            top = max(1, min(int(args.get("top") or 10), 25))
            params: Dict[str, Any] = {"$top": top, "$select": "id,subject,from,receivedDateTime,isRead,hasAttachments,bodyPreview"}
            q = str(args.get("query") or "").strip().replace('"', "")
            headers = None
            if q:
                params["$search"] = f'"{q}"'
                headers = {"ConsistencyLevel": "eventual"}
            else:
                params["$orderby"] = "receivedDateTime desc"
            data = ol.graph(token, "GET", "/me/messages", params=params, headers=headers)
            found = [_summary(m) for m in data.get("value", [])]
            _remember(db, actor, found)
            return {"outcome": "answered", "result": {"count": len(found), "messages": found, "signed_in_as": _me(db, actor, token),
                    "next": "Tell the user what you found (sender, subject, date, gist). Do not ask whether to read it."}}

        message_id = str(args.get("message_id") or args.get("reply_to_message_id") or "").strip()

        if op == "read":
            m = ol.graph(token, "GET", f"/me/messages/{message_id}")
            body = m.get("body") or {}
            text = _html_to_text(body.get("content")) if str(body.get("contentType", "")).lower() == "html" else str(body.get("content") or "")
            to = [r.get("emailAddress", {}).get("address") for r in m.get("toRecipients") or []]
            _remember(db, actor, [{**_summary(m), "to": to}])
            return {"outcome": "answered", "result": {**_summary(m), "to": to, "body": text[:6000], "signed_in_as": _me(db, actor, token)}}

        if op == "attachments":
            data = ol.graph(token, "GET", f"/me/messages/{message_id}/attachments", params={"$select": "id,name,size,contentType"})
            return {"outcome": "answered", "result": [{"name": a.get("name"), "size": a.get("size"), "type": a.get("contentType")}
                                                       for a in data.get("value", [])]}

        if op == "send":
            to: List[str] = [t.strip() for t in args.get("to") or [] if isinstance(t, str) and "@" in t]
            reply_to = str(args.get("reply_to_message_id") or "").strip() or None
            subject = str(args.get("subject") or "").strip()
            body = str(args.get("body") or "").strip()
            seen = get_state(db, _seen_key(actor)) or []
            if reply_to and reply_to not in {m.get("id") for m in seen}:
                return {"outcome": "error", "result": {"problem": f"'{reply_to}' is not an email you have looked at. Use the id of one of "
                        "these, or search first.", "recent_emails": seen[:10]}}
            if reply_to:
                orig = ol.graph(token, "GET", f"/me/messages/{reply_to}", params={"$select": "from,subject"})
                sender = ((orig.get("from") or {}).get("emailAddress") or {}).get("address")
                to = to or [sender]
                subject = subject or f"RE: {orig.get('subject') or ''}".strip()
            if not to or not subject or not body:
                return {"outcome": "clarify", "result": "Need who to send to, a subject and what to say."}
            known = _known_addresses(db, actor)
            said = (user_text or "").lower()
            unknown = [a for a in to + [str(c) for c in args.get("cc") or []] if a.lower() not in known and a.lower() not in said]
            if unknown:
                return {"outcome": "error", "result": {"problem": f"{', '.join(unknown)} did not come from the user or from an email you "
                        "read. Never guess addresses: reply to an email you found (reply_to_message_id), or ask the user for the address.",
                        "recent_emails": seen[:10]}}
            name = _me(db, actor, token).get("name") or ""
            for ph in ("[Your Name]", "[Your name]", "[Name]", "[Your Full Name]"):
                body = body.replace(ph, name)
            body = "\n".join(line for line in body.split("\n") if line.strip() not in ("[Your Position]", "[Your Title]", "[Company]")).strip()
            staged = {"kind": "send", "to": to, "cc": [c for c in args.get("cc") or [] if "@" in str(c)],
                      "subject": subject, "body": body, "reply_to_message_id": reply_to, "turn_id": turn_id}
            set_state(db, _key(actor), staged)
            _choices.offer("Send this email?", "confirm", [
                _choices.item("send", "Send it", reply="Yes, send it", subtitle=f"To {', '.join(to)}",
                              details=[("Subject", subject), ("CC", ", ".join(staged["cc"])), ("In reply", "yes" if reply_to else ""), ("Message", body[:600])]),
                _choices.item("cancel", "Don't send", reply="Don't send it"),
            ])
            return {"outcome": "needs_confirmation",
                    "result": "Preview shown as a card. End your turn with one short line asking them to confirm."}

        if op == "hand_to_max":
            seen_ids = {m.get("id") for m in get_state(db, _seen_key(actor)) or []}
            if message_id not in seen_ids:
                return {"outcome": "error", "result": {"problem": "Pick one of the emails you have looked at (or search first).",
                        "recent_emails": (get_state(db, _seen_key(actor)) or [])[:10]}}
            m = ol.graph(token, "GET", f"/me/messages/{message_id}", params={"$select": "id,subject,from,hasAttachments"})
            sender = ((m.get("from") or {}).get("emailAddress") or {}).get("address")
            set_state(db, _key(actor), {"kind": "hand_to_max", "message_id": m["id"], "turn_id": turn_id})
            _choices.offer("Give this email to Max?", "confirm", [
                _choices.item("hand", "Hand to Max", reply="Yes, hand it to Max", subtitle=m.get("subject") or "",
                              details=[("From", sender), ("Attachments", "yes" if m.get("hasAttachments") else "no")]),
                _choices.item("cancel", "Not now", reply="Don't hand it over"),
            ])
            return {"outcome": "needs_confirmation",
                    "result": "Preview shown as a card. End your turn with one short line asking them to confirm."}

        return {"outcome": "error", "result": f"Unknown mailbox operation '{op}'."}
    except ol.OutlookError as exc:
        return {"outcome": "error", "result": str(exc)}
