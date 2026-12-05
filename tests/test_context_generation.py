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
    assert '[2026-11-29T14:00:03.000+08:00] 准备版本' in str(manager.project())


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
    assert manager.project()[0]['content'].endswith('观察')
    assert not manager.items[0].parts


def test_history_clock_and_late_time_do_not_rewind_anchor():
    manager = ContextGeneration()
    manager.append(HistoryItem(1, "user", "原话一", "2026-11-22T13:59:58+08:00"))
    before = manager.project()
    manager.append(HistoryItem(2, "assistant", "实际交付", "2026-11-22T14:00:03+08:00"))
    manager.append(HistoryItem(3, "user", "迟到原话", "2026-11-22T13:59:59+08:00"))
    manager.append(HistoryItem(4, "user", "新内容", "2026-11-22T14:00:04+08:00"))
    after = manager.project()
    assert after[:len(before)] == before
    assert "[2026-11-22T13:59:59.000+08:00]" in after[-2]["content"]
    assert after[-1]["content"] == "【交流历史，记录4】[2026-11-22T14:00:04.000+08:00] 新内容"
    assert len([f for f in after if f.get("context_kind") == "history_clock"]) == 0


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
    manager.append(HistoryItem(2, "user", "临时观察", observation=True, cycle_id="old",
        parts=({"type": "image", "data": "temporary"},)))
    source = manager.freeze(2)
    manager.expire_cycle("old")
    assert not manager.publish(source, {"interaction_summary": "旧结果", "observation_summary": "旧图"})
    assert len(manager.items) == 2
    assert not manager.items[1].parts
    assert manager.items[1].text == "临时观察"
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


def test_observation_insertion_preserves_exchange_order_and_capture_order():
    manager = ContextGeneration()
    manager.append(HistoryItem(1, 'user', '用户原话', '2026-12-01T11:00:00+08:00'))
    manager.append(HistoryItem(2, 'user', '较新发现', '2026-12-01T11:00:20+08:00', observation=True))
    before = manager.project()
    manager.append(HistoryItem(3, 'assistant', '实际播报', '2026-12-01T11:00:21+08:00'))
    manager.append(HistoryItem(4, 'user', '迟到发现', '2026-12-01T03:00:10+00:00', observation=True))
    after = manager.project()
    assert after[0] == before[0]
    exchange = [frame for frame in after if frame.get('context_kind') != 'observation']
    assert exchange[0] == before[0]
    assert exchange[1]['role'] == 'assistant' and exchange[1]['content'].endswith('实际播报')
    assert after[1]['content'].endswith('迟到发现')
    assert after[2]['content'].endswith('较新发现')
    assert after[-1] == exchange[1]


def test_legacy_observation_label_does_not_rewrite_raw_findings():
    manager = ContextGeneration()
    text = '关注发现（模型观察，须按原图核对，不是用户陈述）：{"finding":"随后跳转活动页","sources（采集时间）":{"from":"2026-12-01T04:00:00+00:00","to":"2026-12-01T04:00:00.125000+00:00"}}'
    manager.append(HistoryItem(1, 'user', text, '2026-12-01T12:00:00+08:00', observation=True))
    rendered = manager.project()[0]['content']
    assert '须按原图核对' not in rendered
    import json
    from datetime import datetime
    payload = json.loads(rendered[rendered.index('{'):])
    assert payload['finding'] == '随后跳转活动页'
    assert datetime.fromisoformat(payload['sources（采集时间）']['to']).timestamp() == datetime.fromisoformat('2026-12-01T04:00:00.125+00:00').timestamp()
    assert '.125' in payload['sources（采集时间）']['to']
    assert payload['finding'] == json.loads(text[text.index('{'):])['finding']
    assert '.125000' not in payload['sources（采集时间）']['to']
    assert manager.items[0].text == text


