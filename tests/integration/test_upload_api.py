from collections.abc import Awaitable, Callable

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from db.models import Candidate, Role, Screening, ScreeningStatus
from tests.conftest import load_pdf
from tests.integration.conftest import JOB_BODY, Actor


async def _setup(client: httpx.AsyncClient, make_user: Callable[..., Awaitable[Actor]]) -> tuple[Actor, str]:
    rec = await make_user(Role.RECRUITER)
    job = await client.post("/jobs", json=JOB_BODY, headers=rec.headers)
    return rec, job.json()["id"]


def _files(*names: str) -> list[tuple[str, tuple[str, bytes, str]]]:
    return [("files", (n.split("/")[-1], load_pdf(n), "application/pdf")) for n in names]


async def test_batch_upload_returns_202_with_per_file_results(client: httpx.AsyncClient,
                                                              make_user: Callable[..., Awaitable[Actor]],
                                                              maker: async_sessionmaker[AsyncSession]) -> None:
    rec, job_id = await _setup(client, make_user)
    r = await client.post(f"/jobs/{job_id}/resumes", headers=rec.headers, files=_files(
        "resumes/r01_ml_intern_strong_single.pdf", "invalid/corrupt.pdf", "invalid/encrypted.pdf",
        "invalid/not_a_pdf.pdf", "resumes/r03_ml_intern_weak_single.pdf"))
    assert r.status_code == 202
    results = r.json()["results"]
    assert [x["error"] is None for x in results] == [True, False, False, False, True]
    assert "corrupt" in results[1]["error"]
    assert "Password" in results[2]["error"]
    assert "not a PDF" in results[3]["error"]
    async with maker() as s:
        statuses = (await s.scalars(select(Screening.status))).all()
    assert statuses == [ScreeningStatus.QUEUED, ScreeningStatus.QUEUED]


async def test_duplicate_upload_is_idempotent(client: httpx.AsyncClient, make_user: Callable[..., Awaitable[Actor]],
                                              maker: async_sessionmaker[AsyncSession]) -> None:
    rec, job_id = await _setup(client, make_user)
    files = _files("resumes/r01_ml_intern_strong_single.pdf")
    first = (await client.post(f"/jobs/{job_id}/resumes", headers=rec.headers, files=files)).json()["results"][0]
    again = (await client.post(f"/jobs/{job_id}/resumes", headers=rec.headers, files=files)).json()["results"][0]
    assert again["duplicate"] is True
    assert again["screening_id"] == first["screening_id"]
    async with maker() as s:
        assert await s.scalar(select(func.count()).select_from(Candidate)) == 1


async def test_upload_limits(client: httpx.AsyncClient, make_user: Callable[..., Awaitable[Actor]],
                             settings: object) -> None:
    rec, job_id = await _setup(client, make_user)
    too_many = _files(*["resumes/r01_ml_intern_strong_single.pdf"] * 21)
    r = await client.post(f"/jobs/{job_id}/resumes", headers=rec.headers, files=too_many)
    assert r.status_code == 422
    assert "At most" in r.json()["error"]["message"]

    big = b"%PDF-1.4\n" + b"0" * (6 * 1024 * 1024)
    r = await client.post(f"/jobs/{job_id}/resumes", headers=rec.headers,
                          files=[("files", ("big.pdf", big, "application/pdf"))])
    assert r.status_code == 202
    assert "limit" in r.json()["results"][0]["error"]


async def test_oversized_request_body_rejected_with_413(client: httpx.AsyncClient,
                                                        make_user: Callable[..., Awaitable[Actor]]) -> None:
    rec, job_id = await _setup(client, make_user)
    huge = b"%PDF-" + b"0" * (27 * 1024 * 1024)
    r = await client.post(f"/jobs/{job_id}/resumes", headers=rec.headers,
                          files=[("files", ("huge.pdf", huge, "application/pdf"))])
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "payload_too_large"


async def test_job_validation_errors_use_error_schema(client: httpx.AsyncClient,
                                                      make_user: Callable[..., Awaitable[Actor]]) -> None:
    rec = await make_user(Role.RECRUITER)
    r = await client.post("/jobs", json={"title": "x", "description": "short", "must_have": []},
                          headers=rec.headers)
    assert r.status_code == 422
    body = r.json()["error"]
    assert body["code"] == "validation_error"
    assert len(body["details"]) == 3


async def test_job_skills_are_normalised(client: httpx.AsyncClient, make_user: Callable[..., Awaitable[Actor]]) -> None:
    rec = await make_user(Role.RECRUITER)
    body = {**JOB_BODY, "must_have": ["python", "sklearn", "Python", "postgres"]}
    r = await client.post("/jobs", json=body, headers=rec.headers)
    assert r.json()["must_have"] == ["Python", "scikit-learn", "PostgreSQL"]
