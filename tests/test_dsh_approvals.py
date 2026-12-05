"""DSH（代理执行宿主）授权的请求归属、语音语义及临时窗口边界。"""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from tests.test_dsh_bridge import FakeClient, FakeContext
from voice_terminal.agent.decision_envelope import Action, DecisionEnvelope, SpeechDecision
from voice_terminal.agent.episode import AgentEpisodeRuntime
from voice_terminal.agent.shadow_registry import VoiceShadowRegistry
from voice_terminal.controller.episode_controller import EpisodeController
from voice_terminal.dsh.approvals import VoiceApprovalEvidence
from voice_terminal.dsh.bridge import DshBridgeError, DshMappingStore, DshShadowAgentSession
from voice_terminal.server.product import ShadowProductProjection
from voice_terminal.server.websocket import SessionRuntime
from voice_terminal.session.context import VOICE_REQUEST_CONTEXT_TYPE
from voice_terminal.session.context_frames import ContextFrame
from voice_terminal.session.conversation_log import USER_TURN
from voice_terminal.session.ledger import SessionLedger
from voice_terminal.session.runtime import ConversationRuntime
from voice_terminal.providers.auxiliary_responses import AuxiliaryResponse


def setup_session(tmp_path, *, voice=False, continuous=False):
    events = []

    async def sink(values):
        events.extend(values)

    class ApprovalClient(FakeClient):
        async def call(self, operation, payload):
            reply = await super().call(operation, payload)
            if operation == "approval.decide" and payload["decision"] == "allowed-until-silence":
                reply["authorization_leases"] = [{"device_id": "local", "category": "file_write", "window_id": "plugin-window"}]
            return reply
    client = ApprovalClient()
    session = DshShadowAgentSession(client=client, mapping_store=DshMappingStore(tmp_path / "map.json"),
                                    context_source=FakeContext(), voice_session_id="voice-a", workspace=tmp_path,
                                    production_sink=sink)
    session.activation_id = "activation-a"
    session.last_applied_revision = 2
    session._run_seq = 1
    state = {"window": ("voice-a", 1), "evidence": {}}
    session.approvals.window_provider = lambda: state["window"]
    session.approvals.evidence_provider = lambda _batch, turn_id: state["evidence"].get(turn_id)
    session.approval_sink = lambda: not events.append("scheduled")
    session.approvals.configure(voice, continuous)
    return session, client, state, events


async def pending(session, approval_id, seq, *, voice_eligible=True, category="file_write", device_id="local"):
    return await session.accept_activity({
        **session._envelope(), "protocol_version": "2.0", "context_revision": session.last_applied_revision,
        "activation_id": session.activation_id, "action_seq": seq,
        "activity": {"stream": "approval", "phase": "started", "item_id": f"approval-{approval_id}",
                     "approval_id": approval_id, "tool_name": "bash", "text": "创建用户指定的目录",
                     "voice_eligible": voice_eligible, "category": category, "device_id": device_id},
    })


class DecisionProvider:
    def __init__(self, decision):
        self.decision = decision
        self.calls = []

    async def complete(self, **kwargs):
        self.calls.append(kwargs)
        return AuxiliaryResponse(output=({"type": "message", "content": [{"type": "output_text",
            "text": json.dumps({"confirmed": self.decision})}]},), usage={})


