import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from core.config import Settings
from core.logging import get_logger
from llm.base import PdfDocument, StructuredOutputError
from llm.structured import CallRecord, StructuredLLM
from screening.budget import estimate_tokens, fit_to_budget
from screening.extract import extract_text
from screening.injection import detect_injection
from screening.pii import strip_pii
from screening.prompts import (
    SYSTEM_PROMPT,
    JobSpec,
    parse_prompt,
    questions_prompt,
    rubric_prompt,
    transcription_prompt,
)
from screening.schemas import InterviewQuestions, ParsedResume, Rubric, SkillStatus, Transcription
from screening.scoring import compute_score
from screening.text import normalize_text
from screening.verify import verify_rubric

log = get_logger(__name__)


class UnreadableResumeError(Exception):
    """Permanent: no text could be obtained from the resume."""


@dataclass
class ScreeningOutcome:
    needs_review: bool = False
    review_reason: str | None = None
    extracted_text: str = ""
    candidate_name: str | None = None
    candidate_email: str | None = None
    used_pdf_fallback: bool = False
    truncated: bool = False
    parsed: dict[str, Any] | None = None
    rubric: dict[str, Any] | None = None
    score: float | None = None
    score_breakdown: dict[str, Any] | None = None
    questions: list[dict[str, Any]] | None = None
    flags: list[dict[str, Any]] = field(default_factory=list)
    verification_pass_rate: float | None = None
    raw_llm_output: str | None = None
    stage_ms: dict[str, int] = field(default_factory=dict)
    calls: list[CallRecord] = field(default_factory=list)

    def metrics(self) -> dict[str, Any]:
        return {
            "stage_ms": self.stage_ms,
            "llm_calls": [c.as_dict() for c in self.calls],
            "total_input_tokens": sum(c.input_tokens for c in self.calls),
            "total_output_tokens": sum(c.output_tokens for c in self.calls),
            "total_cost_usd": round(sum(c.cost_usd for c in self.calls), 6),
        }


class _Timer:
    def __init__(self, outcome: ScreeningOutcome, stage: str) -> None:
        self._outcome, self._stage = outcome, stage

    def __enter__(self) -> None:
        self._start = time.perf_counter()

    def __exit__(self, *_: object) -> None:
        self._outcome.stage_ms[self._stage] = int((time.perf_counter() - self._start) * 1000)


async def _get_text(pdf: bytes, llm: StructuredLLM, settings: Settings, out: ScreeningOutcome) -> str:
    with _Timer(out, "extract"):
        extraction = await asyncio.to_thread(extract_text, pdf)
    if extraction.hidden_text:
        out.flags.append({"type": "hidden_text_removed", "chars": len(extraction.hidden_text)})
        out.flags.extend(detect_injection(extraction.hidden_text, source="hidden_text"))
    if len(extraction.text) >= settings.min_text_chars:
        return extraction.text
    # Scanned PDF: no usable text layer. Let Gemini transcribe it; quotes are later checked
    # against this transcription rather than the original pixels (a known weakness).
    out.used_pdf_fallback = True
    out.flags.append({"type": "pdf_fallback_transcription"})
    with _Timer(out, "transcribe"):
        transcription = await llm.call(stage="transcribe", system=SYSTEM_PROMPT,
                                       contents=[transcription_prompt(), PdfDocument(pdf)],
                                       schema=Transcription, calls=out.calls)
    text = normalize_text(transcription.text)
    if len(text) < settings.min_text_chars:
        raise UnreadableResumeError("No readable text in resume, even after transcription")
    return text


async def run_screening(pdf: bytes, job: JobSpec, llm: StructuredLLM, settings: Settings,
                        *, check_evidence: bool = True) -> ScreeningOutcome:
    """Extract -> strip PII -> parse -> rubric -> verify -> score -> questions.

    Raises UnreadableResumeError (permanent) and TransientLLMError / CircuitOpenError (retry later).
    Schema failures after retry return an outcome with needs_review=True instead of raising.
    """
    out = ScreeningOutcome()
    raw_text = await _get_text(pdf, llm, settings, out)
    out.extracted_text = raw_text
    out.flags.extend(detect_injection(raw_text, source="resume_text"))

    stripped = strip_pii(raw_text)
    out.candidate_name, out.candidate_email = stripped.name, stripped.email
    overhead = estimate_tokens(SYSTEM_PROMPT + rubric_prompt("", job), settings.llm_chars_per_token)
    budget = fit_to_budget(stripped.text, settings.llm_max_input_tokens - overhead, settings.llm_chars_per_token)
    if budget.truncated:
        out.truncated = True
        out.flags.append({"type": "resume_truncated", "dropped_sections": budget.dropped_sections})
    resume = budget.text

    try:
        with _Timer(out, "parse"):
            parsed = await llm.call(stage="parse", system=SYSTEM_PROMPT, contents=[parse_prompt(resume)],
                                    schema=ParsedResume, calls=out.calls)
        out.parsed = parsed.model_dump(mode="json")

        with _Timer(out, "rubric"):
            rubric = await llm.call(stage="rubric", system=SYSTEM_PROMPT, contents=[rubric_prompt(resume, job)],
                                    schema=Rubric, calls=out.calls)
        rubric, report = verify_rubric(rubric, resume_text=resume, must_have=job.must_have,
                                       nice_to_have=job.nice_to_have, check_evidence=check_evidence)
        out.flags.extend(report.flags)
        out.verification_pass_rate = report.pass_rate
        out.rubric = rubric.model_dump(mode="json")
        result = compute_score(rubric, settings)
        out.score, out.score_breakdown = result.score, result.breakdown

        gaps = [i.skill for i in rubric.must_have if i.status == SkillStatus.MISSING]
        unproven = [i.skill for i in [*rubric.must_have, *rubric.nice_to_have]
                    if i.status == SkillStatus.CLAIMED_ONLY]
        with _Timer(out, "questions"):
            questions = await llm.call(
                stage="questions", system=SYSTEM_PROMPT,
                contents=[questions_prompt(resume, job, gaps, unproven,
                                           settings.min_questions, settings.max_questions)],
                schema=InterviewQuestions, calls=out.calls,
                context={"min_questions": settings.min_questions, "max_questions": settings.max_questions},
            )
        out.questions = [q.model_dump(mode="json") for q in questions.questions]
    except StructuredOutputError as exc:
        out.needs_review = True
        out.review_reason = str(exc)
        out.raw_llm_output = exc.raw_output[:20_000]
        log.warning("screening_needs_review", reason=str(exc))
    return out
