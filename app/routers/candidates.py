import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status

from app.deps import SessionDep, load_job, require_roles
from auth.security import AccessClaims
from core.errors import NotFoundError
from db.audit import record_audit
from db.models import Candidate, Role

router = APIRouter(prefix="/candidates", tags=["candidates"])
RecruiterDep = Annotated[AccessClaims, Depends(require_roles(Role.ADMIN, Role.RECRUITER))]


@router.delete("/{candidate_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_candidate(candidate_id: uuid.UUID, session: SessionDep, claims: RecruiterDep) -> None:
    """Right to erasure: removes the PDF, extracted text, screenings and feedback (FK cascade).
    The audit log keeps only that a deletion happened, with ids and no personal data."""
    candidate = await session.get(Candidate, candidate_id)
    if candidate is None or candidate.org_id != claims.org_id:
        raise NotFoundError("Candidate not found")
    await load_job(session, candidate.job_id, claims)
    await session.delete(candidate)
    record_audit(session, org_id=claims.org_id, user_id=claims.user_id, action="delete_candidate",
                 target_type="candidate", target_id=candidate_id)
    await session.commit()
