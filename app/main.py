import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.middleware import RequestContextMiddleware
from app.routers import auth, candidates, health, jobs, screenings
from core.config import Settings, get_settings
from core.errors import AppError
from core.logging import configure_logging, get_logger, request_id_var
from db.session import make_engine, make_sessionmaker
from llm.gemini import GeminiProvider
from llm.resilience import CircuitBreaker
from llm.structured import StructuredLLM
from worker.main import run_worker

log = get_logger(__name__)
FRONTEND = Path(__file__).resolve().parent / "static" / "index.html"


def _error(status: int, code: str, message: str, headers: dict[str, str] | None = None,
           details: list[dict[str, object]] | None = None) -> JSONResponse:
    body: dict[str, object] = {"code": code, "message": message, "request_id": request_id_var.get()}
    if details:
        body["details"] = details
    return JSONResponse({"error": body}, status_code=status, headers=headers)


def create_app(settings: Settings | None = None, llm: StructuredLLM | None = None) -> FastAPI:
    """`llm` is only used with EMBEDDED_WORKER=true; tests pass a fake, production builds Gemini."""
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    if len(settings.jwt_secret.get_secret_value()) < 32:
        raise RuntimeError("JWT_SECRET must be set to at least 32 characters")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(settings)
        app.state.engine = engine
        app.state.sessionmaker = make_sessionmaker(engine)
        stop = asyncio.Event()
        worker_task = None
        if settings.embedded_worker:
            # Trade-off: one service instead of two, but screening competes with request handling
            # for the same event loop and stops whenever the host sleeps (jobs stay queued).
            worker_llm = llm or StructuredLLM(GeminiProvider(settings), settings, CircuitBreaker(
                settings.breaker_failure_threshold, settings.breaker_cooldown_seconds))
            worker_task = asyncio.create_task(run_worker(settings, app.state.sessionmaker, worker_llm, stop))
        yield
        stop.set()
        if worker_task is not None:
            await worker_task
        await engine.dispose()

    app = FastAPI(title="InternIQ", version="1.0.0", lifespan=lifespan)
    app.state.settings = settings
    app.add_middleware(RequestContextMiddleware, max_request_bytes=settings.max_request_bytes)

    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        return _error(exc.status_code, exc.code, exc.message, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        return _error(422, "validation_error", "Request validation failed", details=details)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _error(exc.status_code, "http_error", str(exc.detail), getattr(exc, "headers", None))

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled_error", error_type=type(exc).__name__)
        return _error(500, "internal_error", "Internal server error")

    for router in (health.router, auth.router, jobs.router, screenings.router, candidates.router):
        app.include_router(router)

    @app.get("/", include_in_schema=False)
    async def frontend() -> FileResponse:
        """The single-page recruiter UI. Same origin as the API, so no CORS is needed."""
        return FileResponse(FRONTEND, media_type="text/html", headers={
            "Cache-Control": "no-cache",
            "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                       "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                                       "connect-src 'self'; frame-ancestors 'none'",
        })

    return app
