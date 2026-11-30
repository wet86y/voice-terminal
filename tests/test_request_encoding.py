"""线上正文片段复用：完整字节、失效、后台准备和图片寿命。"""
import asyncio
from copy import deepcopy
import json
import subprocess
import sys
import threading

import httpx
import pytest

from voice_terminal.providers import request_encoding as encoding
from voice_terminal.providers.request_limits import validate_body, RequestCapacityError
from voice_terminal.providers.deepseek import DeepSeekClient
from voice_terminal.session.context_frames import ContextFrame, ContextLane
from voice_terminal.session.multimodal import responses_content


def payload(text="历史中文 🧭\n\t\\\"", *, image=None):
    items = [{"role": "assistant", "content": [{"type": "input_text", "text": text}]}]
    if image is not None:
        items.append({"role": "user", "content": responses_content([
            {"type": "text", "text": "本轮图片"}, {"type": "image", "data": image, "mime_type": "image/png"}])})
    return {"model": "synthetic", "instructions": "固定前缀：中文及转义\\\"\n",
        "input": items, "reasoning": {"effort": "none"},
        "text": {"format": {"schema": {"type": "object", "additionalProperties": False}}},
        "stream": True, "max_output_tokens": 8192}


def ready_encoder(value, *, budget=48*1024**2):
    encoder = encoding.RequestBodyEncoder(budget)
    encoder.publish(encoder.prepare(value), encoder.version)
    return encoder


@pytest.mark.parametrize("text,mime", [("eA==", "image/png"), ("中文\n\\\"/", "image/自定义\""), ("eA=="*100000, "image/jpeg")],
                         ids=["small", "unicode-escaping", "large"])