def test_interaction_image_append_keeps_ready_observation_order_without_resorting():
    manager=ContextGeneration()
    manager.append(HistoryItem(1,'user','交流截图','2026-12-01T12:00:00+08:00',
        parts=({'type':'image','mime_type':'image/png','data':'existing'},)))
    manager.append(HistoryItem(2,'user','观察发现','2026-12-01T12:00:01+08:00',observation=True))
    before=manager.project()
    ordered=manager._ordered_observation_frames
    manager.append(HistoryItem(3,'user','新交流','2026-12-01T12:00:02+08:00'))
    after=manager.project()
    assert manager._ordered_observation_frames is ordered
    assert after[:len(before)] == before
    assert after[-1]['content'].endswith('新交流')


def test_mixed_history_keeps_full_prefix_for_new_and_late_exchange_with_retained_images():
    from voice_terminal.session.context_frames import ContextFrame
    manager = ContextGeneration()
    manager.append(HistoryItem(1, 'user', '用户原话', '2026-12-05T12:00:00+08:00'))
    image = ContextFrame.make(ContextLane.HISTORY, 'user', [
        {'type': 'text', 'text': '观察历史保留图'}, {'type': 'image', 'data': 'ready'}], context_kind='observation')
    image.update(observation_sort_at=datetime.fromisoformat('2026-12-05T12:00:01+08:00').timestamp(),
                 observation_sort_sequence=1)
    manager.retained_frames = (image,)
    before = manager.project()
    for row in [HistoryItem(2, 'system', '时间未知的真实回执'),
                HistoryItem(3, 'assistant', '迟到交付', '2026-12-05T11:59:59+08:00'),
                HistoryItem(4, 'user', '观察发现', '2026-12-05T12:00:02+08:00', observation=True),
                HistoryItem(5, 'user', '新用户输入', '2026-12-05T12:00:03+08:00')]:
        manager.append(row)
        after = manager.project()
        assert after[:len(before)] == before
        assert after[-1]['content'].endswith(row.text)
        before = after
    assert '11:59:59.000' in before[3]['content'], '排列锚点不能改写迟到事实的发生时间'
    before[1]['content'][1]['data'] = '外部修改'
    assert manager.project()[1]['content'][1]['data'] == 'ready'


def test_capture_order_preserves_submillisecond_time_and_source_sequence():
    manager=ContextGeneration()
    manager.append(HistoryItem(1,'user','实际较晚','2026-12-01T12:00:00.123+08:00',observation=True,
        capture_sort_at=100.1239,capture_sequence=20))
    manager.append(HistoryItem(2,'user','迟到的较早材料','2026-12-01T12:00:00.123+08:00',observation=True,
        capture_sort_at=100.1231,capture_sequence=10))
    manager.append(HistoryItem(3,'user','同时间较早采集序号','2026-12-01T12:00:00.123+08:00',observation=True,
        capture_sort_at=100.1239,capture_sequence=15))
    assert [frame['content'].split('] ')[-1] for frame in manager.project()]==[
        '迟到的较早材料','同时间较早采集序号','实际较晚']


def test_multimodal_projection_does_not_recopy_compacted_originals(monkeypatch):
    from voice_terminal.session import context_generation as module
    manager = ContextGeneration()
    for index in range(100):
        manager.append(HistoryItem(index + 1, 'user', f'原文{index}'))
    manager.through_seq = 99
    manager.interaction_summary = '旧前缀摘要'
    manager.items[-1] = replace(manager.items[-1], parts=({'type': 'image', 'data': 'ready'},))
    deepcopy = module.deepcopy

    def no_old_history(value):
        if isinstance(value, HistoryItem):
            assert value.sequence > manager.through_seq
        if isinstance(value, (tuple, list)):
            assert not any(isinstance(row, HistoryItem) and row.sequence <= manager.through_seq for row in value)
        return deepcopy(value)

    monkeypatch.setattr(module, 'deepcopy', no_old_history)
    manager.project()
    manager.append(HistoryItem(101, 'assistant', '增量交付'))
    frames = manager.project()
    frames[1]['content'][1]['data'] = '调用者修改'
    assert manager.project()[1]['content'][1]['data'] == 'ready'
    assert len(manager._projection_items) == 2
    assert len(manager.original_items(limit=32)) == 32
