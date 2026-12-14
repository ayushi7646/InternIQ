import asyncio
import hashlib
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Query, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.exc import IntegrityError

from app.deps import ClaimsDep, SessionDep, SettingsDep, load_job, require_roles
from app.schemas import (
    AssignRequest,
    CandidateList,
    CandidateRow,
    JobCreate,
    JobOut,
    UploadResponse,
    UploadResult,
)
from auth.security import AccessClaims
from core.errors import AppError, InvalidUploadError, NotFoundError
from core.logging import get_logger, request_id_var
from db.audit import record_audit
from db.models import (
    Candidate,
    Job,
    JobAssignment,
    ResumeFile,
    Role,
    Screening,
    ScreeningStatus,
    User,
)
from screening.extract import validate_pdf

router = APIRouter(prefix="/jobs", tags=["jobs"])
log = get_logger(__name__)
RecruiterDep = Annotated[AccessClaims, Depends(require_roles(Role.ADMIN, Role.RECRUITER))]


@router.post("", response_model=JobOut, status_code=status.HTTP_201_CREATED)
async def create_job(body: JobCreate, session: SessionDep, claims: RecruiterDep) -> Job:
    job = Job(org_id=claims.org_id, created_by=claims.user_id, **body.model_dump())
    session.add(job)
    await session.flush()
    record_audit(session, org_id=claims.org_id, user_id=claims.user_id, action="create_job",
                 target_type="job", target_id=job.id)
    await session.commit()
    return job


@router.get("", response_model=list[JobOut])
async def list_jobs(session: SessionDep, claims: ClaimsDep) -> list[Job]:
    query = select(Job).where(Job.org_id == claims.org_id).order_by(Job.created_at.desc())
    if claims.role == Role.HIRING_MANAGER:
        query = query.join(JobAssignment, JobAssignment.job_id == Job.id).where(
            JobAssignment.user_id == claims.user_id
        )
    return list((await session.scalars(query)).all())


@router.get("/{job_id}", response_model=JobOut)
async def get_job(job_id: uuid.UUID, session: SessionDep, claims: ClaimsDep) -> Job:
    return await load_job(session, job_id, claims)


@router.post("/{job_id}/assignments", status_code=status.HTTP_204_NO_CONTENT)
async def assign_hiring_manager(job_id: uuid.UUID, body: AssignRequest, session: SessionDep,
                                claims: RecruiterDep) -> None:
    await load_job(session, job_id, claims)
    user = await session.get(User, body.user_id)
    if user is None or user.org_id != claims.org_id or user.role != Role.HIRING_MANAGER:
        raise NotFoundError("Hiring manager not found")
    if await session.get(JobAssignment, (job_id, body.user_id)) is None:
        session.add(JobAssignment(job_id=job_id, user_id=body.user_id))
        record_audit(session, org_id=claims.org_id, user_id=claims.user_id, action="assign_job",
                     target_type="job", target_id=job_id, detail={"hiring_manager": str(body.user_id)})
        await session.commit()


async def _read_capped(upload: UploadFile, max_bytes: int) -> bytes:
    data = await upload.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise InvalidUploadError(f"File exceeds {max_bytes // (1024 * 1024)} MB limit")
    return data


@router.post("/{job_id}/resumes", response_model=UploadResponse, status_code=status.HTTP_202_ACCEPTED)
async def upload_resumes(
    job_id: uuid.UUID,
    session: SessionDep,
    settings: SettingsDep,
    claims: RecruiterDep,
    files: Annotated[list[UploadFile], File(description="One or more PDF resumes")],
) -> UploadResponse:
    """Validates and queues each file, then returns immediately (202). Screening happens in the
    worker. Each file succeeds or fails on its own; one bad PDF doesn't reject the batch."""
    await load_job(session, job_id, claims)
    if len(files) > settings.max_files_per_upload:
        raise InvalidUploadError(f"At most {settings.max_files_per_upload} files per upload")
    results: list[UploadResult] = []
    for upload in files:
        name = (upload.filename or "resume.pdf")[:255]
        try:
            data = await _read_capped(upload, settings.max_upload_bytes)
            await asyncio.to_thread(validate_pdf, data, max_bytes=settings.max_upload_bytes,
                                    max_pages=settings.max_pdf_pages)
        except AppError as exc:
            results.append(UploadResult(filename=name, error=exc.message))
            continue
        file_hash = hashlib.sha256(data).hexdigest()
        results.append(await _enqueue(session, claims, job_id, name, file_hash, data))
    return UploadResponse(results=results)