@pytest.mark.parametrize("decision", ["allowed-once", "allowed-until-silence", "rejected", "voice"])
def test_accepted_approval_settles_frontend_without_plugin_completion_callback(tmp_path, decision):
    async def run():
        session, _, state, _ = setup_session(tmp_path, voice=True, continuous=True)
        projection = ShadowProductProjection()
        snapshots = []

        async def sink(values):
            projection.update_activities(values)
            snapshots.append(projection.snapshot(session.snapshot()))

        session.activity_sink = sink
        await pending(session, "first", 1)
        assert snapshots[-1]["activities"][0]["phase"] == "started"
        assert snapshots[-1]["user_input_required"]
        if decision == "voice":
            session.gate_provider = DecisionProvider(True)
            batch = session.approvals.voice_context("")
            state["evidence"]["new-turn"] = VoiceApprovalEvidence(3, "同意创建这个目录", 2)
            assert (await submit(session, batch, "new-turn", ("first", "allowed-once")))["decisions"][0]["result"] == "accepted"
        else:
            await session.decide_approval("first", decision, 1)
        final = snapshots[-1]
        row = next(item for item in final["activities"] if item["item_id"] == "approval-first")
        assert row["phase"] == ("failed" if decision == "rejected" else "completed")
        assert not final["user_input_required"]
        assert session.snapshot()["pending_approval_ids"] == []
        await pending(session, "first", 1)  # 旧序号不能重新显示审批按钮。
        assert snapshots[-1]["activities"][0]["phase"] != "started"
        await session.close()
    asyncio.run(run())


@pytest.mark.parametrize("invalid", [None, "foreign_session", "foreign_voice", "old_activation", "wrong_origin", "old_epoch", "wrong_revision", "already_active", "retired"])
def test_scheduled_activation_requires_authenticated_current_binding_and_updates_product(tmp_path, invalid):
    async def run():
        session, _, _, _ = setup_session(tmp_path)
        session.dsh_session_id = "dsh-a"
        session.activation_id = None
        session._last_terminal_activation_id = "old-a"
        projection = ShadowProductProjection()
        snapshots = []

        async def sink(values):
            projection.update_activities(values)
            snapshots.append(projection.snapshot(session.snapshot()))

        session.activity_sink = sink
        start = {**session._envelope(), "activation_id": "scheduled-a", "run_origin": "schedule",
                 "protocol_version": "2.0", "context_revision": 2, "request_id": "request-schedule",
                 "action_seq": 1, "state": "running"}
        # Plugin callbacks use the callback envelope, without the outbound
        # control request's cancellation generation.
        for field in ("control_generation", "authorization_window", "authorization_sequence"):
            start.pop(field, None)
        if invalid == "foreign_session": start["dsh_session_id"] = "foreign"
        if invalid == "foreign_voice": start["voice_session_id"] = "foreign"
        if invalid == "old_activation": start["activation_id"] = "old-a"
        if invalid == "wrong_origin": start["run_origin"] = "voice"
        if invalid == "old_epoch": start["epoch"] = session.epoch - 1
        if invalid == "wrong_revision": start["context_revision"] = 1
        if invalid == "already_active": session.activation_id = "running-a"
        if invalid == "retired": session._retired = True
        assert await session.accept_activity(start) == ("stale" if invalid else "accepted")
        if invalid:
            assert snapshots == []
        else:
            assert session._run_seq == 2
            assert snapshots[-1]["active"] and snapshots[-1]["phase"] == "working"
            assert await session.accept_activity(start) == "duplicate"
            assert session._run_seq == 2
            assert len(snapshots) == 1
            base = {key: value for key, value in start.items() if key not in {"run_origin", "state", "action_seq"}}
            assert await session.accept_activity({**base, "action_seq": 2, "activity": {
                "stream": "output", "phase": "started", "item_id": "job-timer", "tool_name": "定时任务输出", "tool_status": "running", "text": "运行中",
            }}) == "accepted"
            assert await session.accept_event({**base, "request_id": "request-result", "event_id": "result-a", "event": {"type": "result", "text": "定时任务结果"}}) == "accepted"
            assert await session.accept_activity({**base, "action_seq": 3, "state": "idle"}) == "accepted"
            assert snapshots[-1]["active"]  # 根代理结束后，所属后台作业继续实时更新。
            assert await session.accept_activity({**base, "action_seq": 4, "activity": {
                "stream": "output", "phase": "completed", "item_id": "job-timer", "tool_name": "定时任务输出", "tool_status": "completed", "text": "已结束",
            }}) == "accepted"
            assert not snapshots[-1]["active"]
        assert not session.client.calls  # 认证插件已映射原生来源，不再回查同一个 session.state。
        await session.close()
    asyncio.run(run())


