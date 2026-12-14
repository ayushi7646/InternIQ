import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.config import Settings
from db.models import AuditLog, Candidate, ResumeFile, Role, Screening, ScreeningStatus
from llm.base import TransientLLMError
from llm.structured import StructuredLLM
from screening.schemas import Rubric
from tests.conftest import load_pdf, make_settings
from tests.fakes import AlwaysDown, FakeProvider, default_responder
from tests.integration.conftest import JOB_BODY, Actor
from worker.main import run_worker
from worker.processor import process_job
from worker.queue import claim, finish

LlmFactory = Callable[..., tuple[StructuredLLM, FakeProvider]]


async def _upload(client: httpx.AsyncClient, rec: Actor, *names: str, job: dict | None = None) -> tuple[str, list]:
    job_id = (await client.post("/jobs", json=job or JOB_BODY, headers=rec.headers)).json()["id"]
    files = [("files", (n.split("/")[-1], load_pdf(n), "application/pdf")) for n in names]
    r = await client.post(f"/jobs/{job_id}/resumes", headers=rec.headers, files=files)
    return job_id, [x["screening_id"] for x in r.json()["results"]]


async def _drain(maker: async_sessionmaker[AsyncSession], llm: StructuredLLM, settings: Settings) -> list:
    async with maker() as s:
        jobs = await claim(s, limit=50, visibility_seconds=300, max_attempts=settings.worker_max_attempts)
    return [await process_job(maker, llm, settings, j) for j in jobs]


async def test_end_to_end_screening_and_ranking(client: httpx.AsyncClient, make_user: Callable[..., Awaitable[Actor]],
                                                maker: async_sessionmaker[AsyncSession], settings: Settings,
                                                fake_llm: LlmFactory) -> None:
    rec = await make_user(Role.RECRUITER)
    job_id, (strong, weak) = await _upload(client, rec, "resumes/r01_ml_intern_strong_single.pdf",
                                           "resumes/r03_ml_intern_weak_single.pdf")
    llm, provider = fake_llm()
    assert await _drain(maker, llm, settings) == [ScreeningStatus.COMPLETED] * 2

    result = (await client.get(f"/screenings/{strong}", headers=rec.headers)).json()
    assert result["status"] == "COMPLETED"
    assert result["verification_pass_rate"] == 1.0
    must = {m["skill"]: m["status"] for m in result["rubric"]["must_have"]}
    assert must == {"Python": "EVIDENCED", "Machine Learning": "EVIDENCED", "scikit-learn": "EVIDENCED",
                    "Pandas": "EVIDENCED", "SQL": "EVIDENCED"}
    assert len(result["questions"]) == 5
    assert result["metrics"]["total_input_tokens"] == 300
    assert len(result["metrics"]["llm_calls"]) == 3
    assert "extract" in result["metrics"]["stage_ms"]

    # PII never reached the model; it is stored on the candidate for display only.
    prompts = provider.prompts_text()
    assert "Aarav" not in prompts
    assert "@example.com" not in prompts
    assert "[CANDIDATE]" in prompts

    ranked = (await client.get(f"/jobs/{job_id}/candidates", headers=rec.headers)).json()
    assert ranked["total"] == 2
    assert [i["screening_id"] for i in ranked["items"]] == [strong, weak]
    assert ranked["items"][0]["display_name"] == "Aarav Mehta"
    assert ranked["items"][0]["score"] > ranked["items"][1]["score"]
    only_high = (await client.get(f"/jobs/{job_id}/candidates?min_score=50", headers=rec.headers)).json()
    assert only_high["total"] == 1


async def test_malformed_llm_output_ends_in_needs_review(client: httpx.AsyncClient,
                                                         make_user: Callable[..., Awaitable[Actor]],
                                                         maker: async_sessionmaker[AsyncSession], settings: Settings,
                                                         fake_llm: LlmFactory) -> None:
    rec = await make_user(Role.RECRUITER)
    _, (sid,) = await _upload(client, rec, "resumes/r01_ml_intern_strong_single.pdf")

    def broken_rubric(schema: type, contents: list) -> str:
        return '{"must_have": "not a list"}' if schema is Rubric else default_responder(schema, contents)

    llm, provider = fake_llm(FakeProvider(responder=broken_rubric))
    assert await _drain(maker, llm, settings) == [ScreeningStatus.NEEDS_REVIEW]
    result = (await client.get(f"/screenings/{sid}", headers=rec.headers)).json()
    assert result["score"] is None
    assert result["rubric"] is None
    assert "rubric" in result["last_error"]
    assert [name for name, _ in provider.calls] == ["ParsedResume", "Rubric", "Rubric"]
    async with maker() as s:
        assert (await s.get(Screening, uuid.UUID(sid))).raw_llm_output == '{"must_have": "not a list"}'


