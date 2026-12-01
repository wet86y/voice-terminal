import asyncio
import json
import sqlite3
import time
import pytest
from threading import Event, get_ident
from unittest.mock import patch

from voice_terminal.session.ledger import SessionLedger
from voice_terminal.session.contracts import DeliveryReport
from voice_terminal.session.storage import SessionJournal, StoredSequence


def test_deferred_image_archive_snapshots_and_keeps_latest_revision_in_checkpoint(tmp_path, monkeypatch):
    journal = SessionJournal(tmp_path, cache_bytes=0)
    images = StoredSequence(journal, "screen_images", defer_encoding=True)
    entered, release = Event(), Event()
    encode = journal._encode_image
    threads = []

    def delayed(value):
        if isinstance(value, dict) and "attachments" in value:
            threads.append(get_ident())
            if not entered.is_set():
                entered.set()
                assert release.wait(5)
        return encode(value)

    monkeypatch.setattr(journal, "_encode_image", delayed)
    original = {"attachments": [{"base64": "eA==", "role": "global"}]}
    try:
        images.append(original)
        assert entered.wait(5)
        original["attachments"][0]["base64"] = "调用方事后修改"
        assert images[0]["attachments"][0]["base64"] == "eA=="
        images[0] = {"attachments": [{"base64": "eQ==", "role": "global"}]}
        journal.write(journal.STATE_KEY, {"image_sequence": images.checkpoint()})
        release.set()
        assert journal.flush()
        assert threads and all(thread != get_ident() for thread in threads)
        with sqlite3.connect(journal.path) as connection:
            image = connection.execute("SELECT body FROM records WHERE bucket=?", (images.bucket,)).fetchone()
            state = connection.execute("SELECT body FROM records WHERE bucket=?", (journal.STATE_KEY[0],)).fetchone()
        assert json.loads(image[0]) == images[0] == {"attachments": [{"base64": "eQ==", "role": "global"}]}
        assert json.loads(state[0])["image_sequence"] == images.checkpoint()
    finally:
        release.set()
        assert journal.close()


def test_image_archive_failure_keeps_live_context_and_atomic_recovery_checkpoint(tmp_path):
    from tests.test_screen_capture import packet

    ledger = SessionLedger()
    ledger.attach_storage(tmp_path, cache_bytes=0, resume=True)
    assert ledger.journal.flush()
    with sqlite3.connect(ledger.journal.path) as connection:
        connection.execute("CREATE TRIGGER fail_image BEFORE INSERT ON records "
                           "WHEN NEW.bucket LIKE 'screen_images-%' BEGIN SELECT RAISE(FAIL, 'disk failure'); END;")
    try:
        stored = ledger.store_screen_capture(packet(), "conversation", "turn")
        assert ledger.commit_screen_capture(stored)
        expected = ledger.model_context_messages()
        assert not ledger.journal.flush()
        assert ledger.journal.pending_bytes > 0
        assert ledger.model_context_messages() == expected
        with sqlite3.connect(ledger.journal.path) as connection:
            state = json.loads(connection.execute("SELECT body FROM records WHERE bucket=?", (ledger.journal.STATE_KEY[0],)).fetchone()[0])
            assert state["image_sequence"]["count"] == 0, "图片写入失败不能提前提交引用它的恢复检查点"
            connection.execute("DROP TRIGGER fail_image")
        assert ledger.journal.flush()
        assert ledger.journal.pending_bytes == 0 and ledger.journal.error is None
        assert ledger.close_storage()
        restored = SessionLedger()
        restored.attach_storage(tmp_path, cache_bytes=0, resume=True)
        try:
            assert restored.model_context_messages() == expected
        finally:
            assert restored.close_storage()
    finally:
        with sqlite3.connect(ledger.journal.path) as connection:
            connection.execute("DROP TRIGGER IF EXISTS fail_image")
        assert ledger.close_storage()


def test_input_preparation_reads_cold_history_off_loop_and_reuses_ready_projection(tmp_path, monkeypatch):
    async def scenario():
        ledger = SessionLedger(storage_dir=tmp_path, cache_bytes=0)
        try:
            for index in range(12):
                ledger.commit_input(str(index), f"完整原文{index}")
            assert await asyncio.to_thread(ledger.journal.flush)
            loop_thread = get_ident()
            reads = []
            read = ledger.journal.read

            def observed(*args):
                reads.append(get_ident())
                return read(*args)

            monkeypatch.setattr(ledger.journal, "read", observed)
            await ledger.prepare_model_context()
            assert len(reads) == 12 and all(thread != loop_thread for thread in reads)
            before = len(reads)
            await ledger.prepare_model_context()
            messages = ledger.model_context_messages()
            assert len(reads) == before, "准备及派发均不重复读取旧台账，即使读取缓存容量为0"
            assert all(f"完整原文{index}" in json.dumps(messages, ensure_ascii=False) for index in range(12))
            assert ledger._model_entry_cursor == 12
            assert ledger._model_generation.on_publish == ledger._persist_model_summary
        finally:
            assert ledger.close_storage()

    asyncio.run(scenario())


