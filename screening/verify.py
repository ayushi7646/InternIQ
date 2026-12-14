from dataclasses import dataclass, field
from typing import Any

from screening.schemas import Rubric, SkillAssessment, SkillStatus
from screening.skills import canonical_skill, skill_mentioned
from screening.text import normalize_for_match, split_sections


@dataclass
class VerificationReport:
    checked: int = 0
    verified: int = 0
    flags: list[dict[str, Any]] = field(default_factory=list)

    @property
    def pass_rate(self) -> float | None:
        return round(self.verified / self.checked, 4) if self.checked else None


def quote_in_text(quote: str, text: str) -> bool:
    """A quote counts only if it is a real substring after whitespace/case normalisation."""
    needle = normalize_for_match(quote).strip(" .,;:-\"'")
    return bool(needle) and needle in normalize_for_match(text)


def _outside_skills_list(quote: str, resume_text: str) -> bool:
    """True if the quote occurs somewhere other than the skills section."""
    other = "\n".join(body for name, body in split_sections(resume_text) if name != "skills")
    return quote_in_text(quote, other)


def align_to_job(items: list[SkillAssessment], job_skills: list[str], report: VerificationReport,
                 bucket: str) -> list[SkillAssessment]:
    """Return exactly one assessment per job skill (in job order), matched by canonical name.
    Skills the LLM skipped become MISSING and are flagged."""
    by_canon = {canonical_skill(i.skill): i for i in items}
    aligned = []
    for skill in job_skills:
        found = by_canon.get(canonical_skill(skill))
        if found is None:
            report.flags.append({"type": "llm_omitted_skill", "skill": skill, "bucket": bucket})
            aligned.append(SkillAssessment(skill=skill, status=SkillStatus.MISSING))
        else:
            aligned.append(found.model_copy(update={"skill": skill}))
    return aligned


def _verify_one(item: SkillAssessment, resume_text: str, report: VerificationReport) -> SkillAssessment:
    if item.status != SkillStatus.EVIDENCED:
        return item.model_copy(update={"evidence": item.evidence if item.status == SkillStatus.CLAIMED_ONLY else None})
    report.checked += 1
    quote = item.evidence or ""
    fallback = SkillStatus.CLAIMED_ONLY if skill_mentioned(item.skill, resume_text) else SkillStatus.MISSING
    if not quote_in_text(quote, resume_text):
        report.flags.append({"type": "unverified_evidence", "skill": item.skill, "downgraded_to": fallback.value})
        return SkillAssessment(skill=item.skill, status=fallback)
    report.verified += 1
    if not _outside_skills_list(quote, resume_text):
        report.flags.append({"type": "evidence_from_skills_list", "skill": item.skill})
        return SkillAssessment(skill=item.skill, status=SkillStatus.CLAIMED_ONLY, evidence=quote)
    return item


def verify_rubric(rubric: Rubric, *, resume_text: str, must_have: list[str], nice_to_have: list[str],
                  check_evidence: bool = True) -> tuple[Rubric, VerificationReport]:
    """Align the rubric to the job's skills and (optionally) verify every EVIDENCED quote.

    A quote that is not in the resume is downgraded (CLAIMED_ONLY if the skill is at least
    named, else MISSING). A real quote that comes only from the skills list is CLAIMED_ONLY,
    because listing a skill is not evidence of using it.
    """
    report = VerificationReport()
    must = align_to_job(rubric.must_have, must_have, report, "must_have")
    nice = align_to_job(rubric.nice_to_have, nice_to_have, report, "nice_to_have")
    if check_evidence:
        must = [_verify_one(i, resume_text, report) for i in must]
        nice = [_verify_one(i, resume_text, report) for i in nice]
    return rubric.model_copy(update={"must_have": must, "nice_to_have": nice}), report
