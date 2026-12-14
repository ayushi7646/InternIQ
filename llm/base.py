from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel


class LLMError(Exception):
    pass


class TransientLLMError(LLMError):
    """Timeouts, 429, 5xx, network errors: worth retrying."""


class PermanentLLMError(LLMError):
    """Bad request, auth failure, unknown model: retrying will not help."""


class CircuitOpenError(LLMError):
    """The provider is failing; calls are refused until the cooldown passes."""


class StructuredOutputError(LLMError):
    """Output still failed schema validation after the allowed retries."""

    def __init__(self, message: str, raw_output: str) -> None:
        super().__init__(message)
        self.raw_output = raw_output


@dataclass(frozen=True)
class PdfDocument:
    data: bytes


Content = str | PdfDocument


@dataclass(frozen=True)
class LLMResponse:
    text: str
    model: str
    input_tokens: int
    output_tokens: int


class LLMProvider(Protocol):
    async def generate(
        self, *, system: str, contents: list[Content], schema: type[BaseModel]
    ) -> LLMResponse: ...
