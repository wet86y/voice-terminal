"""成品分层存储：互斥驻留、迁移事务、共享预算及回合清理。"""
from types import SimpleNamespace
import asyncio
import json

import pytest

from voice_terminal.screen_observation.storage import ObservationStorage
from voice_terminal.screen_observation.archive import ObservationArchive, ObservationExpired
from voice_terminal.screen_observation.coordinator import ObservationCycle
from voice_terminal.screen_observation.service import ScreenObservationService
from voice_terminal.session.ledger import SessionLedger
from tests.test_observation_coordinator import Transport, material


def test_slow_initial_subtitles_do_not_delay_images_and_are_delivered_later(tmp_path, monkeypatch):
    import threading

    async def run():
        ledger = SessionLedger()
        cycle = ObservationCycle(tmp_path, Transport(), ledger.secondary_mailbox, device_id="local", cycle_id="cycle")
        service = ScreenObservationService(SimpleNamespace(history=ledger), tmp_path)
        service.cycle, cycle.on_transcript = cycle, service._transcript_ready
        entered, release = threading.Event(), threading.Event()
        original = cycle.archive.transcripts
        transcript = {"cycle_id": "cycle", "sequence": 1, "from": .9, "to": 1.1,
                      "text": "图片入库前已经识别的完整台词"}

        def held(*args):
            entered.set()
            assert release.wait(2)
            return original(*args)

        await cycle.start()
        cycle.archive.add_transcript(transcript)
        monkeypatch.setattr(cycle.archive, "transcripts", held)
        try:
            await asyncio.wait_for(cycle.transport.push(), 1)
            assert cycle.ready_through == 1 and not release.is_set()
            ready = ledger.secondary_mailbox.snapshot()
            batches = service.freeze("first", ready)
            assert not service.request_snapshot()["assets"][0]["audio_transcripts"]
            ledger.secondary_mailbox.consume(ready)
            service.consume(batches)
            assert await asyncio.to_thread(entered.wait, 1)
            release.set()
            await cycle._subtitle_task
            await asyncio.gather(*tuple(service._closing))
            await service._reference_task
            assert not ledger.secondary_mailbox.snapshot(), "迟到字幕不能独立唤醒模型"
            service.freeze("late", {})
            assert transcript["text"] in json.dumps(service.request_frames(), ensure_ascii=False)
        finally:
            release.set()
            await service.close()
    asyncio.run(run())


def test_reference_encoding_reuses_ready_mosaic_without_rereading_the_archive(tmp_path, monkeypatch):
    async def run():
        ledger = SessionLedger()
        cycle = ObservationCycle(tmp_path, Transport(), ledger.secondary_mailbox, device_id="local", cycle_id="cycle")
        service = ScreenObservationService(SimpleNamespace(history=ledger), tmp_path)
        service.cycle = cycle
        await cycle.start()
        try:
            await cycle.transport.push()
            row = cycle.pending_batches()[0]["assets"][0]
            service._attention_points = {"point": {"point_key": "point", "focus": "当前进度", "asset": row}}

            def unexpected(*args):
                raise AssertionError("已有就绪拼图不能重新读盘或编码")

            monkeypatch.setattr(cycle.archive, "lease", unexpected)
            service._prepare_references()
            await service._reference_task
            assert service._reference_images["1"] is cycle._encoded["1"]
        finally:
            await service.close()
    asyncio.run(run())


def test_subtitle_preparation_does_not_wait_for_cold_reference_encoding(tmp_path, monkeypatch):
    import threading
    from voice_terminal.providers import request_encoding

    async def run():
        ledger = SessionLedger()
        cycle = ObservationCycle(tmp_path, Transport(), ledger.secondary_mailbox, device_id="local", cycle_id="cycle")
        service = ScreenObservationService(SimpleNamespace(history=ledger), tmp_path)
        service.cycle = cycle
        await cycle.start()
        await cycle.transport.push()
        await cycle._subtitle_task
        row = cycle.pending_batches()[0]["assets"][0]
        cycle.consume("stream-cycle-1")
        service._attention_points = {"point": {"point_key": "point", "focus": "当前进度", "asset": row}}
        encoding, release, subtitles = threading.Event(), threading.Event(), asyncio.Event()
        original_encode, original_subtitles = request_encoding.prepare_image, cycle.prepare_subtitles

        def held(*args):
            encoding.set()
            assert release.wait(2)
            return original_encode(*args)

        async def prepare(*args, **kwargs):
            subtitles.set()
            return await original_subtitles(*args, **kwargs)

        monkeypatch.setattr(request_encoding, "prepare_image", held)
        monkeypatch.setattr(cycle, "prepare_subtitles", prepare)
        service._prepare_references()
        try:
            assert await asyncio.to_thread(encoding.wait, 1)
            await asyncio.wait_for(subtitles.wait(), .5)
            assert not release.is_set()
        finally:
            release.set()
            await service._reference_task
            await service.close()
    asyncio.run(run())


