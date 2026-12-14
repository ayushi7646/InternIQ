from screening.schemas import DimensionScore, Rubric, SkillAssessment, SkillStatus
from screening.verify import quote_in_text, verify_rubric

RESUME = """[CANDIDATE]
Experience
Data Intern, Bluepeak (2025)
- Built a churn model with scikit-learn on 1.2M rows.
- Wrote SQL   queries against the warehouse.
Skills
Python, Pandas, Docker"""

DIM = DimensionScore(rating=2, justification="x")


def _rubric(*items: SkillAssessment, nice: tuple[SkillAssessment, ...] = ()) -> Rubric:
    return Rubric(must_have=list(items), nice_to_have=list(nice), experience_relevance=DIM,
                  project_relevance=DIM, education_fit=DIM)


def test_quote_matching_normalises_whitespace_and_case() -> None:
    assert quote_in_text("wrote sql queries against\nthe warehouse", RESUME)
    assert quote_in_text("Built a churn model with scikit-learn on 1.2M rows.", RESUME)


def test_fabricated_quote_fails() -> None:
    assert not quote_in_text("Deployed models to Kubernetes", RESUME)
    assert not quote_in_text("   ", RESUME)


def test_verified_quote_kept() -> None:
    item = SkillAssessment(skill="SQL", status=SkillStatus.EVIDENCED,
                           evidence="Wrote SQL queries against the warehouse")
    rubric, report = verify_rubric(_rubric(item), resume_text=RESUME, must_have=["SQL"], nice_to_have=[])
    assert rubric.must_have[0].status == SkillStatus.EVIDENCED
    assert report.pass_rate == 1.0


def test_hallucinated_quote_downgraded_to_missing_when_skill_absent() -> None:
    item = SkillAssessment(skill="Kubernetes", status=SkillStatus.EVIDENCED, evidence="Ran Kubernetes clusters")
    rubric, report = verify_rubric(_rubric(item), resume_text=RESUME, must_have=["Kubernetes"], nice_to_have=[])
    assert rubric.must_have[0].status == SkillStatus.MISSING
    assert report.pass_rate == 0.0
    assert report.flags[0]["type"] == "unverified_evidence"


def test_hallucinated_quote_downgraded_to_claimed_when_skill_listed() -> None:
    item = SkillAssessment(skill="Docker", status=SkillStatus.EVIDENCED,
                           evidence="Containerised everything with Docker")
    rubric, _ = verify_rubric(_rubric(item), resume_text=RESUME, must_have=["Docker"], nice_to_have=[])
    assert rubric.must_have[0].status == SkillStatus.CLAIMED_ONLY


def test_quote_from_skills_list_only_is_not_evidence() -> None:
    item = SkillAssessment(skill="Pandas", status=SkillStatus.EVIDENCED, evidence="Python, Pandas, Docker")
    rubric, report = verify_rubric(_rubric(item), resume_text=RESUME, must_have=["Pandas"], nice_to_have=[])
    assert rubric.must_have[0].status == SkillStatus.CLAIMED_ONLY
    assert report.verified == 1  # the quote is real...
    assert any(f["type"] == "evidence_from_skills_list" for f in report.flags)  # ...but only a list


def test_omitted_and_aliased_skills_are_aligned_to_job() -> None:
    sk = SkillAssessment(skill="sklearn", status=SkillStatus.EVIDENCED,
                         evidence="Built a churn model with scikit-learn on 1.2M rows.")
    rubric, report = verify_rubric(_rubric(sk), resume_text=RESUME, must_have=["scikit-learn", "SQL"],
                                   nice_to_have=[])
    assert [i.skill for i in rubric.must_have] == ["scikit-learn", "SQL"]
    assert rubric.must_have[0].status == SkillStatus.EVIDENCED
    assert rubric.must_have[1].status == SkillStatus.MISSING
    assert {"type": "llm_omitted_skill", "skill": "SQL", "bucket": "must_have"} in report.flags


def test_verification_can_be_disabled_for_ablation() -> None:
    item = SkillAssessment(skill="Kubernetes", status=SkillStatus.EVIDENCED, evidence="made up")
    rubric, report = verify_rubric(_rubric(item), resume_text=RESUME, must_have=["Kubernetes"], nice_to_have=[],
                                   check_evidence=False)
    assert rubric.must_have[0].status == SkillStatus.EVIDENCED
    assert report.pass_rate is None
