"""
Census (member list) extraction into the fixed member schema used by IntakeEnvelope.MemberInput.

Spreadsheets with recognisable headers are read deterministically. Anything else (PDF, scan,
spreadsheet without clear headers, member list typed in the email body) goes through the LLM.
"""
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from app.agents.intake.envelope import MemberInput

# first/last name are matched before full name so a bare "name" synonym cannot claim them.
# Synonyms of 4 characters or fewer ("name", "dob", "sex", "plan") must match the header exactly.
COLUMN_SYNONYMS: Dict[str, List[str]] = {
    "first_name": ["first name", "given name"],
    "last_name": ["last name", "surname", "family name"],
    "full_name": ["full name", "member name", "insured name", "employee name", "beneficiary name", "name of member", "name"],
    "dob": ["date of birth", "dob", "d.o.b", "birth date", "birthdate"],
    "gender": ["gender", "sex"],
    "title": ["title", "salutation", "prefix", "honorific"],
    "relation": ["relationship", "relation", "member type", "dependent type", "dependency"],
    "nationality": ["nationality", "country"],
    "emirate": ["emirate", "visa issued emirate", "emirate of visa", "visa emirate", "work location", "location"],
    "category": ["category", "class", "plan"],
}

_GENDER_MAP = {"m": "Male", "male": "Male", "f": "Female", "female": "Female"}

# When Gender column is blank, infer from Title / salutation (common on renewal censuses).
_TITLE_GENDER_MAP = {
    "mr": "Male",
    "mister": "Male",
    "sir": "Male",
    "mrs": "Female",
    "miss": "Female",
    "ms": "Female",
    "madam": "Female",
    "madame": "Female",
    "lady": "Female",
}


def _norm_header(value: Any) -> str:
    return re.sub(r"[^a-z.]+", " ", str(value or "").lower()).strip()


