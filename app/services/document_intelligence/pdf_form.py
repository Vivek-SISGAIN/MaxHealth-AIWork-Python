"""
AcroForm (fillable PDF) helpers.

Checkbox export values on Word/LibreOffice PDFs are often meaningless shared names
("Yes", "No", "NoYoYes"). The per-widget appearance state ``/AS`` is the reliable
signal: anything other than ``/Off`` means that widget is checked.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional


def _widget_as(doc, xref: int) -> Optional[str]:
    try:
        raw = doc.xref_object(xref)
    except Exception:
        return None
    match = re.search(r"/AS\s*/([^\s/>]+)", raw or "")
    return match.group(1) if match else None


_BALLOT_RE = re.compile(r"[\u2610\u2611\u2612\u25a1\u25a0☐☑☒□■]")


def _label_to_right(page, rect, max_width: float = 180.0) -> str:
    """Visible label text immediately to the right of a checkbox widget (one option only)."""
    import fitz

    strip = fitz.Rect(rect.x1, rect.y0 - 5, rect.x1 + max_width, rect.y1 + 5)
    text = (page.get_text("text", clip=strip) or "").strip()
    # Printed ☐ often sits on/near the widget; drop leading ballots, then stop at the next one
    # so "☐ Female" → "Female" and "New ☐ Renew" → "New".
    text = _BALLOT_RE.sub("|", text)
    parts = [p.strip() for p in text.split("|") if p.strip()]
    text = parts[0] if parts else ""
    text = re.sub(r"\s+", " ", text).strip(" \t:-")
    return text


def _is_checked(as_name: Optional[str]) -> bool:
    if not as_name:
        return False
    return as_name != "Off"


def read_pdf_form(path: str) -> Dict[str, Any]:
    """
    Return structured AcroForm data for a PDF.

    {
      "has_form": bool,
      "text_fields": [{"name", "value", "page", "rect", "label_above"}],
      "checkboxes": [{"name", "export_value", "as", "checked", "label", "page", "rect"}],
      "checked_labels": [str, ...]  # human labels of checked boxes
    }
    """
    path = str(path)
    if Path(path).suffix.lower() != ".pdf":
        return {"has_form": False, "text_fields": [], "checkboxes": [], "checked_labels": []}

    try:
        import fitz
    except ImportError:
        return {"has_form": False, "text_fields": [], "checkboxes": [], "checked_labels": []}

    try:
        doc = fitz.open(path)
    except Exception:
        return {"has_form": False, "text_fields": [], "checkboxes": [], "checked_labels": []}

    text_fields: List[Dict[str, Any]] = []
    checkboxes: List[Dict[str, Any]] = []

    try:
        for page in doc:
            for widget in page.widgets() or []:
                rect = [round(v, 2) for v in widget.rect]
                # 7 = text, 2 = checkbox (PyMuPDF field_type constants)
                if widget.field_type == 7:
                    value = (widget.field_value or "").strip()
                    if not value:
                        continue
                    # Label in the left column of typical KYC two-column layout
                    import fitz as _fitz

                    left = _fitz.Rect(0, widget.rect.y0 - 2, widget.rect.x0 - 4, widget.rect.y1 + 2)
                    label = re.sub(r"\s+", " ", (page.get_text("text", clip=left) or "").strip())
                    text_fields.append(
                        {
                            "name": widget.field_name,
                            "value": value,
                            "page": page.number,
                            "rect": rect,
                            "label": label or None,
                        }
                    )
                elif widget.field_type == 2:
                    as_name = _widget_as(doc, widget.xref)
                    checked = _is_checked(as_name)
                    label = _label_to_right(page, widget.rect)
                    checkboxes.append(
                        {
                            "name": widget.field_name,
                            "export_value": widget.field_value,
                            "as": as_name,
                            "checked": checked,
                            "label": label or None,
                            "page": page.number,
                            "rect": rect,
                        }
                    )
    finally:
        doc.close()

    checked_labels = [c["label"] for c in checkboxes if c["checked"] and c.get("label")]
    return {
        "has_form": bool(text_fields or checkboxes),
        "text_fields": text_fields,
        "checkboxes": checkboxes,
        "checked_labels": checked_labels,
    }


def checked_option(checkboxes: List[Dict[str, Any]], options: List[str]) -> Optional[str]:
    """
    Among checked widgets, return the best-matching option label.
    Prefers exact label match, then longest option that is a prefix/whole of the label.
    """
    normalized = [(opt, opt.lower()) for opt in options]
    best: Optional[str] = None
    best_score = -1
    for box in checkboxes:
        if not box.get("checked"):
            continue
        label = (box.get("label") or "").strip().lower()
        if not label:
            continue
        for opt, low in normalized:
            if label == low:
                score = 1000 + len(low)
            elif label.startswith(low):
                score = 500 + len(low)
            elif low.startswith(label) and len(label) >= 4 and len(label) >= len(low) * 0.6:
                # Allow short abbreviations only when lengths are close ("Renew" ≈ "Renewal")
                score = 400 + len(low)
            elif re.search(rf"(^|[^a-z0-9]){re.escape(low)}([^a-z0-9]|$)", label):
                score = 300 + len(low)
            else:
                continue
            if score > best_score:
                best = opt
                best_score = score
    return best
