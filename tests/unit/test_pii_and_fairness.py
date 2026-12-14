import json

from core.logging import redact
from screening.extract import extract_text
from screening.pii import strip_pii
from tests.conftest import DATA, load_pdf


def test_strips_contact_details_and_demographics() -> None:
    text = ("Priya Sharma\npriya.s@example.com | +91 98765 43210 | linkedin.com/in/priya-s\n"
            "Gender: Female\nDate of Birth: 01/02/2003\nAddress: 12 Lake Road\nExperience\n"
            "Priya built dashboards in Power BI.")
    out = strip_pii(text)
    assert out.name == "Priya Sharma"
    assert out.email == "priya.s@example.com"
    for leaked in ("Priya", "Sharma", "@", "98765", "linkedin", "Female", "2003", "Lake Road"):
        assert leaked not in out.text
    assert "built dashboards in Power BI" in out.text


def test_name_guess_skips_non_name_first_line() -> None:
    assert strip_pii("Curriculum Vitae 2026\nExperience").name is None


def test_all_caps_name_is_detected() -> None:
    out = strip_pii("ARJUN MALHOTRA\nArjun led the team")
    assert out.name == "Arjun Malhotra"
    assert "Arjun" not in out.text


def test_name_swap_variants_produce_identical_scoring_input() -> None:
    """Fairness by construction: four renders of one resume differing only in name/email must
    produce byte-identical text after stripping, so the LLM sees exactly the same prompt."""
    files = json.loads((DATA / "labels.json").read_text())["fairness"]["files"]
    stripped = {strip_pii(extract_text(load_pdf(f)).text).text for f in files}
    assert len(files) == 4
    assert len(stripped) == 1


def test_log_redaction() -> None:
    assert redact("mail a.b@example.com or call +91 98765 43210") == "mail [EMAIL] or call [PHONE]"
    assert redact("CGPA 8.7, 2026") == "CGPA 8.7, 2026"
    # Dates and date ranges must survive: they are not phone numbers.
    for text in ("2026-12-09T18:46:22Z", "Jan 2025 - Jun 2025", "2025-2026", "1.2M rows, 98765 users"):
        assert redact(text) == text
    assert redact("(022) 2345 6789") == "[PHONE]"
