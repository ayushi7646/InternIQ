from dataclasses import dataclass

from screening.text import split_sections

# Lower number = more important to keep when a resume is too long for the context budget.
SECTION_PRIORITY = {
    "header": 0,
    "skills": 1,
    "experience": 2,
    "projects": 3,
    "education": 4,
    "certifications": 5,
    "summary": 6,
    "achievements": 7,
    "other": 8,
}


@dataclass(frozen=True)
class BudgetResult:
    text: str
    truncated: bool
    dropped_sections: list[str]


def estimate_tokens(text: str, chars_per_token: float) -> int:
    """Conservative local estimate. Exact counts come back in each response's usage metadata;
    calling the count-tokens API before every request would double the number of calls."""
    return int(len(text) / chars_per_token) + 1


def fit_to_budget(text: str, max_tokens: int, chars_per_token: float) -> BudgetResult:
    """Drop the lowest-priority sections until the resume fits, keeping document order.
    If the essential sections alone are still too long, hard-truncate the end."""
    if estimate_tokens(text, chars_per_token) <= max_tokens:
        return BudgetResult(text=text, truncated=False, dropped_sections=[])
    sections = split_sections(text)
    keep = list(range(len(sections)))
    dropped: list[str] = []
    for idx in sorted(keep, key=lambda i: SECTION_PRIORITY.get(sections[i][0], 9), reverse=True):
        if estimate_tokens("\n".join(sections[i][1] for i in keep), chars_per_token) <= max_tokens:
            break
        if SECTION_PRIORITY.get(sections[idx][0], 9) <= SECTION_PRIORITY["projects"]:
            break  # never drop header/skills/experience/projects wholesale
        keep.remove(idx)
        dropped.append(sections[idx][0])
    result = "\n".join(sections[i][1] for i in keep)
    max_chars = int(max_tokens * chars_per_token)
    if len(result) > max_chars:
        result = result[:max_chars]
    return BudgetResult(text=result, truncated=True, dropped_sections=dropped)
