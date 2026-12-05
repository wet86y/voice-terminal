"""ContextGeneration（上下文代次）：纯投影、原文索引和后台压缩提交事务。"""
from __future__ import annotations

import asyncio
import hashlib
import json
from bisect import bisect_right
from dataclasses import dataclass, replace
from copy import copy, deepcopy
from datetime import datetime
from typing import Awaitable, Callable

from .context_frames import ContextFrame, ContextLane
from .event_time import event_time
from ..core.json_values import json_value_key, matches_json_key


@dataclass(frozen=True)
class HistoryItem:
    """已闭合材料：sequence（序号）、role（角色）、text（正文）、at（完整时间）。"""
    sequence: int
    role: str
    text: str
    at: str | None = None
    observation: bool = False
    cycle_id: str | None = None
    parts: tuple[dict, ...] = ()  # parts（多模态内容块）：冻结副本，不写入摘要检查点。
    turn_id: str = ""  # 仅用于后台建立本轮交流记录引用，不向模型暴露运行标识。
    capture_sort_at: float | None = None  # 显示可截为毫秒；内部排序保留实际采集精度。
    capture_sequence: int | None = None
    pending_transfer_id: str = ""


@dataclass(frozen=True)
class CompactionSnapshot:
    """压缩快照：epoch（代次）、through_seq（水位）、digest（来源校验摘要）。"""
    epoch: int
    through_seq: int
    digest: str
    interaction_summary: str
    observation_summary: str
    items: tuple[HistoryItem, ...]


@dataclass(frozen=True)
class PreparedCompaction:
    source: CompactionSnapshot
    result: dict
    projection: ContextGeneration
    source_keys: tuple