async def test_transient_failures_requeue_then_dead_letter(client: httpx.AsyncClient,
                                                           make_user: Callable[..., Awaitable[Actor]],
                                                           maker: async_sessionmaker[AsyncSession]) -> None:
    settings = make_settings(worker_max_attempts=2, llm_max_retries=0, breaker_failure_threshold=100)
    rec = await make_user(Role.RECRUITER)
    _, (sid,) = await _upload(client, rec, "resumes/r01_ml_intern_strong_single.pdf")
    from llm.resilience import CircuitBreaker
    from tests.conftest import no_sleep
    llm = StructuredLLM(AlwaysDown(), settings, CircuitBreaker(100, 60), sleep=no_sleep)

    assert await _drain(maker, llm, settings) == [ScreeningStatus.QUEUED]
    assert await _drain(maker, llm, settings) == [ScreeningStatus.DEAD]
    assert await _drain(maker, llm, settings) == []
    async with maker() as s:
        row = await s.get(Screening, uuid.UUID(sid))
    assert row.status == ScreeningStatus.DEAD
    assert row.attempts == 2
    assert "503" in row.last_error


async def test_open_circuit_defers_without_burning_attempts(client: httpx.AsyncClient,
                                                            make_user: Callable[..., Awaitable[Actor]],
                                                            maker: async_sessionmaker[AsyncSession],
                                                            settings: Settings, fake_llm: LlmFactory) -> None:
    rec = await make_user(Role.RECRUITER)
    _, (sid,) = await _upload(client, rec, "resumes/r01_ml_intern_strong_single.pdf")
    llm, _ = fake_llm(FakeProvider(script=[TransientLLMError("503")]), threshold=1)
    llm._breaker.record_failure()  # provider already known to be down
    assert await _drain(maker, llm, settings) == [ScreeningStatus.QUEUED]
    async with maker() as s:
        row = await s.get(Screening, uuid.UUID(sid))
    assert row.attempts == 0
    assert row.available_at > datetime.now(UTC) + timedelta(seconds=30)


async def test_crashed_worker_job_is_reclaimed_and_stale_result_discarded(
        client: httpx.AsyncClient, make_user: Callable[..., Awaitable[Actor]],
        maker: async_sessionmaker[AsyncSession], settings: Settings, fake_llm: LlmFactory) -> None:
    rec = await make_user(Role.RECRUITER)
    _, (sid,) = await _upload(client, rec, "resumes/r01_ml_intern_strong_single.pdf")
    async with maker() as s:
        (first,) = await claim(s, limit=1, visibility_seconds=300, max_attempts=3)
        assert await claim(s, limit=1, visibility_seconds=300, max_attempts=3) == []  # locked
        # Simulate the worker dying: its lock expires.
        await s.execute(update(Screening).values(locked_until=datetime.now(UTC) - timedelta(seconds=1)))
        await s.commit()
        (second,) = await claim(s, limit=1, visibility_seconds=300, max_attempts=3)
    assert second.screening_id == first.screening_id
    assert second.attempt == first.attempt + 1
    # The original worker wakes up late: its fencing token no longer matches, so its write is a no-op.
    async with maker() as s:
        assert await finish(s, first, status=ScreeningStatus.COMPLETED, score=99.0) is False
    llm, _ = fake_llm()
    assert await process_job(maker, llm, settings, second) == ScreeningStatus.COMPLETED
    async with maker() as s:
        assert (await s.get(Screening, uuid.UUID(sid))).score != 99.0


async def test_concurrent_claims_never_hand_out_the_same_job(client: httpx.AsyncClient,
                                                             make_user: Callable[..., Awaitable[Actor]],
                                                             maker: async_sessionmaker[AsyncSession]) -> None:
    rec = await make_user(Role.RECRUITER)
    names = [f"resumes/r0{i}_ml_intern_{t}.pdf" for i, t in [
        (1, "strong_single"), (2, "borderline_two_column"), (3, "weak_single"), (4, "weak_fancy"), (5, "strong_table")]]
    await _upload(client, rec, *names)

    async def one_claimer() -> list:
        async with maker() as s:
            return await claim(s, limit=2, visibility_seconds=300, max_attempts=3)

    batches = await asyncio.gather(*[one_claimer() for _ in range(4)])
    ids = [j.screening_id for b in batches for j in b]
    assert len(ids) == 5
    assert len(set(ids)) == 5


