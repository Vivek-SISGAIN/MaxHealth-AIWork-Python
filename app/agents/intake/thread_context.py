"""
Turn a broker's forwarded conversation into one understandable package on the envelope:

  * `latest_text`  → only the broker's own note (that is the instruction; the chain below is evidence)
  * `thread_text`  → the whole chain (inline forwards, quoted replies and attached .eml files) for the LLM
  * `attachments`  → the broker's files plus every document found inside attached emails

Runs once per envelope, before classification. Safe on ordinary emails (it changes nothing for them).
"""
from __future__ import annotations

import os
from typing import Callable, Dict, List, Optional

from app.agents.intake.email_expand import flatten, is_email_attachment, parse_email_bytes, render_expanded
from app.agents.intake.envelope import AttachmentInput, IntakeEnvelope
from app.agents.intake.thread_parser import parse_thread, render_thread

NO_NOTE = (
    "(The broker forwarded an email thread without writing any instruction. Nothing is being asked beyond "
    "setting up / updating the case from the forwarded conversation.)"
)


def expand_forwarded(envelope: IntakeEnvelope, save: Callable[[bytes, str], Dict], max_chars: int = 30000) -> None:
    if envelope.channel != "email" or envelope.thread_text is not None:
        return

    parsed = parse_thread(envelope.body_text, envelope.subject)
    attached = [a for a in envelope.attachments if is_email_attachment(a.filename, a.content_type)]

    kept: List[AttachmentInput] = [a for a in envelope.attachments if a not in attached]
    seen = {a.sha256 for a in kept}
    blocks: List[str] = []
    participants: List[str] = list(parsed.participants)
    count = len(parsed.messages)

    for n, item in enumerate(attached, 1):
        try:
            with open(item.storage_path, "rb") as fh:
                opened = parse_email_bytes(fh.read(), item.filename)
        except Exception as exc:
            print(f"DEBUG: could not open attached email {item.filename}: {exc}")
            kept.append(item)  # keep it as a plain document rather than losing it
            continue
        for k, mail in enumerate(flatten(opened)):
            label = f"Attached email {n}" if k == 0 else f"Attached email {n}, inner message {k}"
            blocks.append(render_expanded(mail, label))
            count += 1
            for addr in [mail.from_email, *mail.to, *mail.cc]:
                if addr and addr not in participants:
                    participants.append(addr)
            for f in mail.files:
                meta = save(f.data, f.filename)
                if meta["sha256"] in seen:
                    continue
                seen.add(meta["sha256"])
                kept.append(
                    AttachmentInput(
                        content_type=f.content_type,
                        origin=f"{label}" + (f": {mail.subject}" if mail.subject else ""),
                        **meta,
                    )
                )

    has_thread = bool(parsed.messages) or bool(blocks)
    envelope.attachments = kept
    if not has_thread:
        envelope.thread_text = ""
        envelope.is_forward = parsed.is_forward
        return

    note = parsed.broker_note if parsed.messages or blocks else ""
    rendered = render_thread(parsed, max_chars=max_chars // 2) if parsed.messages else (
        "THE BROKER'S OWN MESSAGE (top of the email — this is what the broker is asking us):\n" + (note or "(none)")
    )
    if blocks:
        rendered += "\n\nEMAILS ATTACHED TO THE BROKER'S EMAIL:\n\n" + "\n\n".join(blocks)
    envelope.thread_text = rendered[:max_chars]
    envelope.is_forward = True
    envelope.thread_message_count = count
    envelope.thread_participants = participants
    envelope.latest_text = note.strip() or NO_NOTE


def origin_note(attachments: List[AttachmentInput]) -> Optional[str]:
    parts = [f"{a.filename} ({a.origin})" for a in attachments if a.origin]
    return "; ".join(parts) or None


def is_container_file(filename: str) -> bool:
    """Files that carry an email thread rather than being a document themselves."""
    return os.path.basename(filename or "").lower().endswith((".eml", ".msg"))