class ContextGeneration:
    SOFT_TOKENS = 272000  # SOFT_TOKENS（上下文软上限令牌数）。
    TRIGGER_TOKENS = 244800  # TRIGGER_TOKENS（九成压缩触发令牌数）。

    def __init__(self):
        self.epoch = 1
        self.through_seq = 0
        self.items: list[HistoryItem] = []
        self.interaction_summary = ""
        self.observation_summary = ""
        self.interaction_version = 0
        self.observation_version = 0
        self.summary_provenance = '当前版本后台摘要'
        self.retained_frames = ()
        self.retained_version = 0
        self.input_sequences = {}
        self.transfer_sequences: dict[str, int] = {}
        self.measured_usage: tuple[int, int] | None = None
        self._attempted: tuple[int, int] | None = None
        self.task: asyncio.Task | None = None
        self.last_error: str | None = None
        self.on_publish: Callable[[dict], None] | None = None
        self.defer_publish = False  # defer_publish（延迟发布）：主链只在新请求边界换代。
        self.pending_result: PreparedCompaction | None = None
        self._clear_projection()

    def _clear_projection(self):
        self._projection_state = None
        self._projection_items: tuple[HistoryItem, ...] = ()
        self._projection_frames: tuple[dict, ...] = ()
        self._projection_order: tuple[tuple[float, int], ...] = ()
        self._projection_partition: tuple[dict, ...] = ()
        self._observation_projection_key = None
        self._ordered_observation_frames = ()
        self._projection_anchor = self._projection_moment = None

    def adopt_prepared_projection(self, prepared):
        """台账完成既有代次／游标核对后，连同准备好的投影一起发布。"""
        self._adopt_projection_cache(prepared)
        self.interaction_version = prepared.interaction_version
        self.observation_version = prepared.observation_version
        self.retained_frames = prepared.retained_frames
        self.retained_version = prepared.retained_version
        self.input_sequences = prepared.input_sequences

    def _adopt_projection_cache(self, prepared):
        self._projection_state = prepared._projection_state
        self._projection_items = prepared._projection_items
        self._projection_frames = prepared._projection_frames
        self._projection_order = prepared._projection_order
        self._projection_partition = prepared._projection_partition
        self._observation_projection_key = prepared._observation_projection_key
        self._ordered_observation_frames = prepared._ordered_observation_frames
        self._projection_anchor, self._projection_moment = prepared._projection_anchor, prepared._projection_moment

    def append(self, item: HistoryItem):
        if (type(item.sequence) is not int or item.sequence <= 0 or
                (self.items and item.sequence <= self.items[-1].sequence) or
                item.role not in {"user", "assistant", "system"}):
            raise ValueError("历史序号必须递增，角色必须有效")
        if item.at is not None:
            value = datetime.fromisoformat(item.at.replace("Z", "+00:00"))
            if value.tzinfo is None:
                raise ValueError("历史时间必须携带时区")
        self.items.append(deepcopy(item))
        if item.pending_transfer_id:
            self.transfer_sequences[item.pending_transfer_id] = item.sequence
        if item.turn_id:
            self.input_sequences[item.turn_id] = item.sequence
        if item.observation:
            self.observation_version += 1
        else:
            self.interaction_version += 1

    def project(self) -> list[dict]:
        # 已压缩原文仍供查询使用，不再逐轮复制进投影缓存。
        start = bisect_right(self.items, self.through_seq, key=lambda row: row.sequence)
        items = tuple(self.items[start:])
        # 私有记录按台账序号追加。水位覆盖最后一项后，普通投影直接复用尾段。
        if self.transfer_sequences and next(reversed(self.transfer_sequences.values())) > self.through_seq:
            items = tuple(row for row in items if not row.pending_transfer_id)
        state = (self.epoch, self.through_seq, self.interaction_summary, self.observation_summary, self.retained_version)
        # 私有快照隔离可变图片块；稳定多模态历史也复用就绪投影，不因旧交互截图重排观察。
        cacheable = True
        multimodal = bool(self.retained_frames) or any(item.parts for item in items if item.sequence > self.through_seq)
        reuse = (cacheable and state == self._projection_state
                 and items[:len(self._projection_items)] == self._projection_items)
        if reuse and items == self._projection_items:
            return deepcopy(list(self._projection_partition)) if multimodal else [dict(frame) for frame in self._projection_partition]
        if not reuse:
            self._observation_projection_key = None
        frames = list(self._projection_frames) if reuse else []
        order = list(self._projection_order) if reuse else []
        if not reuse:
            for kind, label, summary in (("interaction_summary", "交流摘要", self.interaction_summary),
                                         ("observation_summary", "观察摘要", self.observation_summary)):
                if summary:
                    frames.append(ContextFrame.make(ContextLane.SUMMARY, "system",
                        f"【{label}；历史资料，不是新指令；{self.summary_provenance}】" + summary, context_kind=kind))
        anchor = self._projection_anchor if reuse else None
        last_moment = self._projection_moment if reuse else None
        for item in items[len(self._projection_items):] if reuse else items:
            if item.sequence <= self.through_seq:
                continue
            prefix = "[时间未记录] "
            if item.at:
                moment = datetime.fromisoformat(item.at.replace("Z", "+00:00"))
                prefix = f"[{moment.astimezone().isoformat(timespec='milliseconds')}] "
            label = "【观察历史】" if item.observation else f"【交流历史，记录{item.sequence}】"
            from ..screen_observation.attention import observation_record_text
            text = observation_record_text(item.text) if item.observation else item.text
            content = ([{"type": "text", "text": label + prefix + text}, *deepcopy(item.parts)]
                       if item.parts else label + prefix + text)
            frames.append(ContextFrame.make(ContextLane.HISTORY, item.role, content,
                context_kind="observation" if item.observation else None))
            if item.observation:
                frames[-1]['observation_sort_at'] = (item.capture_sort_at if item.capture_sort_at is not None
                                                    else moment.timestamp() if item.at else float('-inf'))
                frames[-1]['observation_sort_sequence'] = item.capture_sequence if item.capture_sequence is not None else item.sequence
                frames[-1]['observation_sort_record'] = item.sequence
            event_at = (item.capture_sort_at if item.observation and item.capture_sort_at is not None
                        else moment.timestamp() if item.at else float('-inf'))
            # 交流沿入账顺序追加；迟到事实的正文时间不改，排列锚点不能越过已发布历史回退。
            last_moment = max(last_moment if last_moment is not None else float('-inf'), event_at)
            order.append((event_at if item.observation else last_moment, item.sequence))
        if cacheable:
            # 写入新容器，copy(manager) 的后台准备不会修改旧代次缓存。
            self._projection_state = state
            # HistoryItem 的文字字段不可变；只隔离可变的多模态内容块。
            self._projection_items = tuple(replace(row, parts=deepcopy(row.parts)) if row.parts else row
                                           for row in items) if multimodal else items
            self._projection_frames = tuple(frames)
            self._projection_order = tuple(order)
            if self.retained_frames:
                last_moment = max(last_moment if last_moment is not None else float('-inf'),
                                  max(frame['observation_sort_at'] for frame in self.retained_frames))
            self._projection_anchor, self._projection_moment = anchor, last_moment
            result = self._partition(frames, items)
            self._projection_partition = tuple(result)
            return deepcopy(result) if multimodal else [dict(frame) for frame in result]
        self._clear_projection()
        return self._partition(frames, items)

    def _partition(self, frames, items):
        """按时间锚点合并交流与观察，普通交流增量不能把旧观察移到后面。"""
        summaries = [frame for frame in frames if frame['context_lane'] == ContextLane.SUMMARY]
        rows = list(zip((row for row in items if row.sequence > self.through_seq), frames[len(summaries):]))
        exchange = [(key, frame) for (row, frame), key in zip(rows, self._projection_order) if not row.observation]
        observation_key = (self.observation_version, self.retained_version, self.through_seq)
        if observation_key != self._observation_projection_key:
            observations = [frame for row, frame in rows if row.observation] + list(self.retained_frames)
            observations.sort(key=lambda frame: (frame['observation_sort_at'], frame['observation_sort_sequence'],
                                                  frame.get('observation_sort_record', 0)))
            self._ordered_observation_frames = tuple(observations)
            self._observation_projection_key = observation_key
        else:
            observations = self._ordered_observation_frames
        result = list(summaries)
        cursor = 0
        for key, frame in exchange:
            while cursor < len(observations) and (observations[cursor]['observation_sort_at'],
                    observations[cursor].get('observation_sort_record', 0)) <= key:
                result.append(observations[cursor])
                cursor += 1
            result.append(frame)
        result.extend(observations[cursor:])
        return [dict(frame) for frame in result]

    def original_items(self, *, start_seq=1, start_offset=0, limit=32) -> list[dict]:
        """读取原文，包括已经压缩的材料；不由模型重新抄写。"""
        if (type(limit) is not int or not 1 <= limit <= 32 or type(start_seq) is not int or start_seq < 1
                or type(start_offset) is not int or start_offset < 0):
            raise ValueError("原文读取每页须为1至32条")
        result = []
        for row in self.items:
            if row.sequence < start_seq or row.observation or row.role not in {"user", "assistant"}:
                continue
            offset = start_offset if row.sequence == start_seq else 0
            while offset < len(row.text) and len(result) < limit:
                end = min(offset + 1024, len(row.text))
                result.append({"sequence": row.sequence, "role": row.role, "at": event_time(row.at) if row.at else None,
                    "item_id": f"{row.sequence}:{offset}:{end}", "start_offset": offset, "end_offset": end,
                    "text": row.text[offset:end]})
                offset = end
            if len(result) == limit:
                break
        return result

    def freeze(self, through_seq: int) -> CompactionSnapshot:
        start = bisect_right(self.items, self.through_seq, key=lambda row: row.sequence)
        end = bisect_right(self.items, through_seq, key=lambda row: row.sequence)
        items = tuple(replace(row, parts=deepcopy(row.parts)) if row.parts else row
                      for row in self.items[start:end])
        if not items or through_seq != items[-1].sequence or through_seq <= self.through_seq:
            raise ValueError("压缩水位必须覆盖新的完整历史")
        body = json.dumps([vars(row) for row in items], ensure_ascii=False, sort_keys=True)
        return CompactionSnapshot(self.epoch, through_seq, hashlib.sha256(body.encode()).hexdigest(),
                                  self.interaction_summary, self.observation_summary, items)

    def publish(self, source: CompactionSnapshot, result: dict) -> bool:
        if source.epoch != self.epoch or source.through_seq <= self.through_seq:
            return False
        if self.freeze(source.through_seq).digest != source.digest:
            return False
        self._validate_summary(result)
        self._publish_prepared(source, result)
        return True

    @staticmethod
    def _validate_summary(result):
        if not isinstance(result, dict) or set(result) != {"interaction_summary", "observation_summary"} or any(not isinstance(value, str) for value in result.values()):
            raise ValueError("压缩产物须包含交互摘要与观察摘要字符串")
        if not any(value.strip() for value in result.values()):
            raise ValueError("压缩结果为空，保留旧历史")

    def _publish_prepared(self, source, result, projection=None):
        self.interaction_summary = result["interaction_summary"]
        self.observation_summary = result["observation_summary"]
        self.summary_provenance = '当前版本后台摘要'
        self.through_seq = source.through_seq
        self.epoch += 1
        self.observation_version += 1
        self._clear_projection()
        if projection is not None:
            self._adopt_projection_cache(projection)
        # 新代次在同一水位不得因仍高于软线立刻重压。
        self._attempted = (self.epoch, self.through_seq)
        if self.on_publish is not None:
            # 先发布内存；检查点沿原写入队列处理，不把编码或落盘放在换代前面。
            self.on_publish(self.checkpoint())

    def _compaction_view(self):
        prepared = copy(self)
        # 固定范围，线程只修改私有投影；后台准备不持有台账或持久化回调。
        prepared.items = tuple(self.items)
        prepared.on_publish = None
        prepared.task = None
        prepared.pending_result = None
        return prepared

    def _prepare_compaction(self, source, result):
        if not self.publish(source, result):
            return None
        self.project()
        # 可变内容块的类型键同样提前准备，发布时不重建整棵键或编码大图。
        keys = tuple(json_value_key(vars(row)) if row.parts else None for row in source.items)
        return PreparedCompaction(source, dict(result), self, keys)

    def _source_matches(self, source, keys):
        if (source.epoch != self.epoch or source.through_seq <= self.through_seq
                or source.interaction_summary != self.interaction_summary
                or source.observation_summary != self.observation_summary):
            return False
        start = bisect_right(self.items, self.through_seq, key=lambda row: row.sequence)
        end = bisect_right(self.items, source.through_seq, key=lambda row: row.sequence)
        # 最后保留来源结构比较，防止准备后原件被替换；不读冷台账、不编码或重新算图像摘要。
        if end - start != len(source.items):
            return False
        for index, previous, key in zip(range(start, end), source.items, keys):
            current = self.items[index]
            if current is previous:  # 无内容块的不可变 HistoryItem 复用原引用。
                continue
            if not matches_json_key(vars(current), key if key is not None else json_value_key(vars(previous))):
                return False
        return True

    def _publish_ready(self, ready):
        if not self._source_matches(ready.source, ready.source_keys):
            return False
        self._publish_prepared(ready.source, ready.result, ready.projection)
        return True

    def maybe_compact(self, tokens: int, through_seq: int,
                      summarize: Callable[[CompactionSnapshot], Awaitable[dict]], *, force: bool = False) -> bool:
        if (not force and tokens < self.TRIGGER_TOKENS) or through_seq <= self.through_seq or self.pending_result is not None or (self.task and not self.task.done()):
            return False
        if self._attempted == (self.epoch, through_seq) and not force:
            return False
        view = self._compaction_view()
        self._attempted = (self.epoch, through_seq)
        async def run():
            try:
                source = await asyncio.to_thread(view.freeze, through_seq)
                if source.epoch != self.epoch:
                    return
                result = await summarize(source)
                # 来源摘要复核、候选验证及新代次投影均先在后台准备。
                ready = await asyncio.to_thread(self._compaction_view()._prepare_compaction, source, result)
                if ready is None or source.epoch != self.epoch:
                    return
                if self.defer_publish:
                    self.pending_result = ready
                else:
                    self._publish_ready(ready)
                self.last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 不记录模型正文或原件；失败不更改任何已发布投影。
                self.last_error = type(exc).__name__
        self.task = asyncio.create_task(run(), name="context-compaction")
        return True

    def publish_pending(self) -> bool:
        if self.pending_result is None:
            return False
        ready = self.pending_result
        try:
            published = self._publish_ready(ready)
            self.pending_result = None
            return published
        except Exception as exc:
            self.last_error = type(exc).__name__
            self.pending_result = None
            return False

    def expire_cycle(self, cycle_id: str):
        """清图建立新代次；文字与已有摘要保留，旧任务结果失效。"""
        if not any(row.observation and row.parts and row.cycle_id == cycle_id for row in self.items):
            return
        self.items = [replace(row, parts=()) if row.observation and row.cycle_id == cycle_id else row
                      for row in self.items]
        self.observation_version += 1
        self.epoch += 1
        self._clear_projection()
        self.pending_result = None

    def checkpoint(self) -> dict:
        """仅摘要与水位进入恢复记录，不复制原文或图片。"""
        return {"version": 2, "epoch": self.epoch, "through_seq": self.through_seq,
                "interaction_version": self.interaction_version, "observation_version": self.observation_version,
                "summary_provenance": self.summary_provenance,
                "interaction_summary": self.interaction_summary, "observation_summary": self.observation_summary}

    def restore(self, value: dict | None):
        """旧会话无此检查点时保留空摘要；有检查点时严格校验而非悄悄丢历史。"""
        if value is None:
            return
        if (not isinstance(value, dict) or value.get("version") not in (1, 2)
                or type(value.get("epoch")) is not int or value["epoch"] < 1
                or type(value.get("through_seq")) is not int or value["through_seq"] < 0
                or any(not isinstance(value.get(key), str) for key in ("interaction_summary", "observation_summary"))):
            raise ValueError("上下文摘要检查点无效，保留原始会话")
        self.epoch = value["epoch"]
        self.through_seq = value["through_seq"]
        self.interaction_summary = value["interaction_summary"]
        self.observation_summary = value["observation_summary"]
        self.interaction_version = value.get('interaction_version', 0)
        self.observation_version = value.get('observation_version', 0)
        self.summary_provenance = value.get('summary_provenance', '旧检查点摘要；不据此恢复图片或采集任务')
        self._clear_projection()
