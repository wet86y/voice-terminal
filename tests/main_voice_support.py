"""真实主语音请求的内存场景；观察行为和请求审计分别断言，无在线调用。"""
import asyncio
import json
from types import SimpleNamespace

import httpx

from voice_terminal.agent.episode import AgentEpisodeRuntime
from voice_terminal.providers.deepseek import DeepSeekClient
from voice_terminal.screen_observation.coordinator import ObservationCycle
from voice_terminal.screen_observation.service import ScreenObservationService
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


async def ready_images_followup(tmp_path, *, failed_reference_upload=False, include_display=False):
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
    display_enabled = False
    if include_display:
        from voice_terminal.core.event_bus import EventBus
        from voice_terminal.server.floating_display import FloatingDisplaySession
        target = SimpleNamespace(conversation=runtime.conversation, bus=EventBus(displayed.append),
                                 device_registry=SimpleNamespace(active=None))
        runtime.floating_display = FloatingDisplaySession(target)
        display_enabled = runtime.floating_display.set_mode('desktop', {'enabled': True, 'generation': 1})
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
        step_results, consumed = [], []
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
            step_results.append(await runtime._step(identity, {'USER_INPUT_FINALIZED'}))
            consumed.append(cycle.consumed_through)
        return SimpleNamespace(requests=requests, uploads=uploads, events=events,
            history=ledger.model_context_messages(), displayed=displayed,
            step_results=step_results, consumed=consumed, display_enabled=display_enabled)
    finally:
        await service.close()
        client.retire_observation_cycle(cycle.cycle_id)
        await client.close()
