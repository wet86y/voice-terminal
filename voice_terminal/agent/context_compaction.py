"""主语音后台压缩接线：冻结闭合前缀，不阻塞当前请求。"""
from __future__ import annotations

import asyncio
from bisect import bisect_right

from dataclasses import replace
from ..session.context_compaction import summary_chunks, summary_messages


def start_compaction(runtime, source_turn_id, *, force=False):
    provider = runtime.provider
    summarize = getattr(provider, "summarize_context", None)
    manager = getattr(runtime.ledger, "_model_generation", None)
    if manager is None or not callable(summarize) or not manager.items:
        return False
    tokens = max(runtime.context_token_estimate, manager.TRIGGER_TOKENS) if force else runtime.context_token_estimate
    # 软预算只决定是否安排后台工作，未达线或已有产物时不准备历史。
    if (tokens < manager.TRIGGER_TOKENS or manager.pending_result is not None
            or (manager.task is not None and not manager.task.done())):
        return False
    through = manager.items[-1].sequence
    # 最新当前轮次的输入还可能接收播报/精修，不跨越这一未闭合事务。
    if source_turn_id not in getattr(runtime, "_closed_model_turns", set()):
        sequence = manager.input_sequences.get(source_turn_id)
        if sequence is not None:
            through = sequence - 1
    end = bisect_right(manager.items, through, key=lambda row: row.sequence)
    if not end:
        return False
    async def compact(source):
        result = {"interaction_summary": source.interaction_summary,
                  "observation_summary": source.observation_summary}
        chunks = iter(summary_chunks(source))
        while (chunk := await asyncio.to_thread(next, chunks, None)) is not None:
            # 前片结果参与下一片归纳；只有整份冻结来源成功后才能提交新代次。
            messages = await asyncio.to_thread(summary_messages, replace(chunk, **result))
            for attempt in range(3):
                try:
                    result = await summarize(messages)
                    if (not isinstance(result, dict) or set(result) != {"interaction_summary", "observation_summary"}
                            or any(not isinstance(value, str) for value in result.values())):
                        raise ValueError("摘要分片返回结构无效")
                    break
                except Exception as exc:
                    if not getattr(exc, "retryable", False) or attempt == 2:
                        raise
                    # 仅重试可恢复的接口故障，仍使用同一冻结材料，不检验摘要长度。
                    await asyncio.sleep(.8 * (2 ** attempt))
        return result
    manager.defer_publish = True
    started = manager.maybe_compact(tokens, manager.items[end - 1].sequence, compact)
    if started:
        runtime._compaction_provider = provider
        runtime._background_tools.add(manager.task)
        manager.task.add_done_callback(runtime._background_tools.discard)
    return started


async def cancel_compaction(runtime):
    manager = getattr(runtime.ledger, "_model_generation", None)
    if manager is not None and manager.task is not None and not manager.task.done():
        manager.task.cancel()
        await asyncio.gather(manager.task, return_exceptions=True)
