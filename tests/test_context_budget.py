"""主语音预算：官方用量优先，缺失后的线程估算不影响请求发送。"""
import asyncio
import json

import pytest

from tests.test_observation_main_voice_requests import main_voice
from voice_terminal.agent import context_budget
from voice_terminal.session.ledger import SessionLedger


class Provider:
    transport = "responses"

    def __init__(self, usage):
        self.usage = usage
        self.started = False
        self.finished = False

    async def stream_events(self, messages, *, json_mode=False):
        self.started = True
        yield {"type": "content", "text": json.dumps({
            "speak": {"state": "wait", "controls": [], "text": ""}, "actions": []})}
        if self.usage is not None:
            yield {"type": "usage", "usage": {"prompt_tokens": self.usage}}
        self.finished = True
        yield {"type": "finish", "reason": "stop"}


@pytest.mark.parametrize("usage", [250000, None, 0, -1, True])
def test_budget_is_updated_after_send_and_local_count_only_covers_missing_usage(monkeypatch, usage):
    async def scenario():
        calls = []
        provider = Provider(usage)
        runtime, _ = main_voice(provider, SessionLedger())
        runtime.last_turn_id = "turn"
        runtime.inputs["turn"] = {"text": "完整的新输入", "final": True}

        def estimate(*_args):
            assert provider.started and provider.finished
            calls.append("estimate")
            return 123

        monkeypatch.setattr(context_budget, "estimate_context", estimate)
        identity = (runtime.episode_id, "request")
        assert await runtime._step(identity, {"USER_INPUT_FINALIZED"}) == "completed"
        await asyncio.gather(*tuple(runtime._background_tools))
        official = type(usage) is int and usage > 0
        assert calls == ([] if official else ["estimate"])
        assert runtime.context_token_estimate == (usage if official else 123)
        assert runtime.context_usage_percent == pytest.approx(runtime.context_token_estimate * 100 / 272000)

    asyncio.run(scenario())


@pytest.mark.parametrize("invalidation", ["request", "epoch", "session"])
def test_late_background_budget_cannot_overwrite_newer_state(monkeypatch, invalidation):
    async def scenario():
        runtime, _ = main_voice(Provider(None), SessionLedger())
        runtime.ledger.model_context_messages()
        owner = (runtime.episode_id, "request-a", 1)
        runtime._context_budget_owner = owner
        runtime.context_token_estimate = 456

        def estimate(*_args):
            return 999

        monkeypatch.setattr(context_budget, "estimate_context", estimate)
        runtime._start_context_budget_fallback(runtime.provider, [], {}, owner, None)
        if invalidation == "request":
            runtime._context_budget_owner = (runtime.episode_id, "request-b", 1)
        elif invalidation == "epoch":
            runtime.ledger._model_generation.epoch += 1
        else:
            runtime.episode_id = "new-session"
        await asyncio.gather(*tuple(runtime._background_tools))
        assert runtime.context_token_estimate == 456

    asyncio.run(scenario())


def test_official_usage_crossing_soft_line_starts_existing_background_compaction():
    async def scenario():
        provider = Provider(250000)
        started = asyncio.Event()
        release = asyncio.Event()

        async def summarize(_messages):
            started.set()
            await release.wait()
            return {"interaction_summary": "已闭合历史摘要", "observation_summary": ""}

        provider.summarize_context = summarize
        ledger = SessionLedger()
        ledger.commit_input("closed", "上一轮原文")
        runtime, _ = main_voice(provider, ledger)
        runtime.last_turn_id = "current"
        assert await runtime._step((runtime.episode_id, "request"), {"USER_INPUT_FINALIZED"}) == "completed"
        await asyncio.wait_for(started.wait(), 1)
        assert runtime.context_token_estimate == 250000
        assert ledger._model_generation.through_seq == 0
        release.set()
        await asyncio.gather(*tuple(runtime._background_tools))
        assert ledger._model_generation.pending_result is not None

    asyncio.run(scenario())
