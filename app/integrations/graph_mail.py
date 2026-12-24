"""
Microsoft Graph client for the agent's dedicated mailbox (app-only / client credentials).

Azure app registration needs application permissions Mail.ReadWrite and Mail.Send, restricted to
the agent mailbox with an Exchange application access policy.
"""
import base64
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

import httpx

from app.config import settings

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
# Graph caps Outlook message subscriptions at a few days; renew well before expiry.
SUBSCRIPTION_LIFETIME_MINUTES = 4200

MESSAGE_SELECT = ",".join(
    [
        "id",
        "internetMessageId",
        "conversationId",
        "subject",
        "from",
        "toRecipients",
        "ccRecipients",
        "receivedDateTime",
        "body",
        "uniqueBody",
        "hasAttachments",
        "internetMessageHeaders",
    ]
)


class GraphNotConfigured(RuntimeError):
    pass


_OUTLOOK_PASTED_IMAGE = re.compile(r"^image\d{3}\.(png|jpe?g|gif|bmp)$", re.I)


def is_signature_image(item: Dict[str, Any]) -> bool:
    """Logos, banners and signature pictures in the email body, not documents the sender attached.
    Graph marks them isInline; Outlook also names every picture pasted into a body or signature image001.png, image002.png..."""
    kind = str(item.get("contentType") or "").lower()
    name = str(item.get("name") or "").strip()
    if not kind.startswith("image/") and not _OUTLOOK_PASTED_IMAGE.match(name):
        return False
    return bool(item.get("isInline")) or bool(_OUTLOOK_PASTED_IMAGE.match(name))


def shared_mailbox_configured() -> bool:
    """True when the shared agent mailbox (app-only Graph) is set up for sending."""
    return bool(
        settings.GRAPH_TENANT_ID
        and settings.GRAPH_CLIENT_ID
        and settings.GRAPH_CLIENT_SECRET
        and (settings.AGENT_OUTBOUND_MAILBOX or settings.AGENT_MAILBOX)
    )


