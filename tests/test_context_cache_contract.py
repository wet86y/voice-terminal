from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from voice_terminal.agent.decision_schema import decision_schema
from voice_terminal.agent.episode import AgentEpisodeRuntime, RecoverySignal
from voice_terminal.agent.options import AgentOptions
from voice_terminal.agent.prompts import CONVERSATION_BEHAVIOR_PROMPT, SPEECH_QUEUE_DECISION_PROMPT
from voice_terminal.providers.deepseek import DeepSeekClient
from voice_terminal.session.context import (
    CURRENT_USER_INPUT_TYPE, FINAL_OUTPUT_CONSTRAINT, SPEECH_QUEUE_TASK,
    SPEECH_QUEUE_TASK_KIND, VOICE_REQUEST_CONTEXT_TYPE, CurrentInput,
    LLMContextProjector, consolidate_request_tail,
)
from voice_terminal.session.context_frames import ContextFrame, ContextLane
from voice_terminal.session.contracts import DeliveryReport
from voice_terminal.session.ledger import SessionLedger
from voice_terminal.session.runtime import ConversationRuntime


def _runtime_state_frame(snapshot):
    # runtime_state（运行状态）必须是带有 runtime（运行信息）与 speech（语音状态）的 JSON 对象。
    return ContextFrame.make(
        ContextLane.REQUEST_TAIL, "system",
        "当前轮运行状态：" + json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")),
        context_kind="runtime_state",
    )


def _request_packet(messages):
    # voice_request_context（语音请求上下文）现在直接承载根级原生 JSON。
    frame = next(
        item for item in messages
        if ContextFrame.kind_of(item) == VOICE_REQUEST_CONTEXT_TYPE
    )
    return json.loads(frame["content"])


def _current_input(messages):
    # current_user_input（当前用户输入）单独保留为动态用户帧。
    frame = next(
        item for item in messages
        if ContextFrame.kind_of(item) == CURRENT_USER_INPUT_TYPE
    )
    return json.loads(frame["content"])


def test_wire_history_prefix_survives_alternating_voice_and_observation_updates(monkeypatch):
    from datetime import datetime
    from voice_terminal.session.ledger import SessionLedgerEntry
    moment = ['2026-12-05T12:00:00+08:00']
    monkeypatch.setattr('voice_terminal.session.ledger.utc_now_iso', lambda: moment[0])
    ledger = SessionLedger()
    episode = AgentEpisodeRuntime(None, SimpleNamespace(action_definitions=lambda: []),
        SimpleNamespace(speak_snapshot={"queue_status": "empty", "text_only_queue": True}),
        lambda *_: None, ledger=ledger, conversation=ConversationRuntime())
    ledger.commit_input('voice-a', '陪我看看游戏')
    prior = None
    for index, kind in enumerate(['observation_note', 'input', 'speech', 'observation_note', 'input'], 1):
        moment[0] = f'2026-12-05T12:00:0{index}+08:00'
        if kind == 'input':
            ledger.commit_input(f'voice-{index}', '嗯')
        elif kind == 'speech':
            ledger.commit_delivery('speech-a', '已经看到画面', DeliveryReport(status='full', termination='completed', heard_text='已经看到画面'))
        else:
            ledger._append_entry(SessionLedgerEntry(kind, f'观察发现{index}：' + '游戏战斗资料。' * 2000,
                {'occurred_at': moment[0], 'capture_sort_at': datetime.fromisoformat(moment[0]).timestamp(), 'capture_sequence': index}))
        messages = episode.messages({'USER_INPUT_FINALIZED'})
        stable = [frame for frame in messages if ContextFrame.lane_of(frame) != ContextLane.REQUEST_TAIL]
        wire = DeepSeekClient._responses_payload(stable, model='deepseek-flash', schema=decision_schema([]),
            schema_name='decision', reasoning_effort='none', max_output_tokens=100)
        if prior is not None:
            assert wire['instructions'] == prior['instructions']
            assert wire['input'][:len(prior['input'])] == prior['input']
        assert all(not any(key.startswith(('observation_sort_', 'history_sort_')) for key in item) for item in wire['input'])
        prior = wire


def test_pending_material_reminder_is_transient_and_never_enters_history_or_wakes():
    ledger = SessionLedger()
    ledger.commit_input('old', '已经入账的原话')
    observation = SimpleNamespace(preparation_pending=True, request_frames=lambda: [])
    ledger.screen_observation = observation
    runtime = AgentEpisodeRuntime(None, SimpleNamespace(action_definitions=lambda: []),
        SimpleNamespace(speak_snapshot={"queue_status": "empty", "text_only_queue": True}),
        lambda *_: None, ledger=ledger, conversation=ConversationRuntime())
    first = runtime.messages({'USER_INPUT_FINALIZED'})
    assert '部分观察材料或参照尚在准备' in _request_packet(first)['runtime']['pending_context'][0]
    history = [frame for frame in first if ContextFrame.lane_of(frame) == ContextLane.HISTORY]
    assert 'pending_context' not in str(history) and not runtime.pending
    observation.preparation_pending = False
    second = runtime.messages({'USER_INPUT_FINALIZED'})
    assert 'pending_context' not in _request_packet(second)['runtime']
    assert history == [frame for frame in second if ContextFrame.lane_of(frame) == ContextLane.HISTORY]
    assert 'pending_context' not in str(ledger.model_context_messages()) and not runtime.pending


