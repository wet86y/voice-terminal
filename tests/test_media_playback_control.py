"""Direct media control admission, result ownership and writer ordering."""
import asyncio
import threading

import pytest

from voice_terminal.devices.media_protocol import PROTOCOL_VERSION, MediaProtocolError
from voice_terminal.devices.remote_playback import RemotePlaybackOutbox
from voice_terminal.devices.task_journal import DeviceTaskJournal
from voice_terminal.devices.contracts import PlaybackOutcomeUnknown


def outbox():
    return RemotePlaybackOutbox(device_id="device-a", core_session_id="core-a",
        connection_generation=1, executor_generation=1, interaction_generation=1,
        stream_id="stream-a")


def stopped(command):
    return {**{key: value for key, value in command.items()
               if key not in {"successor_playback_key", "fade_ms"}},
        "type": "media.playback.result", "outcome": "applied",
        "samples": {"playback_key": command["playback_key"], "source_sample_rate": 32_000,
                    "accepted_samples": 44_576, "played_samples": 38_400, "rendered_frames": 44_576,
                    "output_frames": 38_400, "output_sample_rate": 32_000, "output_generation": 2,
                    "input_finished": False, "output_complete": False, "device_time_us": 5_000_000,
                    "terminal_reason": "stopped"},
        "snapshot": {"playback_key": command["playback_key"], "enqueued_ms": 1393,
                     "played_ms": 1200, "buffered_ms": 0, "output_estimated_ms": 1200,
                     "started": True, "device_time_us": 5_000_000, "precision": "device_time"}}


def test_stop_admission_does_not_wait_for_journal_or_device():
    async def scenario():
        entered, release = threading.Event(), threading.Event()
        class Journal:
            def record_media_control(self, *_args, **_kwargs):
                entered.set()
                assert release.wait(3)
                return True
        output = outbox()
        output.controls.journal, output.controls.run_id = Journal(), "run-a"
        task = output.controls.request_stop_and_snapshot("old", fade_ms=120)
        assert not task.done()
        command = output.controls.queue.get_nowait()
        assert command["type"] == "media.playback.command"
        assert command["protocol_version"] == PROTOCOL_VERSION == 7
        assert command["playback_key"] == "old" and command["fade_ms"] == 120
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            assert output.controls.accept_result(stopped(command))
            snapshot = await asyncio.wait_for(task, .2)
            assert snapshot.key == "old" and snapshot.output_estimated_ms == 1200
            assert not release.is_set()
        finally:
            release.set()
            await asyncio.gather(*output.controls._persistence)
            await output.close()
    asyncio.run(scenario())


def test_cancelled_prefetch_does_not_consume_a_wire_sequence():
    async def scenario():
        output = outbox()
        await output.enqueue("old", 32_000, bytes(1280))
        old = await output.next_frame(commit=False)
        task = output.controls.request_stop_and_snapshot("old", fade_ms=120)
        command = output.controls.queue.get_nowait()
        assert output.commit_frame(old) is None
        await output.enqueue("next", 32_000, bytes(1280))
        successor = await output.next_frame()
        assert successor.playback_key == "next" and successor.sequence == 0
        output.controls.accept_result(stopped(command))
        await task
        await output.close()
    asyncio.run(scenario())


def test_closed_media_discards_a_prefetched_frame_without_releasing_retired_state():
    async def scenario():
        output = outbox()
        await output.enqueue("old", 32_000, bytes(1280))
        frame = await output.next_frame(commit=False)
        await output.close()
        assert output.commit_frame(frame) is None
        assert output._next_wire_sequence == 0
        assert output._pending_samples == {}
    asyncio.run(scenario())


def test_control_queue_prioritises_commands_without_reordering_them():
    async def scenario():
        output = outbox()
        output.controls.queue.put_nowait({"type": "media.pong"})
        pause = output.controls.request("pause", "old")
        resume = output.controls.request("resume", "old")
        first, second = output.controls.queue.get_nowait(), output.controls.queue.get_nowait()
        assert [first["operation"], second["operation"]] == ["pause", "resume"]
        for command, paused in ((first, True), (second, False)):
            reply = stopped(command)
            reply["paused"] = paused
            assert output.controls.accept_result(reply)
        assert await pause and await resume
        await output.close()
    asyncio.run(scenario())


