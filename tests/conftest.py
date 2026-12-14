import asyncio
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from core.config import Settings

DATA = Path(__file__).resolve().parent.parent / "data"


def make_settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "database_url": os.environ.get(
            "TEST_DATABASE_URL", "postgresql+asyncpg://interniq:interniq@localhost:5432/interniq_test"
        ),
        "jwt_secret": "test-secret-that-is-long-enough-for-hs256-0123",
        "gemini_api_key": "unused-in-tests",
        "llm_backoff_base_seconds": 0.0,
        "llm_backoff_max_seconds": 0.0,
        "worker_retry_delay_seconds": 0,
        "sse_poll_seconds": 0.05,
        "log_level": "WARNING",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


def load_pdf(name: str) -> bytes:
    return (DATA / name).read_bytes()


async def no_sleep(_: float) -> None:
    await asyncio.sleep(0)


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
def pdf() -> Callable[[str], bytes]:
    return load_pdf
