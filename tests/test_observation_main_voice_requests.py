"""陪伴图片进入真实主语音请求：预算、附件解析和后续轮次必须使用同一资料。"""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace

import httpx
import pytest

from voice_terminal.agent.episode import AgentEpisodeRuntime
from voice_terminal.providers.deepseek import DeepSeekClient
from voice_terminal.screen_observation.coordinator import ObservationCycle
from voice_terminal.screen_observation.service import ScreenObservationService
from voice_terminal.session.context_frames import ContextFrame, ContextLane
from voice_terminal.session.ledger import SessionLedger
from voice_terminal.session.runtime import ConversationRuntime
from tests.test_observation_coordinator import Transport


class Registry:
    def begin_turn(self, _turn):
        pass

    def action_definitions(self):
        return []


def main_voice(provider, ledger):
    events = []

    async def emit(kind, payload):
        events.append((kind, payload))

    conversation = ConversationRuntime()
    output = SimpleNamespace(active=False, status='IDLE',
        speak_snapshot={'queue_status': 'empty', 'text_only_queue': True})
    runtime = AgentEpisodeRuntime(provider, Registry(), output, emit,
        conversation=conversation, ledger=ledger, reasoning_mode='fast')
    runtime.episode_id = conversation.conversation_id
    return runtime, events


def provider():
    # 官方路由能力判断沿用真实配置；所有HTTP（超文本传输）请求由下方合成传输接管。
    return DeepSeekClient(base_url='https://api.deepseek.com', model='deepseek-flash',
        api_key='synthetic-credential', transport='responses', thinking='disabled')


def test_ready_observation_budget_never_reads_pixels_or_changes_request(monkeypatch):
    from voice_terminal.agent import context_budget
    client = provider()
    # 就绪编码已由生产者提供；预算只读取脱敏副本。
    messages = [ContextFrame.make(ContextLane.HISTORY, 'user', [
        {'type': 'text', 'text': '完整观察时间和变化说明'},
        {'type': 'image', 'mime_type': 'image/png', 'observation_cycle': 'cycle',
         'data': 'eA==', 'attachment_id': 'asset', 'bytes': 64, 'width': 1, 'height': 1},
    ])]
    before = deepcopy(messages)
    encoded = []
    monkeypatch.setattr(context_budget, '_encoding', lambda: SimpleNamespace(
        encode=lambda text: encoded.append(text) or [1]))
    assert context_budget.estimate_context(client, messages, {}) == 1025
    assert '完整观察时间和变化说明' in encoded[0]
    assert messages == before
    assert 'eA==' not in encoded[0] and 'file_id' not in messages[0]['content'][1]
    assert not client._image_sources


@pytest.mark.parametrize('failed_reference_upload', [False, True])
@pytest.mark.parametrize('include_display', [False, True])
def test_main_voice_uses_ready_images_across_followup_requests(tmp_path, failed_reference_upload, include_display):
    async def run():
        client = provider()
        ledger = SessionLedger()
        transport = Transport()
        (tmp_path / 'archive').mkdir()
        cycle = ObservationCycle(tmp_path / 'archive', transport, ledger.secondary_mailbox,
            device_id='local', cycle_id='cycle')
        owner = SimpleNamespace(history=ledger, llm=client,
            config=SimpleNamespace(screen_observation=SimpleNamespace(enabled=True)))
        service = ScreenObservationService(owner, tmp_path / 'observation')
        service.cycle = cycle
        ledger.screen_observation = service
        client.configure_observation_files(tmp_path / 'files')
        client.begin_observation_cycle(cycle.cycle_id)
        runtime, events = main_voice(client, ledger)
        displayed = []
        if include_display:
            from voice_terminal.core.event_bus import EventBus
            from voice_terminal.server.floating_display import FloatingDisplaySession
            target = SimpleNamespace(conversation=runtime.conversation, bus=EventBus(displayed.append),
                                     device_registry=SimpleNamespace(active=None))
            runtime.floating_display = FloatingDisplaySession(target)
            assert runtime.floating_display.set_mode('desktop', {'enabled': True, 'generation': 1})
        uploads, requests = [], []

        def reply(request):
            if request.method == 'DELETE':
                return httpx.Response(200, json={'deleted': True})
            if request.url.path == '/files':
                uploads.append(request)
                if failed_reference_upload:
                    return httpx.Response(503, text='合成临时上传故障')
                return httpx.Response(200, json={'id': 'file-api-companion'})
            assert request.url.path == '/responses'
            body = json.loads(request.content)
            images = [part for frame in body['input'] for part in frame['content']
                      if part['type'] == 'input_image']
            assert len(images) == (1 if not requests or failed_reference_upload else 0)
            if images:
                assert images[0]['image_url'].startswith('data:image/png;base64,')
                assert 'file_id' not in images[0]
            assert '"observation_ref":' not in json.dumps(body)
            requests.append(body)
            value = {'speak': {'state': 'wait', 'controls': [], 'text': ''}, 'actions': [],
                     'observation_note': '构建已开始，继续留意完成状态。' if len(requests) == 1 else None}
            if include_display:
                value['display'] = [{'content': '# 构建观察', 'duration_seconds': 12}]
            decision = json.dumps(value)
            stream = '\n\n'.join('data: ' + json.dumps(event) for event in (
                {'type': 'response.output_text.delta', 'sequence_number': 1, 'delta': decision},
                {'type': 'response.completed', 'sequence_number': 2,
                 'response': {'status': 'completed', 'usage': {'input_tokens': 100, 'output_tokens': 20}}},
            )) + '\n\n'
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=stream)

        client._client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        try:
            await cycle.start()
            await cycle.transport.push()
            if failed_reference_upload:
                service.record_point(at='1970-01-01T00:00:01+00:00', focus='继续观察构建')
                await service._reference_task
                await asyncio.gather(*tuple(client._image_upload_tasks.values()))
            for index in range(2):
                turn = f'turn-{index}'
                text = f'第{index + 1}轮完整用户输入'
                runtime.conversation.begin_turn(turn)
                ledger.commit_input(turn, text)
                runtime.last_turn_id = turn
                runtime.inputs[turn] = {'text': text, 'final': True}
                identity = (runtime.episode_id, f'request-{index}')
                runtime.agent_step_id = identity[1]
                runtime._identity_turns[identity] = turn
                assert await runtime._step(identity, {'USER_INPUT_FINALIZED'}) == 'completed'
                assert cycle.consumed_through == 1
            assert len(requests) == 2
            assert len(uploads) == (1 if failed_reference_upload else 0), '临时拼图不上传，失败参照上传不在派发前重试'
            assert all('第1轮完整用户输入' in json.dumps(body, ensure_ascii=False) for body in requests)
            assert '第2轮完整用户输入' in json.dumps(requests[1], ensure_ascii=False)
            assert not any(kind == 'error' for kind, _ in events)
            history = ledger.model_context_messages()
            assert bool(failed_reference_upload) == any(part.get('type') == 'image' for frame in history
                if isinstance(frame['content'], list) for part in frame['content'])
            assert '构建已开始' in json.dumps(history, ensure_ascii=False)
            assert '构建已开始' in json.dumps(requests[1], ensure_ascii=False)
            if include_display:
                assert len(displayed) == 2
                assert all(event.type == 'display.command' and event.payload['content'] == '# 构建观察'
                           for event in displayed)
                assert [event.turn_id for event in displayed] == ['turn-0', 'turn-1']
            else:
                assert not displayed
        finally:
            await service.close()
            client.retire_observation_cycle(cycle.cycle_id)
            await client.close()

    asyncio.run(run())