def test_duplicate_stop_reuses_result_and_wrong_owner_cannot_settle_it():
    async def scenario():
        output = outbox()
        first = output.controls.request_stop_and_snapshot("old", fade_ms=120)
        assert output.controls.request_stop_and_snapshot("old", fade_ms=120) is first
        command = output.controls.queue.get_nowait()
        reply = stopped(command)
        reply["executor_generation"] = 2
        with pytest.raises(MediaProtocolError):
            output.controls.accept_result(reply)
        assert not first.done()
        reply["executor_generation"] = 1
        assert output.controls.accept_result(reply)
        assert not output.controls.accept_result(reply)
        assert (await first).key == "old"
        assert output.controls.request_stop_and_snapshot("old", fade_ms=120) is first
        assert output.controls.queue.empty()
        await output.close()
    asyncio.run(scenario())


def test_timeout_is_archived_and_late_receipt_resolves_the_same_command(tmp_path):
    async def scenario():
        output = outbox()
        control = output.controls
        control.journal, control.run_id = DeviceTaskJournal(tmp_path / "commands.sqlite3"), "run-a"
        control.timeout_seconds = .01
        task = control.request_stop_and_snapshot("old", fade_ms=120)
        command = control.queue.get_nowait()
        with pytest.raises(PlaybackOutcomeUnknown):
            await task
        await asyncio.gather(*control._persistence)
        assert control.journal.get(command["command_id"]).status == "unknown"
        assert control.take_settled_commands() == []
        assert control.accept_result(stopped(command))
        await asyncio.gather(*control._persistence)
        assert control.journal.get(command["command_id"]).status == "succeeded"
        assert control.take_settled_commands() == [command["command_id"]]
        assert control.request_stop_and_snapshot("old", fade_ms=120) is task
        await output.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("original_version", [6, PROTOCOL_VERSION])
def test_reconnected_media_settles_original_journal_identity_without_touching_new_owner(tmp_path, original_version):
    async def scenario():
        journal = DeviceTaskJournal(tmp_path / "commands.sqlite3")
        old = outbox()
        old.controls.journal, old.controls.run_id = journal, "run-a"
        old.controls.timeout_seconds = .01
        task = old.controls.request_stop_and_snapshot("old")
        command = old.controls.queue.get_nowait()
        command["protocol_version"] = original_version  # Fixture from the deployed original media writer.
        with pytest.raises(PlaybackOutcomeUnknown):
            await task
        await asyncio.gather(*old.controls._persistence)
        await old.close()
        await asyncio.gather(*old.controls._persistence)

        current = RemotePlaybackOutbox(device_id="device-a", core_session_id="core-b",
            connection_generation=2, executor_generation=2, interaction_generation=2, stream_id="stream-b")
        current.controls.journal, current.controls.run_id = journal, "run-b"
        live = current.controls.request_stop_and_snapshot("new")
        new_command = current.controls.queue.get_nowait()
        wrong = stopped(command)
        wrong["interaction_generation"] = 9
        assert not current.controls.accept_result(wrong)
        await asyncio.gather(*current.controls._persistence)
        assert journal.get(command["command_id"]).status == "unknown"
        assert not live.done()
        assert not current.controls.accept_result(stopped(command))
        await asyncio.gather(*current.controls._persistence)
        record = journal.get(command["command_id"])
        assert record.status == "succeeded" and record.run_id == "run-a"
        stored, original = journal.media_control(command["command_id"])
        assert original == command and stored.result == stopped(command)
        assert stored.result["protocol_version"] == original_version
        assert not current.controls.accept_result(stopped(command))
        await asyncio.gather(*current.controls._persistence)
        assert current.controls.take_settled_commands() == [command["command_id"]]
        assert current.controls.take_settled_commands() == []
        assert not live.done()
        current.controls.accept_result(stopped(new_command))
        assert (await live).key == "new"
        await current.close()
        await asyncio.gather(*current.controls._persistence)
    asyncio.run(scenario())


@pytest.mark.parametrize("wrong_version", [6, 5, PROTOCOL_VERSION + 1, True, "6"])
def test_historical_result_version_cannot_settle_a_current_live_command(wrong_version):
    async def scenario():
        output = outbox()
        task = output.controls.request_stop_and_snapshot("current-key")
        command = output.controls.queue.get_nowait()
        wrong = stopped(command); wrong["protocol_version"] = wrong_version
        with pytest.raises(MediaProtocolError):
            output.controls.accept_result(wrong)
        assert not task.done()
        assert output.controls.take_settled_commands() == []
        output.controls.accept_result(stopped(command))
        assert (await task).key == "current-key"
        await output.close()
    asyncio.run(scenario())