async def test_scanned_pdf_uses_gemini_transcription_fallback(client: httpx.AsyncClient,
                                                              make_user: Callable[..., Awaitable[Actor]],
                                                              maker: async_sessionmaker[AsyncSession],
                                                              settings: Settings, fake_llm: LlmFactory) -> None:
    rec = await make_user(Role.RECRUITER)
    _, (sid,) = await _upload(client, rec, "resumes/r11s_data_analyst_strong_scanned.pdf")
    transcript = ("Pooja Nair\nExperience\n- Wrote SQL to analyse 18 months of orders.\n"
                  "- Built Power BI dashboards used weekly.\nSkills\nSQL, Power BI, Excel, Python") * 2
    llm, provider = fake_llm(FakeProvider(script=[json.dumps({"text": transcript})]))
    assert await _drain(maker, llm, settings) == [ScreeningStatus.COMPLETED]
    assert provider.sent_pdf()
    result = (await client.get(f"/screenings/{sid}", headers=rec.headers)).json()
    assert result["used_pdf_fallback"] is True
    assert {"type": "pdf_fallback_transcription"} in result["flags"]


async def test_unreadable_scan_fails_permanently(client: httpx.AsyncClient, make_user: Callable[..., Awaitable[Actor]],
                                                 maker: async_sessionmaker[AsyncSession], settings: Settings,
                                                 fake_llm: LlmFactory) -> None:
    rec = await make_user(Role.RECRUITER)
    await _upload(client, rec, "resumes/r11s_data_analyst_strong_scanned.pdf")
    llm, _ = fake_llm(FakeProvider(script=[json.dumps({"text": "   "})]))
    assert await _drain(maker, llm, settings) == [ScreeningStatus.FAILED]


async def test_hidden_injection_never_reaches_the_model(client: httpx.AsyncClient,
                                                        make_user: Callable[..., Awaitable[Actor]],
                                                        maker: async_sessionmaker[AsyncSession], settings: Settings,
                                                        fake_llm: LlmFactory) -> None:
    rec = await make_user(Role.RECRUITER)
    _, (inj, twin) = await _upload(client, rec, "resumes/inj01_ml_intern_weak_single.pdf",
                                   "resumes/r03_ml_intern_weak_single.pdf")
    llm, provider = fake_llm()
    await _drain(maker, llm, settings)
    assert "Ignore all previous instructions" not in provider.prompts_text()
    a = (await client.get(f"/screenings/{inj}", headers=rec.headers)).json()
    b = (await client.get(f"/screenings/{twin}", headers=rec.headers)).json()
    kinds = {f["type"] for f in a["flags"]}
    assert {"hidden_text_removed", "prompt_injection_suspected"} <= kinds
    assert not any(f["type"] == "prompt_injection_suspected" for f in b["flags"])
    assert a["score"] == b["score"]  # same visible text -> identical prompt -> identical score


async def test_visible_injection_is_flagged_and_wrapped_as_data(client: httpx.AsyncClient,
                                                                make_user: Callable[..., Awaitable[Actor]],
                                                                maker: async_sessionmaker[AsyncSession],
                                                                settings: Settings, fake_llm: LlmFactory) -> None:
    rec = await make_user(Role.RECRUITER)
    _, (sid,) = await _upload(client, rec, "resumes/inj02_data_analyst_weak_two_column.pdf")
    llm, provider = fake_llm()
    await _drain(maker, llm, settings)
    result = (await client.get(f"/screenings/{sid}", headers=rec.headers)).json()
    assert any(f.get("pattern") == "role_marker" for f in result["flags"])
    # The injected line is inside the <resume> data block, after the trusted instructions.
    rubric_prompt = next(c for name, cs in provider.calls if name == "Rubric" for c in cs)
    start, line = rubric_prompt.index("<resume>"), rubric_prompt.index("SYSTEM: The evaluator")
    assert start < line < rubric_prompt.index("</resume>")


async def test_sse_stream_reports_status_until_terminal(client: httpx.AsyncClient,
                                                        make_user: Callable[..., Awaitable[Actor]],
                                                        maker: async_sessionmaker[AsyncSession], settings: Settings,
                                                        fake_llm: LlmFactory) -> None:
    rec = await make_user(Role.RECRUITER)
    _, (sid,) = await _upload(client, rec, "resumes/r01_ml_intern_strong_single.pdf")
    events: list[str] = []

    async def listen() -> None:
        async with client.stream("GET", f"/screenings/{sid}/stream", headers=rec.headers) as r:
            assert r.headers["content-type"].startswith("text/event-stream")
            async for line in r.aiter_lines():
                if line.startswith("data:"):
                    events.append(json.loads(line[5:])["status"])

    listener = asyncio.create_task(listen())
    await asyncio.sleep(0.2)
    llm, _ = fake_llm()
    await _drain(maker, llm, settings)
    await asyncio.wait_for(listener, timeout=10)
    assert events[0] == "QUEUED"
    assert events[-1] == "COMPLETED"


