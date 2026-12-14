import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from core.config import Settings
from core.logging import get_logger
from llm.base import (
    CircuitOpenError,
    Content,
    LLMProvider,
    LLMResponse,
    StructuredOutputError,
    TransientLLMError,
)
from llm.resilience import CircuitBreaker, backoff_delay

T = TypeVar("T", bound=BaseModel)
log = get_logger(__name__)


@dataclass
class CallRecord:
    stage: str
    model: str
    latency_ms: int
    input_tokens: int
    output_tokens: int
    transport_attempts: int
    validation_retries: int
    cost_usd: float
    ok: bool

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _format_errors(exc: ValidationError | json.JSONDecodeError) -> str:
    if isinstance(exc, json.JSONDecodeError):
        return f"Output was not valid JSON: {exc.msg} at position {exc.pos}"
    return "; ".join(f"{'.'.join(str(p) for p in e['loc']) or 'root'}: {e['msg']}" for e in exc.errors()[:10])


class StructuredLLM:
    """Every LLM call in the app goes through here:
    breaker check -> provider call with timeout -> retry transient errors with jittered backoff
    -> validate with Pydantic -> on failure retry once with the validation error in the prompt.
    Nothing unvalidated is ever returned."""

    def __init__(self, provider: LLMProvider, settings: Settings, breaker: CircuitBreaker,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._provider = provider
        self._settings = settings
        self._breaker = breaker
        self._sleep = sleep

    async def _call_with_retries(self, system: str, contents: list[Content],
                                 schema: type[BaseModel]) -> tuple[LLMResponse, int]:
        s = self._settings
        attempt = 0
        while True:
            self._breaker.before_call()
            try:
                response = await self._provider.generate(system=system, contents=contents, schema=schema)
            except TransientLLMError as exc:
                self._breaker.record_failure()
                if attempt >= s.llm_max_retries:
                    raise
                delay = backoff_delay(attempt, s.llm_backoff_base_seconds, s.llm_backoff_max_seconds)
                log.warning("llm_transient_error", error=str(exc), attempt=attempt + 1, retry_in_s=round(delay, 2))
                attempt += 1
                await self._sleep(delay)
                continue
            self._breaker.record_success()
            return response, attempt + 1

    def _cost(self, input_tokens: int, output_tokens: int) -> float:
        s = self._settings
        cost = input_tokens / 1e6 * s.llm_price_input_per_mtok + output_tokens / 1e6 * s.llm_price_output_per_mtok
        return round(cost, 6)

    async def call(self, *, stage: str, system: str, contents: list[Content], schema: type[T],
                   calls: list[CallRecord], context: dict[str, Any] | None = None) -> T:
        started = time.perf_counter()
        prompt = list(contents)
        in_tok = out_tok = transport_attempts = 0
        model = ""
        raw = ""
        for validation_round in range(self._settings.llm_validation_retries + 1):
            try:
                response, tries = await self._call_with_retries(system, prompt, schema)
            except (TransientLLMError, CircuitOpenError):
                calls.append(CallRecord(stage, model or "n/a", int((time.perf_counter() - started) * 1000),
                                        in_tok, out_tok, transport_attempts, validation_round,
                                        self._cost(in_tok, out_tok), ok=False))
                raise
            transport_attempts += tries
            in_tok += response.input_tokens
            out_tok += response.output_tokens
            model, raw = response.model, response.text
            try:
                result = schema.model_validate(json.loads(raw), context=context)
            except (ValidationError, json.JSONDecodeError) as exc:
                problems = _format_errors(exc)
                log.warning("llm_validation_failed", stage=stage, round=validation_round + 1, errors=problems[:500])
                prompt = [*contents, f"Your previous response failed validation:\n{problems}\n"
                                     "Return corrected JSON that matches the schema exactly."]
                continue
            calls.append(CallRecord(stage, model, int((time.perf_counter() - started) * 1000), in_tok, out_tok,
                                    transport_attempts, validation_round, self._cost(in_tok, out_tok), ok=True))
            log.info("llm_call", stage=stage, model=model, input_tokens=in_tok, output_tokens=out_tok,
                     validation_retries=validation_round)
            return result
        calls.append(CallRecord(stage, model, int((time.perf_counter() - started) * 1000), in_tok, out_tok,
                                transport_attempts, self._settings.llm_validation_retries,
                                self._cost(in_tok, out_tok), ok=False))
        raise StructuredOutputError(f"{stage}: output failed schema validation after retry", raw_output=raw)
