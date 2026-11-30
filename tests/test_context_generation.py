import asyncio
from copy import copy
from dataclasses import replace
from datetime import datetime

from voice_terminal.session.context_frames import ContextLane
from voice_terminal.session.context_generation import ContextGeneration, HistoryItem


def test_projection_reuses_unchanged_rows_and_only_formats_the_append(monkeypatch):
    from voice_terminal.session import context_generation as module
    manager = ContextGeneration()
    manager.append(HistoryItem(1, 'user', '旧原话', '2026-11-29T13:59:58+08:00'))
    first = manager.project()
    calls = []

    class Clock:
        @staticmethod
        def fromisoformat(value):
            calls.append(value)
            return datetime.fromisoformat(value)

    monkeypatch.setattr(module, 'datetime', Clock)
    assert manager.project() == first
    assert calls == [], '未变历史不能重新解析和格式化时间'
    manager.append(HistoryItem(2, 'assistant', '后来回复', '2026-11-29T14:00:03+08:00'))
    calls.clear()
    second = manager.project()
    assert second[:len(first)] == first
    assert len(calls) == 1
    second[0]['content'] = '调用方改写副本'
    assert manager.project()[0] == first[0]
    manager.items[0] = replace(manager.items[0], text='已替换的原话')
    assert '已替换的原话' in str(manager.project())


def test_projection_copy_and_prepared_adoption_never_change_the_original():
    manager = ContextGeneration()
    manager.append(HistoryItem(1, 'user', '主版本', '2026-11-29T13:59:58+08:00'))
    before = manager.project()
    prepared = copy(manager)
    prepared.items = list(manager.items)
    prepared.append(HistoryItem(2, 'assistant', '准备版本', '2026-11-29T14:00:03+08:00'))
    ready = prepared.project()
    assert manager.project() == before
    manager.items = prepared.items
    manager.adopt_prepared_projection(prepared)
    assert manager.project() == ready
    source = manager.freeze(1)
    assert manager.publish(source, {'interaction_summary': '新摘要', 'observation_summary': ''})
    assert manager.project()[0]['context_lane'] == ContextLane.SUMMARY
    assert '[00:03] 准备版本' in str(manager.project())


def test_multimodal_history_keeps_independent_parts_and_observes_source_changes():
    manager = ContextGeneration()
    manager.append(HistoryItem(1, 'user', '观察', observation=True, cycle_id='old',
        parts=({'type': 'image', 'data': 'old', 'mime_type': 'image/png'},)))
    projected = manager.project()
    projected[0]['content'][1]['data'] = '外部副本'
    assert manager.project()[0]['content'][1]['data'] == 'old'
    manager.items[0].parts[0]['data'] = 'new'
    assert manager.project()[0]['content'][1]['data'] == 'new'
    manager.expire_cycle('old')
    assert manager.project() == []


def test_history_clock_and_late_time_do_not_rewind_anchor():
    manager = ContextGeneration()
    manager.append(HistoryItem(1, "user", "原话一", "2026-11-22T13:59:58+08:00"))
    before = manager.project()
    manager.append(HistoryItem(2, "assistant", "实际交付", "2026-11-22T14:00:03+08:00"))
    manager.append(HistoryItem(3, "user", "迟到原话", "2026-11-22T13:59:59+08:00"))
    manager.append(HistoryItem(4, "user", "新内容", "2026-11-22T14:00:04+08:00"))
    after = manager.project()
    assert after[:len(before)] == before
    assert "[2026-11-22T13:59:59+08:00]" in after[-2]["content"]
    assert after[-1]["content"] == "[00:04] 新内容"
    assert len([f for f in after if f.get("context_kind") == "history_clock"]) == 2


def test_background_compaction_retains_increment_and_does_not_retry_same_watermark():
    async def scenario():
        manager = ContextGeneration()
        manager.append(HistoryItem(1, "user", "甲"))
        ready = asyncio.Event()
        async def summarize(snapshot):
            assert snapshot.items[0].text == "甲"
            await ready.wait()
            # 没有压缩产物长度上限；大摘要不触发错误循环。
            return {"interaction_summary": "摘要" * 20000, "observation_summary": ""}
        assert manager.maybe_compact(244800, 1, summarize)
        assert not manager.maybe_compact(244800, 1, summarize)
        manager.append(HistoryItem(2, "assistant", "后来交付"))
        ready.set(); await manager.task
        assert manager.through_seq == 1
        assert manager.project()[0]["context_lane"] == ContextLane.SUMMARY
        assert "后来交付" in manager.project()[-1]["content"]
        assert [row["text"] for row in manager.original_items()] == ["甲", "后来交付"]
        assert not manager.maybe_compact(272001, 1, summarize)
        assert [row.sequence for row in manager.freeze(2).items] == [2]
    asyncio.run(scenario())


def test_expiration_rejects_late_compaction_without_erasing_text():
    manager = ContextGeneration()
    manager.append(HistoryItem(1, "user", "保留文字"))
    manager.append(HistoryItem(2, "user", "临时观察", observation=True, cycle_id="old"))
    source = manager.freeze(2)
    manager.expire_cycle("old")
    assert not manager.publish(source, {"interaction_summary": "旧结果", "observation_summary": "旧图"})
    assert len(manager.items) == 1
    assert "保留文字" in manager.project()[0]["content"]


def test_original_fragments_reconstruct_unicode_and_resume_inside_message():
    manager = ContextGeneration()
    text = ("原文😀，保留标点。\n" * 2000) + "结束"
    manager.append(HistoryItem(1, "user", text))
    first = manager.original_items(limit=8)
    second = manager.original_items(start_seq=1, start_offset=first[-1]['end_offset'])
    assert all(len(item['text']) <= 1024 for item in first + second)
    assert ''.join(item['text'] for item in first + second) == text
    assert len({item['item_id'] for item in first + second}) == len(first + second)
