"""长期观察通道：分块、双路隔离、接收确认、重连和控制回执。"""
import asyncio
import json
import struct
from types import SimpleNamespace

import pytest

from voice_terminal.screen_observation.transport import NativeObservationTransport, RemoteObservationTransport, ObservationOperationError
from voice_terminal.screen_observation.stream import MaterialDecoder, ObservationStreamHub, decode_packet, CHUNK_BYTES
from voice_terminal.screen_observation.coordinator import ObservationCycle
from voice_terminal.session.ledger import SessionLedger
from tests.test_observation_coordinator import material, Transport
from tests.test_observation_audio import audio_metadata


def image_header(sequence=1, **changes):
    row, data=material(sequence)
    row["frames"][0].update(segment_id="segment",device_time_us=sequence*1_000_000)
    return {"kind":"image","sequence":sequence,"offset":0,"total":len(data),"metadata":row,**changes},data


def packet(header,data=b""):
    raw=json.dumps(header).encode()
    return struct.pack("<I",len(raw))+raw+data


def test_chunks_preserve_actual_capture_time_identity_and_interleave_audio():
    decoder=MaterialDecoder("cycle",window={"process_id":123})
    header,_=image_header(); pixels=b"x"*(CHUNK_BYTES+5)
    header["total"]=header["metadata"]["bytes"]=len(pixels)
    assert decoder.accept(header,pixels[:CHUNK_BYTES]) is None
    pcm=b"\x01\x00"*320
    audio={"kind":"audio","sequence":1,"offset":0,"total":len(pcm),"metadata":audio_metadata()}
    assert decoder.accept(audio,pcm)[3]==pcm
    final=decoder.accept({**header,"offset":CHUNK_BYTES},pixels[CHUNK_BYTES:])
    assert final[2]["from"]==1. and final[2]["frames"][0]["device_time_us"]==1_000_000
    assert final[3]==pixels
    assert decoder.accept(header,pixels[:CHUNK_BYTES]) is None


@pytest.mark.parametrize("change",[{"offset":1},{"total":2**22},{"sequence":True},{"offset":-1},
    {"metadata":{"cycle_id":"retired"}}, {"sequence":2}])
def test_stream_rejects_bad_ranges_cycles_and_watermarks(change):
    header,data=image_header()
    with pytest.raises(ValueError):MaterialDecoder("cycle").accept({**header,**change},data)


@pytest.mark.parametrize("raw",[b"x",struct.pack("<I",17000)+b"{}",packet([],b""),packet({},b"x"*(CHUNK_BYTES+1))],
    ids=["truncated","large-header","non-object","large-chunk"])
def test_binary_frame_rejects_invalid_or_oversized_headers(raw):
    with pytest.raises(ValueError):decode_packet(raw)


def test_reconnect_discards_partial_assembly_and_keeps_completed_watermark():
    decoder=MaterialDecoder("cycle")
    first,data=image_header();assert decoder.accept(first,data)[1]==1
    second,data=image_header(2);assert decoder.accept(second,data[:2]) is None
    decoder.reconnect({"image":1,"audio":0})
    assert decoder.accept(first,image_header()[1]) is None
    assert decoder.accept(second,data)[1]==2


@pytest.mark.asyncio
async def test_slow_image_adoption_does_not_block_audio_and_ack_requires_ownership(tmp_path,monkeypatch):
    transport=Transport();transport.window={"process_id":123}
    cycle=ObservationCycle(tmp_path,transport,SessionLedger().secondary_mailbox,device_id="remote",cycle_id="cycle",
        audio_admission=lambda:None,clock=SimpleNamespace(synchronize=lambda *_args,**_kwargs:asyncio.sleep(0),
            project_span=lambda *_:(1.,1.02,.001),project=lambda rows:rows))
    entered,release=asyncio.Event(),asyncio.Event();original=cycle.receive_image
    async def held(*args):
        entered.set();await release.wait();await original(*args)
    monkeypatch.setattr(cycle,"receive_image",held)
    await cycle.start()
    try:
        header,data=image_header();await transport.ingest(header,data);await entered.wait()
        pcm=b"\x01\x00"*320
        await transport.ingest({"kind":"audio","sequence":1,"offset":0,"total":len(pcm),"metadata":audio_metadata()},pcm)
        for _ in range(100):
            if transport.received["audio"]==1:break
            await asyncio.sleep(.001)
        assert transport.received=={"image":0,"audio":1}
        assert cycle.audio.received_through==1 and cycle.ready_through==0
        release.set()
        for _ in range(100):
            if transport.received["image"]==1:break
            await asyncio.sleep(.001)
        assert transport.received=={"image":1,"audio":1} and cycle.consumed_through==0
        assert cycle.archive.status()["assets"]==1
    finally:release.set();await cycle.close()