async def _latest_screening_id(session: SessionDep, candidate_id: uuid.UUID) -> uuid.UUID | None:
    return await session.scalar(
        select(Screening.id).where(Screening.candidate_id == candidate_id).order_by(Screening.created_at.desc())
    )


async def _enqueue(session: SessionDep, claims: AccessClaims, job_id: uuid.UUID, name: str,
                   file_hash: str, data: bytes) -> UploadResult:
    existing = await session.scalar(
        select(Candidate).where(Candidate.job_id == job_id, Candidate.file_hash == file_hash)
    )
    if existing is not None:
        return UploadResult(filename=name, candidate_id=existing.id,
                            screening_id=await _latest_screening_id(session, existing.id), duplicate=True)
    candidate = Candidate(org_id=claims.org_id, job_id=job_id, uploaded_by=claims.user_id,
                          file_hash=file_hash, original_filename=name)
    try:
        async with session.begin_nested():
            session.add(candidate)
            await session.flush()
    except IntegrityError:
        # Same file uploaded concurrently: the other request won the unique constraint.
        winner = await session.scalar(
            select(Candidate).where(Candidate.job_id == job_id, Candidate.file_hash == file_hash)
        )
        assert winner is not None
        return UploadResult(filename=name, candidate_id=winner.id,
                            screening_id=await _latest_screening_id(session, winner.id), duplicate=True)
    screening = Screening(org_id=claims.org_id, job_id=job_id, candidate_id=candidate.id,
                          status=ScreeningStatus.QUEUED, request_id=request_id_var.get())
    session.add_all([ResumeFile(candidate_id=candidate.id, data=data), screening])
    await session.flush()
    record_audit(session, org_id=claims.org_id, user_id=claims.user_id, action="upload_resume",
                 target_type="candidate", target_id=candidate.id, detail={"screening_id": str(screening.id)})
    await session.commit()
    log.info("resume_queued", screening_id=str(screening.id), job_id=str(job_id))
    return UploadResult(filename=name, candidate_id=candidate.id, screening_id=screening.id)


@router.get("/{job_id}/candidates", response_model=CandidateList)
async def ranked_candidates(
    job_id: uuid.UUID,
    session: SessionDep,
    claims: ClaimsDep,
    min_score: Annotated[float | None, Query(ge=0, le=100)] = None,
    status_filter: Annotated[ScreeningStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> CandidateList:
    """Latest screening per candidate, highest score first (unscored last)."""
    await load_job(session, job_id, claims)
    latest = (
        select(Screening)
        .where(Screening.job_id == job_id, Screening.org_id == claims.org_id)
        .ext(distinct_on(Screening.candidate_id))
        .order_by(Screening.candidate_id, Screening.created_at.desc())
        .subquery()
    )
    query = select(latest, Candidate).join(Candidate, Candidate.id == latest.c.candidate_id)
    if min_score is not None:
        query = query.where(latest.c.score >= min_score)
    if status_filter is not None:
        query = query.where(latest.c.status == status_filter)
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = (await session.execute(
        query.order_by(latest.c.score.desc().nulls_last(), latest.c.created_at).limit(limit).offset(offset)
    )).all()
    items = []
    for row in rows:
        must = (row.rubric or {}).get("must_have", [])
        items.append(CandidateRow(
            candidate_id=row.candidate_id,
            screening_id=row.id,
            display_name=row.Candidate.display_name,
            original_filename=row.Candidate.original_filename,
            status=row.status,
            score=row.score,
            breakdown=row.score_breakdown,
            matched_skills=[s["skill"] for s in must if s["status"] == "EVIDENCED"],
            missing_skills=[s["skill"] for s in must if s["status"] == "MISSING"],
            flag_count=len(row.flags or []),
        ))
    return CandidateList(total=total or 0, items=items)
