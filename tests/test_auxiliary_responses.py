"""Shared Responses transport used by evidence collection and conversation handoff."""

from __future__ import annotations

import asyncio
import json

import pytest

from voice_terminal.providers.auxiliary_responses import (
    AuxiliaryResponsesProvider, AuxiliaryProviderError, AuxiliaryResponse,
)


def message(text: str) -> dict:
    return {"type": "message", "status": "completed", "content": [{"type": "output_text", "text": text}]}


class FakeResponse:
    status_code = 200

    def __init__(self, lines):
        self.lines = lines

    async def __aenter__(self): return self
    async def __aexit__(self, *_args): return None
    async def aiter_lines(self):
        for line in self.lines:
            yield line


class FakeClient:
    def __init__(self, response, *args, **kwargs): self.response = response
    def stream(self, *_args, **_kwargs): return self.response
    async def aclose(self): return None


def test_responses_adapter_commits_only_completed_output_and_normalizes_cache_usage(monkeypatch):
    async def scenario():
        streamed = [
            {"type": "response.created", "response": {"id": "private-response"}},
            {"type": "response.in_progress"},
            {"type": "response.output_item.added", "item": {"id": "private-reasoning", "type": "reasoning"}},
            {"type": "response.reasoning_text.delta", "delta": "private reasoning"},
            {"type": "response.output_item.added", "item": {"id": "private-call", "type": "function_call", "call_id": "private-call", "name": "files_search"}},
            {"type": "response.function_call_arguments.delta", "item_id": "private-call", "delta": "{\"query\":\"x\"}"},
            {"type": "response.output_text.delta", "delta": "ignore"},
            {"type": "response.output_item.done", "item": {"id": "private-call", "type": "function_call", "call_id": "private-call", "name": "files_search", "status": "completed"}},
        ]
        complete = {
            "type": "response.completed",
            "response": {
                "status": "completed", "output": [message("authoritative")],
                "usage": {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 80}},
            },
        }
        response = FakeResponse([*(f"data: {json.dumps(item)}" for item in streamed), f"data: {json.dumps(complete)}"])
        client_options = []

        def make_client(*args, **kwargs):
            client_options.append(kwargs)
            return FakeClient(response)

        monkeypatch.setattr("httpx.AsyncClient", make_client)
        provider = AuxiliaryResponsesProvider(
            base_url="https://example.test", api_key="key", model="m",
        )
        received = []
        result = await provider.complete(
            instructions="fixed", input_items=[], tools=[], reasoning_effort="none",
            on_stream=received.append,
        )
        assert result.output == (message("authoritative"),)
        assert result.usage["cached_tokens"] == 80
        assert result.usage["cache_miss_tokens"] == 20
        assert result.usage["cache_hit_ratio"] == 0.8
        assert [item["type"] for item in received] == [
            item["type"] for item in streamed
        ] + ["response.completed"]
        assert received[3]["delta"] == "private reasoning"
        assert client_options == [{"timeout": None}]
        await provider.close()

    asyncio.run(scenario())


def test_responses_adapter_rejects_stream_without_completed(monkeypatch):
    async def scenario():
        monkeypatch.setattr("httpx.AsyncClient", lambda *args, **kwargs: FakeClient(FakeResponse([
            'data: {"type":"response.output_text.delta","delta":"partial"}',
        ])))
        provider = AuxiliaryResponsesProvider(base_url="https://x", api_key="k", model="m")
        with pytest.raises(AuxiliaryProviderError):
            await provider.complete(instructions="i", input_items=[], tools=[], reasoning_effort="high")
        await provider.close()

    asyncio.run(scenario())