def test_dsh_five_slot_observation_only_changes_the_wire_request_tail():
    from voice_terminal.dsh.activity_observation import DshActivityObservation

    observation = DshActivityObservation()
    current = {"activation_id": "active-dsh", "text": observation.progress("第一阶段正在核对")}
    ledger = SessionLedger()
    ledger.commit_input("turn-a", "现在进行到哪里？")
    ledger.set_shadow_runtime_state(available=True, active=True, activation_id=current["activation_id"])
    registry = SimpleNamespace(action_definitions=lambda: [], shadow_observation_snapshot=lambda: dict(current))
    runtime = AgentEpisodeRuntime(None, registry,
        SimpleNamespace(speak_snapshot={"queue_status": "empty", "text_only_queue": True}),
        lambda *_: None, ledger=ledger, conversation=ConversationRuntime())
    runtime.last_turn_id = "turn-a"
    before_entries = list(ledger.entries)
    before_frames = list(ledger._shadow_frames)
    first = runtime.messages({"USER_INPUT_FINALIZED"})
    static_digest, history_digest = runtime.static_context_digest, runtime.history_context_digest
    frozen = dict(current)
    current["text"] = observation.progress("第二阶段开始验证")
    second = runtime.messages({"USER_INPUT_FINALIZED"})
    assert _request_packet(first)["shadow"]["activity_observation"] == frozen["text"]
    assert _request_packet(second)["shadow"]["activity_observation"] == current["text"]
    assert "不进入主语音对话历史" in current["text"]
    assert ledger.entries == before_entries and ledger._shadow_frames == before_frames
    assert "第二阶段开始验证" not in str(ledger.model_context_messages())
    assert runtime.static_context_digest == static_digest and runtime.history_context_digest == history_digest
    wire = []
    for frames in (first, second):
        payload = DeepSeekClient._responses_payload(frames, model="deepseek", schema=decision_schema([]),
            schema_name="decision", reasoning_effort="none", max_output_tokens=100)
        serialized = json.dumps(payload, ensure_ascii=False)
        expected = "第一阶段正在核对" if frames is first else "第二阶段开始验证"
        assert serialized.count(expected) == 1
        assert expected not in payload["instructions"]
        assert "active-dsh" not in serialized
        assert ContextFrame.kind_of(frames[-1]) == "output_constraint"
        wire.append(payload)
    assert wire[0]["instructions"] == wire[1]["instructions"]
    assert wire[0]["text"] == wire[1]["text"], "动态观察不改变输出 Schema"
    stable_count = sum(ContextFrame.lane_of(frame) in {ContextLane.SUMMARY, ContextLane.HISTORY} for frame in first)
    assert stable_count > 0
    assert wire[0]["input"][:stable_count] == wire[1]["input"][:stable_count]
    assert not runtime.pending

    ledger.set_shadow_runtime_state(active=True, activation_id="replacement")
    stale = runtime.messages({"USER_INPUT_FINALIZED"}, shadow_observation=frozen)
    assert "activity_observation" not in _request_packet(stale)["shadow"]
    ledger.set_shadow_runtime_state(active=False)
    assert "activity_observation" not in _request_packet(runtime.messages({"USER_INPUT_FINALIZED"}))["shadow"]


def test_responses_projects_only_static_frames_to_instructions_and_hides_lanes():
    payload = DeepSeekClient._responses_payload(
        [
            ContextFrame.make(ContextLane.STATIC_INSTRUCTIONS, "system", "stable rules"),
            ContextFrame.make(ContextLane.HISTORY, "assistant", "heard text"),
            ContextFrame.make(
                ContextLane.REQUEST_TAIL, "system", "live state",
                context_kind="runtime_state",
            ),
        ],
        model="deepseek", schema=decision_schema([]), schema_name="decision",
        reasoning_effort="none", max_output_tokens=100,
    )
    assert payload["instructions"].startswith("stable rules")
    assert [item["role"] for item in payload["input"]] == ["assistant", "system"]
    assert [item["content"][0]["text"] for item in payload["input"]] == ["heard text", "live state"]
    assert "context_lane" not in str(payload)
    assert "context_kind" not in str(payload)


def test_responses_rejects_model_message_without_lane():
    with pytest.raises(ValueError, match="context_lane"):
        DeepSeekClient._responses_payload(
            [{"role": "user", "content": "missing lane"}],
            model="deepseek", schema=decision_schema([]), schema_name="decision",
            reasoning_effort="none", max_output_tokens=100,
        )


@pytest.mark.parametrize("include_display", [False, True])
def test_wire_prompt_examples_match_frozen_schema_including_inactive_display(include_display):
    from voice_terminal.agent.decision_envelope import provider_schema_diagnostics

    definitions = [{"name": "request_shadow", "parameters": {
        "type": "object", "additionalProperties": False, "required": ["request"],
        "properties": {"request": {"type": "boolean", "const": True}},
    }}]
    runtime = AgentEpisodeRuntime(None, SimpleNamespace(action_definitions=lambda: definitions),
        SimpleNamespace(speak_snapshot={"queue_status": "empty", "text_only_queue": True}),
        lambda *_: None, ledger=SessionLedger(), conversation=ConversationRuntime())
    # 模拟展示当前不可用；完整示例仍须按冻结的四字段合同填写 display=[]。
    schema = decision_schema(definitions, include_display=include_display)
    runtime._frozen_decision_schema = schema
    frames = runtime.messages({"USER_INPUT_FINALIZED"})
    payload = DeepSeekClient._responses_payload(frames, model="deepseek-flash", schema=schema,
        schema_name="voice_decision_v06", reasoning_effort="none", max_output_tokens=1000)
    examples = re.findall(r'^合法[^\n]*示例[^\n]*?：(\{[^\n]+\})$',
                          payload["instructions"], re.MULTILINE)
    assert len(examples) == 3
    for raw in examples:
        assert provider_schema_diagnostics(raw, schema)["provider_schema_valid"] is True
        value = json.loads(raw)
        assert set(value) == set(schema["required"])
        if include_display:
            assert value["display"] == []
    assert payload["input"][-1]["content"][0]["text"] == FINAL_OUTPUT_CONSTRAINT
    repeated = runtime.messages({"USER_INPUT_REFINED"})
    assert [f for f in frames if ContextFrame.lane_of(f) == ContextLane.STATIC_INSTRUCTIONS] == [
        f for f in repeated if ContextFrame.lane_of(f) == ContextLane.STATIC_INSTRUCTIONS]