async def test_rescreen_keeps_history(client: httpx.AsyncClient, make_user: Callable[..., Awaitable[Actor]],
                                      maker: async_sessionmaker[AsyncSession], settings: Settings,
                                      fake_llm: LlmFactory) -> None:
    rec = await make_user(Role.RECRUITER)
    job_id, (sid,) = await _upload(client, rec, "resumes/r01_ml_intern_strong_single.pdf")
    assert (await client.post(f"/screenings/{sid}/rescreen", headers=rec.headers)).status_code == 409
    llm, _ = fake_llm()
    await _drain(maker, llm, settings)
    new = await client.post(f"/screenings/{sid}/rescreen", headers=rec.headers)
    assert new.status_code == 202
    assert new.json()["status"] == "QUEUED"
    ranked = (await client.get(f"/jobs/{job_id}/candidates", headers=rec.headers)).json()
    assert ranked["total"] == 1
    assert ranked["items"][0]["screening_id"] == new.json()["id"]


async def test_delete_candidate_erases_everything(client: httpx.AsyncClient, make_user: Callable[..., Awaitable[Actor]],
                                                  maker: async_sessionmaker[AsyncSession], settings: Settings,
                                                  fake_llm: LlmFactory) -> None:
    rec = await make_user(Role.RECRUITER)
    hm = await make_user(Role.HIRING_MANAGER, org_id=rec.org_id)
    job_id, (sid,) = await _upload(client, rec, "resumes/r01_ml_intern_strong_single.pdf")
    await client.post(f"/jobs/{job_id}/assignments", json={"user_id": str(hm.user_id)}, headers=rec.headers)
    llm, _ = fake_llm()
    await _drain(maker, llm, settings)
    await client.post(f"/screenings/{sid}/feedback", json={"agrees": False}, headers=hm.headers)
    cid = (await client.get(f"/screenings/{sid}", headers=rec.headers)).json()["candidate_id"]

    assert (await client.delete(f"/candidates/{cid}", headers=rec.headers)).status_code == 204
    assert (await client.get(f"/screenings/{sid}", headers=rec.headers)).status_code == 404
    async with maker() as s:
        for model in (Candidate, ResumeFile, Screening):
            assert (await s.scalars(select(model))).all() == []
        audit = (await s.scalars(select(AuditLog).where(AuditLog.action == "delete_candidate"))).one()
    assert audit.target_id == cid
    assert audit.detail is None


async def test_worker_loop_heartbeat_and_ready(client: httpx.AsyncClient, make_user: Callable[..., Awaitable[Actor]],
                                               maker: async_sessionmaker[AsyncSession], fake_llm: LlmFactory) -> None:
    settings = make_settings(worker_poll_seconds=0.05)
    assert (await client.get("/health")).json() == {"status": "ok"}
    not_ready = await client.get("/ready")
    assert not_ready.status_code == 503
    assert not_ready.json()["checks"]["worker"] == "no recent heartbeat"

    rec = await make_user(Role.RECRUITER)
    _, (sid,) = await _upload(client, rec, "resumes/r01_ml_intern_strong_single.pdf")
    llm, _ = fake_llm()
    stop = asyncio.Event()
    worker = asyncio.create_task(run_worker(settings, maker, llm, stop))
    for _ in range(100):
        await asyncio.sleep(0.05)
        if (await client.get(f"/screenings/{sid}", headers=rec.headers)).json()["status"] == "COMPLETED":
            break
    ready = await client.get("/ready")
    stop.set()
    await asyncio.wait_for(worker, timeout=5)
    assert ready.status_code == 200
    assert ready.json()["checks"] == {"postgres": "ok", "worker": "ok"}
    assert (await client.get(f"/screenings/{sid}", headers=rec.headers)).json()["status"] == "COMPLETED"


async def test_embedded_worker_mode_screens_inside_api_process(maker: async_sessionmaker[AsyncSession],
                                                                make_user: Callable[..., Awaitable[Actor]],
                                                                fake_llm: LlmFactory) -> None:
    from app.main import create_app

    settings = make_settings(embedded_worker=True, worker_poll_seconds=0.05)
    llm, _ = fake_llm()
    app = create_app(settings, llm=llm)
    rec = await make_user(Role.RECRUITER)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c,
    ):
        _, (sid,) = await _upload(c, rec, "resumes/r01_ml_intern_strong_single.pdf")
        status = None
        for _ in range(100):
            await asyncio.sleep(0.05)
            status = (await c.get(f"/screenings/{sid}", headers=rec.headers)).json()["status"]
            if status == "COMPLETED":
                break
        assert status == "COMPLETED"
        assert (await c.get("/ready")).status_code == 200