def test_input_preparation_keeps_arrivals_and_existing_compaction_owner(monkeypatch):
    async def scenario():
        ledger = SessionLedger()
        ledger.commit_input("first", "第一轮")
        ledger.model_context_messages()
        manager = ledger._model_generation
        ledger.commit_semantic_event("ready", {"text": "启动前资料"})
        entered, release = Event(), Event()
        project = SessionLedger.model_context_messages

        def delayed(source):
            if source is not ledger:
                entered.set()
                assert release.wait(5)
            return project(source)

        monkeypatch.setattr(SessionLedger, "model_context_messages", delayed)
        task = asyncio.create_task(ledger.prepare_model_context())
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            ledger.commit_input("new", "准备期间的新输入")
            pending = object()
            manager.pending_result = pending
        finally:
            release.set()
            await task
        assert ledger._model_generation is manager
        assert manager.pending_result is pending
        text = json.dumps(ledger.model_context_messages(), ensure_ascii=False)
        assert "第一轮" in text and "启动前资料" in text and "准备期间的新输入" in text
        assert len({item.sequence for item in manager.items}) == len(manager.items) == 3

    asyncio.run(scenario())


@pytest.mark.parametrize("with_image", [False, True])
def test_input_preparation_cannot_restore_history_after_reset(monkeypatch, with_image):
    async def scenario():
        ledger = SessionLedger()
        ledger.commit_input("old", "旧会话原文")
        if with_image:
            from tests.test_screen_capture import packet
            image = ledger.store_screen_capture(packet(), "old", "old")
            ledger.commit_screen_capture(image)
        entered, release = Event(), Event()
        project = SessionLedger.model_context_messages

        def delayed(source):
            if source is not ledger:
                entered.set()
                assert release.wait(5)
            return project(source)

        monkeypatch.setattr(SessionLedger, "model_context_messages", delayed)
        task = asyncio.create_task(ledger.prepare_model_context())
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            ledger.reset()
            ledger.commit_input("new", "新会话原文")
        finally:
            release.set()
            await task
        text = json.dumps(ledger.model_context_messages(), ensure_ascii=False)
        assert "旧会话原文" not in text and "新会话原文" in text
        assert "image" not in text

    asyncio.run(scenario())


def test_live_image_indexes_release_old_owners_and_clear_on_reset(tmp_path):
    import gc
    import weakref
    from tests.test_screen_capture import packet

    ledger = SessionLedger(storage_dir=tmp_path, cache_bytes=0)
    try:
        old = ledger.store_screen_capture(packet(), "conversation", "first")
        ledger.commit_screen_capture(old)
        expected = ledger.model_context_messages()
        old_id, owner = old["capture_id"], weakref.ref(old)
        latest = ledger.store_screen_capture(packet(), "conversation", "second")
        assert ledger.journal.flush()
        del old
        gc.collect()
        assert owner() is None and ledger.live_screen_capture(old_id) is None
        assert ledger.model_context_messages() == expected, "释放活动包不丢失已冻结历史的图片材料"
        assert ledger.live_screen_capture(latest["capture_id"]) is latest
        ledger.reset()
        assert ledger.live_screen_capture(latest["capture_id"]) is None
        assert ledger._latest_screen_capture is None and not ledger._screen_attachments and not ledger._screen_entries
        assert ledger.model_context_messages() == []
    finally:
        assert ledger.close_storage()


def test_disk_history_matches_memory_with_eviction_refinement_delivery_and_reset(tmp_path):
    memory = SessionLedger(); disk = SessionLedger(storage_dir=tmp_path, cache_bytes=256)
    try:
        for i in range(30):
            for ledger in (memory, disk):
                ledger.commit_input(str(i), "用户原文" * 20)
                ledger.commit_semantic_event("notice", {"text": "事件内容" * 20})
        assert disk.journal.flush()
        assert disk.journal.cache_size <= 256
        for ledger in (memory, disk):
            ledger.update_input_refinement("0", "迟到精修", details={"history_content": "禁止改写"})
            ledger.project_shadow_current_turn("active", "当前未结算输入")
        assert disk.context_messages("") == memory.context_messages("")
        assert disk.shadow_context_snapshot() == memory.shadow_context_snapshot()
        assert disk.shadow_context_update(20, epoch=1) == memory.shadow_context_update(20, epoch=1)
        assert disk.has_input("0") and disk.input_refinement("0") == "迟到精修"
        assert disk.journal.flush()
        old_path = disk.journal.path
        disk.reset()
        assert disk.context_messages("") == []
        assert disk.shadow_input_revision == 0
        assert not disk.has_input("0")
        with sqlite3.connect(old_path) as connection:
            assert connection.execute("SELECT count(*) FROM records").fetchone()[0] > 60
    finally:
        assert disk.close_storage()