def test_runtime_tail_is_after_current_user_and_time_is_not_static():
    ledger = SessionLedger()
    runtime = ConversationRuntime()
    projector = LLMContextProjector()
    current = CurrentInput(text="现在精确到秒是多少", primary_transcript="现在精确到秒是多少")
    messages = [ContextFrame.make(ContextLane.STATIC_INSTRUCTIONS, "system", runtime.calendar_baseline)]
    messages.extend(projector.project(ledger, current))
    messages.append(ContextFrame.make(
        ContextLane.REQUEST_TAIL, "system", projector.runtime_tail(current=current, speak_state={
            "state": "speaking", "owner_scope": "current_turn",
            "continuation_mode": "rewrite_tail",
            "text_parts": {
                "committed_prefix": "", "current_clause": "正在播报",
                "prefetched_clause": "", "revisable_tail": "",
            },
        }),
        context_kind="runtime_state",
    ))
    messages = consolidate_request_tail(messages)
    assert _current_input(messages) == {
        "type": CURRENT_USER_INPUT_TYPE, "version": 1, "content": "现在精确到秒是多少",
    }
    assert messages[-3]["context_kind"] == VOICE_REQUEST_CONTEXT_TYPE
    assert messages[-2]["context_kind"] == SPEECH_QUEUE_TASK_KIND
    assert messages[-2]["content"] == SPEECH_QUEUE_TASK
    assert messages[-1]["content"] == FINAL_OUTPUT_CONSTRAINT
    assert '"local_time"' not in messages[0]["content"]
    packet = _request_packet(messages)
    assert packet["type"] == VOICE_REQUEST_CONTEXT_TYPE
    assert packet["version"] == 2
    assert packet["runtime"]["clock"]["local_time"]
    assert packet["speech"]["locked_text"] == "正在播报"
    assert packet["speech"]["editable_text"] == ""


def test_runtime_snapshot_projects_full_long_locked_and_editable_text():
    locked = ("已经锁定的完整上下文。" * 90) + "当前未结束的半句"
    editable = ("后续仍有效的队列内容；" * 70) + "请继续。"
    current = CurrentInput(text="补充一个事实", primary_transcript="补充一个事实")
    rendered = LLMContextProjector.runtime_tail(
        current=current,
        speak_state={
            "state": "speaking",
            "text_parts": {
                "committed_prefix": locked[:-7],
                "current_clause": locked[-7:],
                "prefetched_clause": "",
                "revisable_tail": editable,
            },
        },
    )
    messages = consolidate_request_tail([
        ContextFrame.make(ContextLane.REQUEST_TAIL, "user", current.text,
                          context_kind=CURRENT_USER_INPUT_TYPE),
        ContextFrame.make(ContextLane.REQUEST_TAIL, "system", rendered,
                          context_kind="runtime_state"),
    ])

    packet = _request_packet(messages)
    assert packet["speech"]["locked_text"] == locked
    assert packet["speech"]["editable_text"] == editable
    assert "text_parts" not in packet["speech"]
    assert packet["speech"]["locked_text"] + packet["speech"]["editable_text"] == locked + editable


def test_half_sentence_current_input_and_snapshot_continuation_are_verbatim():
    current_text = "我想把预算提高到五千，然后先等等"
    locked = "安排已确认，先保留这句尚未结束的说明，"
    editable = "后续再补上地点和时间。"
    current = CurrentInput(text=current_text, primary_transcript=current_text)
    messages = consolidate_request_tail([
        *LLMContextProjector().project(SessionLedger(), current),
        _runtime_state_frame({
            "runtime": {"clock": {"local_time": "12:00:00", "precision": "second"}},
            "speech": {"state": "speaking", "locked_text": locked, "editable_text": editable},
        }),
    ])

    assert _current_input(messages)["content"] == current_text
    packet = _request_packet(messages)
    assert packet["speech"]["locked_text"] == locked
    assert packet["speech"]["editable_text"] == editable


def test_reference_material_changes_only_request_tail_and_is_not_consumed():
    from voice_terminal.agent.shadow_registry import VoiceShadowRegistry

    async def emit(*_args):
        pass

    registry = VoiceShadowRegistry(available=True)
    card = {"id": "card", "title": "已知资料", "summary": "原结论", "revision": 1, "has_body": True}
    registry.reference_materials.replace("research_card", [card], read_action="read_research_card")
    conversation = ConversationRuntime()
    runtime = AgentEpisodeRuntime(None, registry, SimpleNamespace(speak_snapshot={"queue_status": "empty"}), emit,
                                  conversation=conversation, ledger=SessionLedger())
    runtime.episode_id = conversation.conversation_id
    first = runtime.messages(set())
    digests = (runtime.static_context_digest, runtime.history_context_digest, runtime.schema_digest)
    registry.reference_materials.replace("research_card", [{**card, "summary": "修订结论", "revision": 2}],
                                         read_action="read_research_card")
    second = runtime.messages(set())
    third = runtime.messages(set())
    assert _request_packet(first)["reference_materials"]["items"][0]["summary"] == "原结论"
    assert _request_packet(second)["reference_materials"]["items"][0]["summary"] == "修订结论"
    assert _request_packet(second)["reference_materials"] == _request_packet(third)["reference_materials"]
    assert (runtime.static_context_digest, runtime.history_context_digest, runtime.schema_digest) == digests
    assert runtime.pending == set(), "资料投影本身不能登记唤醒"


