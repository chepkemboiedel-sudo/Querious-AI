"""A scripted provider for tests (AR-11): no network, no key.

Give it the answers (or :class:`ProviderError`\\ s to raise) in the order they should come
back. It records every payload it receives in ``calls``, so later tests can check what
would have been sent to the model (for example that no row values are in it, H4).
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from .provider import LLMProvider, ProviderError


@dataclass(frozen=True)
class RecordedCall:
    prompt: str
    schema: dict[str, Any]


class MockProvider(LLMProvider):
    def __init__(self, responses: list[dict[str, Any] | ProviderError] | None = None,
                 *, model_name: str = "mock"):
        self.model_name = model_name
        self._responses = list(responses or [])
        self.calls: list[RecordedCall] = []

    def add_response(self, response: dict[str, Any] | ProviderError) -> None:
        self._responses.append(response)

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(RecordedCall(prompt, copy.deepcopy(schema)))
        if not self._responses:
            raise ProviderError("unavailable", "The mock provider has no scripted response left.")
        response = self._responses.pop(0)
        if isinstance(response, ProviderError):
            raise response
        return copy.deepcopy(response)
