import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from app.deps import ClaimsDep, SessionDep, SettingsDep, load_screening, require_roles
from app.schemas import FeedbackCreate, FeedbackOut, ScreeningOut
from auth.security import AccessClaims
from core.errors import ConflictError
from db.audit import record_audit
from db.models import TERMINAL_STATUSES, Feedback, Role, Screening, ScreeningStatus

router = APIRouter(prefix="/screenings", tags=["screenings"])
RecruiterDep = Annotated[AccessClaims, Depends(require_roles(Role.ADMIN, Role.RECRUITER))]
ReviewerDep = Annotated[AccessClaims, Depends(require_roles(Role.ADMIN, Role.HIRING_MANAGER))]


@router.get("/{screening_id}", response_model=ScreeningOut)
async def get_screening(screening_id: uuid.UUID, session: SessionDep, claims: ClaimsDep) -> Screening:
    screening = await load_screening(session, screening_id, claims)
    record_audit(session, org_id=claims.org_id, user_id=claims.user_id, action="view_screening",
                 target_type="screening", target_id=screening_id)
    await session.commit()
    return screening


@router.get("/{screening_id}/stream")
async def stream_status(screening_id: uuid.UUID, request: Request, session: SessionDep,
                        settings: SettingsDep, claims: ClaimsDep) -> StreamingResponse:
    """Server-Sent Events: emits a `status` event whenever the status changes and closes once
    the screening reaches a terminal state. Auth is checked once, before streaming starts."""
    await load_screening(session, screening_id, claims)
    maker = request.app.state.sessionmaker

    async def events() -> AsyncIterator[str]:
        last: ScreeningStatus | None = None
        deadline = time.monotonic() + settings.sse_max_seconds
        while time.monotonic() < deadline:
            if await request.is_disconnected():
                return
            async with maker() as s:
                row = (await s.execute(
                    select(Screening.status, Screening.score, Screening.attempts).where(Screening.id == screening_id)
                )).one_or_none()
            if row is None:
                yield "event: deleted\ndata: {}\n\n"
                return
            if row.status != last:
                last = row.status
                payload = {"status": row.status.value, "score": row.score, "attempts": row.attempts}
                yield f"event: status\ndata: {json.dumps(payload)}\n\n"
                if row.status in TERMINAL_STATUSES:
                    return
            else:
                yield ": keep-alive\n\n"
            await asyncio.sleep(settings.sse_poll_seconds)
        yield "event: timeout\ndata: {}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/{screening_id}/rescreen", response_model=ScreeningOut, status_code=status.HTTP_202_ACCEPTED)
async def rescreen(screening_id: uuid.UUID, session: SessionDep, claims: RecruiterDep) -> Screening:
    """Creates a new screening for the same resume; history is kept."""
    old = await load_screening(session, screening_id, claims)
    if old.status not in TERMINAL_STATUSES:
        raise ConflictError("Screening is still in progress")
    new = Screening(org_id=old.org_id, job_id=old.job_id, candidate_id=old.candidate_id,
                    status=ScreeningStatus.QUEUED)
    session.add(new)
    await session.flush()
    record_audit(session, org_id=claims.org_id, user_id=claims.user_id, action="rescreen",
                 target_type="screening", target_id=new.id, detail={"previous": str(screening_id)})
    await session.commit()
    await session.refresh(new)
    return new


@router.post("/{screening_id}/feedback", response_model=FeedbackOut, status_code=status.HTTP_201_CREATED)
async def give_feedback(screening_id: uuid.UUID, body: FeedbackCreate, session: SessionDep,
                        claims: ReviewerDep) -> Feedback:
    await load_screening(session, screening_id, claims)
    feedback = Feedback(screening_id=screening_id, user_id=claims.user_id, agrees=body.agrees, comment=body.comment)
    session.add(feedback)
    await session.flush()
    record_audit(session, org_id=claims.org_id, user_id=claims.user_id, action="feedback",
                 target_type="screening", target_id=screening_id, detail={"agrees": body.agrees})
    await session.commit()
    return feedback