def parse_dob(value: Any) -> Optional[date]:
    """Dates as typed by brokers: dd/mm/yyyy (UAE default), ISO, '12-Jan-1985', Excel serials."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text.lower() in ("nan", "nat", "none", "-", "n/a"):
        return None
    if re.fullmatch(r"\d{5}(\.0+)?", text):
        serial = int(float(text))
        if 1 < serial < 80000:
            return date(1899, 12, 30) + timedelta(days=serial)
    text = re.sub(r"\s+00:00:00$", "", text)
    for fmt in (
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%d.%m.%Y",
        "%Y-%m-%d",
        "%d/%m/%y",
        "%d-%b-%Y",
        "%d %b %Y",
        "%d-%B-%Y",
        "%d %B %Y",
        "%b %d, %Y",
        "%Y/%m/%d",
    ):
        try:
            parsed = datetime.strptime(text, fmt).date()
            if parsed.year > date.today().year:
                parsed = parsed.replace(year=parsed.year - 100)
            return parsed
        except ValueError:
            continue
    return None


def normalize_gender(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in ("nan", "none", "-", "n/a"):
        return None
    mapped = _GENDER_MAP.get(text.lower())
    if mapped:
        return mapped
    # Title accidentally put in gender cell (e.g. "Miss")
    from_title = gender_from_title(text)
    if from_title:
        return from_title
    return text or None


def gender_from_title(value: Any) -> Optional[str]:
    """Map Miss/Mrs/Ms → Female, Mr → Male. Returns None when unknown."""
    if value is None:
        return None
    raw = str(value).strip().lower().rstrip(".")
    if not raw:
        return None
    # "Miss Georgina…" or bare "Miss"
    token = re.split(r"[\s,]+", raw, maxsplit=1)[0].rstrip(".")
    return _TITLE_GENDER_MAP.get(token)


def resolve_gender(*, gender: Any = None, title: Any = None) -> Optional[str]:
    """Prefer explicit gender; if missing, infer from title (Miss → Female, etc.)."""
    explicit = normalize_gender(gender)
    if explicit in ("Male", "Female"):
        return explicit
    inferred = gender_from_title(title)
    if inferred:
        return inferred
    return explicit


def _match_columns(header_row: List[Any]) -> Dict[str, int]:
    headers = [_norm_header(h) for h in header_row]
    mapping: Dict[str, int] = {}
    for field, synonyms in COLUMN_SYNONYMS.items():
        for synonym in synonyms:
            for idx, header in enumerate(headers):
                if idx in mapping.values():
                    continue
                if header == synonym or (len(synonym) > 4 and synonym in header):
                    mapping[field] = idx
                    break
            if field in mapping:
                break
    return mapping


def _find_header(rows: List[List[Any]]) -> Optional[Tuple[int, Dict[str, int]]]:
    for idx, row in enumerate(rows[:25]):
        mapping = _match_columns(row)
        has_name = "full_name" in mapping or "first_name" in mapping
        if has_name and "dob" in mapping:
            return idx, mapping
    return None


def members_from_rows(rows: List[List[Any]]) -> Optional[List[MemberInput]]:
    """Deterministic read when a header row with name + date of birth is found; None otherwise."""
    found = _find_header(rows)
    if not found:
        return None
    header_idx, mapping = found

    def cell(row: List[Any], field: str) -> Any:
        idx = mapping.get(field)
        if idx is None or idx >= len(row):
            return None
        value = row[idx]
        if value is None or str(value).strip().lower() in ("", "nan", "none"):
            return None
        return value

    members: List[MemberInput] = []
    for row in rows[header_idx + 1 :]:
        name = cell(row, "full_name")
        if not name and ("first_name" in mapping or "last_name" in mapping):
            name = " ".join(str(p).strip() for p in (cell(row, "first_name"), cell(row, "last_name")) if p)
        raw_dob = cell(row, "dob")
        if not name and not raw_dob:
            continue
        dob = parse_dob(raw_dob)
        title = str(cell(row, "title")).strip() if cell(row, "title") else None
        gender = resolve_gender(gender=cell(row, "gender"), title=title)
        extra: Dict[str, Any] = {}
        if raw_dob is not None and dob is None:
            extra["raw_dob"] = str(raw_dob)
        if title:
            extra["title"] = title
        if gender and not normalize_gender(cell(row, "gender")) and title:
            extra["gender_from_title"] = True
        members.append(
            MemberInput(
                full_name=str(name).strip() if name else None,
                dob=dob,
                gender=gender,
                relation=str(cell(row, "relation")).strip() if cell(row, "relation") else None,
                nationality=str(cell(row, "nationality")).strip() if cell(row, "nationality") else None,
                emirate=str(cell(row, "emirate")).strip() if cell(row, "emirate") else None,
                category=str(cell(row, "category")).strip() if cell(row, "category") else None,
                confidence=0.95 if (name and dob) else 0.6,
                extra=extra,
            )
        )
    return members


def _spreadsheet_rows(path: str) -> List[List[List[Any]]]:
    """Read all sheets as row matrices. Returns [] on failure (never raises)."""
    import pandas as pd

    lower = path.lower()
    frames = None
    try:
        if lower.endswith(".csv"):
            last_err: Optional[Exception] = None
            for kwargs in (
                {"header": None, "dtype": object, "encoding": "utf-8"},
                {"header": None, "dtype": object, "encoding": "latin-1"},
                {"header": None, "dtype": object, "encoding": "utf-8", "sep": ";"},
                {"header": None, "dtype": object, "encoding": "utf-8", "sep": "\t"},
            ):
                try:
                    frames = {"csv": pd.read_csv(path, **kwargs)}
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
            if frames is None and last_err:
                print(f"DEBUG: census csv read failed for {path}: {last_err}")
                return []
        else:
            frames = pd.read_excel(path, sheet_name=None, header=None, dtype=object)
    except Exception as exc:
        print(f"DEBUG: census spreadsheet read failed for {path}: {exc}")
        return []

    sheets: List[List[List[Any]]] = []
    for frame in (frames or {}).values():
        try:
            frame = frame.dropna(how="all")
            sheets.append(
                [[None if (isinstance(v, float) and v != v) else v for v in row] for row in frame.values.tolist()]
            )
        except Exception as exc:
            print(f"DEBUG: census sheet normalize failed: {exc}")
    return sheets


def extract_members_with_llm(text: str, source_hint: str = "document") -> List[MemberInput]:
    from app.agents.llm import complete_json, truncate

    if not (text or "").strip():
        return []
    try:
        system = (
            "Extract every person to be insured from this "
            f"{source_hint} sent to a UAE health insurance broker. Return JSON: "
            "{\"members\": [{\"full_name\": str|null, \"dob\": \"YYYY-MM-DD\"|null, \"gender\": \"Male\"|\"Female\"|null, "
            "\"title\": str|null, \"relation\": str|null (Principal/Spouse/Child/...), \"nationality\": str|null, "
            "\"emirate\": str|null, \"category\": str|null, \"confidence\": number 0-1}]}. "
            "Dates written as dd/mm/yyyy are day-first. Never invent a value: use null when it is not in the text. "
            "If gender is not written but title is Miss/Mrs/Ms, set gender Female; if Mr, set Male. "
            "Return {\"members\": []} when there is no member list."
        )
        data = complete_json(system, truncate(text, 20000))
    except Exception as exc:
        print(f"DEBUG: census LLM extract failed: {exc}")
        return []
    members: List[MemberInput] = []
    for item in data.get("members") or []:
        if not isinstance(item, dict):
            continue
        if not item.get("full_name") and not item.get("dob"):
            continue
        title = (item.get("title") or "").strip() or None
        gender = resolve_gender(gender=item.get("gender"), title=title)
        extra: Dict[str, Any] = {}
        if title:
            extra["title"] = title
        members.append(
            MemberInput(
                full_name=(item.get("full_name") or "").strip() or None,
                dob=parse_dob(item.get("dob")),
                gender=gender,
                relation=item.get("relation"),
                nationality=item.get("nationality"),
                emirate=item.get("emirate"),
                category=item.get("category"),
                confidence=float(item.get("confidence") or 0.7),
                extra=extra,
            )
        )
    return members


def extract_census(path: str, text: Optional[str] = None) -> Dict[str, Any]:
    """
    Extract members from census-like files of any common type.

    Never raises. Order: spreadsheet headers → LLM on spreadsheet/OCR/Word text → empty.
    """
    from pathlib import Path as _Path

    from app.services.document_intelligence.text import SPREADSHEET_EXTS, extract_text

    try:
        lower = path.lower()
        ext = _Path(path).suffix.lower()

        if ext in SPREADSHEET_EXTS or lower.endswith((".xlsx", ".xls", ".csv", ".xlsm")):
            best: Optional[List[MemberInput]] = None
            for rows in _spreadsheet_rows(path):
                try:
                    members = members_from_rows(rows)
                except Exception as exc:
                    print(f"DEBUG: members_from_rows failed: {exc}")
                    members = None
                if members and (best is None or len(members) > len(best)):
                    best = members
            if best:
                return {"members": best, "method": "spreadsheet_headers"}

        if text is None:
            text = extract_text(path)
        text = text or ""
        if not text.strip():
            return {"members": [], "method": "empty"}
        members = extract_members_with_llm(text, "census / member list document")
        return {"members": members, "method": "llm" if members else "llm_empty"}
    except Exception as exc:
        print(f"DEBUG: extract_census failed for {path}: {exc}")
        return {"members": [], "method": f"error:{type(exc).__name__}"}