def test_prepared_subtitle_identity_is_not_requeued_after_it_was_delivered(tmp_path):
    async def run():
        ledger = SessionLedger()
        cycle = ObservationCycle(tmp_path, Transport(), ledger.secondary_mailbox, device_id="local", cycle_id="cycle")
        service = ScreenObservationService(SimpleNamespace(history=ledger), tmp_path)
        service.cycle, cycle.on_transcript = cycle, service._transcript_ready
        transcript = {"cycle_id": "cycle", "sequence": 1, "from": .9, "to": 1.1, "text": "已经随图交付的字幕"}
        await cycle.start()
        try:
            cycle.archive.add_transcript(transcript)
            await cycle.transport.push()
            await cycle._subtitle_task
            ready = ledger.secondary_mailbox.snapshot()
            batches = service.freeze("first", ready)
            assert service.request_snapshot()["assets"][0]["audio_transcripts"][0]["text"] == transcript["text"]
            ledger.secondary_mailbox.consume(ready)
            service.consume(batches)
            service._transcript_ready(transcript)
            assert not service._closing and not service._subtitle_pending and not service._recalls
        finally:
            await service.close()
    asyncio.run(run())


def test_recent_materials_are_memory_only_and_expired_materials_are_disk_only(tmp_path):
    now = [1000.]
    store = ObservationStorage(tmp_path, memory_seconds=600, memory_bytes=20, clock=lambda: now[0])
    store.attach()
    try:
        store.put("image", b"picture", 999.)
        store.put("text", "字幕".encode(), 1000.)
        assert store.status()["memory_items"] == 2 and store.status()["disk_bytes"] == 0
        store._stream.seek(0, 2)
        assert store._stream.tell() == 0  # 热材料没有先行磁盘副本。
        now[0] = 1600.
        store.maintain()
        assert set(store._hot).isdisjoint(store._cold)
        assert store.status()["memory_items"] == 0 and store.status()["disk_items"] == 2
        assert store.get("image") == b"picture" and store.get("text").decode() == "字幕"
        assert store.status()["memory_items"] == 0  # 旧材料读取不建立常驻副本。
    finally:
        store.detach()
    assert not store.path.exists()


def test_byte_pressure_spills_oldest_capture_even_when_arrival_order_differs(tmp_path):
    store = ObservationStorage(tmp_path, memory_bytes=8, clock=lambda: 1000.)
    store.attach()
    try:
        store.put("new", b"new!", 999.)
        store.put("older", b"old!", 998.)
        store.put("middle", b"mid!", 998.5)
        assert set(store._hot) == {"new", "middle"} and set(store._cold) == {"older"}
        assert store.status()["memory_bytes"] == 8
        assert all(store.get(key) == data for key, data in
                   (("new", b"new!"), ("older", b"old!"), ("middle", b"mid!")))
    finally:
        store.detach()


def test_failed_spill_restores_hot_material_and_does_not_publish_new_index(tmp_path, monkeypatch):
    store = ObservationStorage(tmp_path, memory_bytes=4, clock=lambda: 1000.)
    store.attach()
    store.put("old", b"old!", 999.)
    original = store._stream
    class FailedDisk:
        def __getattr__(self, name): return getattr(original, name)
        def write(self, data):
            original.write(data[:1])
            raise OSError("合成磁盘故障")
    monkeypatch.setattr(store, "_stream", FailedDisk())
    try:
        with pytest.raises(OSError, match="磁盘故障"):
            store.put("new", b"new!", 1000.)
        assert store.get("old") == b"old!"
        assert store.status()["memory_bytes"] == 4 and store.status()["disk_bytes"] == 0
        assert "new" not in store._sizes and not store._cold
        original.seek(0, 2)
        assert original.tell() == 0
    finally:
        store.detach()


