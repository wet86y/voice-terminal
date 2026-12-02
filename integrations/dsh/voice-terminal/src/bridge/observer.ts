import type { Context } from '../shared/services.js'
import { record } from '../shared/json-record.js'
import { VOICE_CONTEXT_TOKENS } from '../shared/voice-scope.js'
/** Observer component（执行观察组件）：分页归档、有界执行摘要与模型用量。 */
import type { Json } from '../shared/protocol.js'
import { redactSensitive } from '../shared/protocol.js'
import type { Binding } from './contracts.js'
/** session export（会话完整导出）；offset（起点）、limit（页大小）、total（记录上界）。 */
export function exportSessionPage(binding: Pick<Binding, 'handle' | 'exportSnapshot' | 'archiveStart'>, body: Record<string, unknown>): Record<string, Json> {
  const id = body.export_id
  if (typeof id !== 'string' || !id || id.length > 128) throw new Error('invalid export_id（导出标识）')
  if (binding.exportSnapshot?.id !== id) {
    binding.exportSnapshot = { id, records: JSON.parse(JSON.stringify(binding.handle!.agent.session.snapshotEvents().slice(binding.archiveStart ?? 0))) }
  }
  const events = binding.exportSnapshot.records
  const offset = Number(body.offset ?? 0), limit = Number(body.limit ?? 100)
  const total = body.total == null ? events.length : Number(body.total)
  if (!Number.isSafeInteger(offset) || offset < 0 || !Number.isSafeInteger(limit)
      || limit < 1 || limit > 500 || !Number.isSafeInteger(total)
      || total < offset || total > events.length) throw new Error('invalid export range（导出范围）')
  const end = Math.min(offset + limit, total)
  return { records: events.slice(offset, end) as Json, export_id: id,
           total, record_start: binding.archiveStart ?? 0, record_end: (binding.archiveStart ?? 0) + total,
           next_offset: end < total ? end : null }
}


/** readSessionTelemetry（会话用量）：仅导出插件获得的上下文词元和供应商缓存计数。 */
export function readSessionTelemetry(binding: Pick<Binding, 'handle' | 'compaction'>, projections?: Context['sessionProjections']): Record<string, Json> {
  const session = binding.handle!.agent.session
  const count = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
  // cachedSnapshot 不补扫日志或读取上下文正文；仅映射 DSH 已维护的标量投影。
  const values = projections?.cachedSnapshot(session, ['contextPressure', 'tokenUsage'])?.values
  const pressure = values?.contextPressure
  const usage = values?.tokenUsage
  const telemetry: Record<string, Json> = {}
  const used = count(pressure?.projectedTokens) ? pressure.projectedTokens : pressure?.pressureTokens
  if (count(used)) telemetry.context_token_estimate = used
  const budget = binding.compaction?.rootContextTokens ?? VOICE_CONTEXT_TOKENS
  const limit = pressure?.contextWindow === undefined
    ? (count(used) ? budget : undefined) : Math.min(budget, pressure.contextWindow)
  if (count(limit) && limit > 0) {
    telemetry.context_limit_tokens = limit
    if (count(used)) telemetry.context_usage_percent = used / limit * 100
  }
  // 累计用量单独命名，避免把会话总缓存读量当成最近请求的样本。
  if (usage && count(usage.uncachedInputTokens) && count(usage.cacheReadTokens)
      && count(usage.cacheWriteTokens) && count(usage.outputTokens)) {
    const total = usage.uncachedInputTokens + usage.cacheReadTokens + usage.cacheWriteTokens
    telemetry.provider_input_tokens = total
    telemetry.provider_cached_tokens = usage.cacheReadTokens
    telemetry.provider_output_tokens = usage.outputTokens
    telemetry.provider_usage_scope = 'session'
    if (total > 0) telemetry.provider_cache_hit_ratio = usage.cacheReadTokens / total
  }
  return telemetry
}
export function observerData(event: { type: string; data: unknown }, binding?: Binding): Json {
  const type = event.type
  const data = record(event.data)
  const message = record(data.message)
  if (type === 'assistant/message') {
    const content = message.content ?? data.content
    const text = Array.isArray(content)
      ? content.map(record).filter(item => item.type === 'text' || item.type === 'output_text').map(item => String(item.text ?? '')).join('\n')
      : typeof content === 'string' ? content : ''
    return { committed: true, text: redactSensitive(text).slice(0, 4096) }
  }
  if (type === 'tool/call') return { name: String(data.name ?? ''), phase: 'started' }
  if (type === 'tool/result') {
    const block = record(Array.isArray(message.content) ? message.content[0] : undefined)
    const callId = String(block?.toolCallId ?? record(message.source).callId ?? '')
    const name = binding?.pendingTools.get(callId) ?? ''
    const summary = block?.content === undefined ? '' : JSON.stringify(block.content)
    return { name, phase: binding?.toolJobs?.published(binding.handle?.agent, callId) ? 'running' : 'finished', summary: redactSensitive(summary).slice(0, 2048) }
  }
  if (type === 'turn/end') {
    const reason = record(data.reason)
    const kind = typeof reason?.kind === 'string' ? reason.kind : 'unknown'
    const error = record(reason.error)
    return {
      committed: true,
      reason: {
        kind,
        ...(typeof error?.code === 'string' ? { code: redactSensitive(error.code).slice(0, 128) } : {}),
        ...(typeof error?.message === 'string' ? { message: redactSensitive(error.message).slice(0, 512) } : {}),
      },
    }
  }
  if (['turn/start', 'step/end'].includes(type)) return { committed: true }
  return { committed: true }
}
