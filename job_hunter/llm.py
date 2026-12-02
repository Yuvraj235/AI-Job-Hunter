"""Optional model-provider abstraction (none / Ollama / OpenAI-compatible).

The core system is deterministic and never needs a model. When a provider is configured,
it is used only for *constrained* choices — e.g. picking which already-verified company
sentence best fits a role — so a model can never introduce an unverified fact. Any
provider error falls back to the deterministic choice.
"""

from __future__ import annotations

import re
from typing import Protocol

import httpx

from job_hunter.config import Settings, get_settings


class LLMError(RuntimeError):
    pass


class LLMProvider(Protocol):
    name: str

    async def complete(self, prompt: str, *, system: str = "", max_tokens: int = 64) -> str: ...


class NoProvider:
    name = "none"

    async def complete(self, prompt: str, *, system: str = "", max_tokens: int = 64) -> str:
        raise LLMError("No LLM provider is configured (LLM_PROVIDER=none).")


class OllamaProvider:
    name = "ollama"

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        if not settings.ollama_model:
            raise LLMError("Set OLLAMA_MODEL (for example qwen3:8b) to use Ollama.")
        self.base = settings.ollama_base_url.rstrip("/")
        self.model = settings.ollama_model
        self.timeout = settings.llm_timeout_seconds
        self.client = client

    async def complete(self, prompt: str, *, system: str = "", max_tokens: int = 64) -> str:
        payload = {
            "model": self.model,
            "prompt": prompt,
            "system": system,
            "stream": False,
            "think": False,
            "options": {"temperature": 0, "num_predict": max_tokens},
        }
        client = self.client or httpx.AsyncClient(timeout=self.timeout)
        try:
            response = await client.post(f"{self.base}/api/generate", json=payload)
            response.raise_for_status()
            return str(response.json().get("response") or "")
        except (httpx.HTTPError, ValueError) as exc:
            raise LLMError(f"Ollama request failed: {type(exc).__name__}") from exc
        finally:
            if self.client is None:
                await client.aclose()


class OpenAIProvider:
    name = "openai"

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        if not settings.openai_api_key or not settings.openai_model:
            raise LLMError("Set OPENAI_API_KEY and OPENAI_MODEL to use the OpenAI provider.")
        self.base = settings.openai_base_url.rstrip("/")
        self.model = settings.openai_model
        self.key = settings.openai_api_key
        self.timeout = settings.llm_timeout_seconds
        self.client = client

    async def complete(self, prompt: str, *, system: str = "", max_tokens: int = 64) -> str:
        messages = ([{"role": "system", "content": system}] if system else []) + [
            {"role": "user", "content": prompt}
        ]
        client = self.client or httpx.AsyncClient(timeout=self.timeout)
        try:
            response = await client.post(
                f"{self.base}/chat/completions",
                headers={"Authorization": f"Bearer {self.key}"},
                json={"model": self.model, "messages": messages, "max_tokens": max_tokens, "temperature": 0},
            )
            response.raise_for_status()
            return str(response.json()["choices"][0]["message"]["content"] or "")
        except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
            # Never include the key or response body in the error.
            raise LLMError(f"OpenAI-compatible request failed: {type(exc).__name__}") from exc
        finally:
            if self.client is None:
                await client.aclose()


def get_provider(settings: Settings | None = None) -> LLMProvider:
    settings = settings or get_settings()
    if settings.llm_provider == "ollama":
        return OllamaProvider(settings)
    if settings.llm_provider == "openai":
        return OpenAIProvider(settings)
    return NoProvider()


async def choose_index(provider: LLMProvider, question: str, options: list[str]) -> int | None:
    """Ask the model to pick one of ``options`` by number. Returns None on any doubt."""
    if not options or isinstance(provider, NoProvider):
        return None
    numbered = "\n".join(f"{index + 1}. {option}" for index, option in enumerate(options))
    try:
        answer = await provider.complete(
            f"{question}\n\nOptions:\n{numbered}\n\nReply with the option number only.",
            system="You choose between given options. Never write anything except one option number.",
            max_tokens=8,
        )
    except LLMError:
        return None
    match = re.search(r"\d+", answer)
    if not match:
        return None
    index = int(match.group(0)) - 1
    return index if 0 <= index < len(options) else None


async def ollama_status(settings: Settings | None = None) -> dict:
    settings = settings or get_settings()
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(f"{settings.ollama_base_url.rstrip('/')}/api/tags")
            response.raise_for_status()
            models = [row.get("name") for row in response.json().get("models", [])]
    except (httpx.HTTPError, ValueError):
        return {"reachable": False, "models": [], "configured_model": settings.ollama_model}
    return {
        "reachable": True,
        "models": models,
        "configured_model": settings.ollama_model,
        "configured_model_available": settings.ollama_model in models,
    }
