"""时间召回与原文读取：只读取已有材料，保留可还原的正文偏移。"""
import pytest

from voice_terminal.screen_observation.queries import interaction_query, observation_query
from voice_terminal.session.context_generation import ContextGeneration, HistoryItem


def test_original_time_range_pagination_and_exact_item_roundtrip():
    manager = ContextGeneration()
    manager.append(HistoryItem(1, "user", "甲" * 1100, "2026-11-22T10:00:00+08:00"))
    manager.append(HistoryItem(2, "assistant", "已经完成", "2026-11-22T10:01:00+08:00"))
    manager.append(HistoryItem(3, "user", "后续内容", "2026-11-22T11:00:00+08:00"))
    page = interaction_query(manager, start="2026-11-22T09:59:00+08:00",
                             end="2026-11-22T10:02:00+08:00", limit=1)
    first = page["items"][0]
    assert len(first["text"]) == 1024
    assert '.000' in first['at']
    assert manager.items[0].at == '2026-11-22T10:00:00+08:00'
    exact = interaction_query(manager, item_id=first["item_id"])
    assert exact["items"] == [first]
    rest = interaction_query(manager, start="2026-11-22T09:59:00+08:00",
                             end="2026-11-22T10:02:00+08:00", **page["next_cursor"])
    assert first["text"] + rest["items"][0]["text"] == "甲" * 1100
    assert rest["items"][1]["role"] == "assistant"
    assert all(row["sequence"] != 3 for row in rest["items"])


def test_original_query_rejects_naive_dates_invalid_offsets_and_missing_interval():
    manager = ContextGeneration()
    manager.append(HistoryItem(1, "user", "正文"))
    for arguments in ({"start": "2026-11-22"}, {"item_id": "1:0:999"},
                      {"start": "2026-11-22T00:00:00", "end": "2026-11-23T00:00:00"}):
        with pytest.raises(ValueError):
            interaction_query(manager, **arguments)


def test_observation_query_requires_full_timestamp_and_does_not_capture():
    class ArchiveOnly:
        def query(self, **parameters):
            return {"assets": [], "parameters": parameters}
    result = observation_query(ArchiveOnly(), at="2026-11-22T11:00:00+08:00")
    assert result["parameters"]["at"] == "2026-11-22T11:00:00+08:00"
    with pytest.raises(ValueError):
        observation_query(ArchiveOnly(), at="2026-11-22T11:00:00")


@pytest.mark.parametrize("arguments", [
    {"at": 1}, {"at": False}, {"limit": True}, {"offset": 1000001},
    {"start": []}, {"offset": 1},
])
def test_observation_query_enforces_tool_contract_before_reading_archive(arguments):
    class UnreadArchive:
        def query(self, **parameters):
            pytest.fail("无效工具参数不能进入周期图片库")
    with pytest.raises(ValueError):
        observation_query(UnreadArchive(), **{"at": "2026-11-22T11:00:00+08:00", **arguments})


@pytest.mark.parametrize("arguments", [
    {"limit": True}, {"limit": 0}, {"start_seq": 2147483648},
    {"start_offset": -1}, {"start": False}, {"item_id": []},
])
def test_exact_original_lookup_keeps_same_validation_as_paginated_lookup(arguments):
    manager = ContextGeneration()
    manager.append(HistoryItem(1, "user", "正文"))
    with pytest.raises(ValueError):
        interaction_query(manager, **{"item_id": "1:0:2", **arguments})
