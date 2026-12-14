from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.deps import SessionDep, SettingsDep, require_roles
from app.schemas import LoginRequest, RefreshRequest, RegisterRequest, TokenResponse, UserOut
from auth import service
from auth.rate_limit import check_and_record
from auth.security import AccessClaims, hash_password
from core.errors import ConflictError
from db.audit import record_audit
from db.models import Role, User

router = APIRouter(prefix="/auth", tags=["auth"])
AdminDep = Annotated[AccessClaims, Depends(require_roles(Role.ADMIN))]
StaffDep = Annotated[AccessClaims, Depends(require_roles(Role.ADMIN, Role.RECRUITER))]


@router.post("/register", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def register(body: RegisterRequest, session: SessionDep, admin: AdminDep) -> User:
    """Admins create users inside their own organisation. There is no public sign-up."""
    email = body.email.lower()
    if await session.scalar(select(User.id).where(User.email == email)):
        raise ConflictError("A user with this email already exists")
    user = User(org_id=admin.org_id, email=email, password_hash=hash_password(body.password), role=body.role)
    session.add(user)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise ConflictError("A user with this email already exists") from exc
    record_audit(session, org_id=admin.org_id, user_id=admin.user_id, action="create_user",
                 target_type="user", target_id=user.id, detail={"role": body.role.value})
    await session.commit()
    return user


@router.get("/users", response_model=list[UserOut])
async def list_users(session: SessionDep, staff: StaffDep, role: Role | None = None) -> list[User]:
    """Users in the caller's own organisation (used to pick hiring managers for a job)."""
    query = select(User).where(User.org_id == staff.org_id, User.is_active.is_(True)).order_by(User.email)
    if role is not None:
        query = query.where(User.role == role)
    return list((await session.scalars(query)).all())


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest, request: Request, session: SessionDep, settings: SettingsDep) -> TokenResponse:
    ip = request.client.host if request.client else "unknown"
    await check_and_record(
        session,
        [f"ip:{ip}", f"acct:{body.email.lower()}"],
        limit=settings.login_rate_limit_attempts,
        window_seconds=settings.login_rate_limit_window_seconds,
    )
    pair = await service.login(session, settings, body.email, body.password)
    return TokenResponse(access_token=pair.access_token, refresh_token=pair.refresh_token)


@router.post("/refresh", response_model=TokenResponse)
async def refresh(body: RefreshRequest, session: SessionDep, settings: SettingsDep) -> TokenResponse:
    pair = await service.refresh(session, settings, body.refresh_token)
    return TokenResponse(access_token=pair.access_token, refresh_token=pair.refresh_token)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(body: RefreshRequest, session: SessionDep) -> None:
    await service.logout(session, body.refresh_token)