def test_batch_failure_undoes_prior_spills_and_capacity_reservations(tmp_path):
    store = ObservationStorage(tmp_path, memory_bytes=4, capacity_bytes=12, clock=lambda: 1000.)
    store.attach()
    try:
        store.put("old", b"old!", 999.)
        with pytest.raises(BufferError):
            with store.transaction():
                store.put("new", b"new!", 1000.)
                store.put("too-big", b"123456789", 1000.)
        assert set(store._hot) == {"old"} and not store._cold
        store.put("new", b"new!", 1000.)
        assert store.get("old") == b"old!" and store.get("new") == b"new!"
    finally:
        store.detach()


def test_read_lease_survives_memory_to_disk_migration_and_voice_close(tmp_path):
    now=[1000.]
    store=ObservationStorage(tmp_path,clock=lambda:now[0])
    archive=ObservationArchive(tmp_path,'cycle',storage=store)
    row,data=material(1)
    row['from']=row['to']=999.
    row['frames'][0]['captured_at']=999.
    archive.add(row,data)
    with archive.pin(['1']) as reader:
        now[0]=2000.;store.maintain()
        assert store.status()['memory_bytes']==0
        archive.close()
        assert reader.read('1')[1]==data
        with pytest.raises(ObservationExpired): archive.query(at=999)
        assert archive.path.exists()
    assert not archive.path.exists()


def test_more_than_512_transcripts_remain_queryable_and_share_image_budget(tmp_path):
    store = ObservationStorage(tmp_path, memory_bytes=1024, capacity_bytes=2*1024**2, clock=lambda: 1000.)
    archive = ObservationArchive(tmp_path, "cycle", storage=store)
    try:
        for sequence in range(700):
            archive.add_transcript({"cycle_id":"cycle", "sequence":sequence,
                "from":float(sequence), "to":sequence+.5, "text":f"字幕{sequence}"})
        rows = archive.transcripts(0, 1000)
        assert len(rows) == 700 and rows[0]["text"] == "字幕0" and rows[-1]["text"] == "字幕699"
        assert store.status()["memory_bytes"] <= 1024 and store.status()["disk_items"] > 0
        archive.add_transcript({"cycle_id":"second-capture", "sequence":0,
            "from":900., "to":901., "text":"第二采集段"})
        assert len(archive.transcripts(0,1000)) == 701
    finally:
        archive.close()
    assert not store.path.exists()


def test_subtitles_freeze_with_images_are_not_replayed_in_history_and_recall_refreshes(tmp_path):
    async def run():
        ledger = SessionLedger()
        cycle = ObservationCycle(tmp_path, Transport(), ledger.secondary_mailbox, device_id="local", cycle_id="cycle")
        service = ScreenObservationService(SimpleNamespace(history=ledger), tmp_path)
        service.cycle = cycle
        cycle.on_transcript = service._transcript_ready
        try:
            await cycle.start()
            await cycle.transport.push()
            cycle.archive.add_transcript({"cycle_id":"cycle", "sequence":1, "from":.9,"to":1.1,"text":"同期台词"})
            await cycle.prepare_subtitles()
            ready = ledger.secondary_mailbox.snapshot()
            batches = service.freeze("first", ready)
            frozen = service.request_snapshot()
            assert frozen["assets"][0]["audio_transcripts"][0]["text"] == "同期台词"
            text = json.dumps(service.request_frames(), ensure_ascii=False)
            assert "同期台词" in text
            ledger.secondary_mailbox.consume(ready)
            service.consume(batches)
            assert "同期台词" not in json.dumps(ledger.model_context_messages(), ensure_ascii=False)
            late = {"cycle_id":"cycle", "sequence":2,"from":.95,"to":1.05,"text":"迟到字幕"}
            cycle.archive.add_transcript(late); service._transcript_ready(late)
            assert len(frozen["assets"][0]["audio_transcripts"]) == 1
            assert not ledger.secondary_mailbox.project({})
            service.freeze("later", {})
            assert not service.request_snapshot()["recalled"], "字幕原图尚在后台准备，本次不能等待"
            await asyncio.gather(*service._closing)
            await service._reference_task
            assert not ledger.secondary_mailbox.snapshot(), "迟到字幕不独立唤醒模型"
            service.freeze("later-ready", {})
            recalled = service.request_snapshot()["recalled"]
            assert recalled[0]["asset_id"] == "1"
            assert [row["text"] for row in recalled[0]["audio_transcripts"]] == ["同期台词","迟到字幕"]
            newer={"cycle_id":"cycle","sequence":3,"from":.96,"to":1.04,"text":"冻结后才到的字幕"}
            cycle.archive.add_transcript(newer);service._transcript_ready(newer)
            service.consume([])
            assert not service.request_frames()
            service.freeze('newer',{})
            if service._reference_task is not None:
                await asyncio.gather(*service._closing)
            await service._reference_task
            service.freeze('newer-ready', {})
            assert len(recalled[0]['audio_transcripts'])==2
            assert service.request_snapshot()['recalled'][0]['audio_transcripts'][-1]['text']=='冻结后才到的字幕'
            service.consume([])
        finally:
            await service.close()
    asyncio.run(run())


