"""
Build a broker-portal-compatible census workbook from intake members.

Uses the official MaxHealth \"Premium Calculation Sheet\" template, bundled in app/integrations/assets.
"""
from __future__ import annotations

import io
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional, Sequence, Union

from openpyxl import load_workbook

MemberLike = Union[dict, Any]

TEMPLATE_PATH = Path(__file__).resolve().parent / "assets" / "census_template.xlsx"


def _get(m: MemberLike, *keys: str, default: Any = None) -> Any:
    if isinstance(m, dict):
        for k in keys:
            if m.get(k) not in (None, ""):
                return m.get(k)
        return default
    for k in keys:
        v = getattr(m, k, None)
        if v not in (None, ""):
            return v
    return default


def _norm_gender(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in ("f", "female", "2"):
        return "Female"
    if text in ("m", "male", "1"):
        return "Male"
    return str(value or "Male").strip() or "Male"


def _norm_relation(value: Any) -> str:
    """Template expects Employee / Spouse / Child."""
    text = str(value or "").strip().lower()
    if any(x in text for x in ("spouse", "wife", "husband")):
        return "Spouse"
    if any(x in text for x in ("child", "son", "daughter", "dependent")):
        return "Child"
    return "Employee"


def _norm_dob(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, datetime):
        d = value.date()
    elif isinstance(value, date):
        d = value
    else:
        text = str(value).strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text[:10]):
            d = date.fromisoformat(text[:10])
        else:
            return text
    return d.strftime("%d/%m/%Y")


def _norm_category(value: Any) -> str:
    text = str(value or "").strip().upper()
    if not text:
        return "A"
    m = re.search(r"[A-F]", text)
    if m:
        return m.group(0)
    if text.isdigit():
        idx = max(1, min(int(text), 6))
        return chr(ord("A") + idx - 1)
    return "A"


def _norm_salary(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return "above AED 4,000"
    if "below" in text or text in ("below", "<4000", "under"):
        return "below AED 4,000"
    return "above AED 4,000"


def _norm_marital(value: Any, *, relation: Optional[str] = None) -> str:
    """Portal requires Spouse rows to be Married; otherwise use the declared value."""
    rel = (relation or "").strip().lower()
    if rel == "spouse" or any(x in rel for x in ("wife", "husband")):
        return "Married"
    text = str(value or "").strip().lower()
    if "marri" in text or text in ("m", "2"):
        return "Married"
    return "Single"


def _load_template_bytes() -> bytes:
    if TEMPLATE_PATH.is_file():
        return TEMPLATE_PATH.read_bytes()
    raise FileNotFoundError(f"Census template missing at {TEMPLATE_PATH} (it ships with this backend)")


def build_census_xlsx_bytes(
    members: Sequence[MemberLike],
    *,
    default_emirate: Optional[str] = None,
) -> bytes:
    """Return official-template .xlsx bytes for POST /api/case/upload-census."""
    if not members:
        raise ValueError("Cannot build census: no members")

    wb = load_workbook(io.BytesIO(_load_template_bytes()))
    ws = wb[wb.sheetnames[0]]

    for idx, m in enumerate(members, start=1):
        row = idx + 1  # row 1 = headers
        relation = _norm_relation(_get(m, "relation", "relationName"))
        ws.cell(row, 1, idx)  # No.
        ws.cell(row, 2, str(_get(m, "full_name", "name", default="") or "").strip())
        ws.cell(row, 3, _norm_dob(_get(m, "dob", "dateOfBirth", "date_of_birth")))
        ws.cell(
            row,
            4,
            _norm_marital(_get(m, "marital_status", "maritalStatusName"), relation=relation),
        )
        ws.cell(row, 5, _norm_gender(_get(m, "gender", "genderName")))
        ws.cell(row, 6, relation)
        ws.cell(row, 7, str(_get(m, "nationality", default="") or "").strip())
        ws.cell(
            row,
            8,
            str(_get(m, "emirate", "stateName", default=default_emirate or "Dubai") or "Dubai").strip(),
        )
        ws.cell(row, 9, _norm_salary(_get(m, "salary")))
        ws.cell(row, 10, _norm_category(_get(m, "category", "planLevel", default="A")))

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_census_xlsx_file(
    members: Sequence[MemberLike],
    path: str,
    *,
    default_emirate: Optional[str] = None,
) -> str:
    data = build_census_xlsx_bytes(members, default_emirate=default_emirate)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def _is_generated_census(attachment: Any) -> bool:
    status = str(getattr(attachment, "extraction_status", None) or "").lower()
    return status.startswith("generated")


def _is_uploaded_census(attachment: Any) -> bool:
    from app.agents.models import DocType

    dtype = str(getattr(attachment, "doc_type", None) or "").lower()
    if dtype != str(DocType.CENSUS).lower() and dtype != "census":
        return False
    return not _is_generated_census(attachment)


def ensure_census_attachment_from_members(db: Any, case: Any) -> Optional[Any]:
    """
    When members came as raw email/text (no uploaded census file), build the official
    Premium Calculation Sheet .xlsx and attach it so Documents always has a census.
    Regenerates if members change. Skips when a real uploaded census already exists.
    """
    from app.agents.audit import audit
    from app.agents.models import DocType, IntakeAttachment
    from app.agents.storage import save_bytes

    members = list(getattr(case, "members", None) or [])
    if not members:
        return None

    # Query, not case.attachments: a sheet generated earlier in this session may not be on the loaded relationship yet.
    attachments = db.query(IntakeAttachment).filter(IntakeAttachment.case_id == case.id).all()
    if any(_is_uploaded_census(a) for a in attachments):
        return None

    # Drop prior generated census rows so Documents stays a single current sheet.
    for att in attachments:
        if getattr(att, "doc_type", None) == DocType.CENSUS and _is_generated_census(att):
            db.delete(att)
    db.flush()

    emirate = getattr(case, "emirate", None) or next(
        (getattr(m, "emirate", None) for m in members if getattr(m, "emirate", None)),
        "Dubai",
    )
    content = build_census_xlsx_bytes(members, default_emirate=emirate)
    ref = str(getattr(case, "case_ref", None) or "intake").replace("/", "-")
    filename = f"{ref}-census.xlsx"
    meta = save_bytes(content, filename)
    row = IntakeAttachment(
        case_id=case.id,
        message_id=None,
        filename=filename,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        size_bytes=meta["size_bytes"],
        sha256=meta["sha256"],
        storage_path=meta["storage_path"],
        doc_type=DocType.CENSUS,
        doc_type_confidence=1.0,
        extraction_status=f"generated:{len(members)}"[:30],
    )
    db.add(row)
    db.flush()
    details = dict(getattr(case, "details", None) or {})
    details["synthetic_census"] = {
        "attachment_id": row.id,
        "filename": filename,
        "member_count": len(members),
        "source": "members_raw",
    }
    case.details = details
    audit(
        db,
        "census_generated_from_members",
        "attachment",
        row.id,
        case_id=case.id,
        details={"filename": filename, "members": len(members)},
    )
    return row
