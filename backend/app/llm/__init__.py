"""LLM provider interface. The only package allowed to import a model SDK (H13).

``provider`` holds the interface and the one error type, ``gemini`` the interim provider
(OD-1), ``mock`` the scripted provider every test uses (AR-11). Nothing here imports
``app.pipeline``.
"""

from .provider import LLMProvider


def default_provider() -> LLMProvider:
    """The configured provider: Gemini from the environment (OD-1, interim). Callers never name it.

    Raises ``ProviderError("not_configured", ...)`` when the key or model name is missing.
    """
    from .gemini import GeminiProvider

    return GeminiProvider.from_env()
