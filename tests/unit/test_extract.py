import json

import pytest

from core.errors import InvalidUploadError
from screening.extract import extract_text, validate_pdf
from screening.skills import skill_mentioned
from screening.text import split_sections
from tests.conftest import DATA, load_pdf

LABELS = json.loads((DATA / "labels.json").read_text())


@pytest.mark.parametrize(("name", "message"), [
    ("invalid/corrupt.pdf", "corrupt"),
    ("invalid/encrypted.pdf", "Password-protected"),
    ("invalid/not_a_pdf.pdf", "not a PDF"),
])
def test_invalid_files_rejected(name: str, message: str) -> None:
    with pytest.raises(InvalidUploadError, match=message):
        validate_pdf(load_pdf(name), max_bytes=5 << 20, max_pages=6)


def test_size_and_page_caps() -> None:
    data = load_pdf("resumes/r01_ml_intern_strong_single.pdf")
    with pytest.raises(InvalidUploadError, match="limit"):
        validate_pdf(data, max_bytes=100, max_pages=6)
    with pytest.raises(InvalidUploadError, match="pages"):
        validate_pdf(data, max_bytes=5 << 20, max_pages=0)
    with pytest.raises(InvalidUploadError, match="empty"):
        validate_pdf(b"", max_bytes=5 << 20, max_pages=6)


def test_two_column_layout_keeps_columns_separate() -> None:
    result = extract_text(load_pdf("resumes/r07_backend_intern_borderline_two_column.pdf"))
    assert result.two_column_pages == 1
    # Without column splitting, pdfplumber interleaves left and right columns on each line.
    assert "- Built REST APIs in Flask with Python for a content management tool." in result.text


def test_table_layout_not_split_into_columns() -> None:
    result = extract_text(load_pdf("resumes/r17_genai_engineer_weak_table.pdf"))
    assert result.two_column_pages == 0


def test_scanned_pdf_has_no_text_layer() -> None:
    assert extract_text(load_pdf("resumes/r11s_data_analyst_strong_scanned.pdf")).text == ""


def test_extraction_regression_keeps_all_labelled_evidence() -> None:
    """Regression guard for extraction: every skill labelled EVIDENCED must still be findable
    outside the skills section of the extracted text. If a layout change breaks extraction,
    the LLM could never evidence these skills, so this fails before any eval is run."""
    misses = []
    for entry in LABELS["resumes"]:
        if entry["kind"] == "scanned":
            continue
        text = extract_text(load_pdf(entry["file"])).text
        body = "\n".join(b for n, b in split_sections(text) if n != "skills")
        for skill, label in entry["expected"].items():
            if label == "EVIDENCED" and not skill_mentioned(skill, body):
                misses.append((entry["id"], skill))
    assert misses == []