@pytest.mark.parametrize("known_prefix", ["", "一、二、三、四、"])
def test_interruption_facts_survive_stop_acknowledgement_and_followup_wire_requests(known_prefix):
    """实际生产投影不能被后继的‘好，停了’覆盖掉原中断事实。"""
    ledger = SessionLedger()
    conversation = ConversationRuntime()
    output = SimpleNamespace(speak_snapshot={"queue_status": "empty"})
    registry = SimpleNamespace(action_definitions=lambda: [])
    runtime = AgentEpisodeRuntime(None, registry, output, lambda *_args: None,
                                  conversation=conversation, ledger=ledger)
    runtime.episode_id = conversation.conversation_id
    ledger.commit_input("count", "从一数到二十。")
    report = DeliveryReport(
        status="partial" if known_prefix else "unknown", termination="interrupted",
        heard_text=known_prefix, uncertain_text="五、六、七、八、九、十、",
        unheard_text="十一、十二、十三、十四、十五、十六、十七、十八、十九、二十。",
        precision="sentence",
    )
    ledger.commit_delivery("count-speech", "原数数计划", report,
                           metadata={"occurred_at": "2026-11-29T12:13:45+08:00"})
    previous_history = []
    for index, text in enumerate(("停一下。", "刚刚念到哪儿了？", "继续念。")):
        turn = f"followup-{index}"
        ledger.commit_input(turn, text)
        runtime.last_turn_id = turn
        runtime.inputs[turn] = {"text": text, "final": True}
        messages = runtime.messages({"USER_INPUT_FINALIZED"})
        history = [frame for frame in messages if ContextFrame.lane_of(frame) == ContextLane.HISTORY]
        assert history[:len(previous_history)] == previous_history
        previous_history = history
        payload = DeepSeekClient._responses_payload(
            messages, model="deepseek", schema=decision_schema([]), schema_name="decision",
            reasoning_effort="none", max_output_tokens=100,
        )
        wire_text = "\n".join(part["text"] for item in payload["input"] for part in item["content"]
                              if part["type"] == "input_text")
        assert report.uncertain_text in wire_text and report.unheard_text in wire_text
        assert "interrupted" in wire_text
        if known_prefix:
            assert f"<heard>{known_prefix}</heard>" in wire_text
            assert f"<uncertain>{report.uncertain_text}</uncertain>" in wire_text
            assert f"<unheard>{report.unheard_text}</unheard>" in wire_text
        else:
            assert "上一段语音被打断" in wire_text
            assert not any(frame["role"] == "assistant" and "原数数计划" in frame["content"]
                           for frame in history)
        if index == 0:
            ledger.commit_delivery("stop-ack", "好，停了。", DeliveryReport(
                status="full", termination="completed", heard_text="好，停了。"))
            output.speak_snapshot = {"queue_status": "empty", "delivery": {
                "heard_text": "好，停了。", "status": "full", "termination": "completed"}}
    interruptions = [frame for frame in ledger.shadow_context_snapshot().frames
                     if frame.kind == "delivery_interruption"]
    assert len(interruptions) == 1
    assert interruptions[0].content["uncertain"] == report.uncertain_text


def test_dynamic_speak_parts_change_only_request_tail_and_keep_cache_prefix_frozen():
    class Registry:
        status = "READY"

        def action_definitions(self):
            return [{
                "name": "lookup", "description": "读取信息",
                "parameters": {"type": "object", "properties": {}, "required": [],
                               "additionalProperties": False},
            }]

        def begin_turn(self, _turn_id):
            return None

        def service_status(self, _name):
            return self.status

    async def emit(*_args):
        return None

    output = SimpleNamespace(speak_snapshot={
        "queue_status": "speaking",
        "conversation_id": "conversation",
        "turn_id": "turn-a",
        "text": "第一句。第二句。第三句。",
        "sent_chars": len("第一句。第二句。"),
        "rewritable": True,
        "_model_text_parts_valid": True,
        "_model_text_parts": {
            "committed_prefix": "", "current_clause": "第一句。",
            "prefetched_clause": "第二句。", "revisable_tail": "第三句。",
        },
    })
    conversation = ConversationRuntime()
    conversation.begin_turn("turn-a")
    ledger = SessionLedger()
    registry = Registry()
    runtime = AgentEpisodeRuntime(
        None, registry, output, emit,
        conversation=conversation, ledger=ledger, reasoning_mode="fast",
    )
    runtime.episode_id = "conversation"
    runtime.last_turn_id = "turn-a"
    runtime.inputs["turn-a"] = {"text": "继续", "final": False}

    before = runtime.messages({"USER_SEGMENT_UPDATED"}, current_turn_id="turn-a")
    runtime._guard_context_contract(before)
    static_before = [item for item in before if ContextFrame.lane_of(item) == ContextLane.STATIC_INSTRUCTIONS]
    history_before = [item for item in before if ContextFrame.lane_of(item) == ContextLane.HISTORY]
    static_digest = runtime.static_context_digest
    history_digest = runtime.history_context_digest

    output.speak_snapshot = {
        **output.speak_snapshot,
        "sent_chars": len("第一句。第二句。第三句。"),
        "rewritable": False,
        "_model_text_parts": {
            "committed_prefix": "第一句。", "current_clause": "第二句。",
            "prefetched_clause": "第三句。", "revisable_tail": "",
        },
    }
    runtime.reasoning_mode = "deep"  # reasoning_mode（推理模式）变化也只能追加动态帧。
    registry.status = "BUSY"
    ledger.set_shadow_runtime_state(available=True, active=True)
    after = runtime.messages(
        {"TOOL_COMPLETED"}, current_turn_id="turn-a",
        shadow_information={"text": "后台发现新的来源", "source": "observer"},
    )
    runtime._guard_context_contract(after)
    assert [item for item in after if ContextFrame.lane_of(item) == ContextLane.STATIC_INSTRUCTIONS] == static_before
    assert [item for item in after if ContextFrame.lane_of(item) == ContextLane.HISTORY] == history_before
    assert runtime.static_context_digest == static_digest
    assert runtime.history_context_digest == history_digest
    assert any(ContextFrame.kind_of(item) == "reasoning_mode" for item in after)
    packet_before = _request_packet(before)
    packet = _request_packet(after)
    assert packet_before["speech"]["locked_text"] == "第一句。第二句。"
    assert packet_before["speech"]["editable_text"] == "第三句。"
    assert packet["speech"]["locked_text"] == "第一句。第二句。第三句。"
    assert packet["speech"]["editable_text"] == ""
    assert packet["speech"]["continuation_mode"] == "none"
    assert "text_parts" not in packet["speech"]
    assert packet_before["tool_availability"] == {"lookup": "ready"}
    assert packet["tool_availability"] == {"lookup": "busy"}
    assert packet["shadow"]["active"] is True
    assert packet["shadow"]["information"] == {
        "text": "后台发现新的来源", "source": "observer",
    }
    assert packet["runtime"]["clock"]["local_time"]
    assert "第一句。" not in "".join(item["content"] for item in static_before)
    assert "第三句。" not in "".join(item["content"] for item in history_before)


