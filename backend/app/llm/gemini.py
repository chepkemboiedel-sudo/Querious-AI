"""Google Gemini behind the provider interface (OD-1 interim provider, owner decision on #14).

- The API key comes only from the server-side environment variable ``GEMINI_API_KEY``
  (RC-08, AR-4, POLICY D-2). It is sent in a request header, never in the URL, and it never
  appears in logs, error text or ``repr``.
- The model name comes only from configuration, ``QUERIOUS_LLM_MODEL``. Nothing here names
  a model (OD-1 stays open).
- Calls use the lowest-randomness settings: temperature 0, top-k 1, one candidate (RC-06).
- Every failure becomes one :class:`ProviderError`, and every call has a time limit (RC-12).
- The response schema is adapted to the JSON Schema subset Gemini enforces (Issue #92):
  a string ``const`` becomes a one-value ``enum`` (Gemini enforces string enums), a non-string
  ``const`` is dropped, and ``discriminator`` keys are dropped. Without this,
  tag fields such as a plan's ``kind`` reach the model unconstrained and it invents values.
  Callers still validate every answer against their own models (H2).

The call uses the Gemini REST API through the standard library (``urllib``), so no model
SDK and no new dependency is added. Tests pass a fake ``transport`` and never touch the
network or need a key (AR-11).
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import socket
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .provider import LLMProvider, ProviderError

API_KEY_ENV = "GEMINI_API_KEY"
MODEL_ENV = "QUERIOUS_LLM_MODEL"
BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_TIMEOUT_SECONDS = 20.0  # RC-11: a typical question completes within 20 s

# Lowest-randomness settings available (RC-06, AR-10).
GENERATION_SETTINGS: dict[str, Any] = {"temperature": 0.0, "topK": 1, "candidateCount": 1}

# Keys whose values are maps of *names* (not schema keywords): a property called "const" is kept.
_NAME_MAPS = frozenset({"properties", "$defs", "definitions", "patternProperties"})
# Keys whose values are data, not schema: copied unchanged.
_DATA_KEYS = frozenset({"default", "examples", "enum"})


def gemini_schema(schema: Any) -> Any:
    """A copy of ``schema`` that Gemini enforces.

    A string ``const`` becomes a one-value ``enum``. A non-string ``const`` (such as the plan's
    ``ir_version``) is dropped rather than sent as a number enum, which Gemini may refuse; the
    caller's validation still checks it (H2). ``discriminator`` keys are dropped. The caller's
    schema is not changed, and everything else is kept as is.
    """
    if isinstance(schema, list):
        return [gemini_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "discriminator":
            continue
        if key == "const":
            if isinstance(value, str):
                out["enum"] = [value]
        elif key in _DATA_KEYS:
            out[key] = copy.deepcopy(value)
        elif key in _NAME_MAPS and isinstance(value, dict):
            out[key] = {name: gemini_schema(sub) for name, sub in value.items()}
        else:
            out[key] = gemini_schema(value)
    return out


_MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes


class TransportTimeout(Exception):
    """Raised by a transport when the call ran out of time."""


class TransportUnavailable(Exception):
    """Raised by a transport when the service could not be reached."""


# (url, headers, body, timeout seconds) -> response. Swapped for a fake in tests.
Transport = Callable[[str, dict[str, str], bytes, float], HttpResponse]


def urllib_transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> HttpResponse:
    """POST with the standard library. Exceptions carry no request details (no headers)."""
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return HttpResponse(response.status, response.read())
    except urllib.error.HTTPError as exc:
        return HttpResponse(exc.code, exc.read() if exc.fp is not None else b"")
    except (TimeoutError, socket.timeout):
        raise TransportTimeout() from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise TransportTimeout() from None
        raise TransportUnavailable() from None
    except OSError:
        raise TransportUnavailable() from None


class GeminiProvider(LLMProvider):
    """Calls Gemini's ``generateContent`` and returns its JSON answer."""

    def __init__(
        self,
        api_key: str,
        model_name: str,
        *,
        transport: Transport | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ):
        if not api_key or not api_key.strip():
            raise ProviderError(
                "not_configured", f"The LLM API key is not set. Set the {API_KEY_ENV} environment variable."
            )
        if not model_name or not _MODEL_NAME.match(model_name.strip()):
            raise ProviderError(
                "not_configured",
                f"The LLM model name is not set or not valid. Set the {MODEL_ENV} environment variable.",
            )
        self._api_key = api_key.strip()
        self.model_name = model_name.strip()
        self._transport = transport or urllib_transport
        self._timeout = timeout_seconds

    @classmethod
    def from_env(cls, *, transport: Transport | None = None) -> "GeminiProvider":
        """Build the provider from ``GEMINI_API_KEY`` and ``QUERIOUS_LLM_MODEL``."""
        return cls(
            os.environ.get(API_KEY_ENV, ""),
            os.environ.get(MODEL_ENV, ""),
            transport=transport,
        )

    def __repr__(self) -> str:  # never show the key
        return f"GeminiProvider(model_name={self.model_name!r})"

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        url = f"{BASE_URL}/models/{self.model_name}:generateContent"
        headers = {"Content-Type": "application/json", "x-goog-api-key": self._api_key}
        body = json.dumps({
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                **GENERATION_SETTINGS,
                "responseMimeType": "application/json",
                "responseJsonSchema": gemini_schema(schema),
            },
        }).encode("utf-8")

        # Exceptions are turned into a failure first and raised outside the except blocks,
        # so no original exception (which might hold request details) is chained on.
        failure: tuple[str, str] | None = None
        response: HttpResponse | None = None
        try:
            response = self._transport(url, headers, body, self._timeout)
        except TransportTimeout:
            failure = ("timeout", f"The LLM service did not answer within {self._timeout:g} seconds.")
        except TransportUnavailable:
            failure = ("unavailable", "The LLM service could not be reached.")
        except Exception:  # a transport bug must not leak details or hang the pipeline
            failure = ("unavailable", "The LLM service call failed.")
        if failure is not None or response is None:
            raise self._fail(*(failure or ("unavailable", "The LLM service call failed.")))

        if response.status == 429:
            raise self._fail("rate_limited", "The LLM service is rate-limited. Try again shortly.", response.status)
        if response.status >= 500:
            raise self._fail("unavailable", "The LLM service is unavailable.", response.status)
        if response.status >= 400:
            raise self._fail("rejected", "The LLM service refused the request.", response.status)
        if response.status != 200:
            raise self._fail("invalid_response", "The LLM service gave an unexpected answer.", response.status)
        return self._parse(response.body)

    def _parse(self, body: bytes) -> dict[str, Any]:
        answer: Any = None
        valid = True
        try:
            data = json.loads(body)
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(part.get("text", "") for part in parts)
            answer = json.loads(text)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            valid = False
        if not valid:
            raise self._fail("invalid_response", "The LLM answer was not valid JSON.")
        if not isinstance(answer, dict):
            raise self._fail("invalid_response", "The LLM answer was not one JSON object.")
        return answer

    def _fail(self, kind, message: str, status: int | None = None) -> ProviderError:
        # Messages are fixed text; the key is redacted anyway as a second line of defence.
        message = message.replace(self._api_key, "[redacted]")
        log.warning("LLM call failed: kind=%s status=%s model=%s", kind, status, self.model_name)
        return ProviderError(kind, message, status=status)