def test_capture_switch_waits_for_completed_transcript_storage_without_retaining_pcm(tmp_path, monkeypatch):
    import threading
    async def run():
        ledger=SessionLedger(); delivered=[]
        cycle=ObservationCycle(tmp_path,Transport(),ledger.secondary_mailbox,device_id='local',cycle_id='cycle',
            audio_admission=lambda:('fixture',False),on_transcript=delivered.append)
        entered,release=threading.Event(),threading.Event()
        original=cycle.archive.add_transcript
        def held(row, **kwargs):
            entered.set()
            assert release.wait(5)
            original(row, **kwargs)
        monkeypatch.setattr(cycle.archive,'add_transcript',held)
        class Asr:
            url='fixture'
            async def connect(self): pass
            async def close(self): pass
            async def transcribe_observation(self, *_, **kwargs):
                return {'status':'complete','text':'识别完成，迁移尚未结束','route':'offline'}
        audio=cycle.audio;audio._asr=Asr()
        cycle.archive.storage.put_audio('raw', b'\0\0')
        audio._pending.append(({'cycle_id':'cycle','sequence':1,'from':1.,'to':2.},'raw'))
        audio._recognition=asyncio.create_task(audio._recognize('fixture',False))
        try:
            assert await asyncio.to_thread(entered.wait,5)
            closing=asyncio.create_task(audio.close())
            await asyncio.sleep(0)
            assert not closing.done()
            release.set();await closing
            assert not audio._pending and not audio._gaps
            assert len(delivered)==1
            assert cycle.archive.transcripts(1,2)[0]['text']=='识别完成，迁移尚未结束'
        finally:
            release.set();await cycle.close()
    asyncio.run(run())


def test_audio_priority_borrows_images_then_spills_only_excess_and_reclaims_files(tmp_path):
    store=ObservationStorage(tmp_path,memory_bytes=50,audio_memory_bytes=15,capacity_bytes=200,clock=lambda:100.)
    store.attach()
    try:
        for i in range(10):store.put(f"image:{i}",b"p"*5,90.+i)
        assert store.status()["memory_bytes"]==50 and store.status()["disk_bytes"]==0
        for i in range(3):store.put_audio(f"audio:{i}",b"a"*5)
        assert store.status()["memory_bytes"]==50 and store.status()["audio_memory_bytes"]==15
        assert len(store._hot)==7 and len(store._cold)==3
        store.put_audio("overflow",b"b"*5)
        handle=store._audio["overflow"][0]
        assert not isinstance(handle,bytes) and store.get_audio("overflow")==b"b"*5
        before=store.status()["disk_bytes"]
        store.release_audio("overflow")
        assert handle.closed and store.status()["disk_bytes"]==before-5
        for i in range(3):store.release_audio(f"audio:{i}")
        assert store.status()["audio_pending_bytes"]==0
        for i in range(3):store.put(f"new:{i}",b"n"*5,100.)
        assert store.status()["memory_bytes"]==50  # 音频空间空闲后图片可再次借用。
    finally:store.detach()


