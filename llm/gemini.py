import asyncio

import httpx
import httpx2
from google import genai
from google.genai import errors, types
from pydantic import BaseModel

from core.config import Settings
from llm.base import Content, LLMResponse, PdfDocument, PermanentLLMError, TransientLLMError
from llm.schema import gemini_schema

_RETRYABLE_CODES = {408, 429, 500, 502, 503, 504}


class GeminiProvider:
    """Thin adapter over the google-genai SDK. Retries, breaker and validation live in
    llm.structured, so this class only translates calls and errors."""

    def __init__(self, settings: Settings) -> None:
        key = settings.gemini_api_key.get_secret_value()
        if not key:
            raise PermanentLLMError("GEMINI_API_KEY is not set")
        # SDK-level retries disabled: our own retry loop owns backoff and the circuit breaker.
        self._client = genai.Client(
            api_key=key,
            http_options=types.HttpOptions(base_url=settings.gemini_base_url or None,
                                           retry_options=types.HttpRetryOptions(attempts=1)),
        )
        self._settings = settings

    def _parts(self, contents: list[Content]) -> list[types.Part]:
        parts = []
        for item in contents:
            if isinstance(item, PdfDocument):
                parts.append(types.Part.from_bytes(data=item.data, mime_type="application/pdf"))
            else:
                parts.append(types.Part.from_text(text=item))
        return parts

    async def generate(self, *, system: str, contents: list[Content], schema: type[BaseModel]) -> LLMResponse:
        s = self._settings
        # A negative budget leaves thinking at the model's default (newer Gemini generations
        # manage thinking themselves and may reject an explicit budget).
        thinking = (types.ThinkingConfig(thinking_budget=s.llm_thinking_budget)
                    if s.llm_thinking_budget >= 0 else None)
        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=s.llm_temperature,
            response_mime_type="application/json",
            response_json_schema=gemini_schema(schema),
            thinking_config=thinking,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        try:
            response = await asyncio.wait_for(
                self._client.aio.models.generate_content(
                    model=s.gemini_model,
                    contents=[types.Content(role="user", parts=self._parts(contents))],
                    config=config,
                ),
                timeout=s.llm_timeout_seconds,
            )
        except TimeoutError as exc:
            raise TransientLLMError(f"Gemini call timed out after {s.llm_timeout_seconds}s") from exc
        except errors.APIError as exc:
            if exc.code in _RETRYABLE_CODES:
                raise TransientLLMError(f"Gemini HTTP {exc.code}") from exc
            raise PermanentLLMError(f"Gemini HTTP {exc.code}: {exc.message}") from exc
        except (httpx.TransportError, httpx2.TransportError) as exc:  # the SDK may use either client
            raise TransientLLMError(f"Gemini network error: {type(exc).__name__}") from exc
        usage = response.usage_metadata
        return LLMResponse(
            text=response.text or "",
            model=s.gemini_model,
            input_tokens=(usage.prompt_token_count or 0) if usage else 0,
            output_tokens=((usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)) if usage else 0,
        )