def test_request_tail_consolidation_is_lossless_ordered_and_final():
    source = [
        ContextFrame.make(ContextLane.STATIC_INSTRUCTIONS, "system", "rules"),
        ContextFrame.make(ContextLane.HISTORY, "assistant", "heard"),
        ContextFrame.make(
            ContextLane.REQUEST_TAIL, "user", "  用户原文\n第二行  ",
            context_kind="current_user_input",
        ),
        ContextFrame.make(
            ContextLane.REQUEST_TAIL, "system", "恢复原文", context_kind="immediate_recovery",
        ),
        _runtime_state_frame({"runtime": {"clock": {"local_time": "12:00:00"}},
                              "speech": {"state": "empty"}}),
    ]

    messages = consolidate_request_tail(source)

    assert messages[:2] == source[:2]
    assert _current_input(messages) == {
        "type": "current_user_input", "version": 1, "content": "  用户原文\n第二行  ",
    }
    kinds = [ContextFrame.kind_of(frame) for frame in messages]
    assert kinds[-5:] == [
        CURRENT_USER_INPUT_TYPE, "immediate_recovery", VOICE_REQUEST_CONTEXT_TYPE,
        SPEECH_QUEUE_TASK_KIND, "output_constraint",
    ]
    packet = _request_packet(messages)
    assert packet == {
        "type": VOICE_REQUEST_CONTEXT_TYPE,
        "version": 2,
        "runtime": {"clock": {"local_time": "12:00:00"}},
        "speech": {"state": "empty"},
    }
    assert messages[-1]["content"] == FINAL_OUTPUT_CONSTRAINT
    assert messages[-1]["context_kind"] == "output_constraint"


def test_request_tail_without_current_user_does_not_invent_one():
    messages = consolidate_request_tail([
        ContextFrame.make(ContextLane.HISTORY, "user", "committed"),
        _runtime_state_frame({"runtime": {}, "speech": {"state": "empty"}}),
    ])
    assert [frame["role"] for frame in messages] == ["user", "system", "system", "system"]
    assert not any(ContextFrame.kind_of(frame) == CURRENT_USER_INPUT_TYPE for frame in messages)
    assert _request_packet(messages)["speech"] == {"state": "empty"}
    assert messages[-2]["content"] == SPEECH_QUEUE_TASK
    assert messages[-1]["content"] == FINAL_OUTPUT_CONSTRAINT


def test_context_guard_rejects_any_frame_after_output_constraint():
    episode = AgentEpisodeRuntime(
        None, object(), object(), lambda *_args: None,
        conversation=ConversationRuntime(), ledger=SessionLedger(), reasoning_mode="fast",
    )
    messages = consolidate_request_tail([
        _runtime_state_frame({"runtime": {}, "speech": {"state": "empty"}}),
    ])
    messages.append(ContextFrame.make(
        ContextLane.REQUEST_TAIL, "system", "late", context_kind="system_context",
    ))
    with pytest.raises(RuntimeError, match="output constraint"):
        episode._guard_context_contract(messages)


def test_runtime_classifies_recovery_and_runtime_without_loss():
    class Registry:
        def action_definitions(self):
            return []

        def service_status(self, _name):
            return "READY"

    output = SimpleNamespace(
        speak_snapshot={"queue_status": "empty", "text_only_queue": True},
    )
    runtime = AgentEpisodeRuntime(
        None, Registry(), output, lambda *_args: None,
        conversation=ConversationRuntime(), ledger=SessionLedger(), reasoning_mode="fast",
    )
    runtime.episode_id = runtime.conversation.conversation_id
    runtime.last_turn_id = "turn-a"
    runtime.user_speaking = True
    runtime.inputs["turn-a"] = {"text": "当前输入", "final": False}
    signal = RecoverySignal("SPEAK_ENVELOPE_INVALID", "bad", source_request_id="request-a")

    messages = runtime.messages({"EXCEPTION_RECOVERY"}, recovery_signal=signal)
    packet = _request_packet(messages)
    recovery = next(frame for frame in messages
                    if ContextFrame.kind_of(frame) == "immediate_recovery")

    assert messages[-1]["content"] == FINAL_OUTPUT_CONSTRAINT
    assert ContextFrame.kind_of(messages[-2]) == SPEECH_QUEUE_TASK_KIND
    assert packet["version"] == 2
    assert packet["runtime"]["clock"]["local_time"]
    assert packet["speech"]["state"] == "empty"
    assert packet["speech"]["locked_text"] == ""
    assert packet["speech"]["editable_text"] == ""
    assert "SPEAK_ENVELOPE_INVALID" in recovery["content"]

    runtime.minor_protocol_feedback.append({"field": "emotion"})
    minor_messages = runtime.messages({"USER_INPUT_FINALIZED"})
    minor = next(frame for frame in minor_messages
                 if ContextFrame.kind_of(frame) == "minor_protocol_feedback")
    assert _request_packet(minor_messages)["runtime"]["input_status"] == "speaking"
    assert "emotion" in minor["content"]

    runtime.deferred_recovery_feedback.append(signal)
    deferred_messages = runtime.messages({"USER_INPUT_FINALIZED"})
    deferred = next(frame for frame in deferred_messages
                    if ContextFrame.kind_of(frame) == "deferred_recovery")
    assert _request_packet(deferred_messages)["version"] == 2
    assert "SPEAK_ENVELOPE_INVALID" in deferred["content"]
    assert "已回到普通事件调度" not in deferred["content"]
    assert "重新处理最后一条用户输入" not in deferred["content"]


