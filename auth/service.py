from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from auth.security import (
    create_access_token,
    hash_refresh_token,
    new_refresh_token,
    verify_password,
)
from core.config import Settings
from core.errors import UnauthorizedError
from core.logging import get_logger
from db.audit import record_audit
from db.models import RefreshToken, User

log = get_logger(__name__)


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    refresh_token: str


async def _issue(session: AsyncSession, settings: Settings, user: User) -> TokenPair:
    raw = new_refresh_token()
    session.add(
        RefreshToken(
            user_id=user.id,
            token_hash=hash_refresh_token(raw),
            expires_at=datetime.now(UTC) + timedelta(days=settings.refresh_token_days),
        )
    )
    access = create_access_token(settings, user_id=user.id, org_id=user.org_id, role=user.role)
    return TokenPair(access_token=access, refresh_token=raw)


async def login(session: AsyncSession, settings: Settings, email: str, password: str) -> TokenPair:
    user = (await session.execute(select(User).where(User.email == email.lower()))).scalar_one_or_none()
    if not verify_password(password, user.password_hash if user else None) or not user or not user.is_active:
        raise UnauthorizedError("Invalid email or password")
    pair = await _issue(session, settings, user)
    record_audit(session, org_id=user.org_id, user_id=user.id, action="login", target_type="user", target_id=user.id)
    await session.commit()
    return pair


async def refresh(session: AsyncSession, settings: Settings, raw_token: str) -> TokenPair:
    """Rotate: the presented token is revoked and a new pair issued.

    Presenting an already-revoked token means it was stolen or replayed, so every
    refresh token of that user is revoked (reuse detection).
    """
    token = (
        await session.execute(
            select(RefreshToken).where(RefreshToken.token_hash == hash_refresh_token(raw_token)).with_for_update()
        )
    ).scalar_one_or_none()
    if token is None:
        raise UnauthorizedError("Invalid refresh token")
    now = datetime.now(UTC)
    if token.revoked_at is not None:
        await session.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == token.user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await session.commit()
        log.warning("refresh_token_reuse_detected", user_id=str(token.user_id))
        raise UnauthorizedError("Refresh token reuse detected; all sessions revoked")
    if token.expires_at <= now:
        raise UnauthorizedError("Refresh token expired")
    user = await session.get(User, token.user_id)
    if user is None or not user.is_active:
        raise UnauthorizedError("User inactive")
    token.revoked_at = now
    pair = await _issue(session, settings, user)
    await session.commit()
    return pair


async def logout(session: AsyncSession, raw_token: str) -> None:
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.token_hash == hash_refresh_token(raw_token), RefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )
    await session.commit()
