"""主语音与DSH（后台代理宿主）共用的时间召回及交互原文查询。"""
from __future__ import annotations

import re
from datetime import datetime

from .archive import timestamp
from ..session.event_time import event_time


def _validate_query_parameters(name, parameters):
    """查询实参与工具目录共用字段类型及范围，主语音和后台入口执行同一约束。"""
    definition = next(row for row in action_definitions() if row["name"] == name)
    for key, spec in definition["parameters"]["properties"].items():
        value = parameters[key]
        if spec["type"] == "string":
            valid = isinstance(value, str) and ('enum' not in spec or value in spec['enum'])
        else:
            valid = type(value) is int and spec["minimum"] <= value <= spec["maximum"]
        if not valid:
            raise ValueError(f'{key}（{spec["description"]}）类型或范围无效')


def observation_query(cycle, *, at="", start="", end="", offset=0, limit=8):
    _validate_query_parameters("recall_observation", {
        "at": at, "start": start, "end": end, "offset": offset, "limit": limit})
    if at:
        if start or end or offset:
            raise ValueError("时间点查询不能混用时间区间或分页偏移")
        timestamp(at)
        return cycle.query(at=at, offset=offset, limit=limit)
    if not start or not end:
        raise ValueError("须提供完整时间点，或完整起止时间")
    timestamp(start), timestamp(end)
    return cycle.query(start=start, end=end, offset=offset, limit=limit)


def interaction_query(manager, *, item_id="", start="", end="", start_seq=1, start_offset=0, limit=32):
    """原文由程序索引，不经过模型复述；完整时间区间两端均包含。"""
    _validate_query_parameters("read_interaction_originals", {
        "item_id": item_id, "start": start, "end": end,
        "start_seq": start_seq, "start_offset": start_offset, "limit": limit})
    if bool(start) != bool(end):
        raise ValueError("原文时间区间必须同时给出起点和终点")
    first, last = (timestamp(start), timestamp(end)) if start else (None, None)
    if first is not None and first > last:
        raise ValueError("原文查询时间区间倒置")
    if item_id:
        if start or end or not isinstance(item_id, str) or not re.fullmatch(r"[1-9]\d*:\d+:\d+", item_id):
            raise ValueError("原文条目标识或组合查询无效")
        sequence, begin, finish = map(int, item_id.split(":"))
        row = next((row for row in manager.items if row.sequence == sequence
                    and not row.observation and row.role in {"user", "assistant"}), None)
        if row is None or not 0 <= begin < finish <= len(row.text) or finish - begin > 1024:
            raise ValueError("原文条目不存在或偏移无效")
        return {"items": [{"sequence": sequence, "item_id": item_id, "role": row.role,
            "at": event_time(row.at) if row.at else None, "text": row.text[begin:finish], "start_offset": begin, "end_offset": finish}],
            "next_cursor": None}
    # 暂时只筛选索引视图，保留原始条目、序号及正文偏移。
    if first is None:
        rows = manager.original_items(start_seq=start_seq, start_offset=start_offset, limit=limit)
    else:
        from ..session.context_generation import ContextGeneration
        view = ContextGeneration()
        view.items = [row for row in manager.items if row.at is not None
                      and first <= datetime.fromisoformat(row.at.replace("Z", "+00:00")).timestamp() <= last]
        rows = view.original_items(start_seq=start_seq, start_offset=start_offset, limit=limit)
    cursor = ({"start_seq": rows[-1]["sequence"], "start_offset": rows[-1]["end_offset"]}
              if len(rows) == limit else None)
    return {"items": rows, "next_cursor": cursor}


REGION_FIELDS = {
    "x": "选区左边界", "y": "选区上边界", "width": "选区宽度", "height": "选区高度",
    "reference_width": "参考原图宽度", "reference_height": "参考原图高度",
}
REGION_SCHEMA = {"type": "object", "description": "相对参考截图内容区的矩形，单位为像素",
    "additionalProperties": False, "required": list(REGION_FIELDS),
    "properties": {key: {"type": "integer", "minimum": 0 if key in ("x", "y") else 1,
                         "maximum": 65535, "description": label} for key, label in REGION_FIELDS.items()}}


