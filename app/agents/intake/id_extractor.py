"""
Passport / Emirates ID / residence visa reading.

Brokers forward scans and phone photos of identity documents. A vision model reads them; everything it returns is
normalised and validated here (pure functions, unit tested) before it is allowed to fill a member's blanks.
Identity documents never overwrite details the broker already gave: disagreements are reported, not applied.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

KINDS = ("passport", "emirates_id", "residence_visa", "other")

_FILENAME_ID_RE = re.compile(
    r"\b(passport|emirates[\s_-]*id|eid|e[\s_-]?id|national[\s_-]*id|residence[\s_-]*(?:visa|permit)|visa|identity|id[\s_-]*card)\b", re.I
)
_EID_NUMBER_RE = re.compile(r"784[\s-]?\d{4}[\s-]?\d{7}[\s-]?\d")
_MRZ_RE = re.compile(r"P[<A-Z][A-Z]{3}[A-Z<]{10,}|[A-Z0-9<]{30,44}")
_TEXT_ID_RE = re.compile(
    r"\bpassport\b.*\b(nationality|surname|given names?|date of birth)\b|"
    r"federal authority for identity|identity card|emirates id|resident identity|united arab emirates.*(?:id|identity)|"
    r"\bP<[A-Z]{3}[A-Z<]{5,}",
    re.I | re.S,
)

_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def filename_suggests_id(filename: str) -> bool:
    return bool(_FILENAME_ID_RE.search((filename or "").replace("_", " ").replace("-", " ")))


def text_suggests_id(text: Optional[str]) -> bool:
    head = (text or "")[:4000]
    return bool(_EID_NUMBER_RE.search(head) or _TEXT_ID_RE.search(head))


def parse_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    match = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$", text)
    if match:
        y, m, d = (int(x) for x in match.groups())
    else:
        match = re.match(r"^(\d{1,2})[-/. ](\d{1,2})[-/. ](\d{4})$", text)  # day first
        if match:
            d, m, y = (int(x) for x in match.groups())
        else:
            match = re.match(r"^(\d{1,2})[-/. ]([A-Za-z]{3,9})[-/. ,]*(\d{4})$", text)
            if not match:
                return None
            d, y = int(match.group(1)), int(match.group(3))
            m = _MONTHS.get(match.group(2)[:3].lower(), 0)
    try:
        return date(y, m, d)
    except ValueError:
        return None


def format_emirates_id(value: Any) -> Optional[str]:
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 15 and digits.startswith("784"):
        return f"{digits[:3]}-{digits[3:7]}-{digits[7:14]}-{digits[14]}"
    return None


def _passport_number(value: Any) -> Optional[str]:
    text = re.sub(r"[^A-Za-z0-9]", "", str(value or "")).upper()
    return text if 6 <= len(text) <= 9 and re.search(r"\d", text) else None


def _gender(value: Any) -> Optional[str]:
    text = str(value or "").strip().lower()
    if text in ("m", "male", "man"):
        return "Male"
    if text in ("f", "female", "woman"):
        return "Female"
    return None


def _name(value: Any) -> Optional[str]:
    text = re.sub(r"\s+", " ", str(value or "")).strip(" ,.-")
    if len(text) < 3 or not re.search(r"[A-Za-z]", text):
        return None
    if text.isupper():
        text = text.title()
    return text


def normalize_identity(raw: Dict[str, Any], today: Optional[date] = None) -> Dict[str, Any]:
    """Clean one vision result. Invalid values become None so they can never be applied."""
    today = today or date.today()
    kind = str(raw.get("kind") or "other").strip().lower().replace(" ", "_")
    if kind not in KINDS:
        kind = "other"
    dob = parse_date(raw.get("dob"))
    if dob and (dob > today or dob.year < 1900):
        dob = None
    expiry = parse_date(raw.get("expiry_date"))
    issue = parse_date(raw.get("issue_date"))
    try:
        confidence = max(0.0, min(1.0, float(raw.get("confidence"))))
    except (TypeError, ValueError):
        confidence = 0.5
    eid = format_emirates_id(raw.get("emirates_id_number") or raw.get("id_number"))
    if kind == "other" and eid:
        kind = "emirates_id"
    return {
        "kind": kind,
        "full_name": _name(raw.get("full_name")),
        "dob": dob.isoformat() if dob else None,
        "gender": _gender(raw.get("gender")),
        "nationality": _name(raw.get("nationality")),
        "emirates_id_number": eid,
        "passport_number": _passport_number(raw.get("passport_number")),
        "issue_date": issue.isoformat() if issue else None,
        "expiry_date": expiry.isoformat() if expiry else None,
        "expired": bool(expiry and expiry < today),
        "confidence": confidence,
        "legible": bool(raw.get("legible", True)),
        "notes": (str(raw.get("notes") or "")[:300] or None),
    }


def identity_is_useful(identity: Dict[str, Any]) -> bool:
    return identity.get("kind") != "other" and bool(
        identity.get("full_name") and (identity.get("dob") or identity.get("emirates_id_number") or identity.get("passport_number"))
    )


def mask(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    return "•" * max(len(value) - 4, 0) + value[-4:]


def _tokens(name: Any) -> frozenset:
    text = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode()
    return frozenset(t for t in re.split(r"[^a-z]+", text.lower()) if len(t) > 1)


def names_match(a: Any, b: Any) -> bool:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return len(small) >= 2 and small <= big


def plan_member_update(member: Dict[str, Any], identity: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any], List[str]]:
    """
    member: {"full_name", "dob" (iso str|None), "gender", "nationality", "extra": dict}
    Returns (column updates for blanks only, extra updates, conflicts to report).
    """
    updates: Dict[str, Any] = {}
    extra: Dict[str, Any] = {}
    conflicts: List[str] = []
    for key in ("dob", "gender", "nationality"):
        found = identity.get(key)
        if not found:
            continue
        current = member.get(key)
        if not current:
            updates[key] = found
        elif key == "nationality":
            from app.agents.intake.member_identity import nationalities_match

            if not nationalities_match(current, found):
                conflicts.append(
                    f"{member.get('full_name') or 'Member'}: nationality is {current} in the request but {found} on the {identity['kind'].replace('_', ' ')}"
                )
        elif str(current).strip().lower() != str(found).strip().lower():
            label = {"dob": "date of birth", "gender": "gender", "nationality": "nationality"}[key]
            conflicts.append(f"{member.get('full_name') or 'Member'}: {label} is {current} in the request but {found} on the {identity['kind'].replace('_', ' ')}")
    for key, extra_key in (("emirates_id_number", "emirates_id"), ("passport_number", "passport_number")):
        if identity.get(key):
            extra[extra_key] = identity[key]
    if identity.get("kind") == "passport" and identity.get("expiry_date"):
        extra["passport_expiry"] = identity["expiry_date"]
    if identity.get("kind") == "emirates_id" and identity.get("expiry_date"):
        extra["emirates_id_expiry"] = identity["expiry_date"]
    if identity.get("kind") == "residence_visa" and identity.get("expiry_date"):
        extra["visa_expiry"] = identity["expiry_date"]
    return updates, extra, conflicts


def fill_maf_from_identity(maf: Dict[str, Any], identities: List[Dict[str, Any]]) -> int:
    """Fill blank date of birth / nationality / gender on a MAF prefill from matching ID documents. Returns fields filled."""
    filled = 0
    mapping = {"personal.dob": "dob", "personal.nationality": "nationality", "personal.gender": "gender"}
    for member in maf.get("members") or []:
        fields = member.setdefault("fields", {})
        name = (fields.get("personal.full_name") or {}).get("value") or " ".join(
            str((fields.get(p) or {}).get("value") or "") for p in ("personal.first_name", "personal.middle_name", "personal.family_name")
        )
        for identity in identities:
            if not identity_is_useful(identity) or not names_match(name, identity.get("full_name")):
                continue
            for path, key in mapping.items():
                if identity.get(key) and (fields.get(path) or {}).get("value") in (None, ""):
                    fields[path] = {"value": identity[key], "confidence": 0.9, "needs_review": False}
                    missing = member.get("missing_required")
                    if isinstance(missing, list) and path in missing:
                        missing.remove(path)
                    filled += 1
    return filled


# --------------------------------------------------------------------------- vision (I/O)

_SYSTEM = (
    "You read identity documents for a UAE health insurance broker: passports, Emirates ID cards (front or back), UAE "
    "residence visas / permits, and similar. Return JSON: {\"kind\": \"passport\"|\"emirates_id\"|\"residence_visa\"|\"other\", "
    "\"full_name\": str|null, \"dob\": \"YYYY-MM-DD\"|null, \"gender\": \"Male\"|\"Female\"|null, \"nationality\": str|null, "
    "\"emirates_id_number\": \"784-YYYY-NNNNNNN-C\"|null, \"passport_number\": str|null, \"issue_date\": \"YYYY-MM-DD\"|null, "
    "\"expiry_date\": \"YYYY-MM-DD\"|null, \"confidence\": 0-1, \"legible\": true|false, \"notes\": short text|null}. "
    "Read the printed text exactly (for passports prefer the visual zone and cross-check the machine-readable lines at the "
    "bottom); dates on UAE documents are day/month/year. If the image is not an identity document, kind is \"other\" and "
    "every other field is null. Never guess a value you cannot read: use null and lower the confidence."
)


def render_images(path: str, max_pages: int = 2, max_side: int = 1800) -> List[bytes]:
    """PNG bytes for an image file or the first pages of a PDF, downscaled for the vision model."""
    import io

    from PIL import Image

    lower = path.lower()
    images: List[Image.Image] = []
    if lower.endswith(".pdf"):
        import fitz  # PyMuPDF

        with fitz.open(path) as doc:
            for index in range(min(len(doc), max_pages)):
                pix = doc[index].get_pixmap(dpi=170)
                images.append(Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB"))
    else:
        images.append(Image.open(path).convert("RGB"))
    out: List[bytes] = []
    for image in images:
        image.thumbnail((max_side, max_side))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        out.append(buffer.getvalue())
    return out


def extract_identity(path: str, filename: str = "") -> Dict[str, Any]:
    from app.agents.llm import complete_vision_json

    images = render_images(path)
    if not images:
        raise ValueError("no readable pages")
    raw = complete_vision_json(_SYSTEM, f"Filename: {filename or path}\nRead this document.", images)
    return normalize_identity(raw)
