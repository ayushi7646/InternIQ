import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from db.models import Role, ScreeningStatus
from screening.skills import canonical_skill


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=200)


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=10, max_length=200)
    role: Role


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=10, max_length=200)


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"  # noqa: S105 - OAuth2 token type, not a secret


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    email: str
    role: Role


def _clean_skills(values: list[str]) -> list[str]:
    seen: dict[str, None] = {}
    for value in values:
        if value.strip():
            seen.setdefault(canonical_skill(value), None)
    return list(seen)


class JobCreate(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=20, max_length=8000)
    must_have: list[str] = Field(min_length=1, max_length=20)
    nice_to_have: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("must_have", "nice_to_have")
    @classmethod
    def _normalise(cls, values: list[str]) -> list[str]:
        if any(len(v) > 80 for v in values):
            raise ValueError("each skill must be at most 80 characters")
        return _clean_skills(values)


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    title: str
    description: str
    must_have: list[str]
    nice_to_have: list[str]
    created_at: datetime


class AssignRequest(BaseModel):
    user_id: uuid.UUID


class UploadResult(BaseModel):
    filename: str
    candidate_id: uuid.UUID | None = None
    screening_id: uuid.UUID | None = None
    duplicate: bool = False
    error: str | None = None


class UploadResponse(BaseModel):
    results: list[UploadResult]


class ScreeningOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    job_id: uuid.UUID
    candidate_id: uuid.UUID
    status: ScreeningStatus
    attempts: int
    last_error: str | None
    score: float | None
    score_breakdown: dict[str, Any] | None
    rubric: dict[str, Any] | None
    parsed: dict[str, Any] | None
    questions: list[dict[str, Any]] | None
    flags: list[dict[str, Any]] | None
    verification_pass_rate: float | None
    used_pdf_fallback: bool
    truncated: bool
    metrics: dict[str, Any] | None
    created_at: datetime
    completed_at: datetime | None


class CandidateRow(BaseModel):
    candidate_id: uuid.UUID
    screening_id: uuid.UUID
    display_name: str | None
    original_filename: str
    status: ScreeningStatus
    score: float | None
    breakdown: dict[str, Any] | None
    matched_skills: list[str]
    missing_skills: list[str]
    flag_count: int


class CandidateList(BaseModel):
    total: int
    items: list[CandidateRow]


class FeedbackCreate(BaseModel):
    agrees: bool
    comment: str | None = Field(default=None, max_length=2000)


class FeedbackOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    screening_id: uuid.UUID
    agrees: bool
    comment: str | None
    created_at: datetime
