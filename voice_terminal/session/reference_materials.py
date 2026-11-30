"""被动资料槽：保留生产者摘要快照，不消费条目、不参与唤醒调度。"""
from __future__ import annotations

from copy import deepcopy
from collections.abc import Iterable, Mapping


class ReferenceMaterials:
    """按来源原子替换资料；预算和可见范围由生产者决定。"""

    def __init__(self) -> None:
        self._items: dict[tuple[str, str], dict] = {}
        self._snapshot: dict = {"items": []}

    def replace(self, source: str, items: Iterable[Mapping], *, read_action: str) -> bool:
        replacement = {}
        for item in items:
            for field in ("id", "title", "summary"):
                if not isinstance(item.get(field), str) or not item[field].strip():
                    raise ValueError(f"资料 {field}（编号、标题或摘要）不能为空")
            if type(item.get("revision")) is not int or item["revision"] < 1:
                raise ValueError("资料 revision（修订号）必须为正整数")
            if type(item.get("has_body")) is not bool:
                raise ValueError("资料 has_body（是否有额外正文）必须为布尔值")
            key = (source, item["id"])
            if key in replacement:
                raise ValueError("同一来源的资料编号不能重复")
            replacement[key] = {
                "source": source, "id": item["id"], "title": item["title"],
                "summary": item["summary"], "revision": item["revision"],
                "has_body": item["has_body"], "read_action": read_action,
            }
        updated = {key: value for key, value in self._items.items() if key[0] != source}
        updated.update(replacement)
        if updated == self._items:
            return False
        self._items = updated
        self._snapshot = {"items": [updated[key] for key in sorted(updated)]}
        return True

    def snapshot(self) -> dict:
        """每次请求携带完整独立副本，读取不会清空共享槽。"""
        return deepcopy(self._snapshot)
