from collections.abc import Awaitable, Callable

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from db.models import AuditLog, Role
from tests.conftest import make_settings
from tests.integration.conftest import Actor


async def test_login_refresh_rotation_and_reuse_detection(client: httpx.AsyncClient,
                                                         make_user: Callable[..., Awaitable[Actor]]) -> None:
    user = await make_user(Role.RECRUITER)
    r = await client.post("/auth/login", json={"email": user.email, "password": user.password})
    assert r.status_code == 200
    first = r.json()
    assert (await client.get("/jobs", headers={"Authorization": f"Bearer {first['access_token']}"})).status_code == 200

    rotated = await client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert rotated.status_code == 200
    second = rotated.json()
    assert second["refresh_token"] != first["refresh_token"]

    # Replaying the old (now revoked) token signals theft: every session of the user is revoked.
    replay = await client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert replay.status_code == 401
    assert "reuse" in replay.json()["error"]["message"]
    assert (await client.post("/auth/refresh", json={"refresh_token": second["refresh_token"]})).status_code == 401


async def test_logout_revokes_refresh_token(client: httpx.AsyncClient,
                                            make_user: Callable[..., Awaitable[Actor]]) -> None:
    user = await make_user(Role.RECRUITER)
    tokens = (await client.post("/auth/login", json={"email": user.email, "password": user.password})).json()
    assert (await client.post("/auth/logout", json={"refresh_token": tokens["refresh_token"]})).status_code == 204
    assert (await client.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]})).status_code == 401


async def test_wrong_password_and_unknown_email_same_response(client: httpx.AsyncClient,
                                                             make_user: Callable[..., Awaitable[Actor]]) -> None:
    user = await make_user(Role.RECRUITER)
    wrong = await client.post("/auth/login", json={"email": user.email, "password": "nope-nope-nope"})
    unknown = await client.post("/auth/login", json={"email": "ghost@example.com", "password": "nope-nope-nope"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["error"]["message"] == unknown.json()["error"]["message"]


async def test_login_rate_limited_with_retry_after(client: httpx.AsyncClient,
                                                   make_user: Callable[..., Awaitable[Actor]]) -> None:
    user = await make_user(Role.RECRUITER)
    limit = make_settings().login_rate_limit_attempts
    for _ in range(limit):
        await client.post("/auth/login", json={"email": user.email, "password": "bad-password-x"})
    blocked = await client.post("/auth/login", json={"email": user.email, "password": user.password})
    assert blocked.status_code == 429
    assert 1 <= int(blocked.headers["Retry-After"]) <= make_settings().login_rate_limit_window_seconds


async def test_only_admin_registers_users_into_own_org(client: httpx.AsyncClient,
                                                       make_user: Callable[..., Awaitable[Actor]],
                                                       maker: async_sessionmaker[AsyncSession]) -> None:
    admin = await make_user(Role.ADMIN)
    recruiter = await make_user(Role.RECRUITER, org_id=admin.org_id)
    body = {"email": "new.hm@example.com", "password": "long-enough-password", "role": "HIRING_MANAGER"}
    assert (await client.post("/auth/register", json=body, headers=recruiter.headers)).status_code == 403
    created = await client.post("/auth/register", json=body, headers=admin.headers)
    assert created.status_code == 201
    assert created.json()["role"] == "HIRING_MANAGER"
    assert (await client.post("/auth/register", json=body, headers=admin.headers)).status_code == 409
    async with maker() as s:
        assert await s.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "create_user")) == 1


async def test_missing_or_garbage_token_is_401(client: httpx.AsyncClient) -> None:
    assert (await client.get("/jobs")).status_code == 401
    r = await client.get("/jobs", headers={"Authorization": "Bearer not.a.jwt"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthorized"
    assert r.headers["x-request-id"] == r.json()["error"]["request_id"]


async def test_list_users_is_staff_only_and_org_scoped(client: httpx.AsyncClient,
                                                       make_user: Callable[..., Awaitable[Actor]]) -> None:
    admin = await make_user(Role.ADMIN)
    recruiter = await make_user(Role.RECRUITER, org_id=admin.org_id)
    hm = await make_user(Role.HIRING_MANAGER, org_id=admin.org_id)
    outsider = await make_user(Role.HIRING_MANAGER)
    everyone = await client.get("/auth/users", headers=recruiter.headers)
    assert everyone.status_code == 200
    emails = {u["email"] for u in everyone.json()}
    assert emails == {admin.email, recruiter.email, hm.email}
    assert outsider.email not in emails
    managers = (await client.get("/auth/users?role=HIRING_MANAGER", headers=admin.headers)).json()
    assert [u["email"] for u in managers] == [hm.email]
    assert (await client.get("/auth/users", headers=hm.headers)).status_code == 403


async def test_frontend_is_served_with_security_headers(client: httpx.AsyncClient) -> None:
    r = await client.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert "<title>InternIQ</title>" in r.text
