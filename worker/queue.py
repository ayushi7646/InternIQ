"""Postgres-backed job queue. The screenings table is the queue.

Why not FastAPI BackgroundTasks: they run inside the API process, so a restart or crash
silently loses queued work and there is no retry. Why not Celery + Redis: it adds two moving
parts that this workload (a few LLM calls per resume) doesn't need. Postgres already gives
durability, row locks and transactions; FOR UPDATE SKIP LOCKED lets many workers claim
different rows without blocking each other.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import Screening, ScreeningStatus

_CLAIM_SQL = text(
    """
    UPDATE screenings s
    SET status = 'PROCESSING',
        attempts = s.attempts + 1,
        locked_until = now() + make_interval(secs => :visibility)
    WHERE s.id IN (
        SELECT id FROM screenings
        WHERE attempts < :max_attempts
          AND ((status = 'QUEUED' AND available_at <= now())
               OR (status = 'PROCESSING' AND locked_until < now()))
        ORDER BY available_at
        FOR UPDATE SKIP LOCKED
        LIMIT :limit
    )
    RETURNING s.id, s.attempts
    """
)

# A job whose lock expired after its last allowed attempt (worker crashed every time) is dead.
_DEAD_SQL = text(
    """
    UPDATE screenings
    SET status = 'DEAD', locked_until = NULL, completed_at = now(),
        last_error = coalesce(last_error, 'worker lost the job on every attempt')
    WHERE status = 'PROCESSING' AND locked_until < now() AND attempts >= :max_attempts
    """
)


@dataclass(frozen=True)
class ClaimedJob:
    screening_id: uuid.UUID
    attempt: int  # fencing token: only the holder of this attempt number may finish the job


async def claim(session: AsyncSession, *, limit: int, visibility_seconds: int, max_attempts: int) -> list[ClaimedJob]:
    await session.execute(_DEAD_SQL, {"max_attempts": max_attempts})
    rows = (
        await session.execute(
            _CLAIM_SQL, {"limit": limit, "visibility": visibility_seconds, "max_attempts": max_attempts}
        )
    ).all()
    await session.commit()
    return [ClaimedJob(screening_id=r.id, attempt=r.attempts) for r in rows]


def _owned(job: ClaimedJob):
    return (
        (Screening.id == job.screening_id)
        & (Screening.attempts == job.attempt)
        & (Screening.status == ScreeningStatus.PROCESSING)
    )


async def finish(session: AsyncSession, job: ClaimedJob, **values: object) -> bool:
    """Write the result only if this worker still owns the job. If the visibility timeout
    expired and another worker re-claimed it, attempts changed and this write is a no-op."""
    result = await session.execute(
        update(Screening).where(_owned(job)).values(locked_until=None, completed_at=datetime.now(UTC), **values)
    )
    await session.commit()
    return result.rowcount == 1


async def retry_later(session: AsyncSession, job: ClaimedJob, *, error: str, delay_seconds: float,
                      max_attempts: int, refund_attempt: bool = False) -> ScreeningStatus:
    """Put the job back in the queue, or dead-letter it once attempts are used up.
    refund_attempt is used when we never really tried (circuit open), so it isn't penalised."""
    attempts = job.attempt - 1 if refund_attempt else job.attempt
    if attempts >= max_attempts:
        await finish(session, job, status=ScreeningStatus.DEAD, last_error=error[:2000])
        return ScreeningStatus.DEAD
    await session.execute(
        update(Screening).where(_owned(job)).values(
            status=ScreeningStatus.QUEUED,
            attempts=attempts,
            locked_until=None,
            available_at=datetime.now(UTC) + timedelta(seconds=delay_seconds),
            last_error=error[:2000],
        )
    )
    await session.commit()
    return ScreeningStatus.QUEUED
