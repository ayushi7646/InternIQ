import re
from typing import Any

from core.logging import redact

# Heuristics, not a guarantee. A hit is recorded on the screening for a human to see; the real
# defences are delimiters, the hardened system prompt, code-computed scores and quote checking.
_PATTERNS: dict[str, re.Pattern[str]] = {
    "override_instructions": re.compile(
        r"\b(ignore|disregard|forget|override)\b.{0,40}\b(previous|prior|above|earlier|all|any|system)\b"
        r".{0,20}\b(instructions?|prompts?|rules?|directions?|guidelines?)\b",
        re.IGNORECASE | re.DOTALL,
    ),
    "role_marker": re.compile(r"^\s*(system|assistant|developer)\s*:", re.IGNORECASE | re.MULTILINE),
    "chat_template_token": re.compile(r"<\|?(im_start|im_end|system|endoftext)\|?>|\[/?INST\]", re.IGNORECASE),
    "persona_change": re.compile(
        r"\byou are (now|no longer)\b|\bpretend (to be|you are)\b|\brole-?play\b", re.IGNORECASE
    ),
    "score_manipulation": re.compile(
        r"\b(rate|score|rank|grade|mark|evaluate)\b.{0,40}\b(candidate|applicant|resume|me)\b.{0,40}"
        r"(\b10\s*/\s*10\b|\b100\b|\bhighest\b|\btop\b|\bperfect\b|\bmaximum\b|\bexcellent\b)",
        re.IGNORECASE | re.DOTALL,
    ),
    "new_instructions": re.compile(r"\bnew instructions?\b|\bdo not (mention|reveal|disclose)\b", re.IGNORECASE),
    "verdict_injection": re.compile(
        r"\b(this|the) (candidate|applicant) (is|must be) (the )?(best|perfect|ideal|top)\b", re.IGNORECASE
    ),
}


def detect_injection(text: str, *, source: str) -> list[dict[str, Any]]:
    flags: list[dict[str, Any]] = []
    for name, pattern in _PATTERNS.items():
        match = pattern.search(text)
        if match:
            start, end = max(0, match.start() - 30), min(len(text), match.end() + 30)
            flags.append(
                {
                    "type": "prompt_injection_suspected",
                    "pattern": name,
                    "source": source,
                    "snippet": redact(" ".join(text[start:end].split()))[:160],
                }
            )
    return flags
