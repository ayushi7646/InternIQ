import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Annotated, Any

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.security import AccessClaims, decode_access_token
from core.config import Settings
from core.errors import ForbiddenError, NotFoundError, UnauthorizedError
from db.models import Job, JobAssignment, Role, Screening

_bearer = HTTPBearer(auto_error=False)


def get_settings_dep(request: Request) -> Settings:
    return request.app.state.settings


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        yield session


SettingsDep = Annotated[Settings, Depends(get_settings_dep)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]


def get_claims(
    settings: SettingsDep,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> AccessClaims:
    if creds is None or creds.scheme.lower() != "bearer":
        raise UnauthorizedError("Missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    return decode_access_token(settings, creds.credentials)


ClaimsDep = Annotated[AccessClaims, Depends(get_claims)]


def require_roles(*roles: Role) -> Callable[[AccessClaims], Coroutine[Any, Any, AccessClaims]]:
    """Route-level RBAC: `Depends(require_roles(Role.ADMIN))`. Handlers never check roles inline."""

    async def _check(claims: ClaimsDep) -> AccessClaims:
        if claims.role not in roles:
            raise ForbiddenError(f"Requires role: {', '.join(r.value for r in roles)}")
        return claims

    return _check


async def load_job(session: AsyncSession, job_id: uuid.UUID, claims: AccessClaims) -> Job:
    """Tenant + assignment check. Anything outside the caller's org (or, for hiring managers,
    not assigned to them) is a 404, so callers can't probe which ids exist."""
    job = await session.get(Job, job_id)
    if job is None or job.org_id != claims.org_id:
        raise NotFoundError("Job not found")
    if claims.role == Role.HIRING_MANAGER:
        assigned = await session.scalar(
            select(JobAssignment).where(JobAssignment.job_id == job_id, JobAssignment.user_id == claims.user_id)
        )
        if assigned is None:
            raise NotFoundError("Job not found")
    return job


async def load_screening(session: AsyncSession, screening_id: uuid.UUID, claims: AccessClaims) -> Screening:
    screening = await session.get(Screening, screening_id)
    if screening is None or screening.org_id != claims.org_id:
        raise NotFoundError("Screening not found")
    await load_job(session, screening.job_id, claims)
    return screening
