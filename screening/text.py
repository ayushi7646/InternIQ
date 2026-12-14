import re
import unicodedata

_SPACES = re.compile("[ \t\u00a0\u2000-\u200b\u202f\u205f\u3000]+")
_MANY_NEWLINES = re.compile(r"\n{3,}")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-"})
_ANY_WS = re.compile(r"\s+")

SECTION_KEYWORDS: dict[str, tuple[str, ...]] = {
    "summary": ("summary", "objective", "profile", "about me", "professional summary"),
    "experience": ("experience", "work experience", "employment", "internships", "internship",
                   "professional experience", "work history"),
    "projects": ("projects", "project", "academic projects", "personal projects", "key projects"),
    "skills": ("skills", "technical skills", "core skills", "skills & tools", "tech stack", "technologies"),
    "education": ("education", "academics", "academic background", "qualifications"),
    "certifications": ("certifications", "certificates", "courses", "certification"),
    "achievements": ("achievements", "awards", "honors", "honours", "accomplishments"),
    "other": ("hobbies", "interests", "extracurricular", "activities", "languages", "publications",
              "positions of responsibility", "volunteering", "declaration", "personal details"),
}
_HEADING_LOOKUP = {kw: section for section, kws in SECTION_KEYWORDS.items() for kw in kws}


def normalize_text(text: str) -> str:
    """Canonical form stored for every resume: NFKC (splits ligatures), no control chars,
    single spaces, at most one blank line between blocks."""
    text = unicodedata.normalize("NFKC", text).translate(_QUOTES)
    text = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    lines = [_SPACES.sub(" ", line).strip() for line in text.split("\n")]
    return _MANY_NEWLINES.sub("\n\n", "\n".join(lines)).strip()


def normalize_for_match(text: str) -> str:
    """Looser form used only for evidence verification: whitespace collapsed, casefolded."""
    return _ANY_WS.sub(" ", normalize_text(text)).casefold().strip()


def heading_section(line: str) -> str | None:
    """Return the section a line introduces, if it looks like a resume heading."""
    cleaned = line.strip().strip(":").strip("-").strip().lower()
    if not cleaned or len(cleaned) > 40:
        return None
    return _HEADING_LOOKUP.get(cleaned)


def split_sections(text: str) -> list[tuple[str, str]]:
    """Split resume text into (section, body) blocks in document order.
    Text before the first heading is the 'header' section."""
    sections: list[tuple[str, list[str]]] = [("header", [])]
    for line in text.split("\n"):
        section = heading_section(line)
        if section is not None:
            sections.append((section, [line]))
        else:
            sections[-1][1].append(line)
    return [(name, "\n".join(lines)) for name, lines in sections if "\n".join(lines).strip()]
