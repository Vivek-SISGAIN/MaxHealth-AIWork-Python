"""
Understand a forwarded / replied email thread (plain text, no I/O).

Brokers are the only people who write to the agent. They often forward the whole conversation they had with
their client (and sometimes insurers) with a short note on top. This module splits such a body into:

  * the broker's own note (the top of the email — the instruction to us), and
  * the individual messages of the chain below it, each with sender / date / subject when the headers are there.

It understands Outlook ("From: / Sent: / To: / Subject:"), Gmail ("---------- Forwarded message ---------"),
Apple Mail ("Begin forwarded message:"), "On <date>, <name> <email> wrote:" replies and a few German / French
header labels. Anything it cannot split is simply left as the broker's note, so nothing is ever lost.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

_FWD_SUBJECT = re.compile(r"^\s*(?:(?:re|aw|sv|antw)\s*:\s*)*(?:fw|fwd|wg|tr|rv)\s*:", re.I)
_FORWARD_MARKER = re.compile(r"forwarded message|begin forwarded message|forwarded by\b", re.I)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
_ANGLE_EMAIL_RE = re.compile(r"<\s*([^<>\s@]+@[^<>\s]+)\s*>")

# Header labels (lower-case) that can appear in a forwarded header block
_HEADER_KEYS = {
    "from", "sent", "date", "to", "cc", "bcc", "subject", "reply-to", "importance", "attachments",
    "von", "gesendet", "an", "betreff", "cci",
    "de", "envoyé", "envoye", "à", "objet",
}
_FROM_KEYS = ("from", "von", "de")
_DATE_KEYS = ("sent", "date", "gesendet", "envoyé", "envoye")
_OTHER_KEYS = ("subject", "to", "betreff", "objet", "an")
_FIELD_RE = re.compile(r"^\*?\s*([A-Za-zÀ-ÿ\-]{2,12})\s*:\*?\s*(.*)$")

_BANNER_RE = re.compile(
    r"^\s*(?:"
    r"[_=\-]{5,}"  # ________ or ------ lines
    r"|-{2,}\s*(?:original message|forwarded message|forwarded by.*|message d'origine|ursprüngliche nachricht)\s*-{2,}"
    r"|begin forwarded message:?"
    r")\s*$",
    re.I,
)
_WROTE_RE = re.compile(r"^\s*>*\s*(?:on|am|le)\s.{4,250}?(?:wrote|schrieb|a écrit)\s*:\s*$", re.I)
_DISCLAIMER_RE = re.compile(
    r"^\s*(?:disclaimer\b|confidentiality notice|this (?:e-?mail|message)(?: and any attachments)? "
    r"(?:is|are|may be|contains) (?:confidential|intended|privileged)|caution:\s*this (?:e-?mail|message)|"
    r"the information contained in this (?:e-?mail|message))",
    re.I,
)


@dataclass
class ThreadMessage:
    index: int
    from_name: Optional[str] = None
    from_email: Optional[str] = None
    date: Optional[str] = None
    subject: Optional[str] = None
    to: List[str] = field(default_factory=list)
    cc: List[str] = field(default_factory=list)
    text: str = ""


@dataclass
class ParsedThread:
    is_forward: bool
    broker_note: str
    messages: List[ThreadMessage]
    participants: List[str]

    @property
    def has_history(self) -> bool:
        return bool(self.messages)


# --------------------------------------------------------------------------- helpers


def _norm(line: str) -> str:
    return re.sub(r"^[\s>]+", "", line).rstrip()


def _emails(value: Optional[str]) -> List[str]:
    return [m.group(0).lower() for m in _EMAIL_RE.finditer(value or "")]


def _split_address(value: str) -> Tuple[Optional[str], Optional[str]]:
    value = (value or "").strip()
    angle = _ANGLE_EMAIL_RE.search(value)
    if angle:
        name = value[: angle.start()].strip(' "\'')
        return (name or None), angle.group(1).lower()
    found = _EMAIL_RE.search(value)
    if found:
        name = (value[: found.start()] + value[found.end():]).strip(' "\'<>()')
        return (name or None), found.group(0).lower()
    return (value.strip(' "\'') or None), None


def _parse_header_block(lines: List[str], start: int) -> Optional[Tuple[dict, int]]:
    """Read From:/Sent:/To:/Subject: lines from `start`. Returns (fields, index of first body line)."""
    fields: dict = {}
    last: Optional[str] = None
    i = start
    while i < len(lines) and i - start < 16:
        raw = lines[i]
        normalised = _norm(raw)
        if not normalised.strip():
            break
        match = _FIELD_RE.match(normalised)
        if match and match.group(1).lower() in _HEADER_KEYS:
            last = match.group(1).lower()
            fields[last] = match.group(2).strip()
        elif raw[:1] in (" ", "\t") and last:  # wrapped To:/Cc: list
            fields[last] = (fields[last] + " " + normalised.strip()).strip()
        else:
            break
        i += 1
    if not any(k in fields for k in _FROM_KEYS):
        return None
    if not (any(k in fields for k in _DATE_KEYS) and any(k in fields for k in _OTHER_KEYS)):
        return None
    if i < len(lines) and not _norm(lines[i]).strip():
        i += 1
    return fields, i


def _banner_start(lines: List[str], header_line: int) -> int:
    """Include a separator / '-----Original Message-----' line directly above a header block."""
    cut = header_line
    steps = 0
    j = header_line - 1
    while j >= 0 and steps < 4:
        stripped = lines[j].strip()
        if not stripped:
            j -= 1
            steps += 1
            continue
        if _BANNER_RE.match(lines[j]):
            cut = j
            j -= 1
            steps += 1
            continue
        break
    return cut


def _wrote_boundary(lines: List[str], i: int) -> Optional[Tuple[int, str]]:
    """'On Mon, 1 Dec 2026 at 10:00, Name <a@b.com> wrote:' (possibly wrapped over two lines)."""
    line = lines[i]
    if _WROTE_RE.match(line):
        return 1, line
    if re.match(r"^\s*>*\s*(?:on|am|le)\s", line, re.I) and i + 1 < len(lines):
        joined = line.strip() + " " + lines[i + 1].strip()
        if _WROTE_RE.match(joined):
            return 2, joined
    return None


def _clean(text: str) -> str:
    lines = [re.sub(r"^\s*>+ ?", "", ln) for ln in (text or "").split("\n")]
    out: List[str] = []
    for ln in lines:
        if _DISCLAIMER_RE.match(ln) and sum(len(x) for x in out) > 40:
            break
        out.append(ln.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


# --------------------------------------------------------------------------- public API


def parse_thread(text: Optional[str], subject: Optional[str] = None) -> ParsedThread:
    body = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = body.split("\n")

    # (cut_index, body_start_index, header_fields | None, wrote_text | None)
    boundaries: List[Tuple[int, int, Optional[dict], Optional[str]]] = []
    i = 0
    while i < len(lines):
        match = _FIELD_RE.match(_norm(lines[i]))
        if match and match.group(1).lower() in _FROM_KEYS:
            parsed = _parse_header_block(lines, i)
            if parsed:
                fields, body_start = parsed
                boundaries.append((_banner_start(lines, i), body_start, fields, None))
                i = body_start
                continue
        wrote = _wrote_boundary(lines, i)
        if wrote:
            consumed, joined = wrote
            boundaries.append((i, i + consumed, None, joined))
            i += consumed
            continue
        i += 1

    if not boundaries:
        note = _clean(body)
        is_fwd = bool(_FWD_SUBJECT.match(subject or "")) or bool(_FORWARD_MARKER.search(body))
        return ParsedThread(is_forward=is_fwd, broker_note=note, messages=[], participants=[])

    note = _clean("\n".join(lines[: boundaries[0][0]]))
    messages: List[ThreadMessage] = []
    participants: List[str] = []

    def remember(*values: Optional[str]) -> None:
        for value in values:
            for addr in _emails(value):
                if addr not in participants:
                    participants.append(addr)

    for n, (cut, body_start, fields, wrote_text) in enumerate(boundaries):
        end = boundaries[n + 1][0] if n + 1 < len(boundaries) else len(lines)
        segment = _clean("\n".join(lines[body_start:end]))
        message = ThreadMessage(index=n + 1, text=segment)
        if fields is not None:
            from_value = next((fields[k] for k in _FROM_KEYS if k in fields), "")
            message.from_name, message.from_email = _split_address(from_value)
            message.date = next((fields[k] for k in _DATE_KEYS if k in fields), None)
            message.subject = next((fields[k] for k in ("subject", "betreff", "objet") if k in fields), None)
            to_value = next((fields[k] for k in ("to", "an") if k in fields), "")
            cc_value = fields.get("cc", "")
            message.to = _emails(to_value)
            message.cc = _emails(cc_value)
            remember(from_value, to_value, cc_value)
        elif wrote_text:
            angle = _ANGLE_EMAIL_RE.search(wrote_text)
            plain = _EMAIL_RE.search(wrote_text)
            message.from_email = (angle.group(1) if angle else (plain.group(0) if plain else "")).lower() or None
            name_part = re.sub(r"^\s*>*\s*(?:on|am|le)\s", "", wrote_text, flags=re.I)
            name_part = re.sub(r"\s*(?:wrote|schrieb|a écrit)\s*:\s*$", "", name_part, flags=re.I)
            if angle:
                name_part = name_part[: name_part.rfind("<")] if "<" in name_part else name_part
                name_part = name_part.split(",")[-1].split(" at ")[-1].strip(' "\'')
                message.from_name = re.sub(r"^\d{1,2}:\d{2}\s*(?:am|pm)?\s*", "", name_part, flags=re.I).strip() or None
            message.date = None
            remember(wrote_text)
        messages.append(message)

    explicit_forward = bool(_FWD_SUBJECT.match(subject or "")) or bool(_FORWARD_MARKER.search(body))
    # Thread dropped in with no words of our own is a forward even when the subject prefix was edited away.
    is_forward = explicit_forward or (not note and bool(messages))
    return ParsedThread(is_forward=is_forward, broker_note=note, messages=messages, participants=participants)


def _truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n[… truncated]"


def render_thread(parsed: ParsedThread, max_chars: int = 24000) -> str:
    """Compact, labelled text for the LLM: the broker's own note first, then each message of the chain."""
    parts: List[str] = []
    if parsed.broker_note:
        parts.append("THE BROKER'S OWN MESSAGE (top of the email — this is what the broker is asking us):\n" + _truncate(parsed.broker_note, 4000))
    else:
        parts.append("THE BROKER'S OWN MESSAGE: (none — the thread was forwarded without a note)")
    if parsed.messages:
        used = sum(len(p) for p in parts)
        per_message = max(1500, (max_chars - used) // max(len(parsed.messages), 1))
        total = len(parsed.messages)
        parts.append(f"FORWARDED / QUOTED THREAD — {total} message(s), newest first as they appear in the email:")
        for message in parsed.messages:
            who = " ".join(x for x in (message.from_name, f"<{message.from_email}>" if message.from_email else None) if x) or "unknown sender"
            head = f"[Message {message.index} of {total}] From: {who}"
            if message.date:
                head += f" | Date: {message.date}"
            if message.subject:
                head += f" | Subject: {message.subject}"
            if message.to:
                head += f" | To: {', '.join(message.to[:6])}"
            parts.append(head + "\n" + _truncate(message.text, per_message))
    return "\n\n".join(parts)
