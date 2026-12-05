"""The LLM provider interface 🔒 (ARCHITECTURE.md Section 5; RC-16, RC-12, DD-01, H13).

Every model call in Querious goes through :class:`LLMProvider`. The ambiguity check and the
planner receive a provider and call ``complete_json(prompt, schema)``; they never import a
model SDK or know which provider is behind it, so the model can change without touching
pipeline logic (RC-16). This package imports nothing from ``app.pipeline``.

The interface carries only what the caller puts in ``prompt`` and ``schema``. What may go
into a prompt is the caller's responsibility and is limited by H4 / AR-3.

Every failure of a provider call is raised as :class:`ProviderError` with a ``kind``, so the
pipeline can show a clear service error instead of hanging or a partial answer (RC-12).
Error text never contains the API key (RC-08, AR-4).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Literal

ProviderErrorKind = Literal[
    "not_configured",   # the key or the model name is missing or unusable
    "unavailable",      # the service could not be reached or failed (network, 5xx)
    "rate_limited",     # the service refused because of rate or quota limits (429)
    "timeout",          # no answer within the time limit
    "rejected",         # the service refused the request (other 4xx)
    "invalid_response", # the answer was not one JSON object
]


class ProviderError(Exception):
    """A model call failed. ``kind`` says how; the message is safe to log and show."""

    def __init__(self, kind: ProviderErrorKind, message: str, *, status: int | None = None):
        self.kind = kind
        self.status = status
        super().__init__(message)


class LLMProvider(ABC):
    """One model behind one method. Implementations: ``GeminiProvider``, ``MockProvider``."""

    #: Identifier of the model in use, recorded with each audit record (RC-09, POLICY E-3).
    model_name: str

    @abstractmethod
    def complete_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        """Send ``prompt`` and return the model's answer as one JSON object.

        ``schema`` is the JSON Schema the answer should follow (for example the query-plan
        schema). The answer is *not* validated here: the caller validates it, because only
        the caller knows the contract. Raises :class:`ProviderError` on any failure.
        """
