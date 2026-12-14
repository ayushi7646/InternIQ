import re
from dataclasses import dataclass

from core.logging import mask_phones

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_URL = re.compile(r"(?:https?://|www\.)\S+|\b(?:linkedin|github|gitlab|twitter|x)\.com/\S+", re.IGNORECASE)
_SENSITIVE_LINE = re.compile(
    r"^\s*(gender|sex|d\.?o\.?b\.?|date of birth|age|marital status|nationality|religion|caste|"
    r"address|father'?s name|mother'?s name|blood group)\s*[:\-]",
    re.IGNORECASE,
)
_NAME_TOKEN = re.compile(r"^[A-Z][A-Za-z'\-.]*$")
CANDIDATE_TOKEN = "[CANDIDATE]"  # noqa: S105 - placeholder, not a secret


@dataclass(frozen=True)
class StrippedResume:
    text: str
    name: str | None
    email: str | None


def _guess_name(text: str) -> str | None:
    """Resumes almost always open with the candidate's name on its own line."""
    for line in text.split("\n")[:3]:
        line = line.strip()
        if not line:
            continue
        tokens = line.split()
        if 2 <= len(tokens) <= 4 and all(_NAME_TOKEN.match(t) for t in tokens) and len(line) <= 50:
            return line.title() if line.isupper() else line
        return None
    return None


def strip_pii(text: str) -> StrippedResume:
    """Remove identity signals before scoring so the LLM can't use them.

    Name, email, phone, profile URLs and demographic lines (gender, DOB, address...) are
    removed. The name and email are returned separately so they can be shown to recruiters.
    """
    name = _guess_name(text)
    email_match = _EMAIL.search(text)
    lines = [line for line in text.split("\n") if not _SENSITIVE_LINE.match(line)]
    out = "\n".join(lines)
    out = _URL.sub("[URL]", out)
    out = _EMAIL.sub("[EMAIL]", out)
    out = mask_phones(out)
    if name:
        out = re.sub(re.escape(name), CANDIDATE_TOKEN, out, flags=re.IGNORECASE)
        for token in name.split():
            if len(token.strip(".")) >= 3:
                out = re.sub(rf"\b{re.escape(token)}\b", CANDIDATE_TOKEN, out, flags=re.IGNORECASE)
    return StrippedResume(text=out, name=name, email=email_match.group(0) if email_match else None)
