import json

import pytest

from core.config import Settings
from llm.base import CircuitOpenError, PermanentLLMError, StructuredOutputError, TransientLLMError
from llm.resilience import CircuitBreaker
from llm.structured import CallRecord, StructuredLLM
from screening.schemas import InterviewQuestions, Transcription
from tests.conftest import make_settings, no_sleep
from tests.fakes import AlwaysDown, FakeProvider


def _llm(provider: object, settings: Settings, threshold: int = 5) -> StructuredLLM:
    return StructuredLLM(provider, settings, CircuitBreaker(threshold, 60), sleep=no_sleep)


async def test_valid_output_returned_and_recorded(settings: Settings) -> None:
    provider = FakeProvider(script=[json.dumps({"text": "hello"})])
    calls: list[CallRecord] = []
    result = await _llm(provider, settings).call(stage="t", system="s", contents=["p"], schema=Transcription,
                                                 calls=calls)
    assert result.text == "hello"
    assert calls[0].ok
    assert calls[0].validation_retries == 0
    assert calls[0].input_tokens == 100
    assert calls[0].cost_usd > 0


async def test_invalid_output_retried_with_error_in_prompt(settings: Settings) -> None:
    provider = FakeProvider(script=['{"wrong": 1}', json.dumps({"text": "fixed"})])
    calls: list[CallRecord] = []
    result = await _llm(provider, settings).call(stage="t", system="s", contents=["p"], schema=Transcription,
                                                 calls=calls)
    assert result.text == "fixed"
    retry_prompt = provider.calls[1][1][-1]
    assert "failed validation" in retry_prompt
    assert "text" in retry_prompt
    assert calls[0].validation_retries == 1


async def test_second_validation_failure_raises_with_raw_output(settings: Settings) -> None:
    provider = FakeProvider(script=["not json at all", '{"also": "wrong"}'])
    with pytest.raises(StructuredOutputError) as info:
        await _llm(provider, settings).call(stage="t", system="s", contents=["p"], schema=Transcription, calls=[])
    assert info.value.raw_output == '{"also": "wrong"}'
    assert len(provider.calls) == 2


async def test_context_validation_enforces_question_count(settings: Settings) -> None:
    few = json.dumps({"questions": [{"question": "Explain your project in depth?", "targets": "x",
                                     "rationale": "y"}]})
    provider = FakeProvider(script=[few, few])
    with pytest.raises(StructuredOutputError):
        await _llm(provider, settings).call(stage="q", system="s", contents=["p"], schema=InterviewQuestions,
                                            calls=[], context={"min_questions": 5, "max_questions": 8})


async def test_transient_errors_retried_then_succeed(settings: Settings) -> None:
    provider = FakeProvider(script=[TransientLLMError("429"), TransientLLMError("503"),
                                    json.dumps({"text": "ok"})])
    calls: list[CallRecord] = []
    await _llm(provider, settings).call(stage="t", system="s", contents=["p"], schema=Transcription, calls=calls)
    assert calls[0].transport_attempts == 3


async def test_transient_errors_exhaust_retries(settings: Settings) -> None:
    provider = AlwaysDown()
    calls: list[CallRecord] = []
    with pytest.raises(TransientLLMError):
        await _llm(provider, settings, threshold=100).call(stage="t", system="s", contents=["p"],
                                                           schema=Transcription, calls=calls)
    assert provider.calls == settings.llm_max_retries + 1
    assert calls[0].ok is False


async def test_permanent_error_not_retried(settings: Settings) -> None:
    provider = FakeProvider(script=[PermanentLLMError("400 bad model")])
    with pytest.raises(PermanentLLMError):
        await _llm(provider, settings).call(stage="t", system="s", contents=["p"], schema=Transcription, calls=[])
    assert len(provider.calls) == 1


async def test_breaker_opens_and_stops_calling_provider() -> None:
    settings = make_settings(llm_max_retries=10)
    provider = AlwaysDown()
    llm = _llm(provider, settings, threshold=3)
    with pytest.raises(CircuitOpenError):
        await llm.call(stage="t", system="s", contents=["p"], schema=Transcription, calls=[])
    assert provider.calls == 3  # breaker cut the retry loop short
    with pytest.raises(CircuitOpenError):
        await llm.call(stage="t", system="s", contents=["p"], schema=Transcription, calls=[])
    assert provider.calls == 3  # no call reached the provider while open
