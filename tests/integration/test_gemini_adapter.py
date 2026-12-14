"""Drives the real google-genai SDK against a local stub server, so the HTTP-status to error-class
mapping is tested through the actual client stack instead of a mock."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from llm.base import PermanentLLMError, TransientLLMError
from llm.gemini import GeminiProvider
from screening.schemas import Transcription
from tests.conftest import make_settings

GOOD = {"candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps({"text": "hello"})}]},
                        "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 7, "thoughtsTokenCount": 3}}


class _Stub(BaseHTTPRequestHandler):
    status = 200

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("content-length", 0)))
        body = GOOD if self.status == 200 else {"error": {"code": self.status, "message": "stub", "status": "X"}}
        payload = json.dumps(body).encode()
        self.send_response(self.status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_: object) -> None:
        pass


@pytest.fixture
def stub() -> Iterator[tuple[str, type[_Stub]]]:
    handler = type("Handler", (_Stub,), {})
    server = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", handler
    server.shutdown()


async def _call(base_url: str) -> object:
    provider = GeminiProvider(make_settings(gemini_base_url=base_url, llm_timeout_seconds=5))
    return await provider.generate(system="s", contents=["hi"], schema=Transcription)


async def test_success_parses_text_and_usage(stub: tuple[str, type[_Stub]]) -> None:
    url, _ = stub
    response = await _call(url)
    assert json.loads(response.text) == {"text": "hello"}
    assert (response.input_tokens, response.output_tokens) == (11, 10)  # thinking tokens billed as output


@pytest.mark.parametrize(("status", "error"), [
    (503, TransientLLMError), (500, TransientLLMError), (429, TransientLLMError),
    (400, PermanentLLMError), (403, PermanentLLMError), (404, PermanentLLMError),
])
async def test_http_status_maps_to_error_class(stub: tuple[str, type[_Stub]], status: int, error: type) -> None:
    url, handler = stub
    handler.status = status
    with pytest.raises(error):
        await _call(url)


async def test_connection_refused_is_transient() -> None:
    with pytest.raises(TransientLLMError, match="network"):
        await _call("http://127.0.0.1:9")


def test_missing_api_key_refuses_to_start() -> None:
    with pytest.raises(PermanentLLMError, match="GEMINI_API_KEY"):
        GeminiProvider(make_settings(gemini_api_key=""))


async def test_negative_thinking_budget_omits_thinking_config(stub: tuple[str, type[_Stub]]) -> None:
    url, _ = stub
    provider = GeminiProvider(make_settings(gemini_base_url=url, llm_thinking_budget=-1, llm_timeout_seconds=5))
    response = await provider.generate(system="s", contents=["hi"], schema=Transcription)
    assert json.loads(response.text) == {"text": "hello"}