def validate_region(region):
    if (not isinstance(region, dict) or set(region) != set(REGION_FIELDS)
            or any(type(region[k]) is not int or not (0 if k in ("x", "y") else 1) <= region[k] <= 65535
                   for k in REGION_FIELDS)
            or region["x"] + region["width"] > region["reference_width"]
            or region["y"] + region["height"] > region["reference_height"]):
        raise ValueError("观察选区必须位于参考截图的有效内容区内")
    return dict(region)


def action_definitions():
    def action(name, description, properties):
        return {"name": name, "description": description, "parameters": {"type": "object",
            "properties": properties, "required": list(properties), "additionalProperties": False}}
    text = lambda description: {"type": "string", "description": description}
    number = lambda description, minimum, maximum: {"type": "integer", "minimum": minimum, "maximum": maximum, "description": description}
    operation = {"type": "string", "enum": ["start", "stop", "status"], "description": "开启、退出或查询当前持续观察"}
    companion = action("screen_companion", "同一持续观察入口可观察整屏或单独窗口。开始或切换时指定目标；停止和查询作用于当前周期。",
        {"operation": operation})
    # 严格输出协议要求每个对象分支的字段全部必填，用明确分支表示可选的范围。
    start = {"operation": {"type": "string", "enum": ["start"]},
             "target": {"type": "string", "minLength": 1, "maxLength": 512,
                        "description": "desktop（启动时绑定的显示器）或唯一完整窗口标题"}}
    monitor = {"monitor_id": {"type": "string", "minLength": 1, "maxLength": 128, "description": "截图返回的显示器标识"},
               "target": {"type": "string", "enum": ["desktop"]}}
    companion["parameters"] = {"anyOf": [
        action("screen_companion", "", {**start, **extra})["parameters"]
        for extra in ({}, {"region": REGION_SCHEMA}, monitor, {**monitor, "region": REGION_SCHEMA})
    ] + [companion["parameters"]]}  # 旧无目标开启保留当前范围，首次默认整屏。
    return [companion,
        action("record_observation_point", "管理多个有意观察记录点。set（新增或更新）按名称保存关注目标与时间参照，异名点并存、同名只更新该点；remove（移除）只删除指定名称，clear（清空）清除全部。每次带时间设点只选一张已封定拼图，直接查询无需先召回；保留图片进入观察历史并去重，停止采集仍可使用，会话结束释放。只保留当前任务需要的点，任务结束及时移除。",
        {"operation": {"type": "string", "enum": ["set", "remove", "clear"], "description": "set（新增或更新）、remove（移除指定点）、clear（清空全部）"},
         "point_key": text("稳定的记录点名称；同一关注目标复用同名，clear时为空"),
         "at": text("set时使用图片给出的带时区完整时间；只设置文字关注目标、remove或clear时为空"),
         "focus": text("set时简短说明当前关注什么，不抄录整屏状态；remove或clear时为空")}),
        action("recall_observation", "按带时区的完整时间点或时间区间回顾当前语音运行回合的拼图，自动附上匹配图片覆盖区间的程序音字幕及识别状态；区间按拼图分页。",
        {"at": text("时间点，带时区完整时间；区间查询时为空字符串"),
         "start": text("区间起点，带时区完整时间；时间点查询时为空字符串"),
         "end": text("区间终点，带时区完整时间；时间点查询时为空字符串"),
         "offset": number("分页起始位置，首次为0", 0, 1000000),
         "limit": number("本页拼图上限，1至8；字幕随对应图片交付", 1, 8)}),
        action("read_interaction_originals", "读取本会话交互原文短条目，包含角色、完整时间和原文偏移；可按条目标识或时间区间查询。无需读取全部原文。",
        {"item_id": text("原文条目标识；普通分页时为空字符串"),
         "start": text("完整带时区的区间起点；不筛选时间时为空字符串"),
         "end": text("完整带时区的区间终点；不筛选时间时为空字符串"),
         "start_seq": number("起始原文序号，首次为1", 1, 2147483647),
         "start_offset": number("起始正文字符偏移，首次为0", 0, 2147483647),
         "limit": number("本页原文短条目上限，1至32", 1, 32)})]
