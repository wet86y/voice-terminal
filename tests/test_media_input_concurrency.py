"""Signed media endpoint keeps consuming input during slow PCM/control writes."""
from __future__ import annotations
import asyncio
import base64
import json
import os
import time
from unittest.mock import patch
import pytest

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tests.device_gateway_support import configure_test_gateway
from tests.test_device_media_endpoint import _LocalCapture,_Vault,_simulate_native_trust_write,_ssh_public_key,_signed_gateway_post
from voice_terminal.config import AppConfig,PersonaConfig
from voice_terminal.devices.capture_router import SelectableCapturePort
from voice_terminal.devices.media_protocol import PROTOCOL_VERSION,MediaFrame,AudioProcessingStatus,encode_frame
from voice_terminal.devices.remote_playback import decode_playback_frame
from voice_terminal.devices.trust import device_request_proof_message
from voice_terminal.model_registry.service import ModelRegistryService
from voice_terminal.server.product import ProductSettingsStore
from voice_terminal.server.websocket import SessionRuntime,create_app


async def _media_scenario(delay, data, mode):
    data.mkdir(exist_ok=True)
    config=AppConfig(model_dir=data/'models',persona=PersonaConfig(directory=data/'persona'))
    settings=ProductSettingsStore(path=data/'product-settings.json',config=config)
    runtime=SessionRuntime(config,product_settings=settings,runtime_data_dir=data/'runtime')
    gateway_port=configure_test_gateway(runtime)
    async def no_provider_probe(): return True
    runtime.refresh_client_tts_service=no_provider_probe
    model_registry=ModelRegistryService(config=config,registry_path=data/'model-registry.json',vault=_Vault())
    with patch.dict(os.environ,{'VOICE_WEB_ORIGINS':'http://127.0.0.1:9123'}):
        app=create_app(runtime,model_registry=model_registry,product_settings=settings)
    app.state.test_gateway_origin=f'http://127.0.0.1:{gateway_port}'
    capture_route=SelectableCapturePort(_LocalCapture())
    runtime._capture_router=capture_route
    await capture_route.start()
    class ListeningEdge:
        async def stop_listening(self):
            runtime.state.listening=False
            await capture_route.stop()
        async def start_listening(self):
            await capture_route.start()
            runtime.state.listening=True
    runtime.controller=ListeningEdge()
    runtime.state.listening=True
    # Fixed, public test seed; used only in this isolated simulated trust store.
    private_key=Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    _simulate_native_trust_write(runtime,'media-audit',_ssh_public_key(private_key))
    connection=await runtime.open_remote_device_session('media-audit',['audio_stream'])
    prepare=await _signed_gateway_post(app,private_key,'media-audit','/v1/interaction/prepare',
        {'protocol_version':1,'connection_generation':connection.connection_generation})
    assert prepare.status_code==200,prepare.text
    generation=prepare.json()['interaction_generation']
    handshake=dict(protocol_version=PROTOCOL_VERSION,stream_id='media-audit-stream',
        connection_generation=connection.connection_generation,executor_generation=connection.executor_generation,
        interaction_generation=generation,uplink_codec='pcm',downlink_codec='pcm',
        encoder_pre_skip_samples=0,downlink_encoder_pre_skip_samples=0)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url=app.state.test_gateway_origin) as client:
        response=await client.post('/v1/challenge',json={'protocol_version':1,'device_id':'media-audit','method':'GET','path':'/v1/media'})
    assert response.status_code==200,response.text
    challenge=response.json()
    timestamp=time.time_ns()//1_000_000
    proof=device_request_proof_message(method='GET',path='/v1/media',device_id='media-audit',
        core_session_id=challenge['core_session_id'],challenge=challenge['challenge'],timestamp_ms=timestamp,payload=handshake)
    headers=[(b'host',f'127.0.0.1:{gateway_port}'.encode()),(b'x-voice-terminal-device-id',b'media-audit'),
        (b'x-voice-terminal-core-session-id',challenge['core_session_id'].encode()),
        (b'x-voice-terminal-challenge',challenge['challenge'].encode()),
        (b'x-voice-terminal-timestamp-ms',str(timestamp).encode()),
        (b'x-voice-terminal-signature',base64.b64encode(private_key.sign(proof)))]
    query='&'.join(f'{key}={value}' for key,value in handshake.items()).encode()
    incoming=asyncio.Queue()
    await incoming.put({'type':'websocket.connect'})
    tasks=[]; emitted={}; accepted=[]; send_waits=[]; capture=None

    async def consume():
        while True:
            f=await capture_route.read_frame()
            accepted.append(dict(sequence=f.start_sample//320,
                input_delay_ms=round((time.monotonic()-emitted[f.start_sample//320])*1000,3),
                discontinuity=f.discontinuity_before))

    async def produce():
        start=asyncio.get_running_loop().time()
        # Capture timestamps follow the source sample clock even if the Python
        # producer has to catch up after a delayed scheduling interval.
        source_time_us=time.monotonic_ns()//1000
        for i in range(60):
            await asyncio.sleep(max(0,start+i*.02-asyncio.get_running_loop().time()))
            emitted[i]=time.monotonic()
            frame=MediaFrame(stream_id='media-audit-stream',sequence=i,start_sample=i*320,
                sample_count=320,device_time_us=source_time_us+i*20000,payload=(i+1).to_bytes(2,'little')*320,
                device_id='media-audit',core_session_id=runtime.core_session_id,
                connection_generation=connection.connection_generation,executor_generation=connection.executor_generation,
                interaction_generation=generation,audio_processing=AudioProcessingStatus('ready',True,True,1,None))
            await incoming.put({'type':'websocket.receive','bytes':encode_frame(frame)})
        await asyncio.sleep(.15)
        await incoming.put({'type':'websocket.disconnect','code':1000})

    async def downlink():
        await asyncio.sleep(.2)
        if mode == 'pcm':
            await runtime._enqueue_player_audio('duplex-probe',16000,bytes(640))
        else:
            await incoming.put({'type':'websocket.receive','text':json.dumps(dict(
                type='media.ping',protocol_version=PROTOCOL_VERSION,sequence=1))})

    async def receive(): return await incoming.get()

    async def send(message):
        nonlocal capture
        if message.get('type')!='websocket.send': return
        if isinstance(message.get('bytes'),bytes):
            f=decode_playback_frame(message['bytes'])
            before=time.monotonic()
            await asyncio.sleep(delay)
            send_waits.append(round((time.monotonic()-before)*1000,3))
            await incoming.put({'type':'websocket.receive','text':json.dumps(dict(
                type='playback.accepted',protocol_version=PROTOCOL_VERSION,device_id='media-audit',delivery_device_id='media-audit',
                core_session_id=runtime.core_session_id,connection_generation=connection.connection_generation,
                executor_generation=connection.executor_generation,interaction_generation=generation,
                stream_id='media-audit-stream',sequence=f.sequence,fields={'sequence':'diagnostic receipt'}))})
            return
        if not isinstance(message.get('text'),str): return
        body=json.loads(message['text'])
        if body['type']=='clock.sync.request':
            now=time.monotonic_ns()//1000
            await incoming.put({'type':'websocket.receive','text':json.dumps(dict(
                type='clock.sync.response',protocol_version=PROTOCOL_VERSION,sync_id=body['sync_id'],
                device_receive_us=now,device_send_us=now))})
        elif body['type']=='media.pong':
            before=time.monotonic()
            await asyncio.sleep(delay)
            send_waits.append(round((time.monotonic()-before)*1000,3))
        elif body['type']=='media.ready':
            capture=capture_route._active_port
            capture.queue=asyncio.Queue(maxsize=6)
            tasks.extend([asyncio.create_task(consume()),asyncio.create_task(produce()),asyncio.create_task(downlink())])

    scope={'type':'websocket','asgi':{'version':'3.0'},'http_version':'1.1','scheme':'ws',
        'path':'/v1/media','raw_path':b'/v1/media','query_string':query,'headers':headers,
        'server':('127.0.0.1',gateway_port),'client':('127.0.0.1',49152),'subprotocols':[],'state':{}}
    try:
        await asyncio.wait_for(app(scope,receive,send),8)
        assert capture is not None,'media handshake did not complete'
        assert len(accepted)>0
        return dict(case=f'media-downlink-{round(delay*1000)}ms',sent_frames=len(emitted),
            accepted_frames=len(accepted),max_input_delay_ms=max(x['input_delay_ms'] for x in accepted),
            frames_delayed_over_120ms=sum(x['input_delay_ms']>120 for x in accepted),
            send_waits_ms=send_waits,capture_diagnostics=capture.diagnostics,
            frames=accepted)
    finally:
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)


@pytest.mark.parametrize("mode", ["pcm", "control"])
def test_signed_duplex_media_keeps_all_uplink_audio_during_slow_downlink(tmp_path, mode):
    result = asyncio.run(_media_scenario(.4, tmp_path / mode, mode))
    assert result["sent_frames"] == 60
    assert result["accepted_frames"] == 60
    assert result["capture_diagnostics"]["dropped_chunks"] == 0
    assert [frame["sequence"] for frame in result["frames"]] == list(range(60))
    assert result["send_waits_ms"] and min(result["send_waits_ms"]) >= 300
    assert result["max_input_delay_ms"] < 200
    assert not result["frames_delayed_over_120ms"]