def test_orphan_historical_six_result_is_not_acknowledged_or_replayed(tmp_path):
    async def scenario():
        output = outbox()
        output.controls.journal = DeviceTaskJournal(tmp_path / "commands.sqlite3")
        output.controls.run_id = "run-new"
        command = {"type": "media.playback.command", "protocol_version": 6,
            **output.controls.identity, "command_id": "orphan-six-command", "operation": "stop",
            "playback_key": "old-key", "successor_playback_key": None, "fade_ms": 0}
        assert output.controls.accept_result(stopped(command)) is False
        await asyncio.gather(*output.controls._persistence)
        assert output.controls.journal.get(command["command_id"]) is None
        assert output.controls.take_settled_commands() == []
        assert not output.controls._commands and output.controls.queue.empty()
        await output.close()
    asyncio.run(scenario())


def test_result_is_converted_once_and_invalid_precise_samples_cannot_settle(monkeypatch):
    async def scenario():
        import voice_terminal.devices.media_playback as controls
        output = outbox()
        task = output.controls.request_stop_and_snapshot("old")
        command = output.controls.queue.get_nowait()
        convert = controls.decode_playback_samples
        calls = []
        def convert_once(value, key):
            calls.append(value)
            return convert(value, key)
        monkeypatch.setattr(controls, "decode_playback_samples", convert_once)
        reply = stopped(command)
        reply["samples"]["played_samples"] = 44_577
        with pytest.raises(MediaProtocolError):
            output.controls.accept_result(reply)
        assert not task.done()
        reply = stopped(command)
        reply["samples"]["terminal_reason"] = None
        with pytest.raises(MediaProtocolError):
            output.controls.accept_result(reply)
        assert not task.done()
        calls.clear()
        output.controls.accept_result(stopped(command))
        assert (await task).key == "old"
        assert len(calls) == 1
        assert not output.controls.accept_result(stopped(command))
        assert len(calls) == 1
        await output.close()
    asyncio.run(scenario())


def test_unanswered_observations_retire_with_unknown_and_do_not_block_new_commands():
    async def scenario():
        output = outbox()
        tasks = []
        for index in range(output.controls.RECENT_LIMIT + 8):
            tasks.append(output.controls.request_stop_and_snapshot(f"key-{index}"))
            command = output.controls.queue.get_nowait()
            assert command["playback_key"] == f"key-{index}"
        assert len(output.controls._pending) <= output.controls.RECENT_LIMIT
        assert len(output.controls._commands) <= output.controls.RECENT_LIMIT
        assert output.controls.request_stop_and_snapshot(f"key-{index}") is tasks[-1]
        await output.close()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert all(isinstance(item, PlaybackOutcomeUnknown) for item in results)
    asyncio.run(scenario())


def test_native_samples_are_authoritative_over_rounded_legacy_snapshot():
    async def scenario():
        output = outbox()
        task = output.controls.request_stop_and_snapshot("old")
        command = output.controls.queue.get_nowait()
        reply = stopped(command)
        # A stale legacy display snapshot cannot credit audio the device's
        # precise old-key fact says never reached the output callback.
        reply["snapshot"].update(enqueued_ms=9000, played_ms=9000, output_estimated_ms=9000)
        reply["samples"]["played_samples"] = 160
        reply["samples"]["output_frames"] = 160
        output.controls.accept_result(reply)
        snapshot = await task
        assert snapshot.enqueued_ms == 1393
        assert snapshot.played_ms == snapshot.output_estimated_ms == 5
        assert snapshot.buffered_ms == 0
        await output.close()
    asyncio.run(scenario())


def test_replace_uses_one_command_and_one_typed_terminal():
    async def scenario():
        output = outbox()
        task = output.controls.request_replacement("old", "new", max_ms=600)
        command = output.controls.queue.get_nowait()
        assert command["operation"] == "replace" and command["successor_playback_key"] == "new"
        reply = stopped(command)
        reply["samples"]["terminal_reason"] = "replaced"
        reply["replacement"] = {"reason": "envelope_complete", "started_device_time_us": 4_880_000,
            "finished_device_time_us": 5_000_000, "events_device_time_us": {"old_audio_silenced": 5_000_000},
            "attenuated_range_ms": [1080, 1200]}
        output.controls.accept_result(reply)
        result = await task
        assert result.replacement_id == command["command_id"] and result.snapshot.key == "old"
        assert result.attenuated_range_ms == (1080, 1200)
        assert output.controls.queue.empty()
        assert output.controls.request_replacement("old", "new", max_ms=600) is task
        await output.close()
    asyncio.run(scenario())


