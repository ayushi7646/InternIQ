from dataclasses import dataclass
from typing import Any

from core.config import Settings
from screening.schemas import Rubric, SkillAssessment, SkillStatus


@dataclass(frozen=True)
class ScoreResult:
    score: float
    breakdown: dict[str, Any]


def _skill_credit(items: list[SkillAssessment], settings: Settings) -> float:
    if not items:
        return 1.0  # job lists none, so nothing is lacking
    credit = {
        SkillStatus.EVIDENCED: settings.credit_evidenced,
        SkillStatus.CLAIMED_ONLY: settings.credit_claimed_only,
        SkillStatus.MISSING: 0.0,
    }
    return sum(credit[i.status] for i in items) / len(items)


def compute_score(rubric: Rubric, settings: Settings) -> ScoreResult:
    """Deterministic 0-100 score from the (already verified) rubric.

    The LLM only judges each component; arithmetic and weights live here, so the same rubric
    always gives the same score and every point can be traced to a component.
    """
    components = {
        "must_have": _skill_credit(rubric.must_have, settings),
        "nice_to_have": _skill_credit(rubric.nice_to_have, settings),
        "experience": rubric.experience_relevance.rating / 4,
        "projects": rubric.project_relevance.rating / 4,
        "education": rubric.education_fit.rating / 4,
    }
    weights = {
        "must_have": settings.weight_must_have,
        "nice_to_have": settings.weight_nice_to_have,
        "experience": settings.weight_experience,
        "projects": settings.weight_projects,
        "education": settings.weight_education,
    }
    contributions = {k: round(100 * weights[k] * components[k], 2) for k in components}
    score = round(sum(100 * weights[k] * components[k] for k in components), 1)
    return ScoreResult(
        score=score,
        breakdown={"components": components, "weights": weights, "contributions": contributions},
    )
