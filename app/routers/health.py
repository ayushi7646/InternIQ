import asyncio
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text

from db.models import WorkerHeartbeat

router = APIRouter(tags=["health"])


@router.get("/health")
async def health() -> dict[str, str]:
    """Liveness: the process is up. No dependencies checked."""
    return {"status": "ok"}


@router.get("/ready")
async def ready(request: Request) -> JSONResponse:
    """Readiness: Postgres answers and at least one worker heartbeat is recent."""
    settings = request.app.state.settings
    checks: dict[str, str] = {}
    try:
        async with request.app.state.sessionmaker() as session:
            await asyncio.wait_for(session.execute(text("SELECT 1")), timeout=3)
            checks["postgres"] = "ok"
            last_seen = await session.scalar(select(func.max(WorkerHeartbeat.last_seen)))
        cutoff = datetime.now(UTC) - timedelta(seconds=settings.worker_heartbeat_stale_seconds)
        checks["worker"] = "ok" if last_seen and last_seen >= cutoff else "no recent heartbeat"
    except Exception as exc:  # any DB failure means not ready
        checks["postgres"] = f"error: {type(exc).__name__}"
        checks.setdefault("worker", "unknown")
    ok = all(v == "ok" for v in checks.values())
    return JSONResponse({"status": "ready" if ok else "not_ready", "checks": checks}, status_code=200 if ok else 503)
