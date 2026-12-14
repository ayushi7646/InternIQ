import pytest
from pydantic import ValidationError

from core.config import Settings
from screening.schemas import DimensionScore, Rubric, SkillAssessment, SkillStatus
from screening.scoring import compute_score
from tests.conftest import make_settings


def _rubric(must: list[SkillStatus], nice: list[SkillStatus], exp: int, proj: int, edu: int) -> Rubric:
    def items(statuses: list[SkillStatus]) -> list[SkillAssessment]:
        return [SkillAssessment(skill=f"s{i}", status=s, evidence="quote" if s == SkillStatus.EVIDENCED else None)
                for i, s in enumerate(statuses)]

    def dim(r: int) -> DimensionScore:
        return DimensionScore(rating=r, justification="x")

    return Rubric(must_have=items(must), nice_to_have=items(nice), experience_relevance=dim(exp),
                  project_relevance=dim(proj), education_fit=dim(edu))


E, C, M = SkillStatus.EVIDENCED, SkillStatus.CLAIMED_ONLY, SkillStatus.MISSING


def test_perfect_rubric_scores_100(settings: Settings) -> None:
    assert compute_score(_rubric([E, E], [E], 4, 4, 4), settings).score == 100.0


def test_empty_rubric_scores_zero_except_empty_skill_lists(settings: Settings) -> None:
    # No skills listed by the job means nothing is lacking there: those weights are fully credited.
    result = compute_score(_rubric([], [], 0, 0, 0), settings)
    assert result.score == pytest.approx(100 * (settings.weight_must_have + settings.weight_nice_to_have))


def test_weighted_arithmetic_is_exact(settings: Settings) -> None:
    # must: (1 + 0.3 + 0)/3, nice: 0.3, exp 2/4, proj 3/4, edu 1/4
    result = compute_score(_rubric([E, C, M], [C], 2, 3, 1), settings)
    expected = 100 * (0.5 * (1.3 / 3) + 0.15 * 0.3 + 0.15 * 0.5 + 0.15 * 0.75 + 0.05 * 0.25)
    assert result.score == round(expected, 1)
    assert sum(result.breakdown["contributions"].values()) == pytest.approx(expected, abs=0.05)


def test_same_rubric_always_same_score(settings: Settings) -> None:
    rubric = _rubric([E, C], [M], 3, 2, 2)
    assert len({compute_score(rubric, settings).score for _ in range(20)}) == 1


def test_claimed_only_counts_less_than_evidenced(settings: Settings) -> None:
    assert compute_score(_rubric([C], [], 0, 0, 0), settings).score < compute_score(
        _rubric([E], [], 0, 0, 0), settings).score


def test_weights_must_sum_to_one() -> None:
    with pytest.raises(ValidationError, match=r"sum to 1\.0"):
        make_settings(weight_must_have=0.9)


def test_evidenced_without_quote_is_rejected() -> None:
    with pytest.raises(ValidationError, match="no evidence quote"):
        SkillAssessment(skill="Python", status=SkillStatus.EVIDENCED, evidence="  ")


def test_rating_bounds_enforced() -> None:
    with pytest.raises(ValidationError):
        DimensionScore(rating=5, justification="too high")