def test_image_archive_reuses_prepared_url_bytes_with_original_json_semantics(monkeypatch, text, mime):
    image = encoding.PreparedImage(text, mime)
    value = {"capture_id": "fixture", "attachments": [{"base64": image, "mime_type": mime}], "facts": (False, 0, -0.0)}
    expected = encoding.json_bytes(value)
    encode = encoding.json_bytes

    def small_only(part):
        assert part is not image, "归档不能再次编码图片 Base64"
        return encode(part)

    monkeypatch.setattr(encoding, "json_bytes", small_only)
    assert encoding.prepared_json_bytes(value) == expected
    # 持久化沿用原日志的标量规则，不借用供应商的更严格数值限制。
    value["legacy_number"] = float("nan")
    leaf = lambda part: json.dumps(part, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert encoding.prepared_json_bytes(value, encode_leaf=leaf) == leaf(value)


def test_prepared_fields_history_and_image_never_reencode_unchanged_text(monkeypatch):
    image = encoding.prepare_image(b"owned-image" * 10000)
    old = payload("完整稳定历史" * 10000, image=image)
    encoder = ready_encoder(old)
    current = deepcopy(old)
    current["input"].append({"role": "user", "content": [{"type": "input_text", "text": "本轮新增\n🧭"}]})
    expected = encoding.json_bytes(current)
    called, original = [], encoding.json_bytes

    def record(value):
        if isinstance(value, str):
            called.append(value)
        return original(value)

    monkeypatch.setattr(encoding, "json_bytes", record)
    assert validate_body(current, encoder=encoder) == expected
    assert "本轮新增\n🧭" in called
    assert old["instructions"] not in called
    assert old["input"][0]["content"][0]["text"] not in called
    assert not any(value.startswith("data:image/") for value in called)
    assert max(map(len, called)) < 100
    called.clear()
    assert encoder.encode(deepcopy(current)) == expected
    assert "本轮新增\n🧭" not in called


def test_unchanged_provider_fields_and_schema_reuse_existing_version_keys(monkeypatch):
    current = payload()
    encoder = ready_encoder(current)
    expected = encoding.json_bytes(current)
    provider = DeepSeekClient(base_url="https://api.deepseek.com", model="deepseek-flash",
        api_key="synthetic", transport="responses", thinking="disabled")
    schema = current["text"]["format"]["schema"]
    schema_json = provider._request_schema_json(schema)

    def unexpected(*args):
        raise AssertionError('稳定字段命中不应创建新的嵌套版本键')

    monkeypatch.setattr(encoding, "_key", unexpected)
    assert encoder.encode(deepcopy(current)) == expected
    assert provider._request_schema_json(deepcopy(schema)) == schema_json


def test_fragment_encoding_matches_original_bytes_through_replacements_and_reset():
    import random
    rng = random.Random(7319)
    current = payload()
    encoder = ready_encoder(current)
    for index in range(160):
        current = deepcopy(current)
        current["input"].append({"role": "system", "content": [{"type": "input_text",
            "text": "".join(rng.choice('中文🧭\\\"\n\t abc') for _ in range(40))}]})
        if index % 7 == 0:
            current["input"] = current["input"][-6:]
        if index % 11 == 0:
            current["instructions"] = f"摘要换代：{index}"
            current["input"].reverse()
        current["reasoning"]["effort"] = "none" if index % 2 else "low"
        current["text"]["format"]["schema"]["additionalProperties"] = (False, 0, True, 1)[index % 4]
        if index % 5 == 0:
            current["text"]["format"]["schema"] = dict(reversed(list(current["text"]["format"]["schema"].items())))
        assert encoder.encode(current) == encoding.json_bytes(current)
    encoder.clear()
    assert encoder.snapshot is None
    assert encoder.encode(current) == encoding.json_bytes(current)


def test_cached_text_does_not_hide_envelope_type_members_or_member_order():
    original = payload("完整且不允许改写的正文")
    encoder = ready_encoder(original)
    variants = []
    changed = deepcopy(original)
    changed["input"][0] = dict(reversed(list(changed["input"][0].items())))
    variants.append(changed)
    changed = deepcopy(original)
    changed["input"][0]["content"][0] = dict(reversed(list(changed["input"][0]["content"][0].items())))
    variants.append(changed)
    changed = deepcopy(original)
    changed["input"][0]["content"][0]["text"] = False
    variants.append(changed)
    changed = deepcopy(original)
    changed["input"][0]["metadata"] = {"source": "changed"}
    variants.append(changed)
    changed = deepcopy(original)
    changed["input"][0]["content"].append({"type": "input_text", "text": "另一个完整内容块"})
    variants.append(changed)
    variants.append(dict(reversed(list(original.items()))))
    for changed in variants:
        assert encoder.encode(changed) == encoding.json_bytes(changed)


def test_unready_or_evicted_cache_keeps_original_encoding_and_capacity(monkeypatch):
    current = payload("完整材料" * 100)
    encoder = encoding.RequestBodyEncoder(1)
    assert encoder.encode(current) == encoding.json_bytes(current)
    encoder.publish(encoder.prepare(current), encoder.version)
    assert not encoder.snapshot.fields and not encoder.snapshot.items
    expected = encoding.json_bytes(current)
    monkeypatch.setattr("voice_terminal.providers.request_limits.MAX_BODY_BYTES", len(expected))
    assert validate_body(current, encoder=encoder) == expected
    monkeypatch.setattr("voice_terminal.providers.request_limits.MAX_BODY_BYTES", len(expected)-1)
    with pytest.raises(RequestCapacityError):
        validate_body(current, encoder=encoder)
    previous = encoder.version
    snapshot = encoder.prepare(current)
    encoder.clear()
    encoder.publish(snapshot, previous)
    assert encoder.snapshot is None


@pytest.mark.parametrize("number", [float("nan"), float("inf"), -float("inf")])
def test_cached_encoder_preserves_rejection_of_non_json_numbers(number):
    current = payload()
    encoder = ready_encoder(current)
    current["max_output_tokens"] = number
    with pytest.raises(ValueError):
        encoder.encode(current)


def test_image_fragment_is_immutable_shared_and_follows_transport_form():
    image = encoding.prepare_image(b"owned synthetic image")
    assert deepcopy(image) is image
    assert len(image.encoded_url) + len(image) == image.prepared_bytes
    assert image.prepared_bytes == encoding.image_prepared_size(len(b"owned synthetic image"))
    with pytest.raises(AttributeError):
        image.encoded_url = b"changed"
    current = payload(image=image)
    encoder = ready_encoder(current)
    assert encoder.encode(current) == encoding.json_bytes(current)
    part = current["input"][-1]["content"][-1]
    part["detail"] = "low"
    assert encoder.encode(current) == encoding.json_bytes(current)
    part.pop("image_url")
    part["file_id"] = "file-api-new-reference"
    assert encoder.encode(current) == encoding.json_bytes(current)
    assert b"base64" not in encoder.encode(current)
    image_url = image.url('image/custom;name="\\🧭')
    assert encoding._fragment(image_url) == encoding.json_bytes(image_url)


def test_provider_does_not_wait_for_encoding_preparation_and_reset_discards_late_result(monkeypatch):
    async def run():
        provider = DeepSeekClient(base_url="https://api.deepseek.com", model="deepseek-flash",
            api_key="synthetic", transport="responses", thinking="disabled")
        messages = [ContextFrame.make(ContextLane.HISTORY, "user", "完整正文")]
        schema = {"type": "object", "properties": {}, "additionalProperties": False}
        entered, release = threading.Event(), threading.Event()
        original = provider._body_encoder.prepare

        def held(value):
            entered.set()
            assert release.wait(2)
            return original(value)

        monkeypatch.setattr(provider._body_encoder, "prepare", held)
        provider.prepare_request_encoding(messages, schema)
        preparation = provider._encoding_preparation
        assert await asyncio.to_thread(entered.wait, 1)

        def reply(request):
            assert json.loads(request.content)["input"][0]["content"][0]["text"] == "完整正文"
            return httpx.Response(200, text='data: {"type":"response.completed","sequence_number":1,"response":{"status":"completed"}}\n\n')

        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        try:
            async def request():
                return [event async for event in provider.stream_events(messages, schema=schema)]
            await asyncio.wait_for(request(), 1)
            assert not release.is_set() and provider._body_encoder.snapshot is None
            provider.set_session_id("next-conversation")
            release.set()
            await asyncio.gather(preparation, return_exceptions=True)
            assert provider._body_encoder.snapshot is None
        finally:
            release.set()
            await provider.close()
    asyncio.run(run())


def test_hot_provider_requests_match_original_wire_bytes_and_schema_changes():
    async def run():
        provider = DeepSeekClient(base_url="https://api.deepseek.com", model="deepseek-flash",
            api_key="synthetic", transport="responses", thinking="disabled")
        schema = {"type": "object", "properties": {}, "additionalProperties": False}
        image = encoding.prepare_image(b"owned inline image")
        messages = [ContextFrame.make(ContextLane.STATIC_INSTRUCTIONS, "system", "固定指令"),
                    ContextFrame.make(ContextLane.HISTORY, "assistant", "完整历史"),
                    ContextFrame.make(ContextLane.REQUEST_TAIL, "user", [
                        {"type": "image", "data": image, "mime_type": "image/png"}])]
        provider.prepare_request_encoding(messages[:2], schema)
        await provider._encoding_preparation
        assert provider._body_encoder.snapshot is not None
        expected = []

        def reply(request):
            assert request.content == expected[-1]
            assert int(request.headers["Content-Length"]) == len(request.content)
            return httpx.Response(200, text='data: {"type":"response.completed","sequence_number":1,"response":{"status":"completed"}}\n\n')

        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        try:
            for index in range(4):
                if index == 1:
                    messages.insert(-1, ContextFrame.make(ContextLane.HISTORY, "user", "新增历史 🧭"))
                if index == 2:
                    schema["additionalProperties"] = 0
                    messages[-1]["content"][0] = {"type": "image", "file_id": "file-api-reference", "bytes": 18}
                if index == 3:
                    schema = dict(reversed(list(schema.items())))
                    messages[1]["content"] = "摘要换代后的正文"
                body = provider._responses_payload(messages, model=provider.model, schema=schema,
                    schema_name="voice_decision_v06", reasoning_effort="off", max_output_tokens=provider.max_output_tokens)
                expected.append(encoding.json_bytes(body))
                assert [event async for event in provider.stream_events(messages, schema=schema)]
            provider.clear_request_encoding()
            assert provider._body_encoder.snapshot is None and provider._schema_encoding is None
        finally:
            await provider.close()
    asyncio.run(run())


def test_listening_preparation_loads_diagnostic_dependencies_without_starting_episode():
    code = """
import asyncio, sys
from types import SimpleNamespace
from voice_terminal.agent.episode import AgentEpisodeRuntime
from voice_terminal.session.ledger import SessionLedger
from voice_terminal.session.runtime import ConversationRuntime
assert 'voice_terminal.speaker.audit' not in sys.modules
async def run():
    async def emit(*args): pass
    runtime = AgentEpisodeRuntime(None, SimpleNamespace(action_definitions=lambda: []),
        SimpleNamespace(status='IDLE'), emit, conversation=ConversationRuntime(), ledger=SessionLedger())
    await runtime.prepare_context()
    assert 'voice_terminal.speaker.audit' in sys.modules
    assert runtime.episode_id is None and runtime._heartbeat_clock is None
asyncio.run(run())
"""
    result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("blocked", ["history", "persona"])
def test_static_and_history_encoding_prepare_without_waiting_for_the_other_source(blocked, monkeypatch):
    from types import SimpleNamespace
    from voice_terminal.agent.episode import AgentEpisodeRuntime
    from voice_terminal.agent.persona import PersonaDocuments
    from voice_terminal.session.ledger import SessionLedger
    from voice_terminal.session.runtime import ConversationRuntime

    async def run():
        async def emit(*args):
            pass
        provider = DeepSeekClient(base_url="https://api.deepseek.com", model="deepseek-flash",
            api_key="synthetic", transport="responses", thinking="disabled")
        ledger = SessionLedger()
        ledger.commit_input("old", "待准备的完整历史")
        runtime = AgentEpisodeRuntime(provider, SimpleNamespace(action_definitions=lambda: []),
            SimpleNamespace(status="IDLE"), emit, conversation=ConversationRuntime(), ledger=ledger)
        entered, release, independent = asyncio.Event(), threading.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()
        if blocked == "history":
            original = ledger.prepare_model_context
            async def held():
                entered.set()
                await asyncio.to_thread(release.wait, 2)
                await original()
            monkeypatch.setattr(ledger, "prepare_model_context", held)
            original_prepare = provider.prepare_request_encoding
            def preparing(*args):
                original_prepare(*args)
                independent.set()
            monkeypatch.setattr(provider, "prepare_request_encoding", preparing)
        else:
            def load():
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(2)
                return PersonaDocuments()
            runtime.persona_loader = SimpleNamespace(load=load)
            original_prepare = provider.prepare_history_encoding
            def preparing(*args):
                original_prepare(*args)
                independent.set()
            monkeypatch.setattr(provider, "prepare_history_encoding", preparing)
        preparation = asyncio.create_task(runtime.prepare_context())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            await asyncio.wait_for(independent.wait(), 1)
            task = provider._encoding_preparation if blocked == "history" else provider._history_encoding_preparation
            await asyncio.wait_for(asyncio.shield(task), 1)
            assert not release.is_set() and not preparation.done()
            assert provider._body_encoder.snapshot is not None
            if blocked == "history":
                assert provider._body_encoder.snapshot.fields
            else:
                assert provider._body_encoder.snapshot.items
        finally:
            release.set()
            await preparation
            await provider.close()
    asyncio.run(run())
