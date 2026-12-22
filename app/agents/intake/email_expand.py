"""
Open an attached email (.eml / message/rfc822) so a broker who forwards a conversation "as attachment" is
understood exactly like one who forwards inline. Pure stdlib, no I/O besides the bytes handed in.
"""
from __future__ import annotations

import html as _html
import re
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from typing import List, Optional, Tuple

MAX_DEPTH = 3
_EML_EXT = (".eml",)
_TAG_RE = re.compile(r"<[^>]+>")
_BLOCK_RE = re.compile(r"</?(?:p|div|br|tr|li|h[1-6]|table)\b[^>]*>", re.I)
_STYLE_RE = re.compile(r"<(style|script|head)\b.*?</\1>", re.I | re.S)
# Signature logos and tracking pixels are not documents
_MIN_IMAGE_BYTES = 30 * 1024


@dataclass
class EmbeddedFile:
    filename: str
    content_type: Optional[str]
    data: bytes


@dataclass
class ExpandedEmail:
    subject: Optional[str] = None
    from_name: Optional[str] = None
    from_email: Optional[str] = None
    date: Optional[str] = None
    to: List[str] = field(default_factory=list)
    cc: List[str] = field(default_factory=list)
    body_text: str = ""
    files: List[EmbeddedFile] = field(default_factory=list)
    # Messages that were themselves attached inside this one (depth-limited), oldest last.
    nested: List["ExpandedEmail"] = field(default_factory=list)


def is_email_attachment(filename: Optional[str], content_type: Optional[str]) -> bool:
    name = (filename or "").lower()
    ctype = (content_type or "").lower()
    return name.endswith(_EML_EXT + (".msg",)) or ctype in ("message/rfc822", "application/eml", "application/vnd.ms-outlook")


_ANGLE_RE = re.compile(r"<\s*([^<>\s@]+@[^<>\s]+)\s*>")
_ADDR_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")


def _msg_addresses(value) -> List[str]:
    return [a.lower() for a in _ADDR_RE.findall(str(value or ""))]


def _msg_to_expanded(msg, depth: int) -> ExpandedEmail:
    """Convert an extract_msg message object (duck-typed so it can be unit tested)."""
    sender = str(getattr(msg, "sender", None) or "")
    angle = _ANGLE_RE.search(sender)
    sender_email = (angle.group(1) if angle else (_ADDR_RE.search(sender).group(0) if _ADDR_RE.search(sender) else "")).lower() or None
    if not sender_email:
        sender_email = (str(getattr(msg, "senderEmail", None) or "").lower() or None)
    sender_name = sender.split("<")[0].strip(' "\'') or None
    body = getattr(msg, "body", None) or ""
    if isinstance(body, bytes):
        body = body.decode("utf-8", errors="replace")
    if not body.strip():
        raw_html = getattr(msg, "htmlBody", None)
        if raw_html:
            body = html_to_text(raw_html.decode("utf-8", errors="replace") if isinstance(raw_html, bytes) else str(raw_html))
    date_value = getattr(msg, "date", None)
    result = ExpandedEmail(
        subject=(str(getattr(msg, "subject", None) or "").strip() or None),
        from_name=sender_name,
        from_email=sender_email,
        date=(str(date_value) if date_value else None),
        to=_msg_addresses(getattr(msg, "to", None)),
        cc=_msg_addresses(getattr(msg, "cc", None)),
        body_text=body.strip(),
    )
    for att in getattr(msg, "attachments", None) or []:
        try:
            data = getattr(att, "data", None)
            name = getattr(att, "longFilename", None) or getattr(att, "shortFilename", None) or getattr(att, "name", None)
            kind = str(getattr(att, "type", "") or "").lower()
            if hasattr(data, "attachments") and hasattr(data, "subject"):  # embedded message
                if depth < MAX_DEPTH:
                    result.nested.append(_msg_to_expanded(data, depth + 1))
                continue
            if "msg" in kind and not isinstance(data, (bytes, bytearray)):
                continue
            if not isinstance(data, (bytes, bytearray)) or not data:
                continue
            ctype = (getattr(att, "mimetype", None) or "").lower() or None
            inline = bool(getattr(att, "cid", None) or getattr(att, "contentId", None))
            if (ctype or "").startswith("image/") and (inline or len(data) < _MIN_IMAGE_BYTES):
                continue
            if not name:
                continue
            if is_email_attachment(name, ctype) and depth < MAX_DEPTH:
                try:
                    result.nested.append(parse_email_bytes(bytes(data), name, depth + 1))
                except Exception:
                    pass
                continue
            result.files.append(EmbeddedFile(filename=str(name), content_type=ctype, data=bytes(data)))
        except Exception:
            continue
    return result