def test_scheduled_formal_result_adopts_binding_before_observation_arrives(tmp_path):
    async def run():
        session, _, _, _ = setup_session(tmp_path)
        session.dsh_session_id = "dsh-a"
        session.activation_id = None

        result = {**session._envelope(), "protocol_version": "2.0", "context_revision": 2,
                  "activation_id": "scheduled-a", "run_origin": "schedule", "request_id": "request-result", "event_id": "result-a",
                  "event": {"type": "result", "text": "定时任务结果"}}
        for field in ("control_generation", "authorization_window", "authorization_sequence"):
            result.pop(field, None)
        await session.prepare_callback_binding(result)
        result.pop("run_origin")  # 正式 HTTP 回调入口在准备绑定后剥离来源元数据。
        assert await session.accept_event(result) == "accepted"
        assert session.activation_id is None
        assert session._run_seq == 2
        assert session.client.calls == []
        late_start = {key: value for key, value in result.items() if key not in {"event_id", "event"}}
        late_start.update(run_origin="schedule", action_seq=1, state="running")
        await session.prepare_callback_binding(late_start)
        assert session.activation_id is None
        late_start.pop("run_origin")
        assert await session.accept_activity(late_start) == "stale"
        assert session.activation_id is None
        assert session._run_seq == 2
        await session.close()
    asyncio.run(run())


def test_approval_delivery_has_own_identity_and_does_not_share_observation_watermark(tmp_path):
    async def run():
        session, _, _, _ = setup_session(tmp_path)
        base = {**session._envelope(), "protocol_version": "2.0", "context_revision": 2,
                "activation_id": session.activation_id}
        assert await session.accept_activity({**base, "action_seq": 100, "state": "running"}) == "accepted"
        assert await pending(session, "independent", 2) == "accepted"
        assert await pending(session, "independent", 2) == "duplicate"
        assert session._last_action_seq == 100
        assert await session.accept_activity({**base, "action_seq": 99, "state": "idle"}) == "stale"
        done = {**base, "action_seq": 3, "activity": {"stream": "approval", "phase": "failed",
                "item_id": "approval-cancel-first", "approval_id": "cancel-first", "tool_name": "bash", "text": "已取消"}}
        assert await session.accept_activity(done) == "accepted"
        assert await pending(session, "cancel-first", 1) == "stale"
        assert "cancel-first" not in session.approvals.pending
        forged = {**base, "epoch": session.epoch + 1, "action_seq": 4, "activity": done["activity"]}
        assert await session.accept_activity(forged) == "stale"
        await session.close()
    asyncio.run(run())


def test_category_projection_never_auto_approves_other_pending_requests_and_expires(tmp_path):
    async def run():
        session, client, state, _ = setup_session(tmp_path, voice=True)
        assert await pending(session, "first", 1) == "accepted"
        await session.decide_approval("first", "allowed-until-silence", 1)
        assert session.snapshot()["continuous_approval"] is True
        assert client.calls[-1][0] == "approval.decide"
        assert client.calls[-1][1]["decision"] == "allowed-until-silence"
        assert await pending(session, "second", 2, category="process_control") == "accepted"
        session._schedule_auto_approvals()
        assert session._approval_auto_task is None
        assert "second" in session.approvals.pending
        assert session.approvals.voice_context("")["items"][0]["approval_id"] == "second"
        assert len([name for name, _ in client.calls if name == "approval.decide"]) == 1
        state["window"] = None
        assert session.snapshot()["continuous_approval"] is False
        state["window"] = ("voice-a", 2)
        assert await pending(session, "third", 3) == "accepted"
        assert "third" in session.approvals.pending
        assert len([name for name, _ in client.calls if name == "approval.decide"]) == 1
        await session.close()
    asyncio.run(run())


def test_continuous_button_requires_active_recording_and_only_grants_after_acceptance(tmp_path):
    async def run():
        session, client, state, _ = setup_session(tmp_path)
        await pending(session, "first", 1)
        state["window"] = None
        with pytest.raises(DshBridgeError, match="录音"):
            await session.decide_approval("first", "allowed-until-silence", 1)
        assert client.calls == []
        assert not session.approvals.continuous_active
    asyncio.run(run())



