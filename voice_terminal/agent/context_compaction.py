"""主语音后台压缩接线：冻结闭合前缀，不阻塞当前请求。"""
from __future__ import annotations

import asyncio
from bisect import bisect_right

from dataclasses import replace
from ..session.context_compaction import summary_chunks, summary_messages


def start_compaction(runtime, source_turn_id, *, force=False, through_seq=None):
    provider = runtime.provider
    summarize = getattr(provider, "summarize_context", None)
    manager = getattr(runtime.ledger, "_model_generation", None)
    if manager is None or not callable(summarize) or not manager.items:
        return False
    tokens = runtime.context_token_estimate
    # 软预算只决定是否安排后台工作，未达线或已有产物时不准备历史。
    if ((not force and tokens < manager.TRIGGER_TOKENS) or manager.pending_result is not None
            or (manager.task is not None and not manager.task.done())):
        return False
    through = manager.items[-1].sequence if through_seq is None else through_seq
    # 最新当前轮次的输入还可能接收播报/精修，不跨越这一未闭合事务。
    if source_turn_id not in getattr(runtime, "_closed_model_turns", set()):
        sequence = manager.input_sequences.get(source_turn_id)
        if sequence is not None:
            through = min(through, sequence - 1)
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
    started = manager.maybe_compact(tokens, manager.items[end - 1].sequence, compact, force=force)
    if started:
        runtime._compaction_provider = provider
        runtime._background_tools.add(manager.task)
        manager.task.add_done_callback(runtime._background_tools.discard)
    return started


async def compact_session_context(runtime, *, manual, pending_transfers):
    """静默只派发候选。手动在停听检查点发布，覆盖本次冻结的已闭合尾段。"""
    ledger = runtime.ledger
    manager = ledger._model_generation
    budget = runtime.options.max_context_tokens
    usage = manager.measured_usage if manager is not None else None
    if not manual and usage and usage[0] == manager.epoch and usage[1] * 100 <= budget * 35:
        return "below_threshold"
    await ledger.prepare_model_context()
    manager = ledger._model_generation
    if manager is None:
        raise RuntimeError("语音上下文准备期间已切换。")
    if not manual:
        usage = manager.measured_usage
        if usage and usage[0] == manager.epoch:
            tokens = usage[1]
        elif manager.items:
            # 重启或换代后可能还没有本代回执。只在静默到期的后台工作中估算。
            from .context_budget import estimate_context
            view = manager._compaction_view()
            static = runtime._static_context_frames()
            schema = runtime._decision_schema() if getattr(runtime.provider, "supports_decision_schema", False) else {}
            tokens = await asyncio.to_thread(lambda: estimate_context(runtime.provider, [*static, *view.project()], schema))
            if ledger._model_generation is not manager or manager.epoch != view.epoch:
                return "stale"
        else:
            return "empty"
        if tokens * 100 <= budget * 35:
            return "below_threshold"
    pending_transfers.recover_captures()
    if pending_transfers.entry_ids():
        ledger.stage_pending_transfers(pending_transfers.snapshot())
        await ledger.prepare_model_context()
        if ledger._model_generation is not manager:
            raise RuntimeError("语音会话已切换。")
        if manager.transfer_sequences and manager.through_seq:
            # 补交上次已成功发布、在消费槽位前中断的检查点。
            ledger.on_transfers_published(manager, manager.through_seq)
    if not manager.items:
        return "empty"
    through = manager.items[-1].sequence
    live_turn = runtime.active_request_source_turn_id or (
        runtime.last_turn_id if not runtime.input_scope_closed else None)
    if live_turn and live_turn not in runtime._closed_model_turns:
        first = manager.input_sequences.get(live_turn)
        if first is not None:
            end = bisect_right(manager.items, first - 1, key=lambda item: item.sequence)
            through = manager.items[end - 1].sequence if end else 0
    if through <= manager.through_seq:
        return "empty"
    if not callable(getattr(runtime.provider, "summarize_context", None)):
        raise RuntimeError("当前语音模型不支持会话压缩。")
    if not manual:
        started = start_compaction(runtime, live_turn, force=True, through_seq=through)
        return "scheduled" if started else "pending"

    # 就绪或在途的常规候选先发布，只为其尚未覆盖的已闭合记录补做摘要。
    if manager.task and not manager.task.done():
        await asyncio.shield(manager.task)
    if ledger._model_generation is not manager:
        raise RuntimeError("语音会话已切换。")
    manager.publish_pending()
    if manager.through_seq < through:
        if not start_compaction(runtime, live_turn, force=True, through_seq=through):
            raise RuntimeError("未能启动语音会话压缩。")
        await asyncio.shield(manager.task)
        if ledger._model_generation is not manager:
            raise RuntimeError("语音会话已切换。")
        manager.publish_pending()
        if manager.through_seq < through:
            raise RuntimeError(f"语音摘要尚未发布：{manager.last_error or '历史来源已变化'}")
    return "published"


async def cancel_compaction(runtime):
    manager = getattr(runtime.ledger, "_model_generation", None)
    if manager is not None and manager.task is not None and not manager.task.done():
        manager.task.cancel()
        await asyncio.gather(manager.task, return_exceptions=True)
