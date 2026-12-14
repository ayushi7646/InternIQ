import asyncio
import contextlib
import os
import signal
import socket
from datetime import UTC, datetime

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.config import Settings, get_settings
from core.logging import configure_logging, get_logger
from db.models import WorkerHeartbeat
from db.session import make_engine, make_sessionmaker
from llm.gemini import GeminiProvider
from llm.resilience import CircuitBreaker
from llm.structured import StructuredLLM
from worker.processor import process_job
from worker.queue import ClaimedJob, claim

log = get_logger(__name__)


async def _heartbeat(maker: async_sessionmaker[AsyncSession], worker_id: str) -> None:
    async with maker() as session:
        now = datetime.now(UTC)
        await session.execute(
            insert(WorkerHeartbeat).values(worker_id=worker_id, last_seen=now)
            .on_conflict_do_update(index_elements=["worker_id"], set_={"last_seen": now})
        )
        await session.commit()


async def run_worker(settings: Settings, maker: async_sessionmaker[AsyncSession], llm: StructuredLLM,
                     stop: asyncio.Event) -> None:
    """Poll-claim-process loop. Concurrency is bounded by a semaphore so we stay inside the
    LLM provider's rate limits; on stop we finish in-flight jobs and claim nothing new."""
    worker_id = f"{socket.gethostname()}-{os.getpid()}"
    slots = asyncio.Semaphore(settings.worker_concurrency)
    in_flight: set[asyncio.Task[object]] = set()
    log.info("worker_started", worker_id=worker_id, concurrency=settings.worker_concurrency)

    async def _run(job: ClaimedJob) -> None:
        try:
            await process_job(maker, llm, settings, job)
        finally:
            slots.release()

    while not stop.is_set():
        try:
            await _heartbeat(maker, worker_id)
            free = settings.worker_concurrency - len(in_flight)
            jobs = []
            if free > 0:
                async with maker() as session:
                    jobs = await claim(session, limit=free,
                                       visibility_seconds=settings.worker_visibility_timeout_seconds,
                                       max_attempts=settings.worker_max_attempts)
            for job in jobs:
                await slots.acquire()
                task = asyncio.create_task(_run(job))
                in_flight.add(task)
                task.add_done_callback(in_flight.discard)
        except Exception:
            log.exception("worker_loop_error")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=settings.worker_poll_seconds)
    if in_flight:
        log.info("worker_draining", in_flight=len(in_flight))
        await asyncio.gather(*in_flight, return_exceptions=True)
    log.info("worker_stopped", worker_id=worker_id)


async def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    engine = make_engine(settings)
    maker = make_sessionmaker(engine)
    llm = StructuredLLM(GeminiProvider(settings), settings,
                        CircuitBreaker(settings.breaker_failure_threshold, settings.breaker_cooldown_seconds))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows event loop
            signal.signal(sig, lambda *_: stop.set())
    try:
        await run_worker(settings, maker, llm, stop)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
