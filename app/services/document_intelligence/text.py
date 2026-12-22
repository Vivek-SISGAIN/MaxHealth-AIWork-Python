"""
Plain-text extraction for any intake attachment.

Supported (best-effort, never raises):
  PDF, images (png/jpg/jpeg/tif/tiff/webp/bmp), Excel/CSV, Word (.docx/.doc),
  plain text / eml, and unknown types via lightweight fallbacks.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

SPREADSHEET_EXTS = (".xlsx", ".xls", ".csv", ".xlsm", ".xlsb")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp", ".gif")
WORD_EXTS = (".docx", ".doc")


def _textract():
    from app.utils.aws_textract import TextractParser

    parser = TextractParser()
    if not getattr(parser, "client", None):
        raise RuntimeError("AWS Textract is not configured; cannot read scanned documents")
    return parser


def _safe_read_spreadsheet(path: str) -> str:
    import pandas as pd

    ext = Path(path).suffix.lower()
    parts = []
    try:
        if ext == ".csv":
            # Try common encodings / separators.
            last_err: Optional[Exception] = None
            for kwargs in (
                {"header": None, "dtype": str, "encoding": "utf-8"},
                {"header": None, "dtype": str, "encoding": "latin-1"},
                {"header": None, "dtype": str, "encoding": "utf-8", "sep": ";"},
                {"header": None, "dtype": str, "encoding": "utf-8", "sep": "\t"},
            ):
                try:
                    frames = {"csv": pd.read_csv(path, **kwargs)}
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
                    frames = None
            if frames is None:
                raise last_err or RuntimeError("csv read failed")
        else:
            frames = pd.read_excel(path, sheet_name=None, header=None, dtype=str)
    except Exception as exc:
        print(f"DEBUG: spreadsheet text read failed for {path}: {exc}")
        return ""

    for name, frame in frames.items():
        parts.append(f"--- Sheet {name} ---")
        try:
            parts.append(frame.fillna("").astype(str).to_csv(index=False, header=False))
        except Exception:
            parts.append(str(frame.fillna("")))
    return "\n".join(parts)


def _safe_read_docx(path: str) -> str:
    import docx

    document = docx.Document(path)
    parts = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text.strip() for cell in row.cells))
    return "\n".join(parts)


def _safe_read_doc_legacy(path: str) -> str:
    """Best-effort for old .doc — try textract/antiword-style libs if present."""
    try:
        import textract  # type: ignore

        raw = textract.process(path)
        return raw.decode("utf-8", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    except Exception:
        pass
    # Last resort: strip printable runs from binary (often yields partial body text).
    try:
        data = Path(path).read_bytes()
        chars = []
        run = []
        for b in data:
            if 32 <= b < 127 or b in (9, 10, 13):
                run.append(chr(b))
            else:
                if len(run) >= 4:
                    chars.append("".join(run))
                run = []
        if len(run) >= 4:
            chars.append("".join(run))
        return "\n".join(chars)
    except Exception as exc:
        print(f"DEBUG: legacy .doc read failed for {path}: {exc}")
        return ""


def extract_text(path: str, max_chars: int = 60000) -> str:
    """
    Extract plain text from any common attachment type.

    Never raises — returns "" when nothing readable so intake can continue.
    """
    text = ""
    try:
        ext = Path(path).suffix.lower()
        if ext == ".pdf":
            try:
                from app.utils.pdf_parser import PDFParser

                text = PDFParser().analyze_document(path).get("raw_text", "") or ""
            except Exception as exc:
                print(f"DEBUG: PDF text extract failed for {path}: {exc}")
                text = ""
            if len(text.strip()) < 50:
                try:
                    result = _textract()._analyze_pdf_as_images(path, fast_mode=True)
                    text = result.get("raw_text", "") or text
                except Exception as exc:
                    print(f"DEBUG: PDF OCR fallback failed for {path}: {exc}")
        elif ext in IMAGE_EXTS:
            try:
                text = _textract().analyze_document(path).get("raw_text", "") or ""
            except Exception as exc:
                print(f"DEBUG: image OCR failed for {path}: {exc}")
                text = ""
        elif ext in SPREADSHEET_EXTS:
            text = _safe_read_spreadsheet(path)
        elif ext == ".docx":
            try:
                text = _safe_read_docx(path)
            except Exception as exc:
                print(f"DEBUG: docx read failed for {path}: {exc}")
                text = ""
        elif ext == ".doc":
            text = _safe_read_doc_legacy(path)
        elif ext in (".txt", ".eml", ".md", ".rtf", ".html", ".htm"):
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    text = fh.read()
            except Exception as exc:
                print(f"DEBUG: text file read failed for {path}: {exc}")
                text = ""
        else:
            # Unknown extension: try as text, then OCR if it looks like an image magic, else empty.
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    sample = fh.read(max_chars)
                if sample and sum(1 for c in sample if c.isprintable() or c.isspace()) / max(len(sample), 1) > 0.85:
                    text = sample
            except Exception:
                text = ""
            if not text.strip():
                try:
                    text = _textract().analyze_document(path).get("raw_text", "") or ""
                except Exception as exc:
                    print(f"DEBUG: unknown-type OCR failed for {path}: {exc}")
                    text = ""
    except Exception as exc:
        print(f"DEBUG: extract_text unexpected failure for {path}: {exc}")
        text = ""

    return (text or "")[:max_chars]