@pytest.mark.asyncio
async def test_remote_open_registers_one_long_stream_without_file_transfer(tmp_path):
    hub=ObservationStreamHub();calls=[]
    connection=SimpleNamespace(connected=True,connection_generation=3,executor_generation=7)
    registry=SimpleNamespace(connection=lambda _:connection)
    async def execute(**call):
        calls.append(call)
        assert hub.find("remote","cycle") is transport
        assert call["arguments"]=={"operation":"open_window","cycle_id":"cycle","capture_audio":True,
            "stream_protocol":1,"window":{"process_id":123}}
        return SimpleNamespace(status="succeeded",result={"state":"running","stream_protocol":1})
    transport=RemoteObservationTransport(SimpleNamespace(execute=execute),hub,registry,"remote",connection,window={"process_id":123})
    transport.bind(SimpleNamespace())
    try:
        assert await transport.open("cycle")=={"state":"running","stream_protocol":1}
        assert len(calls)==1 and calls[0]["expected_connection"] is connection
        connection.connected=False
        with pytest.raises(RuntimeError):transport.ensure_current()
    finally:await transport.close()
    assert hub.find("remote","cycle") is None


@pytest.mark.asyncio
async def test_remote_start_failure_releases_registered_stream():
    hub=ObservationStreamHub();connection=SimpleNamespace(connected=True)
    async def execute(**_):raise RuntimeError("synthetic remote failure")
    transport=RemoteObservationTransport(SimpleNamespace(execute=execute),hub,SimpleNamespace(connection=lambda _:connection),"remote",connection)
    transport.bind(SimpleNamespace())
    with pytest.raises(RuntimeError,match="synthetic remote failure"):await transport.open("cycle")
    assert hub.find("remote","cycle") is None and not transport._consumer_tasks


@pytest.mark.asyncio
async def test_framed_operation_error_keeps_native_worker_and_following_reply(tmp_path):
    executable=tmp_path/"synthetic-host.exe";executable.write_bytes(b"never executed")
    transport=NativeObservationTransport(executable,tmp_path);reader=asyncio.StreamReader();calls=[]
    class Writer:
        def write(self,raw):
            header=json.loads(raw[4:]);calls.append(header)
            reply={"kind":"reply","request_id":header["request_id"],"payload_bytes":0,
                "ok":header["operation"]=="status"}
            reply.update({"result":{"state":"running"}} if reply["ok"] else {"error":"合成业务失败"})
            reader.feed_data(packet(reply))
        async def drain(self):pass
    process=SimpleNamespace(returncode=None,stdin=Writer(),stdout=reader)
    transport.process=process;transport.cycle_id="cycle"
    reading=asyncio.create_task(transport._read())
    try:
        with pytest.raises(ObservationOperationError,match="合成业务失败"):await transport.request("unsupported")
        assert transport.process is process
        assert await transport.request("status")=={"state":"running"}
        assert len({h["request_id"]for h in calls})==2
    finally:reading.cancel();await asyncio.gather(reading,return_exceptions=True)


@pytest.mark.asyncio
async def test_full_material_budget_resumes_image_receiver_after_empty_asr_consumes_audio(tmp_path):
    permit=None;transport=Transport();transport.window={"process_id":123}
    clock=SimpleNamespace(synchronize=lambda *_a,**_k:asyncio.sleep(0),project_span=lambda *_:(1.,1.02,.001),project=lambda rows:rows)
    cycle=ObservationCycle(tmp_path,transport,SessionLedger().secondary_mailbox,device_id="remote",cycle_id="cycle",
        clock=clock,capacity_bytes=640,audio_admission=lambda:permit)
    class Recognizer:
        url="fixture"
        async def connect(self):pass
        async def close(self):pass
        async def transcribe_observation(self,*_,**__):return {"status":"complete","text":"","route":"offline"}
    cycle.audio._asr=Recognizer()
    await cycle.start()
    try:
        await cycle.audio.receive(audio_metadata(),b"\x01\x00"*320)
        header,data=image_header();await transport.ingest(header,data)
        for _ in range(100):
            if cycle.state.get("image_receive_state")=="capacity":break
            await asyncio.sleep(.001)
        assert cycle.state["image_receive_state"]=="capacity" and transport.received["image"]==0
        assert cycle.archive.storage.status()["audio_pending_bytes"]==640
        permit=("fixture",False)
        await cycle.audio._recognize(*permit)
        for _ in range(100):
            if transport.received["image"]==1:break
            await asyncio.sleep(.001)
        assert transport.received["image"]==1 and cycle.ready_through==1 and cycle.consumed_through==0
        assert cycle.archive.storage.status()["audio_pending_bytes"]==0
    finally:await cycle.close()


