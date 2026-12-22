"""
Multi-category TOB regressions: each category must be read from its own section.

Run inside the API container:
    docker compose run --rm --no-deps -v ./tests:/app/tests maxhealth-ai sh -c "pip install -q pytest && python -m pytest tests/test_tob_category_sections.py -q"
"""
from pathlib import Path

import pytest

from app.api.tobs import (
    FIRST_PAGE_OCR_MARKER,
    _extract_category_section_from_tob_text,
    _pick_cigna_plan_number,
)

CIGNA_SC_PDF = Path(__file__).parent / "fixtures" / "tob" / "CIGNA_SC.pdf"
FILLER = "Network Cigna Healthcare. Benefit wording that repeats on every page. " * 20


def _cat(n: int, plan: int) -> str:
    return f"(CAT {n}) - Smart Care - DOH No. 5481{n}\nPlan\nSmartCare by\nCigna - plan {plan}\nClarifications\n{FILLER}\n"


def _page_one_ocr() -> str:
    return f"\n\n{FIRST_PAGE_OCR_MARKER}\n(CAT 1) - Smart Care - DOH No. 54811\nPlan\nSmartCare by\nCigna - plan 1\nInside the UAE\n"


def test_sections_stop_at_the_next_numbered_category():
    text = _cat(1, 1) + _cat(2, 1) + _cat(3, 2)
    a = _extract_category_section_from_tob_text(text, "A")
    b = _extract_category_section_from_tob_text(text, "B")
    assert "CAT 2" not in a and "CAT 3" not in a
    assert b.startswith("CAT 2") and "CAT 1" not in b and "CAT 3" not in b


def test_first_page_ocr_stays_with_the_category_it_names():
    text = _cat(1, 1) + _cat(2, 1) + _cat(3, 2) + _page_one_ocr()
    a = _extract_category_section_from_tob_text(text, "A")
    c = _extract_category_section_from_tob_text(text, "C")
    assert FIRST_PAGE_OCR_MARKER in a
    assert FIRST_PAGE_OCR_MARKER not in c and "plan 1" not in c.lower()
    assert _pick_cigna_plan_number(c) == 2


def test_first_page_ocr_without_a_category_heading_is_kept():
    text = _cat(1, 1) + _cat(2, 3) + f"\n\n{FIRST_PAGE_OCR_MARKER}\nNetwork Cigna Open 3\n"
    assert FIRST_PAGE_OCR_MARKER in _extract_category_section_from_tob_text(text, "B")


def test_plan_pick_uses_the_most_mentioned_plan_not_the_lowest_number():
    assert _pick_cigna_plan_number("SmartCare by Cigna - plan 2 ... Cigna plan 2 ... see also plan 1") == 2
    assert _pick_cigna_plan_number("Cigna - plan 3 then Cigna - plan 1") == 3  # tie -> earliest
    assert _pick_cigna_plan_number("SmartCare Plan 2\nCigna – plan 2") == 2
    assert _pick_cigna_plan_number("no plan named here") is None


@pytest.mark.skipif(not CIGNA_SC_PDF.exists(), reason="Cigna SmartCare fixture missing")
def test_cigna_smartcare_three_category_tob():
    """CAT 1 and CAT 2 are SmartCare plan 1, CAT 3 is plan 2 (Cigna Open 1, 1, 2 -> Neuron CN, CN, GN+)."""
    import fitz

    from app.services.network_engine_service import NetworkEngineService

    with fitz.open(CIGNA_SC_PDF) as doc:
        text = "\n\n".join(page.get_text() for page in doc)
    text += _page_one_ocr()  # what the extractor appends when the network row is only in an image

    plans = {cat: _pick_cigna_plan_number(_extract_category_section_from_tob_text(text, cat)) for cat in "ABC"}
    assert plans == {"A": 1, "B": 1, "C": 2}

    engine = NetworkEngineService()
    tiers = {cat: engine.get_mapped_tier("Cigna SmartCare", f"Cigna Open {n}", "NEURON") for cat, n in plans.items()}
    assert "CN" in tiers["A"] and "CN" in tiers["B"] and "GN+" in tiers["C"]
