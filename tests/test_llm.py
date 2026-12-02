import json

import httpx
import pytest

from job_hunter.config import Settings
from job_hunter.llm import (
    LLMError,
    NoProvider,
    OllamaProvider,
    OpenAIProvider,
    choose_index,
    get_provider,
)


def test_default_provider_is_none_and_core_needs_no_model():
    assert isinstance(get_provider(Settings(_env_file=None)), NoProvider)
    with pytest.raises(ValueError):
        Settings(_env_file=None, llm_provider="something-else")
    with pytest.raises(LLMError):
        OllamaProvider(Settings(_env_file=None, llm_provider="ollama", ollama_model=""))
    with pytest.raises(LLMError):
        OpenAIProvider(Settings(_env_file=None, llm_provider="openai"))


@pytest.mark.asyncio
async def test_ollama_and_openai_providers_and_constrained_choice():
    def ollama(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["model"] == "qwen3:8b" and body["options"]["temperature"] == 0
        return httpx.Response(200, json={"response": "2"})

    provider = OllamaProvider(
        Settings(_env_file=None, llm_provider="ollama", ollama_model="qwen3:8b"),
        client=httpx.AsyncClient(transport=httpx.MockTransport(ollama)),
    )
    assert await choose_index(provider, "Pick", ["a", "b", "c"]) == 1

    def openai(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer sk-test"
        return httpx.Response(200, json={"choices": [{"message": {"content": "Option 9"}}]})

    provider = OpenAIProvider(
        Settings(_env_file=None, llm_provider="openai", openai_api_key="sk-test", openai_model="m"),
        client=httpx.AsyncClient(transport=httpx.MockTransport(openai)),
    )
    assert await choose_index(provider, "Pick", ["a", "b"]) is None  # out of range → deterministic fallback

    def broken(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "secret details"})

    provider.client = httpx.AsyncClient(transport=httpx.MockTransport(broken))
    with pytest.raises(LLMError) as error:
        await provider.complete("x")
    assert "sk-test" not in str(error.value) and "secret" not in str(error.value)
    assert await choose_index(provider, "Pick", ["a", "b"]) is None
    assert await choose_index(NoProvider(), "Pick", ["a"]) is None
