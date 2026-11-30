"""当前在线TTS验证：静音缓存、取消交接与在线回执；退役本地模型不再接入。"""
from __future__ import annotations
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from voice_terminal.providers.minimax_tts import MiniMaxTtsClient
from voice_terminal.config import load_config
from scripts.workspace_assets import ManagedRun


async def playback_gate_case(client):
    """真实适配器经过公共管线；回调写入测试缓冲，始终不打开音频设备。"""
    from voice_terminal.audio.player import PcmPlayer
    from voice_terminal.controller.episode_output import EpisodeSpeechOutput, SpeechHandle
    async def noop(*args, **kwargs):
        pass
    player = PcmPlayer(sample_rate=client.sample_rate, channels=1, output_device=None)
    controller = SimpleNamespace(tts=client, player=player,
        options=SimpleNamespace(tts_pacing=False, tts_lead_ms=2500, tts_local_buffer_ms=3000),
        bridge_options={}, _turn_timings={}, _track=lambda task: task)
    output = EpisodeSpeechOutput(controller)
    output.runtime = SimpleNamespace(gate=lambda identity: None, emit=noop, log=noop,
                                    user_speaking=True, closed=False, request_started_at=None)
    output.loop = asyncio.get_running_loop()
    output._playback_hold = True
    output._playback_release.clear()
    handle = SpeechHandle(output, ("verification", "gate"), "gate-turn", 0, "calm")
    handle.tts_client = client
    handle.text = "第一段正文必须提前生成，但在播放许可关闭时保持静音。第二段保留正常预取窗口。最后一段文字仍应保持可改。"
    output.handle = handle
    output._handles_by_token[handle.workspace.token] = handle
    async def deltas():
        yield handle.text
        yield None
    task = asyncio.create_task(output._play_stream(handle.workspace, handle.workspace.token, deltas(),
                                                   handle=handle, speech_id=handle.speech_id))
    handle.task = task
    try:
        async with asyncio.timeout(90):
            while handle.tts_session is None or not handle.tts_session.received_bytes:
                if task.done():
                    await task
                    raise AssertionError("公共管线没有提前合成音频")
                await asyncio.sleep(.01)
        buffer = bytearray(3200)
        player._callback(buffer, 1600, None, None)
        assert not any(buffer) and player.buffered_ms == 0, "关闭播放许可时设备缓冲存在声音"
        cached_bytes = handle.tts_session.received_bytes
        locked_chars = handle.sent_chars
        if client.effective_scheduling == "sentence_window":
            assert locked_chars < len(handle.text), "正常锁定窗口扩大到整个可改尾巴"
            assert len(handle.admission.submitted_clauses) <= 2, "超过当前块加一个预取块"
        output.runtime.user_speaking = False
        output.release_held()
        heard = False
        async with asyncio.timeout(120):
            while not task.done():
                frames = max(1, client.sample_rate // 50)
                buffer = bytearray(frames * 2)
                player._callback(buffer, frames, None, None)
                heard = heard or any(buffer)
                await asyncio.sleep(.005)
        await task
        assert heard, "授权后回调没有读到音频"
        return {"held_pcm_bytes": cached_bytes, "locked_chars_before_release": locked_chars,
                "silent_before_release": True, "audio_after_release": True}
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if handle.tts_session is not None:
            await handle.tts_session.close()


async def cancellation_case(client, *, before_audio):
    """取消前不读取音频；cancelled（已取消）的读流必须为空。"""
    old = client.session(fresh=True)
    await old.start()
    arrived = asyncio.Event()
    old.first_audio_callback = arrived.set
    long_text = "这是一段用于检验提前合成取消交接的播报正文，所有音频暂存在事务内部，不进入播放器。" * 6
    sending = asyncio.create_task(old.send_text(long_text))
    if before_audio:
        await asyncio.sleep(.03)
    else:
        async with asyncio.timeout(120):
            while not int(getattr(old, "received_bytes", 0)):
                await asyncio.sleep(.01)
    cached = int(getattr(old, "received_bytes", 0))
    started = time.perf_counter()
    confirmed = await old.cancel(timeout_seconds=2)
    await asyncio.gather(sending, return_exceptions=True)
    cancel_ms = round((time.perf_counter() - started) * 1000, 2)
    await old.close()
    release_ms = round((time.perf_counter() - started) * 1000, 2)
    native_release = getattr(old, "context_release_confirmed", None)
    assert [chunk async for chunk in old.audio_chunks()] == [], "旧事务取消后仍返回音频"
    assert int(getattr(old, "_buffered_bytes", 0)) == 0, "旧事务缓存未释放"
    fresh = client.session(fresh=True)
    first_time = []
    fresh.first_audio_callback = lambda: first_time.append(time.perf_counter()) if not first_time else None
    await fresh.start()
    await fresh.send_text("新的请求应完整生成，不携带上一事务的音频。")
    if getattr(fresh, "bidi", False):
        await fresh.flush()
    else:
        await fresh.finish()
    chunks = []
    async with asyncio.timeout(120):
        async for chunk in fresh.audio_chunks():
            if not first_time:
                first_time.append(time.perf_counter())
            chunks.append(chunk)
    count = sum(map(len, chunks))
    assert count > 0, "取消后的新请求没有完整音频"
    receipts = int(getattr(fresh, "completed_segments", 0))
    await fresh.close()
    return {"before_audio": before_audio, "cached_bytes": cached, "cancel_confirmed": confirmed,
            "cancel_ms": cancel_ms, "old_session_close_ms": release_ms, "native_release_confirmed": native_release,
            "next_first_audio_ms": round((first_time[0] - started) * 1000, 2),
            "next_pcm_bytes": count,
            "next_completed_segments": receipts if not getattr(fresh, "bidi", False) else None,
            "next_server_boundary_events": receipts if getattr(fresh, "bidi", False) else None}












async def online(report):
    config = load_config(ROOT / "config/default.yaml", ROOT / ".local/config/local.yaml")
    key = os.environ.get(config.tts.api_key_env, "").strip()
    if not key:
        raise RuntimeError("未发现在线语音凭据。")
    for transport in ("websocket", "websocket_bidi"):
        client = MiniMaxTtsClient(base_url=config.tts.base_url, websocket_path=config.tts.websocket_path,
                                 model=config.tts.model, api_key=key, sample_rate=config.tts.sample_rate,
                                 voice_id=config.tts.voice_id, transport=transport,
                                 scheduling="sentence_window" if transport == "websocket" else "playback_window",
                                 emotion_mode="off", timeout_ms=30000)
        try:
            result = await cancellation_case(client, before_audio=False)
            if transport == "websocket":
                assert result["next_completed_segments"] > 0, "标准传输缺少可信分段回执"
            report[transport] = result
            report[transport]["playback_gate"] = await playback_gate_case(client)
            print(json.dumps({transport: result}, ensure_ascii=False), flush=True)
        finally:
            await client.close()


async def main(args):
    saved_path = ROOT / ".local/cache/reports/tts-integration/results.json"
    report = {}
    report["fields"] = {"before_audio": "首音频前取消", "cached_bytes": "取消前已生成字节",
              "cancel_confirmed": "应用层取消确认", "cancel_ms": "应用层取消毫秒",
              "old_session_close_ms": "旧会话关闭毫秒", "native_release_confirmed": "原生执行锁与上下文释放确认，在线为无此机制",
              "next_first_audio_ms": "取消至下一请求首音频毫秒",
              "next_pcm_bytes": "新请求完整音频字节", "next_completed_segments": "客户端正文块完成回执数，仅标准传输与本地",
              "next_server_boundary_events": "双向流式的服务端边界事件数，不表示客户端文本块回执"}
    report["fields"].update(held_pcm_bytes="播放许可关闭时缓存字节", locked_chars_before_release="授权前锁定字数",
                            silent_before_release="授权前回调静音", audio_after_release="授权后回调顺序读取音频")
    try:
        if args.online:
            await online(report)
    finally:
        path = ROOT / ".local/cache/reports/tts-integration/results.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--online", action="store_true", help="online（在线真实验证，会产生少量合成用量）")
    asyncio.run(main(parser.parse_args()))