async def submit(session, batch, turn_id, *choices):
    return await session.submit_voice_approvals({
        "batch_id": batch["batch_id"],
        "decisions": [{"approval_id": approval_id, "decision": decision} for approval_id, decision in choices],
    }, turn_id)


@pytest.mark.parametrize("decision, confirmed", [("allowed-once", True), ("rejected", True), ("allowed-once", False)])
def test_voice_requires_delivered_batch_and_explicit_semantic_verdict(tmp_path, decision, confirmed):
    async def run():
        session, client, state, events = setup_session(tmp_path, voice=True, continuous=True)
        provider = DecisionProvider(confirmed)
        session.gate_provider = provider
        await pending(session, "first", 1)
        assert events == ["scheduled"]
        batch = session.approvals.voice_context("turn-a")
        assert batch["can_resolve"] is False
        assert (await submit(session, batch, "turn-a", ("first", decision)))["result"] == "conflict"
        assert provider.calls == []
        state["evidence"]["turn-b"] = VoiceApprovalEvidence(3, "明确答复这项操作", 2)
        reply = await submit(session, batch, "turn-b", ("first", decision))
        assert (reply["result"] == "accepted") is confirmed
        assert session.approvals.continuous_active is (confirmed and decision == "allowed-once")
        calls = [body for name, body in client.calls if name == "approval.decide"]
        assert len(calls) == int(confirmed)
        if calls:
            assert calls[0]["approval_id"] == "first"
            assert calls[0]["decision"] == ("allowed-until-silence" if decision == "allowed-once" else decision)
        assert provider.calls[0]["tools"] == []
        assert json.loads(provider.calls[0]["input_items"][0]["content"])["已实际传达的询问"] == batch["question"]
        if not confirmed:
            assert (await submit(session, batch, "turn-b", ("first", "rejected")))["result"] == "conflict"
            assert len(provider.calls) == 1
        await session.close()
    asyncio.run(run())


def test_mixed_batch_freezes_announced_requests_and_settles_each_once(tmp_path):
    async def run():
        session, client, state, events = setup_session(tmp_path, voice=True, continuous=True)
        await pending(session, "first", 1)
        await pending(session, "second", 2)
        assert events == ["scheduled"]
        batch = session.approvals.voice_context("")
        assert [row["approval_id"] for row in batch["items"]] == ["first", "second"]
        await pending(session, "late", 3)
        assert session.approvals.voice_context("") == batch
        state["evidence"]["turn-b"] = VoiceApprovalEvidence(3, "同意第一项，拒绝第二项", 2)
        state["evidence"]["turn-c"] = VoiceApprovalEvidence(4, "一个无关的后续用户轮次", 2)
        session.gate_provider = DecisionProvider(True)
        assert (await submit(session, batch, "turn-b", ("late", "allowed-once")))["result"] == "conflict"
        await session.decide_approval("first", "allowed-once", 1)
        answer = await submit(session, batch, "turn-b", ("first", "allowed-once"), ("second", "rejected"))
        assert [row["result"] for row in answer["decisions"]] == ["duplicate", "accepted"]
        assert not session.approvals.continuous_active
        assert [row[1]["approval_id"] for row in client.calls if row[0] == "approval.decide"] == ["first", "second"]
        assert tuple(session.approvals.pending) == ("late",)
        assert (await submit(session, batch, "turn-b", ("second", "rejected")))["result"] == "stale"
        await session.close()
    asyncio.run(run())


