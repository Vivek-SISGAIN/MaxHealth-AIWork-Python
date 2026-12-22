"""
Turn whatever file a broker gives Max into the format the Broker Portal (.NET) accepts.

What the .NET CaseController checks (and stores):
  * upload-tob / upload-tobs / upload-other-tobs / upload-claim-report / upload-claim-run-off:
    PDF only (".pdf" extension), saved under tempfiles by file name. The returned names go on the case as
    tobFileNames / otherTobFileNames (comma-separated) and the TOB is read from that PDF later.
  * upload-census / reupload-census: exactly one ".xlsx" laid out as the portal's census template
    (No., Name, DOB, Marital status, Gender, Relation, Nationality, Emirate, Salary, Category). Any other
    layout is rejected with "This is not a valid census file. Please download the template and use it."

So: images / Word / Excel / text TOBs are rendered to PDF; censuses in any layout (another Excel layout,
CSV, PDF, scan) are read into members and written into the official template.
"""
from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any, List, Optional

from app.integrations.portal_errors import PortalActionError

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif"}
SHEET_EXTS = {".xlsx", ".xlsm", ".xls", ".csv"}
TEXT_EXTS = {".txt", ".html", ".htm", ".md"}

# Portal endpoints and the one format each accepts.
PDF_ONLY_ENDPOINTS = ("/api/case/upload-tob", "/api/case/upload-tobs", "/api/case/upload-other-tobs",
                      "/api/case/upload-claim-report", "/api/case/upload-claim-run-off")
CENSUS_ENDPOINTS = ("/api/case/upload-census", "/api/case/reupload-census")


class PortalFileError(PortalActionError):
    pass


def _out_path(src: Path, suffix: str) -> Path:
    out = src.with_name(f"{src.stem}{suffix}")
    return out if out != src else src.with_name(f"{src.stem}-converted{suffix}")


# ------------------------------------------------------------------------------------------ PDF
def _html_to_pdf(body_html: str, out: Path, *, landscape: bool = False) -> None:
    import fitz  # PyMuPDF

    css = (
        "body{font-family:sans-serif;font-size:9pt;line-height:1.3}"
        "h1,h2,h3{font-size:11pt;margin:6pt 0 3pt}"
        "table{border-collapse:collapse;width:100%;margin-bottom:8pt}"
        "td,th{border:0.5pt solid #999;padding:2pt 3pt;vertical-align:top;font-size:8pt}"
        "th{background:#eee;font-weight:bold}"
    )
    story = fitz.Story(html=f"<html><body>{body_html}</body></html>", user_css=css)
    page = fitz.paper_rect("a4-l" if landscape else "a4")
    where = page + (28, 28, -28, -28)
    writer = fitz.DocumentWriter(str(out))
    more = 1
    pages = 0
    while more and pages < 400:
        dev = writer.begin_page(page)
        more, _ = story.place(where)
        story.draw(dev)
        writer.end_page()
        pages += 1
    writer.close()


def _cell(v: Any) -> str:
    if v is None or (isinstance(v, float) and v != v):
        return ""
    if hasattr(v, "strftime"):
        return v.strftime("%d/%m/%Y")
    return html.escape(str(v))


def _sheet_html(path: Path) -> tuple[str, bool]:
    import pandas as pd

    if path.suffix.lower() == ".csv":
        frames = {"Sheet": pd.read_csv(path, header=None, dtype=object)}
    else:
        try:
            frames = pd.read_excel(path, sheet_name=None, header=None, dtype=object)
        except ImportError as exc:  # .xls needs xlrd
            raise PortalFileError(
                f"I can't open the old Excel format of {path.name}. Please save it as .xlsx or PDF and send it again."
            ) from exc
    parts: List[str] = []
    widest = 0
    for name, frame in frames.items():
        frame = frame.dropna(how="all").dropna(axis=1, how="all")
        if frame.empty:
            continue
        widest = max(widest, frame.shape[1])
        rows = "".join("<tr>" + "".join(f"<td>{_cell(v)}</td>" for v in row) + "</tr>" for row in frame.values.tolist())
        if len(frames) > 1:
            parts.append(f"<h2>{html.escape(str(name))}</h2>")
        parts.append(f"<table>{rows}</table>")
    if not parts:
        raise PortalFileError(f"{path.name} is empty, so there is no TOB to upload.")
    return "".join(parts), widest > 6