@pytest.mark.parametrize("prompt_kind", ["normal", "secondary_mailbox", "final_silence", "kws_wake"])
@pytest.mark.parametrize("recovering", [False, True])
def test_queue_policy_survives_context_fit_and_is_last_before_output_guard(prompt_kind, recovering):
    """真实消息组装、裁剪及供应商投影都必须保留请求末尾的队列规则。"""
    class Registry:
        def action_definitions(self):
            return []

    output = SimpleNamespace(speak_snapshot={"queue_status": "empty", "text_only_queue": True})
    runtime = AgentEpisodeRuntime(
        None, Registry(), output, lambda *_args: None,
        options=AgentOptions(max_context_tokens=128),
        conversation=ConversationRuntime(), ledger=SessionLedger(), reasoning_mode="fast",
    )
    runtime.episode_id = runtime.conversation.conversation_id
    runtime.last_turn_id = "turn-a"
    runtime.inputs["turn-a"] = {"text": "需要回答的新问题" * 512, "final": True}
    runtime.context_token_estimate = 1000  # 上一轮已知软预算超限，不截断本轮材料。
    signal = (RecoverySignal(
        "SPEAK_ENVELOPE_INVALID", "bad", source_request_id="request-a",
        dispatch_context={"origin_prompt_kind": prompt_kind},
    ) if recovering else None)
    messages = runtime.messages(
        {"EXCEPTION_RECOVERY"} if recovering else {"USER_INPUT_FINALIZED"},
        recovery_signal=signal, prompt_kind=prompt_kind, reasoning_effort="low",
    )
    assert _current_input(messages)["content"] == "需要回答的新问题" * 512
    assert runtime.context_token_estimate > runtime.options.max_context_tokens
    payload = DeepSeekClient._responses_payload(
        messages, model="deepseek-flash", schema=decision_schema([]),
        schema_name="voice_decision_v06", reasoning_effort="low", max_output_tokens=100,
    )
    assert SPEECH_QUEUE_DECISION_PROMPT in payload["instructions"]
    # 节奏提示曾在精简时清空；在裁剪、恢复与各类评估中都应完整保留一份。
    assert CONVERSATION_BEHAVIOR_PROMPT.strip()
    assert payload["instructions"].count(CONVERSATION_BEHAVIOR_PROMPT) == 1
    packet_item = next(item for item in payload["input"]
                       if VOICE_REQUEST_CONTEXT_TYPE in item["content"][0]["text"])
    packet = json.loads(packet_item["content"][0]["text"])
    assert packet["type"] == VOICE_REQUEST_CONTEXT_TYPE and packet["version"] == 2
    assert isinstance(packet["runtime"], dict) and isinstance(packet["speech"], dict)
    assert payload["input"][-2]["content"][0]["text"] == SPEECH_QUEUE_TASK
    details = [ContextFrame.kind_of(frame) for frame in messages
               if ContextFrame.lane_of(frame) == ContextLane.REQUEST_TAIL]
    assert SPEECH_QUEUE_TASK_KIND in details
    assert "runtime_state" not in details  # runtime_state（运行状态）已原生投影为 JSON 快照。
    if prompt_kind != "normal":
        assert prompt_kind in details
    if recovering:
        assert "immediate_recovery" in details
    assert payload["input"][-1]["content"][0]["text"] == FINAL_OUTPUT_CONSTRAINT


def test_soft_budget_preserves_typed_current_input_before_final_constraint():
    episode = AgentEpisodeRuntime(
        None, object(), object(), lambda *_args: None,
        options=AgentOptions(max_context_tokens=128),
        conversation=ConversationRuntime(), ledger=SessionLedger(), reasoning_mode="fast",
    )
    episode.last_turn_id = "turn-a"
    episode.inputs["turn-a"] = {"text": "x" * 4096}
    episode.context_token_estimate = 1000
    messages = episode.messages({"USER_SEGMENT_UPDATED"})
    current = _current_input(messages)
    assert episode.context_token_estimate > episode.options.max_context_tokens
    assert current["content"] == "x" * 4096
    assert messages[-3]["context_kind"] == VOICE_REQUEST_CONTEXT_TYPE
    assert messages[-2]["content"] == SPEECH_QUEUE_TASK
    assert messages[-1]["content"] == FINAL_OUTPUT_CONSTRAINT


def test_calendar_epoch_persists_after_midnight_until_session_reset():
    runtime = ConversationRuntime()
    runtime._calendar_baseline_day = "1900-01-01"  # simulate a live session crossing midnight
    runtime._calendar_day = "1900-01-01"
    first = runtime.calendar_epoch_if_changed()
    second = runtime.calendar_epoch_if_changed()
    assert first is not None and "当前日期 epoch" in first
    assert second is not None and "当前日期 epoch" in second


def test_usage_normalization_keeps_missing_cache_metrics_missing():
    official = DeepSeekClient._normalize_usage({
        "input_tokens": 100, "output_tokens": 5,
        "input_tokens_details": {"cached_tokens": 64},
    })
    assert official["prompt_tokens"] == 100
    assert official["cached_tokens"] == 64
    assert official["cache_miss_tokens"] == 36
    relay = DeepSeekClient._normalize_usage({"prompt_tokens": 20, "prompt_cache_hit_tokens": 12})
    assert relay["cached_tokens"] == 12 and relay["cache_miss_tokens"] == 8
    unavailable = DeepSeekClient._normalize_usage({"prompt_tokens": 20})
    assert "cached_tokens" not in unavailable and "cache_miss_tokens" not in unavailable


def test_context_guards_reject_history_rewrite_and_static_drift():
    class Registry:
        def action_definitions(self):
            return []

    async def emit(*_args):
        return None

    episode = AgentEpisodeRuntime(None, Registry(), object(), emit,
                                  conversation=ConversationRuntime(), ledger=SessionLedger(),
                                  reasoning_mode="fast")
    initial = consolidate_request_tail([
        ContextFrame.make(ContextLane.STATIC_INSTRUCTIONS, "system", "rules"),
        ContextFrame.make(ContextLane.HISTORY, "user", "one"),
        _runtime_state_frame({"runtime": {}, "speech": {"state": "empty"}}),
    ])
    episode._guard_context_contract(initial)
    extended = initial[:2] + [ContextFrame.make(ContextLane.HISTORY, "assistant", "heard")] + initial[2:]
    episode._guard_context_contract(extended)
    rewritten = extended.copy()
    rewritten[1] = ContextFrame.make(ContextLane.HISTORY, "user", "changed")
    with pytest.raises(RuntimeError, match="history"):
        episode._guard_context_contract(rewritten)