def test_full_budget_transcript_replaces_raw_atomically_without_waiting_model(tmp_path):
    store=ObservationStorage(tmp_path,memory_bytes=512,audio_memory_bytes=256,capacity_bytes=1024,clock=lambda:2.)
    archive=ObservationArchive(tmp_path,"cycle",storage=store)
    try:
        store.put("image",b"p"*512,1.)
        store.put_audio("raw",b"a"*512)
        handle=store._audio["raw"][0]
        archive.add_transcript({"cycle_id":"capture","sequence":1,"from":1.,"to":2.,"text":"替代原件"},replacing_audio="raw")
        assert handle.closed and store.status()["audio_pending_bytes"]==0
        assert store.status()["material_bytes"]<1024 and archive.transcripts(1,2)[0]["text"]=="替代原件"
        assert store.get("image")==b"p"*512
    finally:archive.close()


def test_audio_spill_failure_restores_borrowed_image_memory(tmp_path,monkeypatch):
    store=ObservationStorage(tmp_path,memory_bytes=5,audio_memory_bytes=5,clock=lambda:100.)
    store.attach();store.put("image",b"image",99.)
    original=store._stream
    class DiskFailure:
        def __getattr__(self,name):return getattr(original,name)
        def write(self,data):raise OSError("合成失败")
    monkeypatch.setattr(store,"_stream",DiskFailure())
    try:
        with pytest.raises(OSError):store.put_audio("audio",b"audio")
        assert store.get("image")==b"image" and not store._cold and not store._audio
        assert store.status()["memory_bytes"]==5 and store.status()["material_bytes"]==5
    finally:store.detach()


def test_main_checkpoint_status_and_consume_do_not_wait_for_material_locks(tmp_path):
    import threading
    import time
    async def run():
        ledger=SessionLedger();cycle=ObservationCycle(tmp_path,Transport(),ledger.secondary_mailbox,device_id="local",cycle_id="cycle")
        service=ScreenObservationService(SimpleNamespace(history=ledger),tmp_path);service.cycle=cycle
        await cycle.start();await cycle.transport.push()
        entered,release=threading.Event(),threading.Event()
        def hold():
            with cycle.archive._lock,cycle.archive.storage._lock:
                entered.set();release.wait(3)
        holding=asyncio.create_task(asyncio.to_thread(hold));await asyncio.to_thread(entered.wait,3)
        try:
            start=time.perf_counter()
            assert service.status()["archive"]["assets"]==1
            batches=service.freeze("request",ledger.secondary_mailbox.snapshot())
            assert service.request_snapshot()["assets"][0]["asset_id"]=="1"
            service.consume(batches)
            service.invalidate()
            assert cycle.closed and cycle.archive.status()["closed"]
            assert time.perf_counter()-start<.15
            assert not release.is_set()
        finally:release.set();await holding;await service.close()
    asyncio.run(run())


def test_parallel_subtitle_preparation_for_different_images_does_not_discard_ready_views(tmp_path,monkeypatch):
    import threading
    async def run():
        cycle=ObservationCycle(tmp_path,Transport(),SessionLedger().secondary_mailbox,device_id="local",cycle_id="cycle")
        row1,row2=material(1)[0],material(2)[0]
        entered,release=threading.Event(),threading.Event()
        def transcripts(first,last):
            if first==1.:
                entered.set();assert release.wait(3)
            return [{"sequence":int(first),"text":str(first)}]
        monkeypatch.setattr(cycle.archive,"transcripts",transcripts)
        first=asyncio.create_task(cycle.prepare_subtitles([row1]))
        try:
            assert await asyncio.to_thread(entered.wait,3)
            await cycle.prepare_subtitles([row2])
            release.set();await first
            assert cycle.subtitles(row1)["audio_transcripts"][0]["sequence"]==1
            assert cycle.subtitles(row2)["audio_transcripts"][0]["sequence"]==2
        finally:release.set();await first;await cycle.close()
    asyncio.run(run())
