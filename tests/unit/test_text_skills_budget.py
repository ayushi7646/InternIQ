import pytest

from screening.budget import fit_to_budget
from screening.skills import canonical_skill, skill_mentioned
from screening.text import normalize_text, split_sections


@pytest.mark.parametrize(("raw", "canon"), [
    ("sklearn", "scikit-learn"), ("JS", "JavaScript"), ("Postgres", "PostgreSQL"), ("k8s", "Kubernetes"),
    ("  machine   learning ", "Machine Learning"), ("Rust", "Rust"),
])
def test_canonical_skill(raw: str, canon: str) -> None:
    assert canonical_skill(raw) == canon


def test_skill_mentioned_uses_word_boundaries_and_aliases() -> None:
    assert skill_mentioned("CI/CD", "pipelines in GitHub Actions")
    assert skill_mentioned("C++", "wrote C++ services")
    assert not skill_mentioned("Java", "JavaScript developer")
    assert not skill_mentioned("SQL", "used MySQLWorkbench daily")
    # two-letter aliases are too ambiguous in free text ("ML" inside "HTML" etc.)
    assert not skill_mentioned("Machine Learning", "built HTML pages")


def test_normalize_text_handles_ligatures_spacing_and_quotes() -> None:
    raw = "E\ufb03cient\u00a0  model\r\n\n\n\n\u201cquoted\u201d \u2013 done\x07"
    assert normalize_text(raw) == 'Efficient model\n\n"quoted" - done'


def test_split_sections_detects_headings() -> None:
    text = "Name\nSKILLS\nPython\nExperience:\nIntern at X\nHobbies\nChess"
    assert [n for n, _ in split_sections(text)] == ["header", "skills", "experience", "other"]


def test_budget_noop_when_it_fits() -> None:
    result = fit_to_budget("short resume", max_tokens=100, chars_per_token=4)
    assert not result.truncated


def test_budget_drops_low_priority_sections_first() -> None:
    text = "\n".join(["Name", "Experience", "x" * 400, "Hobbies", "y" * 800, "Summary", "z" * 400])
    result = fit_to_budget(text, max_tokens=150, chars_per_token=4)  # ~208 tokens after dropping hobbies
    assert result.truncated
    assert result.dropped_sections == ["other", "summary"]
    assert "x" * 400 in result.text
    assert "y" not in result.text


def test_budget_hard_truncates_when_essentials_too_long() -> None:
    text = "Experience\n" + "x" * 5000
    result = fit_to_budget(text, max_tokens=100, chars_per_token=4)
    assert result.truncated
    assert len(result.text) == 400