def _docx_html(path: Path) -> str:
    import docx  # python-docx

    doc = docx.Document(str(path))
    out: List[str] = []
    body = doc.element.body
    for child in body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            text = "".join(t.text or "" for t in child.iter() if t.tag.endswith("}t"))
            if text.strip():
                out.append(f"<p>{html.escape(text)}</p>")
        elif tag == "tbl":
            rows = []
            for tr in child.iter():
                if not tr.tag.endswith("}tr"):
                    continue
                cells = []
                for tc in tr.iterchildren():
                    if tc.tag.endswith("}tc"):
                        cells.append(html.escape(" ".join(
                            "".join(t.text or "" for t in p.iter() if t.tag.endswith("}t"))
                            for p in tc.iter() if p.tag.endswith("}p")
                        ).strip()))
                rows.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
            out.append(f"<table>{''.join(rows)}</table>")
    if not out:
        raise PortalFileError(f"{path.name} has no text, so there is no TOB to upload.")
    return "".join(out)


def ensure_pdf(path: str) -> str:
    """Path of a PDF version of `path` (the same path when it already is a PDF)."""
    src = Path(path)
    ext = src.suffix.lower()
    if ext == ".pdf":
        return str(src)
    out = _out_path(src, ".pdf")
    try:
        if ext in IMAGE_EXTS:
            import fitz

            with fitz.open(str(src)) as img:
                pdf_bytes = img.convert_to_pdf()
            with fitz.open("pdf", pdf_bytes) as doc:
                doc.save(str(out))
        elif ext in SHEET_EXTS:
            body, wide = _sheet_html(src)
            _html_to_pdf(body, out, landscape=wide)
        elif ext == ".docx":
            _html_to_pdf(_docx_html(src), out)
        elif ext in TEXT_EXTS:
            raw = src.read_text(encoding="utf-8", errors="ignore")
            body = raw if ext in (".html", ".htm") else "".join(f"<p>{html.escape(line)}</p>" for line in raw.splitlines())
            _html_to_pdf(body, out)
        else:
            raise PortalFileError(
                f"The Broker Portal only takes TOBs as PDF and I can't convert a {ext or 'file without extension'} "
                f"({src.name}). Please send it as PDF, Word, Excel or an image."
            )
    except PortalFileError:
        raise
    except Exception as exc:
        raise PortalFileError(f"I couldn't turn {src.name} into a PDF for the portal ({exc}). Please send it as PDF.") from exc
    return str(out)


# ------------------------------------------------------------------------------------------ census
def _norm(v: Any) -> str:
    return re.sub(r"[^a-z]", "", str(v or "").lower())


def is_template_census(path: str) -> bool:
    """True when the .xlsx already has the portal template's header row."""
    from openpyxl import load_workbook

    from app.integrations.census_xlsx import _load_template_bytes

    import io

    try:
        tpl = load_workbook(io.BytesIO(_load_template_bytes()), read_only=True)
        want = [_norm(c) for c in next(tpl[tpl.sheetnames[0]].iter_rows(max_row=1, values_only=True)) if c]
        wb = load_workbook(path, read_only=True, data_only=True)
        ws = wb[wb.sheetnames[0]]
        for row in ws.iter_rows(max_row=5, values_only=True):
            got = [_norm(c) for c in row if c not in (None, "")]
            if got:
                hits = sum(1 for w in want if w in got)
                return bool(want) and hits >= max(1, int(len(want) * 0.8))
    except Exception:
        return False
    return False


def ensure_census_xlsx(path: str, *, default_emirate: Optional[str] = None) -> str:
    """Path of the census in the portal's .xlsx template (the same path when it already is one)."""
    src = Path(path)
    if src.suffix.lower() == ".xlsx" and is_template_census(str(src)):
        return str(src)
    from app.integrations.census_xlsx import build_census_xlsx_file
    from app.services.document_intelligence.census_extractor import extract_census

    found = extract_census(str(src))
    members = found.get("members") or []
    if not members:
        raise PortalFileError(
            f"I couldn't read any members from {src.name}, so I can't build the portal's census sheet. "
            "Please send the census with each person's name, date of birth, gender and relation."
        )
    out = _out_path(src, "-census.xlsx")
    build_census_xlsx_file(members, str(out), default_emirate=default_emirate)
    return str(out)


def convert_for_endpoint(endpoint_path: str, paths: List[str]) -> List[str]:
    """Convert each file to what this portal endpoint accepts (unchanged for other endpoints)."""
    p = (endpoint_path or "").lower().split("?")[0]
    if p in PDF_ONLY_ENDPOINTS:
        return [ensure_pdf(x) for x in paths]
    if p in CENSUS_ENDPOINTS:
        return [ensure_census_xlsx(x) for x in paths]
    return list(paths)