def test_journal_preserves_pending_data_on_disk_failure_and_retries(tmp_path):
    journal = SessionJournal(tmp_path, cache_bytes=0)
    sequence = StoredSequence(journal, "entries")
    try:
        # 真实 SQLite（本地数据库）只读错误：已写成功的记录仍可读取，失败正文不释放。
        with sqlite3.connect(journal.path) as connection:
            connection.execute("CREATE TRIGGER fail_insert BEFORE INSERT ON records BEGIN SELECT RAISE(FAIL, 'disk failure'); END;")
        sequence.append({"kind": "event", "content": "完整待写正文"})
        assert not journal.flush()
        assert sequence[0]["content"] == "完整待写正文"
        assert journal.pending_bytes > 0
        assert not journal.close()
        with sqlite3.connect(journal.path) as connection:
            connection.execute("DROP TRIGGER fail_insert")
        sequence[0] = sequence[0]
        assert journal.flush()
        assert journal.pending_bytes == 0
        assert sequence[0]["content"] == "完整待写正文"
    finally:
        assert journal.close()


def test_metadata_written_again_after_eviction_keeps_frozen_prefix(tmp_path):
    ledger = SessionLedger(storage_dir=tmp_path, cache_bytes=0)
    try:
        ledger.commit_input("first", "第一版")
        assert ledger.journal.flush()
        before = ledger.context_messages("")
        ledger.update_input_refinement("first", "修正版")
        assert ledger.journal.flush()
        assert ledger.context_messages("") == before
        assert ledger.input_refinement("first") == "修正版"
    finally:
        ledger.close_storage()


def test_readable_document_and_archive_identity_keep_complete_records(tmp_path):
    from voice_terminal.handoff import PairedArchiveStore, RecordView, stable_id
    journal = SessionJournal(tmp_path / "journals", cache_bytes=128)
    sequence = StoredSequence(journal, "complete")
    items = [{"kind": "input", "content": "第一条"}, {"kind": "event", "content": "长文" * 10000}]
    for item in items:
        sequence.append(item)
    assert journal.flush()
    store = PairedArchiveStore(tmp_path / "archives", streaming=True)
    view = RecordView((sequence, lambda value: value))
    archive = store.save(voice_session_id="voice", dsh_session_id="", cwd="cwd",
                         voice_records=view, dsh_records=[], captures=[])
    expected = stable_id("voice", "", "cwd", json.dumps({"voice": items, "dsh": []}, ensure_ascii=False, sort_keys=True))
    assert archive.archive_id == expected
    source = json.loads((archive.directory / "source.json").read_text(encoding="utf-8"))
    assert source["voice"] == items
    assert (archive.directory / "voice-000002.txt").is_file()
    assert journal.close()
    assert "第一条" in journal.path.with_suffix(".md").read_text(encoding="utf-8")


def test_native_shadow_record_view_keeps_raw_archive_and_filtered_records(tmp_path):
    from voice_terminal.handoff import PairedArchiveStore, RecordView
    raw = [{"type": "assistant/message", "data": {"message": {"content": "后台完整正文"}}}]
    view = RecordView((raw, lambda value: value))
    archive = PairedArchiveStore(tmp_path, streaming=True).save(
        voice_session_id="voice", dsh_session_id="native", cwd="cwd",
        voice_records=[], dsh_records=view, captures=[])
    assert json.loads((archive.directory / "source.json").read_text(encoding="utf-8"))["dsh"] == raw
    assert archive.dsh_records[0]["data"] == raw[0]["data"]