def test_archive_backlog_is_bounded_and_does_not_block_current_stop():
    async def scenario():
        entered, release = threading.Event(), threading.Event()
        class Journal:
            def record_media_control(self, *_args, **_kwargs):
                entered.set()
                assert release.wait(3)
                return True
        output = outbox()
        control = output.controls
        control.journal, control.run_id = Journal(), "run-a"
        first = control.request_stop_and_snapshot("old-0")
        command = control.queue.get_nowait()
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            control.accept_result(stopped(command))
            await first
            for index in range(control.RECENT_LIMIT + 8):
                task = control.request_stop_and_snapshot(f"old-{index + 1}")
                command = control.queue.get_nowait()
                control.accept_result(stopped(command))
                assert (await task).key == f"old-{index + 1}"
            assert len(control._archive) <= control.RECENT_LIMIT
            assert len(control._commands) <= control.RECENT_LIMIT
            assert len(control._persistence) == 1
            assert control.take_settled_commands() == []
            assert not release.is_set()
        finally:
            release.set()
            await asyncio.gather(*control._persistence)
            await output.close()
    asyncio.run(scenario())


def test_failed_terminal_archive_is_retried_by_same_receipt_before_ack(tmp_path, monkeypatch):
    async def scenario():
        output = outbox()
        control = output.controls
        control.journal, control.run_id = DeviceTaskJournal(tmp_path / "commands.sqlite3"), "run-a"
        write = control.journal.record_media_control
        failures = [True]
        def fail_once(*args, **kwargs):
            if kwargs["status"] == "succeeded" and failures and failures.pop():
                raise OSError("test archive failure")
            return write(*args, **kwargs)
        monkeypatch.setattr(control.journal, "record_media_control", fail_once)
        task = control.request_stop_and_snapshot("old")
        command = control.queue.get_nowait()
        await asyncio.gather(*control._persistence)
        reply = stopped(command)
        control.accept_result(reply)
        await task
        await asyncio.gather(*control._persistence)
        assert control.take_settled_commands() == []
        assert not control.accept_result(reply)
        await asyncio.gather(*control._persistence)
        assert control.journal.get(command["command_id"]).status == "succeeded"
        assert control.take_settled_commands() == [command["command_id"]]
        await output.close()
    asyncio.run(scenario())


def test_retired_unknown_owner_is_not_stopped_via_the_successor_stream():
    async def scenario():
        from types import SimpleNamespace
        from voice_terminal.controller.episode_output import EpisodeSpeechOutput
        old, current = outbox(), outbox()
        task = old.controls.request_stop_and_snapshot("old", fade_ms=120)
        old.controls.queue.get_nowait()
        original = task.playback_terminal
        old.controls.close()
        with pytest.raises(PlaybackOutcomeUnknown):
            await task
        def wrong_route(_key):
            raise AssertionError("A retired original media owner must never use today's player route")
        output = object.__new__(EpisodeSpeechOutput)
        output.player = SimpleNamespace(request_stop_and_snapshot=wrong_route)
        output._unresolved_stops = {"old-speech":("old",original)}
        assert output._request_unresolved_stops("reset") == []
        assert old.controls.queue.empty() and current.controls.queue.empty()
        assert output._unresolved_stops["old-speech"] == ("old",original)
        await old.close()
        await current.close()
    asyncio.run(scenario())


def test_control_audit_captures_queue_write_and_receipt_without_front_path_logging(monkeypatch):
    async def scenario():
        from voice_terminal import request_audit
        records = []
        monkeypatch.setattr(request_audit,"write_record",lambda kind,**fields:records.append((kind,fields)))
        output = outbox()
        task = output.controls.request_stop_and_snapshot("old", fade_ms=120)
        command = output.controls.queue.get_nowait()
        assert records == [], "audit formatting cannot run inside synchronous control admission"
        output.controls.record_written(command["command_id"],123,456)
        output.controls.accept_result(stopped(command))
        await task
        await asyncio.sleep(0)
        assert [value[1]["phase"] for value in records] == ["queued","written","received"]
        assert all(kind == "media_playback_control" for kind,_ in records)
        assert all(fields["command_id"] == command["command_id"] and fields["playback_key"] == "old"
                   and fields["operation"] == "stop" for _,fields in records)
        assert records[1][1]["write_started_ns"] == 123 and records[1][1]["write_finished_ns"] == 456
        assert all(not {"text","snapshot","samples","credential"}.intersection(fields) for _,fields in records)
        await output.close()
    asyncio.run(scenario())