@pytest.mark.parametrize("first", ["workbench", "voice"])
def test_workbench_and_voice_concurrently_submit_opposite_decisions(tmp_path, first):
    async def run():
        session, client, state, _ = setup_session(tmp_path, voice=True)
        session.gate_provider = DecisionProvider(True)
        await pending(session, "target", 1)
        await pending(session, "untouched", 2)
        batch = session.approvals.voice_context("")
        state["evidence"]["reply"] = VoiceApprovalEvidence(3, "同意第一项", 2)
        entered, release = asyncio.Event(), asyncio.Event()
        original_call = client.call

        async def block_receipt(operation, payload):
            if operation == "approval.decide":
                entered.set()
                await release.wait()
            return await original_call(operation, payload)

        client.call = block_receipt

        async def voice():
            reply = await submit(session, batch, "reply", ("target", "allowed-once"))
            return reply["decisions"][0]["result"]

        async def workbench():
            return (await session.decide_approval("target", "rejected", 1))["result"]

        channels = {"workbench": workbench, "voice": voice}
        first_task = asyncio.create_task(channels.pop(first)())
        await asyncio.wait_for(entered.wait(), 2)
        competing = asyncio.Event()

        async def second():
            competing.set()
            return await next(iter(channels.values()))()

        second_task = asyncio.create_task(second())
        await asyncio.wait_for(competing.wait(), 2)
        assert not second_task.done()
        release.set()
        assert await asyncio.wait_for(asyncio.gather(first_task, second_task), 2) == ["accepted", "stale"]
        decisions = [payload["decision"] for name, payload in client.calls if name == "approval.decide"]
        assert decisions == ["rejected" if first == "workbench" else "allowed-once"]
        assert tuple(session.approvals.pending) == ("untouched",)
        await session.close()

    asyncio.run(run())