def test_same_dsh_session_different_segments_keep_repeated_text_and_absolute_ranges(tmp_path):
    from voice_terminal.handoff import PairedArchiveStore
    store = PairedArchiveStore(tmp_path / "archives")
    records = [{"type": "user/message", "data": {"role": "user", "content": "相同的本轮请求"}}]
    archives = [store.save(voice_session_id=f"voice-{index}", dsh_session_id="persistent-dsh", cwd="cwd",
        voice_records=[], dsh_records=records, captures=[], dsh_record_start=start)
        for index, start in enumerate([0, 100])]
    manifest = json.loads((archives[1].directory / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["dsh_record_range"] == {"start": 100, "end": 101}
    merged = store.organizer_material(archives)
    assert len(merged.dsh_records) == 2
    assert all(item["record"]["data"]["content"] == "相同的本轮请求" for item in merged.dsh_records)


def test_semantic_identity_preparation_survives_cold_restore_and_reset(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from voice_terminal.agent.screen_input import ScreenInputMixin

    async def scenario():
        ledger = SessionLedger()
        ledger.attach_storage(tmp_path, cache_bytes=0, resume=True)
        batch = {'request_id': 'batch', 'cycle_id': 'cycle', 'assets': []}
        source = {'asset_id': 'asset', 'from': 1., 'to': 2.}
        assert ledger.commit_screen_observation(batch)
        assert ledger.commit_observation_note('note', '观察发现', 'cycle', [source], '')
        ledger.commit_semantic_event('查询', {'query_id': 'old-content-query'})
        ledger.commit_semantic_event('查询', {}, metadata={'query_id': 'old-metadata-query'})
        assert ledger.close_storage()
        restored = SessionLedger()
        restored.attach_storage(tmp_path, cache_bytes=0, resume=True)
        try:
            calls = []

            async def control(*_args, **_kwargs):
                calls.append('control')
                return {'state': 'ready'}

            restored.screen_observation = SimpleNamespace(control=control)
            runtime = SimpleNamespace(ledger=restored, closed=False, input_scope_closed=False,
                episode_id='session', _wake=lambda _kind: None)
            action = SimpleNamespace(name='screen_companion', arguments={'operation': 'status'})
            with monkeypatch.context() as guard:
                guard.setattr(restored.journal, 'read', lambda *_args: pytest.fail('实时去重不得冷读台账'))
                assert not restored.commit_screen_observation(batch)
                assert not restored.commit_observation_note('retry', '观察发现', 'cycle', [source], '')
                assert not restored.commit_observation_note('note', '不同的文字', 'cycle', [source], '')
                assert restored.has_observation_query('old-content-query')
                assert restored.has_observation_query('old-metadata-query')
                assert restored.commit_screen_observation({**batch, 'request_id': 'new-batch'})
                assert restored.commit_observation_note('correction', '更正发现', 'cycle', [source], '')
                late = {**source, 'audio_transcripts': [{'text': '迟到字幕'}]}
                assert restored.commit_observation_note('late', '观察发现', 'cycle', [late], '')
                for _ in range(2):
                    await ScreenInputMixin._execute_observation_query(runtime, ('session', 'query'), action)
                assert calls == ['control']
                restored.reset()
                assert restored.commit_screen_observation(batch)
                assert restored.commit_observation_note('note', '观察发现', 'cycle', [source], '')
                assert not restored.has_observation_query('old-content-query')
        finally:
            assert restored.close_storage()

    asyncio.run(scenario())


def test_checkpoint_encoding_is_background_and_each_commit_prepares_one_state(tmp_path, monkeypatch):
    async def scenario():
        ledger = SessionLedger(storage_dir=tmp_path)
        assert await asyncio.to_thread(ledger.journal.flush)
        journal = ledger.journal
        entered, release = Event(), Event()
        encode, write = journal._encode, journal.write
        loop_thread = get_ident()
        states = []

        def delayed(value):
            if isinstance(value, dict) and value.get('schema_version') == 1:
                assert get_ident() != loop_thread
                entered.set()
                assert release.wait(5)
            return encode(value)

        def record(key, value, **kwargs):
            if key == journal.STATE_KEY:
                states.append(value)
            return write(key, value, **kwargs)

        monkeypatch.setattr(journal, '_encode', delayed)
        monkeypatch.setattr(journal, 'write', record)
        try:
            ledger.commit_input('first', '完整原文', details={'speaker_summary': {'identity': 'speaker'}})
            assert len(states) == 1
            assert await asyncio.to_thread(entered.wait, 5)
            ledger.model_context_messages()
            manager = ledger._model_generation
            source = manager.freeze(1)
            previous_callback = manager.on_publish

            def published(candidate):
                assert manager.epoch == candidate['epoch'] and manager.through_seq == candidate['through_seq']
                previous_callback(candidate)

            manager.on_publish = published
            assert manager.publish(source, {'interaction_summary': '就绪摘要', 'observation_summary': ''})
            assert '就绪摘要' in str(ledger.model_context_messages())
            count = len(states)
            ledger.commit_semantic_event('新事实', {'text': '写入器慢时仍可提交'})
            assert len(states) == count + 1
            count = len(states)
            ledger.commit_delivery('speech', '实际交付', DeliveryReport(
                status='full', termination='completed', heard_text='实际交付'))
            assert len(states) == count + 1
            assert not release.is_set(), '所有业务动作都必须在慢编码完成之前返回'
        finally:
            release.set()
            assert await asyncio.to_thread(ledger.close_storage)
        with sqlite3.connect(journal.path) as connection:
            saved = json.loads(connection.execute('SELECT body FROM records WHERE bucket=?', (journal.STATE_KEY[0],)).fetchone()[0])
            assert saved['session_state']['context_generation']['through_seq'] == 1
            assert saved['sequences']['entries']['count'] == len(ledger.entries)

    asyncio.run(scenario())
