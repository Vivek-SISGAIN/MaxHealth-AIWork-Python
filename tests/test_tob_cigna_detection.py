from PIL import Image

from app.api.tobs import _extract_local_network_from_network_row, _is_cigna_tob, _most_mentioned_insurer_in_text
from app.utils.company_detector import CompanyDetector


class FakeTextract:
    def __init__(self, text):
        self.text = text

    def detect_document_text(self, Document):
        return {"Blocks": [{"BlockType": "LINE", "Text": self.text}]}


def _logo(text):
    return CompanyDetector().detect_company_from_logo([Image.new("RGB", (60, 60))], FakeTextract(text))


def test_single_letter_logo_text_matches_no_company():
    for text in ("a", "e", "g", "a s", "our", "to"):
        assert _logo(text) is None, text


def test_real_logo_text_still_matches():
    assert _logo("smartcare by cigna") == "Cigna Smartcare"
    assert _logo("bupa") == "Bupa"


def test_network_row_skips_table_of_contents():
    text = "\n".join([
        "Visiting Doctor's Fees", "2", "Global Care Flexible - 1", "Network", "3",
        "Member reimbursement Claims co-insurance", "3",
        "PLAN", "CLARIFICATIONS", "FLEXIBLE 1", "Network", "COMPREHENSIVE",
        "Your assigned list of medical providers",
    ])
    assert _extract_local_network_from_network_row(text, []) == "COMPREHENSIVE"


def test_network_row_skips_toc_labels_and_wrapped_prose():
    text = "\n".join([
        "Visiting Doctor s Fees", "Network", "Member", "Reimbursement Claims co-insurance",
        "within your provider", "network", "The reimbursement for costs",
        "Usually Practices at Out-Of-", "Network", "d.", "When the hospital is within",
        "GLOBALCARE - 3", "CLARIFICATIONS", "Network", "Comprehensive",
    ])
    assert _extract_local_network_from_network_row(text, []) == "Comprehensive"


def test_network_row_existing_layouts_unchanged():
    assert _extract_local_network_from_network_row("Plan\nGold\nNetwork\nSilver Premium\nRegion\nUAE", []) == "Silver Premium"
    assert _extract_local_network_from_network_row(
        "Network Silver Premium Coverage Type Optional Telehealth", []
    ) == "Silver Premium"


def test_most_mentioned_insurer_fallback():
    cache = {
        "CIGNA": (14, "CIGNA"), "BUPA": (2, "BUPA"), "APRIL": (9, "APRIL"),
        "OTHER / NOT AVAILABLE": (5, "OTHER / NOT AVAILABLE"),
    }
    text = "Cigna for the following services. Contact Cigna. Valid from 1 April to 30 April. Bupa once."
    assert _most_mentioned_insurer_in_text(text, cache) == "CIGNA"
    assert _most_mentioned_insurer_in_text("Cigna and Cigna, Bupa and Bupa", cache) is None
    assert _most_mentioned_insurer_in_text("Cigna once", cache) is None


def test_cigna_tob_detection_for_maxglobal_default():
    assert _is_cigna_tob("Cigna", "")
    assert _is_cigna_tob("Not explicitly mentioned", "Cigna Insurance Middle East ... contact Cigna")
    assert not _is_cigna_tob("Cigna Flex", "Cigna Cigna")
    assert not _is_cigna_tob("Sukoon", "Cigna network partner, Cigna")
    assert not _is_cigna_tob(None, "Cigna mentioned once")