def test_main_voice_context_and_action_use_delivered_question_and_original_reply(tmp_path):
    async def run():
        session, client, _, _ = setup_session(tmp_path)
        session.gate_provider = DecisionProvider(True)
        registry = VoiceShadowRegistry(available=True)
        conversation = ConversationRuntime()
        ledger = SessionLedger()
        history = ledger.conversation

        async def emit(*_args):
            pass

        episode = AgentEpisodeRuntime(None, registry, SimpleNamespace(status="IDLE"), emit,
                                      conversation=conversation, ledger=ledger)
        episode.episode_id = conversation.conversation_id
        episode._ensure_runner = lambda: None  # 由夹具提供确定性心跳。
        controller = EpisodeController.__new__(EpisodeController)
        controller.episode, controller.registry, controller.history = episode, registry, ledger
        controller._committed_workspaces = {}
        controller._publish = emit
        runtime = SessionRuntime.__new__(SessionRuntime)
        runtime.core_session_id = "isolated-core"
        runtime.shadow_session = session
        runtime.controller = controller
        runtime.state = SimpleNamespace(listening=True, input_owner="asr")
        runtime.quiet_policy = SimpleNamespace(passive=lambda: False)
        runtime.device_registry = SimpleNamespace(generation=1, state_snapshot=lambda: ([], 1, None))
        runtime.device_remote_sessions = None
        runtime.product_settings = SimpleNamespace(settings_only=lambda: {"approvals": {"voice_confirmation_enabled": True}})
        runtime.history = SimpleNamespace(conversation=history)
        runtime.conversation = conversation
        runtime.configure_dsh_approvals()

        def approvals(turn_id=None):
            messages = episode.messages(episode.pending, current_turn_id=turn_id)
            packet = next(frame for frame in messages if ContextFrame.kind_of(frame) == VOICE_REQUEST_CONTEXT_TYPE)
            return json.loads(packet["content"]).get("approvals")

        async def user(turn_id, text):
            history.append(USER_TURN, conversation_id=episode.episode_id, turn_id=turn_id, text=text, status="final")
            await episode.observe("USER_INPUT_FINALIZED", turn_id=turn_id, text=text)

        async def player_receipt(speech_id, question, *, interrupted=False):
            heard = question[:len(question) // 2] if interrupted else question
            await controller._agent_event("speech.completed", {
                "conversation_id": episode.episode_id, "speech_id": speech_id, "owner_scope": "main",
                "text": question, "status": "interrupted" if interrupted else "completed",
                "delivery": {"status": "partial" if interrupted else "full",
                             "termination": "interrupted" if interrupted else "completed",
                             "heard_text": heard, "unheard_text": question[len(heard):]},
            })

        await pending(session, "first", 1)
        await pending(session, "second", 2)
        assert episode.pending == {"APPROVAL_PENDING"}
        seen = []

        async def model_dispatch(kinds):
            assert kinds == {"APPROVAL_PENDING"}
            seen.append(approvals())
            return True

        episode._start_dispatch = model_dispatch
        await episode._on_heartbeat(time.monotonic())
        assert len(seen) == 1
        batch = seen[0]
        assert batch["needs_question"] and not batch["can_resolve"]
        assert [row["approval_id"] for row in batch["items"]] == ["first", "second"]
        arguments = {"batch_id": batch["batch_id"], "decisions": [
            {"approval_id": "first", "decision": "allowed-once"},
            {"approval_id": "second", "decision": "rejected"},
        ]}
        question = batch["question"]
        await player_receipt("interrupted", question, interrupted=True)
        await user("early", "同意")
        assert approvals("early")["needs_question"] and not approvals("early")["can_resolve"]
        assert (await session.submit_voice_approvals(arguments, "early"))["result"] == "conflict"
        assert not any(name == "approval.decide" for name, _ in client.calls)
        await player_receipt("completed", question)
        assert not approvals("early")["can_resolve"]

        await user("reply", "同意第一项，拒绝第二项")
        await user("later", "顺便说一下当前时间")
        assert approvals("reply")["can_resolve"]
        identity = (episode.episode_id, "reply-request")
        episode._identity_turns[identity] = "reply"
        envelope = DecisionEnvelope(SpeechDecision("none", "calm", ""), (Action("resolve_approvals", arguments),))
        await episode._dispatch_actions_v06(identity, "later", envelope)
        await asyncio.gather(*tuple(episode._background_tools))
        assert [(payload["approval_id"], payload["decision"]) for name, payload in client.calls if name == "approval.decide"] == [
            ("first", "allowed-once"), ("second", "rejected"),
        ]
        assert not session.approvals.pending
        assert ledger.entries[-1].content["tool"] == "resolve_approvals"
        assert "APPROVAL_RESULT" in episode.pending
        adjudication = json.loads(session.gate_provider.calls[0]["input_items"][0]["content"])
        assert adjudication["用户原话"] == "同意第一项，拒绝第二项"
        assert adjudication["已实际传达的询问"] == question
        episode.pending.clear()
        await pending(session, "workbench", 3, voice_eligible=False)
        assert episode.pending == {"APPROVAL_PENDING"}
        assert approvals() == {"workbench_notice": 1}
        assert approvals() is None
        assert list(session.approvals.pending) == ["workbench"]

    asyncio.run(run())


@pytest.mark.parametrize("change", ["stop", "answer_changed", "request_settled", "setting_off", "new_input"])
def test_voice_guard_uses_recorded_answer_during_inference(tmp_path, change):
    async def run():
        session, client, state, _ = setup_session(tmp_path, voice=True, continuous=True)
        entered, release = asyncio.Event(), asyncio.Event()

        class BlockingProvider(DecisionProvider):
            async def complete(self, **kwargs):
                entered.set()
                await release.wait()
                return await super().complete(**kwargs)

        session.gate_provider = BlockingProvider(True)
        await pending(session, "first", 1)
        batch = session.approvals.voice_context("")
        state["evidence"]["turn-b"] = VoiceApprovalEvidence(3, "同意", 2)
        task = asyncio.create_task(submit(session, batch, "turn-b", ("first", "allowed-once")))
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        if change == "stop": state["window"] = None
        if change == "answer_changed": state["evidence"]["turn-b"] = VoiceApprovalEvidence(3, "别执行了", 2)
        if change == "request_settled": session.approvals.pending.clear()
        if change == "setting_off": session.approvals.configure(False, True)
        if change == "new_input": state["evidence"]["turn-c"] = VoiceApprovalEvidence(4, "另一件事", 2)
        release.set()
        assert (await task)["result"] == ("accepted" if change == "new_input" else "stale")
        assert len(client.calls) == int(change == "new_input")
        assert session.approvals.continuous_active is (change == "new_input")
        await session.close()
    asyncio.run(run())
