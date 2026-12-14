"""Test doubles for the LLM provider. These never stand in for evaluation numbers: they only
exercise the plumbing (validation, retries, verification, queue) deterministically."""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from pydantic import BaseModel

from llm.base import Content, LLMResponse, PdfDocument, TransientLLMError
from screening.schemas import InterviewQuestions, ParsedResume, Rubric, Transcription
from screening.skills import skill_mentioned
from screening.text import split_sections


def _resume_block(prompt: str) -> str:
    match = re.search(r"<resume>\n(.*)\n</resume>", prompt, re.DOTALL)
    return match.group(1) if match else ""


def _job_skills(prompt: str, heading: str) -> list[str]:
    match = re.search(rf"{heading}:\n((?:- .*\n)+)", prompt)
    if not match:
        return []
    return [line[2:].strip() for line in match.group(1).strip().split("\n") if line[2:].strip() != "(none)"]


def rule_based_rubric(prompt: str) -> dict:
    """A deterministic stand-in for the model: EVIDENCED if a non-skills-section line names the
    skill (that line is the quote), CLAIMED_ONLY if only the skills list names it."""
    resume = _resume_block(prompt)
    body_lines = [ln for name, body in split_sections(resume) if name != "skills" for ln in body.split("\n")]

    def assess(skill: str) -> dict:
        for line in body_lines:
            if line.strip() and skill_mentioned(skill, line):
                return {"skill": skill, "status": "EVIDENCED", "evidence": line.strip()}
        if skill_mentioned(skill, resume):
            return {"skill": skill, "status": "CLAIMED_ONLY", "evidence": None}
        return {"skill": skill, "status": "MISSING", "evidence": None}

    must = [assess(s) for s in _job_skills(prompt, "Must-have skills")]
    evidenced = sum(1 for m in must if m["status"] == "EVIDENCED")
    rating = min(4, evidenced)
    return {
        "must_have": must,
        "nice_to_have": [assess(s) for s in _job_skills(prompt, "Nice-to-have skills")],
        "experience_relevance": {"rating": rating, "justification": "rule-based test double"},
        "project_relevance": {"rating": rating, "justification": "rule-based test double"},
        "education_fit": {"rating": 2, "justification": "rule-based test double"},
        "risks": [],
    }


def default_responder(schema: type[BaseModel], contents: list[Content]) -> str:
    prompt = "\n".join(c for c in contents if isinstance(c, str))
    if schema is ParsedResume:
        return json.dumps({"education": [], "experience": [], "projects": [], "skills": [], "certifications": []})
    if schema is Rubric:
        return json.dumps(rule_based_rubric(prompt))
    if schema is InterviewQuestions:
        return json.dumps({"questions": [
            {"question": f"Walk me through question number {i} about your main project.", "targets": "depth",
             "rationale": "test double"} for i in range(5)]})
    if schema is Transcription:
        return json.dumps({"text": "[transcribed by fake provider]"})
    raise AssertionError(f"unexpected schema {schema}")


@dataclass
class FakeProvider:
    """Records every call. `script` items are consumed first: a str is returned as the raw
    output, an Exception is raised. After the script runs out, `responder` answers."""

    script: list[str | Exception] = field(default_factory=list)
    responder: Callable[[type[BaseModel], list[Content]], str] = default_responder
    calls: list[tuple[str, list[Content]]] = field(default_factory=list)

    async def generate(self, *, system: str, contents: list[Content], schema: type[BaseModel]) -> LLMResponse:
        self.calls.append((schema.__name__, list(contents)))
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception):
                raise item
            text = item
        else:
            text = self.responder(schema, contents)
        return LLMResponse(text=text, model="fake-model", input_tokens=100, output_tokens=50)

    def prompts_text(self) -> str:
        return "\n".join(c for _, contents in self.calls for c in contents if isinstance(c, str))

    def sent_pdf(self) -> bool:
        return any(isinstance(c, PdfDocument) for _, contents in self.calls for c in contents)


class AlwaysDown:
    def __init__(self) -> None:
        self.calls = 0

    async def generate(self, *, system: str, contents: list[Content], schema: type[BaseModel]) -> LLMResponse:
        self.calls += 1
        raise TransientLLMError("HTTP 503")