@pytest.mark.asyncio
async def test_observation_gateway_reuses_real_signature_and_rejects_scope_replay(tmp_path):
    import base64
    import time
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from voice_terminal.devices.trust import DeviceTrustStore,DeviceRequestAuthenticator,device_request_proof_message
    from voice_terminal.server.http_api import create_app
    from tests.device_gateway_support import configure_test_gateway
    store=DeviceTrustStore(tmp_path);key=Ed25519PrivateKey.generate()
    public=key.public_key().public_bytes(serialization.Encoding.OpenSSH,serialization.PublicFormat.OpenSSH).decode()
    store.approve("remote",public)
    core="1"*32;auth=DeviceRequestAuthenticator(store,core_session_id=core)
    connection=SimpleNamespace(connected=True,connection_generation=3,executor_generation=7)
    hub=ObservationStreamHub();runtime=SimpleNamespace(core_session_id=core,device_trust_store=store,
        device_request_authenticator=auth,history=SimpleNamespace(screen_observation=SimpleNamespace(streams=hub)))
    port=configure_test_gateway(runtime);app=create_app(runtime)
    transport=RemoteObservationTransport(None,hub,SimpleNamespace(connection=lambda _:connection),"remote",connection)
    transport.cycle_id="cycle";hub.register(transport)
    payload={"protocol_version":1,"cycle_id":"cycle","connection_generation":3,"executor_generation":7}
    def headers():
        challenge=auth.issue_challenge("remote","GET","/v1/observation")["challenge"]
        now=time.time_ns()//1_000_000
        proof=device_request_proof_message(method="GET",path="/v1/observation",device_id="remote",
            core_session_id=core,challenge=challenge,timestamp_ms=now,payload=payload)
        return {"x-voice-terminal-device-id":"remote","x-voice-terminal-core-session-id":core,
            "x-voice-terminal-challenge":challenge,"x-voice-terminal-timestamp-ms":str(now),
            "x-voice-terminal-signature":base64.b64encode(key.sign(proof)).decode()}
    async def invoke(query,identity,*,server_port=port):
        from urllib.parse import urlencode
        scope={"type":"websocket","asgi":{"version":"3.0"},"scheme":"ws","path":"/v1/observation",
            "raw_path":b"/v1/observation","query_string":urlencode(query).encode(),"http_version":"1.1",
            "headers":[(k.encode(),v.encode())for k,v in identity.items()],"server":("127.0.0.1",server_port),
            "client":("127.0.0.1",123),"subprotocols":[]}
        incoming=iter([{"type":"websocket.connect"},{"type":"websocket.disconnect","code":1000}]);sent=[]
        async def receive():return next(incoming)
        async def send(message):sent.append(message)
        await app(scope,receive,send)
        return sent
    # Retired is a terminal authenticated result, distinct from an untrusted rejection.
    hub.unregister(transport)
    signed=headers();sent=await invoke(payload,signed)
    assert sent[0]["type"]=="websocket.accept" and json.loads(sent[1]["text"])["type"]=="observation.retired"
    assert (await invoke(payload,signed))[0]["code"]==1008  # 一次性挑战不能重放。
    assert (await invoke({**payload,"cycle_id":"other"},headers()))[0]["code"]==1008
    assert (await invoke(payload,headers(),server_port=port+1))[0]["code"]==1008
    hub.register(transport)
    assert (await invoke({**payload,"executor_generation":8},headers()))[0]["code"]==1008


@pytest.mark.asyncio
async def test_legacy_file_mode_start_is_stopped_without_waiting_for_stream():
    calls=[];hub=ObservationStreamHub();connection=SimpleNamespace(connected=True)
    async def execute(**request):
        calls.append(request["arguments"])
        return SimpleNamespace(status="succeeded",result={"state":"running"})
    transport=RemoteObservationTransport(SimpleNamespace(execute=execute),hub,SimpleNamespace(connection=lambda _:connection),"remote",connection)
    transport.bind(SimpleNamespace())
    with pytest.raises(RuntimeError,match="同步更新两端"):await transport.open("cycle")
    assert [row["operation"]for row in calls]==["open","stop"]
    assert calls[-1]=={"operation":"stop","cycle_id":"cycle"} and hub.find("remote","cycle") is None