def parse_msg(data: bytes, depth: int = 0) -> ExpandedEmail:
    """Outlook .msg (needs the extract-msg package; raises a clear error when it is missing)."""
    try:
        import extract_msg
    except ImportError as exc:  # pragma: no cover - depends on deployment
        raise RuntimeError("Outlook .msg support needs the 'extract-msg' package") from exc
    import io

    msg = extract_msg.openMsg(io.BytesIO(data))
    try:
        return _msg_to_expanded(msg, depth)
    finally:
        try:
            msg.close()
        except Exception:
            pass


def parse_email_bytes(data: bytes, filename: Optional[str] = None, depth: int = 0) -> ExpandedEmail:
    """Open an attached email whatever its format (.eml MIME or Outlook .msg)."""
    is_msg = (filename or "").lower().endswith(".msg") or data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    return parse_msg(data, depth) if is_msg else parse_eml(data, depth)


def html_to_text(value: str) -> str:
    value = _STYLE_RE.sub(" ", value or "")
    value = _BLOCK_RE.sub("\n", value)
    value = _TAG_RE.sub("", value)
    value = _html.unescape(value).replace("\xa0", " ")
    value = re.sub(r"[ \t]+", " ", value)
    return re.sub(r"\n\s*\n\s*\n+", "\n\n", value).strip()


def _addresses(values) -> List[str]:
    return [addr.lower() for _name, addr in getaddresses([str(v) for v in values if v]) if addr]


def _body_of(message) -> str:
    plain = message.get_body(preferencelist=("plain",))
    if plain is not None:
        try:
            text = plain.get_content()
            if text and text.strip():
                return text.strip()
        except Exception:
            pass
    rich = message.get_body(preferencelist=("html",))
    if rich is not None:
        try:
            return html_to_text(rich.get_content())
        except Exception:
            pass
    return ""


def parse_eml(data: bytes, depth: int = 0) -> ExpandedEmail:
    message = BytesParser(policy=policy.default).parsebytes(data)
    sender_list = getaddresses([str(message.get("From") or "")])
    from_name, from_email = (sender_list[0] if sender_list else ("", ""))
    result = ExpandedEmail(
        subject=(str(message.get("Subject") or "").strip() or None),
        from_name=(from_name or None),
        from_email=(from_email.lower() or None),
        date=(str(message.get("Date") or "").strip() or None),
        to=_addresses(message.get_all("To", [])),
        cc=_addresses(message.get_all("Cc", [])),
        body_text=_body_of(message),
    )
    for part in message.iter_attachments():
        ctype = (part.get_content_type() or "").lower()
        filename = part.get_filename()
        if ctype == "message/rfc822":
            inner = part.get_payload(0) if part.is_multipart() else None
            if inner is not None and depth < MAX_DEPTH:
                try:
                    result.nested.append(parse_eml(inner.as_bytes(policy=policy.default), depth + 1))
                except Exception:
                    pass
            continue
        try:
            payload = part.get_content()
        except Exception:
            continue
        if isinstance(payload, str):
            payload = payload.encode(part.get_content_charset() or "utf-8", errors="replace")
        if not isinstance(payload, (bytes, bytearray)) or not payload:
            continue
        disposition = (part.get_content_disposition() or "").lower()
        if ctype.startswith("image/") and (disposition == "inline" or len(payload) < _MIN_IMAGE_BYTES):
            continue
        if not filename:
            if ctype == "application/pdf":
                filename = "document.pdf"
            else:
                continue
        if is_email_attachment(filename, ctype) and depth < MAX_DEPTH:
            try:
                result.nested.append(parse_email_bytes(bytes(payload), filename, depth + 1))
            except Exception:
                pass
            continue
        result.files.append(EmbeddedFile(filename=filename, content_type=ctype, data=bytes(payload)))
    return result


def flatten(email_obj: ExpandedEmail) -> List[ExpandedEmail]:
    """The message followed by everything attached inside it, depth first."""
    out = [email_obj]
    for inner in email_obj.nested:
        out.extend(flatten(inner))
    return out


def all_files(email_obj: ExpandedEmail) -> List[Tuple[ExpandedEmail, EmbeddedFile]]:
    return [(item, f) for item in flatten(email_obj) for f in item.files]


def render_expanded(email_obj: ExpandedEmail, label: str, max_chars: int = 6000) -> str:
    who = " ".join(x for x in (email_obj.from_name, f"<{email_obj.from_email}>" if email_obj.from_email else None) if x) or "unknown sender"
    head = f"[{label}] From: {who}"
    if email_obj.date:
        head += f" | Date: {email_obj.date}"
    if email_obj.subject:
        head += f" | Subject: {email_obj.subject}"
    if email_obj.to:
        head += f" | To: {', '.join(email_obj.to[:6])}"
    if email_obj.files:
        head += f" | Attachments: {', '.join(f.filename for f in email_obj.files)}"
    body = (email_obj.body_text or "").strip()
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + "\n[… truncated]"
    return head + "\n" + body
