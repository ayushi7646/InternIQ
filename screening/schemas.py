"""Pydantic models every LLM response must pass before it is stored."""

from enum import StrEnum

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator


class SkillEvidence(BaseModel):
    skill: str = Field(min_length=1, max_length=80)
    evidence: str = Field(min_length=1, max_length=400, description="Exact quote copied from the resume")


class Experience(BaseModel):
    title: str = Field(max_length=200)
    organization: str = Field(max_length=200)
    duration: str | None = Field(default=None, max_length=100)
    summary: str = Field(max_length=800)


class Project(BaseModel):
    name: str = Field(max_length=200)
    summary: str = Field(max_length=800)
    technologies: list[str] = Field(default_factory=list, max_length=30)


class Education(BaseModel):
    degree: str = Field(max_length=200)
    institution: str = Field(max_length=200)
    year: str | None = Field(default=None, max_length=50)
    score: str | None = Field(default=None, max_length=50)


class ParsedResume(BaseModel):
    education: list[Education] = Field(default_factory=list, max_length=10)
    experience: list[Experience] = Field(default_factory=list, max_length=20)
    projects: list[Project] = Field(default_factory=list, max_length=20)
    skills: list[SkillEvidence] = Field(default_factory=list, max_length=60)
    certifications: list[str] = Field(default_factory=list, max_length=30)


class SkillStatus(StrEnum):
    EVIDENCED = "EVIDENCED"  # used in a project or job, with a quote proving it
    CLAIMED_ONLY = "CLAIMED_ONLY"  # listed (e.g. in a skills section) but never shown in use
    MISSING = "MISSING"


class SkillAssessment(BaseModel):
    skill: str = Field(min_length=1, max_length=80)
    status: SkillStatus
    evidence: str | None = Field(default=None, max_length=400)

    @model_validator(mode="after")
    def _evidence_required(self) -> "SkillAssessment":
        if self.status == SkillStatus.EVIDENCED and not (self.evidence and self.evidence.strip()):
            raise ValueError(f"skill '{self.skill}' is EVIDENCED but has no evidence quote")
        return self


class DimensionScore(BaseModel):
    rating: int = Field(ge=0, le=4, description="0 = none, 4 = excellent")
    justification: str = Field(min_length=1, max_length=600)


class Rubric(BaseModel):
    must_have: list[SkillAssessment]
    nice_to_have: list[SkillAssessment]
    experience_relevance: DimensionScore
    project_relevance: DimensionScore
    education_fit: DimensionScore
    risks: list[str] = Field(default_factory=list, max_length=10)


class InterviewQuestion(BaseModel):
    question: str = Field(min_length=10, max_length=500)
    targets: str = Field(min_length=1, max_length=120, description="Skill or gap this question probes")
    rationale: str = Field(min_length=1, max_length=400)


class InterviewQuestions(BaseModel):
    questions: list[InterviewQuestion]

    @field_validator("questions")
    @classmethod
    def _count_in_range(cls, value: list[InterviewQuestion], info: ValidationInfo) -> list[InterviewQuestion]:
        ctx = info.context or {}
        low, high = ctx.get("min_questions", 1), ctx.get("max_questions", 20)
        if not low <= len(value) <= high:
            raise ValueError(f"expected {low}-{high} questions, got {len(value)}")
        return value


class Transcription(BaseModel):
    text: str


class BareScore(BaseModel):
    """Ablation baseline only: the LLM picks the number itself."""

    score: int = Field(ge=0, le=100)
    reasoning: str = Field(max_length=800)
