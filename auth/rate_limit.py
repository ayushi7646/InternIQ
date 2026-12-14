import math
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.errors import RateLimitedError
from db.models import LoginAttempt


def retry_after_seconds(oldest_in_window: datetime, window_seconds: int, now: datetime) -> int:
    """Seconds until the oldest attempt slides out of the window."""
    remaining = (oldest_in_window + timedelta(seconds=window_seconds) - now).total_seconds()
    return max(1, math.ceil(remaining))


async def check_and_record(
    session: AsyncSession, keys: list[str], *, limit: int, window_seconds: int
) -> None:
    """Sliding-window log limiter stored in Postgres.

    Every attempt is a row. An attempt is rejected when any key (IP, account) already has
    `limit` rows inside the window. Rejected attempts are not recorded, so a blocked client
    can't extend its own lockout forever by retrying.
    """
    now = datetime.now(UTC)
    window_start = now - timedelta(seconds=window_seconds)
    await session.execute(delete(LoginAttempt).where(LoginAttempt.created_at < window_start))
    for key in keys:
        count, oldest = (
            await session.execute(
                select(func.count(), func.min(LoginAttempt.created_at)).where(
                    LoginAttempt.key == key, LoginAttempt.created_at >= window_start
                )
            )
        ).one()
        if count >= limit:
            await session.commit()
            raise RateLimitedError(retry_after_seconds(oldest, window_seconds, now))
    session.add_all(LoginAttempt(key=key, created_at=now) for key in keys)
    await session.commit()