def test_late_refinement_does_not_rewrite_cached_history_prefix():
    """The production P0 sequence must remain cache-prefix safe.

    A Paraformer final can be used to answer the user before SenseVoice
    returns.  Once an assistant delivery has followed it, the late refinement
    must be request-tail evidence for that same turn, never a mutation of the
    earlier user HISTORY frame.
    """

    class Registry:
        def action_definitions(self):
            return []

    async def emit(*_args):
        return None

    ledger = SessionLedger()
    projector = LLMContextProjector()
    episode = AgentEpisodeRuntime(
        None, Registry(), object(), emit,
        conversation=ConversationRuntime(), ledger=ledger, reasoning_mode="fast",
    )
    before_current = CurrentInput(
        text="初始转录", primary_transcript="初始转录",
        finalized=True, turn_id="turn-a",
        transcript_updates=(
            {"kind": "asr_final", "source": "paraformer", "text": "初始转录", "revision": 1},
        ),
    )

    def request(current: CurrentInput):
        return consolidate_request_tail([
            ContextFrame.make(ContextLane.STATIC_INSTRUCTIONS, "system", "stable rules"),
            *projector.project(ledger, current),
            ContextFrame.make(
                ContextLane.REQUEST_TAIL, "system",
                projector.runtime_tail(current=current, speak_state={"state": "empty"}),
                context_kind="runtime_state",
            ),
        ])

    ledger.commit_input("turn-a", "初始转录")
    before = request(before_current)
    episode._guard_context_contract(before)
    before_history = [frame for frame in before if frame["context_lane"] == ContextLane.HISTORY]

    ledger.commit_delivery("speech-a", "已经完整播出的回答", DeliveryReport(
        status="full", termination="completed", heard_text="", precision="playback_complete",
    ))
    ledger.update_input_refinement("turn-a", "晚到精修转录")
    after_current = CurrentInput(
        text="初始转录", primary_transcript="初始转录",
        finalized=True, turn_id="turn-a", recent_events=("USER_INPUT_REFINED",),
        transcript_updates=(
            {"kind": "asr_final", "source": "paraformer", "text": "初始转录", "revision": 1},
            {"kind": "refinement", "source": "sensevoice", "text": "晚到精修转录", "revision": 2,
             "audio_cues": [{"start_ms": 0, "end_ms": 900, "text": "晚到精修转录",
                             "language": "zh", "emotion": "HAPPY",
                             "events": ["Speech", "BGM"], "raw_tags": ["HAPPY", "BGM"]}]},
        ),
    )
    after = request(after_current)

    # Regression assertion: this used to raise
    # ``existing history frames changed during a session`` here.
    episode._guard_context_contract(after)
    after_history = [frame for frame in after if frame["context_lane"] == ContextLane.HISTORY]
    assert after_history[:len(before_history)] == before_history
    assert before_history[-1]["role"] == "user"
    assert before_history[-1]["content"].endswith(" 初始转录")
    assert after_history[-1]["role"] == "assistant"
    assert after_history[-1]["content"].endswith(
        '<voice_delivery status="full">已经完整播出的回答</voice_delivery>')
    assert "晚到精修转录" not in before_history[-1]["content"]
    packet = _request_packet(after)
    runtime_content = json.dumps(packet["runtime"], ensure_ascii=False, separators=(",", ":"))
    assert '"kind":"refinement"' in runtime_content
    assert '"text":"晚到精修转录"' in runtime_content
    assert '"triggered_by":["refinement"]' in runtime_content
    assert '"audio_cues":[{"start_ms":0,"end_ms":900,"emotion":"HAPPY","events":["BGM"]}]' in runtime_content
    assert "raw_tags" not in runtime_content
    assert "language" not in runtime_content
    provider = DeepSeekClient._responses_payload(
        after, model="deepseek", schema=decision_schema([]), schema_name="decision",
        reasoning_effort="none", max_output_tokens=100,
    )
    assert "audio_cues" in json.dumps(provider["input"], ensure_ascii=False)

    later = request(CurrentInput(
        text="初始转录", primary_transcript="初始转录", finalized=True,
        turn_id="turn-a", transcript_updates=after_current.transcript_updates,
    ))
    assert '"audio_cues"' not in json.dumps(later, ensure_ascii=False)


