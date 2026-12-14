import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import asyncpg
import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.main import create_app
from auth.security import create_access_token, hash_password
from core.config import Settings
from db.models import Org, Role, User
from db.session import make_engine, make_sessionmaker
from llm.resilience import CircuitBreaker
from llm.structured import StructuredLLM
from tests.conftest import make_settings, no_sleep
from tests.fakes import FakeProvider

ROOT = Path(__file__).resolve().parents[2]
TABLES = ("audit_log, feedback, screenings, resume_files, candidates, job_assignments, jobs, refresh_tokens, "
          "login_attempts, worker_heartbeats, users, orgs")


async def _recreate_db(url: str) -> None:
    dsn = url.replace("postgresql+asyncpg://", "postgresql://")
    name = dsn.rsplit("/", 1)[1]
    admin = await asyncpg.connect(dsn.rsplit("/", 1)[0] + "/postgres")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()


@pytest.fixture(scope="session")
def migrated_db() -> str:
    """Fresh database per test session, schema built by the real Alembic migrations."""
    settings = make_settings()
    asyncio.run(_recreate_db(settings.database_url))
    env = {**os.environ, "DATABASE_URL": settings.database_url}
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, env=env, check=True,
                   capture_output=True)
    return settings.database_url


@pytest.fixture
async def maker(migrated_db: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = make_engine(make_settings())
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE"))
    yield make_sessionmaker(engine)
    await engine.dispose()


@pytest.fixture
async def client(maker: async_sessionmaker[AsyncSession], settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


@dataclass
class Actor:
    user_id: uuid.UUID
    org_id: uuid.UUID
    email: str
    password: str
    headers: dict[str, str]


@pytest.fixture
def make_user(maker: async_sessionmaker[AsyncSession], settings: Settings
              ) -> Callable[..., Awaitable[Actor]]:
    async def _make(role: Role, org_id: uuid.UUID | None = None, email: str | None = None) -> Actor:
        async with maker() as session:
            if org_id is None:
                org = Org(name=f"org-{uuid.uuid4().hex[:8]}")
                session.add(org)
                await session.flush()
                org_id = org.id
            password = "correct-horse-battery"
            user = User(org_id=org_id, email=email or f"{role.value.lower()}-{uuid.uuid4().hex[:6]}@example.com",
                        password_hash=hash_password(password), role=role)
            session.add(user)
            await session.commit()
            token = create_access_token(settings, user_id=user.id, org_id=org_id, role=role)
            return Actor(user.id, org_id, user.email, password, {"Authorization": f"Bearer {token}"})

    return _make


@pytest.fixture
def fake_llm(settings: Settings) -> Callable[..., tuple[StructuredLLM, FakeProvider]]:
    def _make(provider: FakeProvider | None = None, threshold: int = 5) -> tuple[StructuredLLM, FakeProvider]:
        provider = provider or FakeProvider()
        return StructuredLLM(provider, settings, CircuitBreaker(threshold, 60), sleep=no_sleep), provider

    return _make


JOB_BODY = {
    "title": "Machine Learning Engineer Intern",
    "description": "Build and evaluate ML models on tabular data with Python and SQL.",
    "must_have": ["Python", "Machine Learning", "scikit-learn", "Pandas", "SQL"],
    "nice_to_have": ["PyTorch", "Docker", "Git"],
}