class GraphMailClient:
    def __init__(
        self,
        tenant_id: Optional[str] = None,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        mailbox: Optional[str] = None,
        http: Optional[httpx.Client] = None,
        *,
        for_send: bool = False,
    ):
        self.tenant_id = tenant_id or settings.GRAPH_TENANT_ID
        self.client_id = client_id or settings.GRAPH_CLIENT_ID
        self.client_secret = client_secret or settings.GRAPH_CLIENT_SECRET
        inbound = mailbox or settings.AGENT_MAILBOX
        outbound = settings.AGENT_OUTBOUND_MAILBOX or inbound
        self.mailbox = outbound if for_send else inbound
        self.inbound_mailbox = inbound
        self.outbound_mailbox = outbound
        if not all([self.tenant_id, self.client_id, self.client_secret, self.mailbox]):
            raise GraphNotConfigured(
                "Set GRAPH_TENANT_ID, GRAPH_CLIENT_ID, GRAPH_CLIENT_SECRET and AGENT_MAILBOX for the email channel."
            )
        self.http = http or httpx.Client(timeout=60)
        self._token: Optional[str] = None
        self._token_expires_at = 0.0

    @classmethod
    def for_inbound(cls, **kwargs) -> "GraphMailClient":
        return cls(for_send=False, **kwargs)

    @classmethod
    def for_outbound(cls, **kwargs) -> "GraphMailClient":
        return cls(for_send=True, **kwargs)

    @property
    def uses_separate_outbound(self) -> bool:
        return bool(self.inbound_mailbox and self.outbound_mailbox and self.inbound_mailbox.lower() != self.outbound_mailbox.lower())

    # ---- auth / transport -------------------------------------------------

    def _get_token(self) -> str:
        if self._token and time.time() < self._token_expires_at - 60:
            return self._token
        response = self.http.post(
            f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0/token",
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "scope": "https://graph.microsoft.com/.default",
            },
        )
        response.raise_for_status()
        data = response.json()
        self._token = data["access_token"]
        self._token_expires_at = time.time() + int(data.get("expires_in", 3600))
        return self._token

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        if not url.startswith("http"):
            url = f"{GRAPH_BASE}{url}"
        headers = kwargs.pop("headers", {}) or {}
        headers["Authorization"] = f"Bearer {self._get_token()}"
        for attempt in range(4):
            response = self.http.request(method, url, headers=headers, **kwargs)
            if response.status_code in (429, 503, 504) and attempt < 3:
                time.sleep(int(response.headers.get("Retry-After", 2 ** attempt)))
                continue
            response.raise_for_status()
            return response
        return response

    @property
    def _user(self) -> str:
        return f"/users/{self.mailbox}"

    # ---- reading ----------------------------------------------------------

    def get_message(self, message_id: str) -> Dict[str, Any]:
        response = self._request(
            "GET",
            f"{self._user}/messages/{message_id}",
            params={"$select": MESSAGE_SELECT},
            headers={"Prefer": 'outlook.body-content-type="text"'},
        )
        return response.json()

    def list_attachments(self, message_id: str) -> List[Dict[str, Any]]:
        """
        File attachments with decoded bytes. Emails attached to the message (a broker forwarding "as attachment")
        come back as .eml files (raw MIME). Inline images (signature logos) are skipped.
        """
        response = self._request("GET", f"{self._user}/messages/{message_id}/attachments")
        attachments = []
        for item in response.json().get("value", []):
            kind = item.get("@odata.type")
            if kind == "#microsoft.graph.itemAttachment":
                try:
                    raw = self._request("GET", f"{self._user}/messages/{message_id}/attachments/{item['id']}/$value")
                except Exception as exc:
                    print(f"DEBUG: could not read attached email '{item.get('name')}': {exc}")
                    continue
                name = item.get("name") or "attached email"
                if not name.lower().endswith(".eml"):
                    name += ".eml"
                attachments.append(
                    {
                        "id": item.get("id"),
                        "name": name,
                        "content_type": "message/rfc822",
                        "size": item.get("size") or len(raw.content),
                        "content": raw.content,
                    }
                )
                continue
            if kind != "#microsoft.graph.fileAttachment":
                continue
            if is_signature_image(item):
                continue
            content = item.get("contentBytes")
            if content is None:
                raw = self._request("GET", f"{self._user}/messages/{message_id}/attachments/{item['id']}/$value")
                data = raw.content
            else:
                data = base64.b64decode(content)
            attachments.append(
                {
                    "id": item.get("id"),
                    "name": item.get("name") or "attachment",
                    "content_type": item.get("contentType"),
                    "size": item.get("size") or len(data),
                    "content": data,
                }
            )
        return attachments

    def delta_messages(self, delta_link: Optional[str], initial_since: Optional[datetime] = None) -> Tuple[List[str], str]:
        """
        Return (new message ids, next delta link) for the inbox.

        The first sync (no delta link) only looks back to initial_since so the agent does not
        process the mailbox history.
        """
        ids: List[str] = []
        if delta_link:
            url = delta_link
            params = None
        else:
            since = (initial_since or datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            url = f"{GRAPH_BASE}{self._user}/mailFolders/inbox/messages/delta"
            params = {"$select": "id,receivedDateTime", "$filter": f"receivedDateTime ge {since}"}
        while True:
            response = self._request("GET", url, params=params)
            data = response.json()
            for item in data.get("value", []):
                if "@removed" not in item and item.get("id"):
                    ids.append(item["id"])
            if "@odata.nextLink" in data:
                url, params = data["@odata.nextLink"], None
                continue
            return ids, data.get("@odata.deltaLink", delta_link or "")

    # ---- writing ----------------------------------------------------------

    def _attach_files(self, draft_id: str, attachments: Optional[List[Dict[str, Any]]] = None) -> None:
        """Attach local files to a draft. Each item: {path|content_b64, filename, content_type?}."""
        import base64
        from pathlib import Path

        for item in attachments or []:
            if not isinstance(item, dict):
                continue
            filename = str(item.get("filename") or "attachment.bin")
            content_type = str(item.get("content_type") or "application/octet-stream")
            raw = item.get("content_b64")
            if raw:
                content_b64 = str(raw)
            else:
                path = Path(str(item.get("path") or ""))
                if not path.is_file():
                    continue
                content_b64 = base64.b64encode(path.read_bytes()).decode("ascii")
            self._request(
                "POST",
                f"{self._user}/messages/{draft_id}/attachments",
                json={
                    "@odata.type": "#microsoft.graph.fileAttachment",
                    "name": filename,
                    "contentType": content_type,
                    "contentBytes": content_b64,
                    **({"isInline": True, "contentId": str(item["content_id"])} if item.get("content_id") else {}),
                },
            )

    def reply_in_thread(
        self,
        message_id: str,
        subject: str,
        html_body: str,
        extra_to: Optional[List[str]] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        """Reply to the broker's message so it stays in the same conversation. Returns the sent draft id."""
        draft = self._request("POST", f"{self._user}/messages/{message_id}/createReply").json()
        patch: Dict[str, Any] = {"subject": subject, "body": {"contentType": "HTML", "content": html_body}}
        if extra_to:
            recipients = draft.get("toRecipients", []) + [{"emailAddress": {"address": a}} for a in extra_to]
            patch["toRecipients"] = recipients
        self._request("PATCH", f"{self._user}/messages/{draft['id']}", json=patch)
        self._attach_files(draft["id"], attachments)
        self._request("POST", f"{self._user}/messages/{draft['id']}/send")
        return draft["id"]

    def send_mail(
        self,
        to: List[str],
        subject: str,
        html_body: str,
        cc: Optional[List[str]] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        if attachments:
            # Draft → attach → send keeps large PDFs out of a single sendMail payload.
            draft = self._request(
                "POST",
                f"{self._user}/messages",
                json={
                    "subject": subject,
                    "body": {"contentType": "HTML", "content": html_body},
                    "toRecipients": [{"emailAddress": {"address": a}} for a in to],
                    **(
                        {"ccRecipients": [{"emailAddress": {"address": a}} for a in cc]}
                        if cc
                        else {}
                    ),
                },
            ).json()
            self._attach_files(draft["id"], attachments)
            self._request("POST", f"{self._user}/messages/{draft['id']}/send")
            return
        message: Dict[str, Any] = {
            "subject": subject,
            "body": {"contentType": "HTML", "content": html_body},
            "toRecipients": [{"emailAddress": {"address": a}} for a in to],
        }
        if cc:
            message["ccRecipients"] = [{"emailAddress": {"address": a}} for a in cc]
        self._request("POST", f"{self._user}/sendMail", json={"message": message, "saveToSentItems": True})

    def set_categories(self, message_id: str, categories: List[str]) -> None:
        """Tag the message in Outlook so the team can see what the agent did with it."""
        self._request("PATCH", f"{self._user}/messages/{message_id}", json={"categories": categories})

    # ---- change notifications ---------------------------------------------

    def create_subscription(self, notification_url: str, client_state: str) -> Dict[str, Any]:
        expiry = datetime.now(timezone.utc) + timedelta(minutes=SUBSCRIPTION_LIFETIME_MINUTES)
        response = self._request(
            "POST",
            "/subscriptions",
            json={
                "changeType": "created",
                "notificationUrl": notification_url,
                "resource": f"{self._user}/mailFolders('inbox')/messages",
                "expirationDateTime": expiry.strftime("%Y-%m-%dT%H:%M:%S.0000000Z"),
                "clientState": client_state,
            },
        )
        return response.json()

    def renew_subscription(self, subscription_id: str) -> Dict[str, Any]:
        expiry = datetime.now(timezone.utc) + timedelta(minutes=SUBSCRIPTION_LIFETIME_MINUTES)
        response = self._request(
            "PATCH",
            f"/subscriptions/{subscription_id}",
            json={"expirationDateTime": expiry.strftime("%Y-%m-%dT%H:%M:%S.0000000Z")},
        )
        return response.json()


def iter_header(message: Dict[str, Any], name: str) -> Iterator[str]:
    for header in message.get("internetMessageHeaders") or []:
        if (header.get("name") or "").lower() == name.lower():
            yield header.get("value") or ""
