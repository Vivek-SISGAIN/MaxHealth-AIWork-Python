"""File storage for intake attachments (shared folder between the API and the worker)."""
import hashlib
import os
import re
from datetime import datetime, timezone

from app.config import settings


def safe_filename(name: str) -> str:
    name = os.path.basename(name or "attachment")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return (name or "attachment")[:150]


def save_bytes(content: bytes, filename: str) -> dict:
    """Store the file under AGENT_STORAGE_DIR/YYYY/MM and return its metadata (incl. sha256)."""
    digest = hashlib.sha256(content).hexdigest()
    now = datetime.now(timezone.utc)
    folder = os.path.join(settings.AGENT_STORAGE_DIR, f"{now:%Y}", f"{now:%m}")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{digest[:16]}_{safe_filename(filename)}")
    if not os.path.exists(path):
        with open(path, "wb") as fh:
            fh.write(content)
    return {"filename": filename, "sha256": digest, "storage_path": path, "size_bytes": len(content)}