def test_soft_budget_preserves_oversized_locked_and_editable_snapshot_atomically():
    locked = ("不可更改的锁定正文。" * 900) + "尚未结束，"
    editable = ("仍然有效的旧尾巴；" * 800) + "最后一句。"
    text = locked + editable
    output = SimpleNamespace(speak_snapshot={
        "queue_status": "speaking",
        "conversation_id": "conversation",
        "turn_id": "turn-a",
        "text": text,
        "sent_chars": len(locked),
        "rewritable": True,
        "_model_text_parts_valid": True,
        "_model_text_parts": {
            "committed_prefix": locked[:len(locked) // 3],
            "current_clause": locked[len(locked) // 3:2 * len(locked) // 3],
            "prefetched_clause": locked[2 * len(locked) // 3:],
            "revisable_tail": editable,
        },
    })
    conversation = ConversationRuntime()
    conversation.begin_turn("turn-a")
    episode = AgentEpisodeRuntime(
        None, object(), output, lambda *_args: None,
        options=AgentOptions(max_context_tokens=128), conversation=conversation,
        ledger=SessionLedger(), reasoning_mode="fast",
    )
    episode.episode_id = "conversation"
    episode.last_turn_id = "turn-a"
    episode.inputs["turn-a"] = {"text": "请保留上下文", "final": False}
    episode.context_token_estimate = 1000
    messages = episode.messages({"USER_SEGMENT_UPDATED"}, current_turn_id="turn-a")
    packet = _request_packet(messages)
    assert episode.context_token_estimate > episode.options.max_context_tokens
    assert packet["speech"]["locked_text"] == locked
    assert packet["speech"]["editable_text"] == editable
    assert packet["speech"]["locked_text"] + packet["speech"]["editable_text"] == text


def test_stable_request_reuses_digests_and_appends_the_exact_history_hash(monkeypatch):
    from datetime import datetime
    from voice_terminal.session import context as context_module
    instant = datetime.now().astimezone()
    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant if tz is None else instant.astimezone(tz)
    monkeypatch.setattr(context_module, 'datetime', FrozenClock)
    from types import SimpleNamespace
    from tests.test_json_schema_shadow import _runtime
    from voice_terminal.session.context_frames import ContextFrame, ContextLane
    runtime = _runtime(SimpleNamespace(supports_decision_schema=True, transport='responses'))
    runtime.last_turn_id = 'current'
    runtime.inputs['current'] = {'text': '当前内容', 'final': False}
    runtime.ledger.commit_input('old', '既有完整历史')
    first = runtime.messages({'USER_INPUT_FINALIZED'})
    canonical = runtime._canonical_digest
    def forbidden(*args):
        raise AssertionError('未变化的稳定片段不能重复完整序列化求摘要')
    monkeypatch.setattr(runtime, '_canonical_digest', forbidden)
    assert runtime.messages({'USER_INPUT_FINALIZED'}) == first
    runtime.ledger.commit_input('new', '追加的完整历史')
    second = runtime.messages({'USER_INPUT_FINALIZED'})
    history = [frame for frame in second if ContextFrame.lane_of(frame) == ContextLane.HISTORY]
    assert runtime.history_context_digest == canonical(history)
    assert any('追加的完整历史' in str(frame) for frame in history)
    diagnostic = runtime.snapshot(include_history=False)
    assert diagnostic['interaction_context_digest'] == diagnostic['history_context_digest']
    assert diagnostic['observation_context_digest'] == runtime.observation_context_digest


def test_unchanged_context_reuses_version_keys_without_rebuilding_nested_graphs(monkeypatch):
    from datetime import datetime
    from voice_terminal.session import context as context_module
    instant = datetime.now().astimezone()
    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant if tz is None else instant.astimezone(tz)
    monkeypatch.setattr(context_module, 'datetime', FrozenClock)
    from tests.test_json_schema_shadow import _runtime
    runtime = _runtime(SimpleNamespace(supports_decision_schema=True, transport='responses'))
    runtime._frozen_decision_schema = runtime._decision_schema()
    first = runtime.messages({'USER_INPUT_FINALIZED'})

    def unexpected(*args):
        raise AssertionError('稳定请求不应重新构造嵌套版本键')

    monkeypatch.setattr(runtime, '_context_cache_key', unexpected)
    assert runtime.messages({'USER_INPUT_FINALIZED'}) == first


def test_static_render_cache_preserves_catalog_member_order_and_json_types():
    from types import SimpleNamespace
    from tests.test_json_schema_shadow import _runtime
    runtime = _runtime(SimpleNamespace(supports_decision_schema=True, transport='responses'))
    runtime._frozen_tool_catalog = ({'name': 'a', 'description': 'b'},)
    before = runtime._static_context_frames()
    runtime._frozen_tool_catalog = ({'description': 'b', 'name': 'a'},)
    after = runtime._static_context_frames()
    assert before != after
    runtime._frozen_tool_catalog = ({'description': 'b', 'name': True},)
    boolean = runtime._static_context_frames()
    runtime._frozen_tool_catalog = ({'description': 'b', 'name': 1},)
    assert runtime._static_context_frames() != boolean


def test_cached_schema_digest_still_rejects_in_place_type_changes():
    from tests.test_json_schema_shadow import _runtime
    runtime = _runtime(SimpleNamespace(supports_decision_schema=True, transport='responses'))
    runtime._frozen_decision_schema = runtime._decision_schema()
    runtime.messages({'USER_INPUT_FINALIZED'})
    before = runtime.schema_digest
    runtime._frozen_decision_schema['additionalProperties'] = 0  # False == 0，但 JSON 正文不同。
    with pytest.raises(RuntimeError, match='action schema changed'):
        runtime.messages({'USER_INPUT_FINALIZED'})
    assert runtime.schema_digest == before
    runtime._frozen_decision_schema['additionalProperties'] = False
    runtime.messages({'USER_INPUT_FINALIZED'})
    assert runtime.schema_digest == before


def test_ending_episode_releases_stable_context_caches():
    import asyncio
    from tests.test_scheduler_staircase import _speaking_runtime, _BlockingProvider
    async def run():
        runtime = _speaking_runtime(_BlockingProvider())
        runtime.ledger.commit_input('old', '旧会话的完整正文')
        runtime.messages({'USER_INPUT_FINALIZED'})
        assert runtime._static_frame_cache and runtime._stable_digest_cache
        await runtime.end('reset')
        assert runtime._static_frame_cache is None
        assert runtime._stable_digest_cache == {}
        assert runtime._history_digest_state is None
    asyncio.run(run())


def test_current_user_reference_survives_observation_partition_and_repeated_words():
    from tests.test_json_schema_shadow import _runtime
    from types import SimpleNamespace
    runtime = _runtime(SimpleNamespace(supports_decision_schema=True, transport='responses'))
    runtime.ledger.commit_input('first', '请设置观察点')
    source = {'asset_id': 'sample', 'from': 1, 'to': 2}
    runtime.ledger.commit_observation_note('obs', '页面已经切换', 'test', [source], '')
    runtime.ledger.commit_input('second', '请设置观察点')
    runtime.last_turn_id = 'second'
    runtime.inputs['second'] = {'text': '请设置观察点', 'final': True}
    messages = runtime.messages({'USER_INPUT_FINALIZED'})
    packet = _request_packet(messages)
    assert packet['runtime']['user_request_reference'] == {'exchange_sequence': 3}
    assert packet['runtime']['user_update_this_request'] is True
    assert any('【交流历史，记录3】' in str(frame['content']) for frame in messages)
    assert any('【交流历史，记录1】' in str(frame['content']) for frame in messages)
    assert not any(frame.get('context_kind') == 'current_user_input' for frame in messages)


def test_complete_examples_remain_legal_when_shadow_not_in_frozen_catalog():
    from types import SimpleNamespace
    from tests.test_json_schema_shadow import _runtime
    from voice_terminal.providers.deepseek import DeepSeekClient
    from voice_terminal.agent.decision_envelope import provider_schema_diagnostics
    runtime=_runtime(SimpleNamespace(supports_decision_schema=True,transport='responses'))
    runtime.registry.action_definitions=lambda: []
    messages=runtime.messages({'USER_INPUT_FINALIZED'})
    schema=runtime._decision_schema()
    body=DeepSeekClient._responses_payload(messages,model='deepseek-flash',schema=schema,
        schema_name='voice_decision_v06',reasoning_effort='off',max_output_tokens=1000)
    examples=re.findall(r'^合法[^\n]*示例[^\n]*?：(\{[^\n]+\})$',body['instructions'],re.MULTILINE)
    assert len(examples)==2
    assert all(provider_schema_diagnostics(raw,schema)['provider_schema_valid'] for raw in examples)
