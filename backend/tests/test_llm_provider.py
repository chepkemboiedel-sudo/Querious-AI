"""The LLM provider interface, the Gemini provider and the mock (TMP-02; RC-08, RC-12, RC-16, DD-01, H13).

No test here touches the network or needs a real key (AR-11): Gemini gets a fake transport,
and the standard-library transport is tested with ``urlopen`` replaced.
"""

from __future__ import annotations

import ast
import inspect
import json
import logging
import socket
import urllib.error
from pathlib import Path

import pytest

from app.llm import gemini
from app.llm.gemini import (
    API_KEY_ENV,
    MODEL_ENV,
    GeminiProvider,
    HttpResponse,
    TransportTimeout,
    TransportUnavailable,
    urllib_transport,
)
from app.llm.mock import MockProvider, RecordedCall
from app.llm.provider import LLMProvider, ProviderError

LLM_DIR = Path(__file__).resolve().parents[1] / "app" / "llm"
FAKE_KEY = "test-key-NOT-REAL-7f3a9c"
FAKE_MODEL = "configured-model-001"
SCHEMA = {"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]}


def gemini_body(answer_text: str) -> bytes:
    return json.dumps({"candidates": [{"content": {"parts": [{"text": answer_text}]}}]}).encode()


class FakeTransport:
    """Records each request and returns a scripted response or raises a scripted error."""

    def __init__(self, result):
        self.result = result
        self.requests: list[tuple[str, dict[str, str], dict, float]] = []

    def __call__(self, url, headers, body, timeout):
        self.requests.append((url, headers, json.loads(body), timeout))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(API_KEY_ENV, FAKE_KEY)
    monkeypatch.setenv(MODEL_ENV, FAKE_MODEL)


# --- the interface -----------------------------------------------------------------------

def test_interface_is_complete_json_prompt_schema_returning_dict() -> None:
    method = LLMProvider.complete_json
    assert getattr(method, "__isabstractmethod__", False)
    assert list(inspect.signature(method).parameters) == ["self", "prompt", "schema"]
    assert issubclass(GeminiProvider, LLMProvider)
    assert issubclass(MockProvider, LLMProvider)


# --- Gemini: configuration ---------------------------------------------------------------

def test_key_and_model_come_from_the_environment(env) -> None:
    transport = FakeTransport(HttpResponse(200, gemini_body('{"x": 1}')))
    provider = GeminiProvider.from_env(transport=transport)
    assert provider.model_name == FAKE_MODEL
    assert provider.complete_json("hello", SCHEMA) == {"x": 1}

    url, headers, _, _ = transport.requests[0]
    assert url.endswith(f"/models/{FAKE_MODEL}:generateContent")
    assert url.startswith("https://")
    assert headers["x-goog-api-key"] == FAKE_KEY


def test_key_is_sent_only_in_a_header(env) -> None:
    transport = FakeTransport(HttpResponse(200, gemini_body('{"x": 1}')))
    GeminiProvider.from_env(transport=transport).complete_json("hello", SCHEMA)
    url, _, body, _ = transport.requests[0]
    assert FAKE_KEY not in url
    assert FAKE_KEY not in json.dumps(body)


def test_no_model_name_is_hard_coded() -> None:
    # OD-1 is open: no string in app/llm names a Gemini (or any vendor) model.
    model_like = ("gemini-", "gpt-", "claude-", "models/gemini")
    for path in LLM_DIR.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                lowered = node.value.lower()
                assert not any(m in lowered for m in model_like), (path.name, node.value)


@pytest.mark.parametrize("unset, named", [(API_KEY_ENV, API_KEY_ENV), (MODEL_ENV, MODEL_ENV)])
def test_missing_configuration_is_a_clear_error(env, monkeypatch, unset, named) -> None:
    monkeypatch.delenv(unset)
    with pytest.raises(ProviderError) as info:
        GeminiProvider.from_env(transport=FakeTransport(AssertionError("must not be called")))
    assert info.value.kind == "not_configured"
    assert named in str(info.value)


def test_blank_key_is_a_clear_error(env, monkeypatch) -> None:
    monkeypatch.setenv(API_KEY_ENV, "   ")
    with pytest.raises(ProviderError) as info:
        GeminiProvider.from_env()
    assert info.value.kind == "not_configured"
    assert API_KEY_ENV in str(info.value)


@pytest.mark.parametrize("model", ["../other", "a/b", "model?key=x", "has space"])
def test_model_name_cannot_change_the_url(env, monkeypatch, model) -> None:
    monkeypatch.setenv(MODEL_ENV, model)
    with pytest.raises(ProviderError) as info:
        GeminiProvider.from_env()
    assert info.value.kind == "not_configured"


# --- Gemini: lowest randomness (RC-06) ---------------------------------------------------

def test_calls_use_the_lowest_randomness_settings(env) -> None:
    transport = FakeTransport(HttpResponse(200, gemini_body('{"x": 1}')))
    GeminiProvider.from_env(transport=transport).complete_json("hello", SCHEMA)
    _, _, body, _ = transport.requests[0]
    config = body["generationConfig"]
    assert config["temperature"] == 0
    assert config["topK"] == 1
    assert config["candidateCount"] == 1
    assert config["responseMimeType"] == "application/json"
    assert config["responseJsonSchema"] == SCHEMA
    assert body["contents"] == [{"role": "user", "parts": [{"text": "hello"}]}]


# --- Gemini: failures become one typed error (RC-12) -------------------------------------

@pytest.mark.parametrize("result, kind", [
    (HttpResponse(429, b'{"error": "quota"}'), "rate_limited"),
    (HttpResponse(500, b""), "unavailable"),
    (HttpResponse(503, b"overloaded"), "unavailable"),
    (TransportUnavailable(), "unavailable"),
    (TransportTimeout(), "timeout"),
    (RuntimeError("transport bug"), "unavailable"),
    (HttpResponse(400, b'{"error": "bad"}'), "rejected"),
    (HttpResponse(403, b""), "rejected"),
    (HttpResponse(204, b""), "invalid_response"),
    (HttpResponse(200, b"not json"), "invalid_response"),
    (HttpResponse(200, b'{"candidates": []}'), "invalid_response"),
    (HttpResponse(200, gemini_body("not json")), "invalid_response"),
    (HttpResponse(200, gemini_body("[1, 2]")), "invalid_response"),
])
def test_failures_raise_one_typed_provider_error(env, result, kind) -> None:
    provider = GeminiProvider.from_env(transport=FakeTransport(result))
    with pytest.raises(ProviderError) as info:
        provider.complete_json("hello", SCHEMA)
    assert info.value.kind == kind
    assert info.value.__cause__ is None and info.value.__context__ is None


def test_every_call_has_a_time_limit(env) -> None:
    transport = FakeTransport(HttpResponse(200, gemini_body('{"x": 1}')))
    GeminiProvider.from_env(transport=transport).complete_json("hello", SCHEMA)
    timeout = transport.requests[0][3]
    assert 0 < timeout <= gemini.DEFAULT_TIMEOUT_SECONDS


# --- the standard-library transport, without the network ---------------------------------

@pytest.mark.parametrize("raised, expected", [
    (socket.timeout("timed out"), TransportTimeout),
    (TimeoutError(), TransportTimeout),
    (urllib.error.URLError(socket.timeout("timed out")), TransportTimeout),
    (urllib.error.URLError("Name or service not known"), TransportUnavailable),
    (ConnectionResetError(), TransportUnavailable),
])
def test_urllib_transport_maps_errors_and_passes_the_timeout(monkeypatch, raised, expected) -> None:
    seen = {}

    def fake_urlopen(request, timeout):
        seen["timeout"] = timeout
        raise raised

    monkeypatch.setattr(gemini.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(expected) as info:
        urllib_transport("https://example.invalid/x", {"x-goog-api-key": FAKE_KEY}, b"{}", 3.0)
    assert seen["timeout"] == 3.0
    assert info.value.__context__ is None or info.value.__suppress_context__


def test_urllib_transport_returns_http_errors_as_responses(monkeypatch) -> None:
    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", {}, None)

    monkeypatch.setattr(gemini.urllib.request, "urlopen", fake_urlopen)
    response = urllib_transport("https://example.invalid/x", {}, b"{}", 1.0)
    assert response.status == 429


# --- the key never appears in logs or error text (RC-08, AR-4) ---------------------------

@pytest.mark.parametrize("result", [
    HttpResponse(429, f'{{"error": "{FAKE_KEY}"}}'.encode()),
    HttpResponse(500, FAKE_KEY.encode()),
    HttpResponse(400, FAKE_KEY.encode()),
    HttpResponse(200, gemini_body(f"not json {FAKE_KEY}")),
    TransportTimeout(),
    TransportUnavailable(),
    RuntimeError(f"failed with key {FAKE_KEY}"),
])
def test_key_never_appears_in_errors_or_logs(env, caplog, result) -> None:
    caplog.set_level(logging.DEBUG)
    provider = GeminiProvider.from_env(transport=FakeTransport(result))
    with pytest.raises(ProviderError) as info:
        provider.complete_json("hello", SCHEMA)
    error = info.value
    assert FAKE_KEY not in str(error)
    assert FAKE_KEY not in repr(error)
    assert FAKE_KEY not in caplog.text
    assert error.__cause__ is None and error.__context__ is None  # nothing chained that holds it
    assert caplog.records, "the failure is logged (without the key)"


def test_key_never_appears_in_repr_or_config_errors(env, monkeypatch, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    provider = GeminiProvider.from_env()
    assert FAKE_KEY not in repr(provider)
    assert FAKE_KEY not in str(provider)

    monkeypatch.setenv(MODEL_ENV, "bad/model")
    with pytest.raises(ProviderError) as info:
        GeminiProvider.from_env()
    assert FAKE_KEY not in str(info.value)
    assert FAKE_KEY not in caplog.text


# --- the mock provider -------------------------------------------------------------------

def test_mock_returns_scripted_responses_in_order_and_records_payloads() -> None:
    mock = MockProvider([{"a": 1}, {"b": 2}])
    assert mock.complete_json("first", SCHEMA) == {"a": 1}
    assert mock.complete_json("second", {"type": "object"}) == {"b": 2}
    assert mock.calls == [RecordedCall("first", SCHEMA), RecordedCall("second", {"type": "object"})]


def test_mock_raises_scripted_errors_and_runs_out_with_a_provider_error() -> None:
    mock = MockProvider([ProviderError("rate_limited", "slow down")])
    with pytest.raises(ProviderError) as info:
        mock.complete_json("p", SCHEMA)
    assert info.value.kind == "rate_limited"
    with pytest.raises(ProviderError) as info:
        mock.complete_json("p", SCHEMA)
    assert info.value.kind == "unavailable"
    assert len(mock.calls) == 2


def test_mock_records_copies_so_later_changes_do_not_rewrite_history() -> None:
    schema = {"type": "object"}
    answer = {"a": [1]}
    mock = MockProvider([answer])
    returned = mock.complete_json("p", schema)
    schema["type"] = "changed"
    returned["a"].append(2)
    assert mock.calls[0].schema == {"type": "object"}
    assert answer == {"a": [1]}


# --- boundaries (H13, ARCHITECTURE Section 4) --------------------------------------------

def _imports(path: Path) -> list[str]:
    names = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.append(node.module)
    return names


def test_llm_imports_nothing_from_pipeline() -> None:
    files = list(LLM_DIR.glob("*.py"))
    assert files
    for path in files:
        for name in _imports(path):
            assert not (name == "app.pipeline" or name.startswith("app.pipeline.")), path.name
            assert not name.startswith("pipeline"), path.name
