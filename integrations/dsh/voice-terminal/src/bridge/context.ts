import { MessageId } from '@deepseek-ai/dsh-llm'
import type { Agent } from '@deepseek-ai/dsh-agent'
import type { UserMessage } from '@deepseek-ai/dsh-llm'
import type {} from '@deepseek-ai/dsh-time-context'
import { record } from '../shared/json-record.js'
/** Context component（上下文组件）：安全点合并、压缩恢复与运行提醒。 */
import { randomUUID } from 'node:crypto'
import { BRIDGE_PROTOCOL_VERSION } from '../shared/protocol.js'
import type { Json, Envelope } from '../shared/protocol.js'
import { BRIDGE_NAME as name, MAX_OBSERVER_RECORDS } from '../shared/identity.js'
import { bindingCallback } from './callbacks.js'
import { createBridgeUserMessage } from './messages.js'
import type { Binding, PendingContext } from './contracts.js'
import { frameKey, freshFrames, imageContent, rememberFrames, prepareContextImages } from './images.js'
import { digest } from '../shared/protocol.js'
import { contextHeading } from '../shared/voice-context-rendering.js'

/** 仅替换语音根代理本步新生成的时钟说明，沿用官方注入节奏和持久来源，不改写历史。 */
export function installVoiceTimeContext(agent: Agent): void {
  const systemTimeZone = Intl.DateTimeFormat().resolvedOptions().timeZone
  agent.ctx.on('agent/pre-step', async (payload, next) => {
    if (payload.agent !== agent) return next()
    const decision = await next()
    if (decision.kind === 'reject') return decision
    let changed = false
    const messages = decision.messages.map(message => {
      if (message.source.kind !== 'time-context') return message
      changed = true
      const text = `当前时刻（UTC）：${new Date().toISOString()}\n`
        + `未指定时区的日期时间使用最新权威语音会话中的时区；未提供时使用系统时区 ${systemTimeZone}。`
        + '用户明确指定的时区优先，不因浏览器时区缺失而重复询问。'
      return { ...message, content: [{ type: 'text' as const, text }],
        source: { ...message.source, sections: [{ name: 'time-context', text }] } }
    })
    return changed ? { ...decision, messages } : decision
  }, { prepend: true })
}

function contextMessage(binding: Binding, pending: PendingContext): UserMessage {
  const message = createBridgeUserMessage([{
    type: 'text',
    text: contextHeading(pending.revision, pending.update)
      + (binding.handle && binding.activationId && binding.execution ? '\n当前执行环境：'
        + JSON.stringify(binding.execution.view(binding.handle.agent, binding.activationId)) : ''),
  }, ...imageContent(binding, pending.frames)], pending.messageId)
  const keys: Record<string, string> = {}  // 仅本批身份；完整追加日志投影负责恢复，避免逐条复制累计索引。
  for (const frame of pending.frames) keys[frameKey(binding, frame)] = digest(frame)
  return { ...message, source: { kind: 'plugin:voice-terminal-shadow-bridge', voice_context: { epoch: binding.epoch, voice_session_id: binding.voiceSessionId, frames: keys } } }
}

export function enqueueAuthoritativeContext(
  binding: Binding,
  body: Envelope,
  update: 'snapshot' | 'delta',
): 'inserted' | 'replaced' | 'already_claimed' {
  const revision = Number(body.context_revision)
  const fromRevision = update === 'snapshot' ? 0 : Number(body.from_revision)
  const rawFrames = (Array.isArray(body.frames) ? body.frames : []) as Json[]
  const frames = freshFrames(binding, rawFrames, true)
  const prior = binding.pendingContext
  if (prior) {
    const merged: PendingContext = update === 'snapshot'
      ? { messageId: prior.messageId, update, fromRevision: 0, revision, frames }
      : {
          messageId: prior.messageId,
          update: prior.update,
          fromRevision: prior.fromRevision,
          revision,
          frames: [...new Map([...prior.frames, ...frames].map(frame => [frameKey(binding, frame), frame])).values()],
        }
    if (binding.handle!.agent.inbox.replace(MessageId(prior.messageId), contextMessage(binding, merged))) {
      rememberFrames(binding, merged.frames)
      binding.pendingContext = merged
      binding.queuedMessages?.set(merged.messageId, revision)
      console.info('[voice-shadow-bridge] context merge', {
        action: 'replaced', from_revision: merged.fromRevision,
        context_revision: revision, frame_count: merged.frames.length,
        target: 'next_step',
        message_id: merged.messageId,
      })
      return 'replaced'
    }
  }
  const remaining = freshFrames(binding, rawFrames)
  if (!remaining.length) return 'already_claimed'
  const pending: PendingContext = {
    messageId: randomUUID(), update, fromRevision, revision, frames: remaining,
  }
  binding.pendingContext = pending
  binding.queuedMessages?.set(pending.messageId, revision)
  binding.handle!.agent.inject(contextMessage(binding, pending))
  rememberFrames(binding, pending.frames)
  const action = prior ? 'already_claimed' : 'inserted'
  console.info('[voice-shadow-bridge] context merge', {
    action, from_revision: fromRevision, context_revision: revision,
    frame_count: frames.length, target: 'next_step', message_id: pending.messageId,
  })
  return action
}

function runtimeReminderMessage(binding: Binding, messageId: string, elapsedMs: number): UserMessage {
  return createBridgeUserMessage([{
    type: 'text',
    text: [
      'VOICE SHADOW RUNTIME ADVISORY',
      `Activation: ${binding.activationId ?? ''}`,
      `Elapsed: ${(elapsedMs / 1000).toFixed(1)} seconds`,
      '',
      '【运行时限提醒】本次 Shadow activation 已运行较长时间。请立即收敛已有信息，停止低收益思考、重复搜索和非必要工具调用，并尽快输出可用结果。',
    ].join('\n'),
  }], messageId)
}

export function deliverRuntimeReminder(
  binding: Binding,
  nowMs = Date.now(),
): false | 'inserted' | 'replaced' | 'already_claimed' {
  // Runtime reminder interval（运行提醒间隔）: 0 or less = disabled (no periodic advisory; the managed
  // one-time system prompt carries the only time-budget guidance), > 0 = advisory every N ms.
  // Guarding here also protects the crossedIntervals division from a zero interval.
  if (!(binding.reminderIntervalMs > 0)) return false
  if (
    binding.state !== 'active' || !binding.activationId
    || binding.activationStartedAt === undefined
  ) return false
  const elapsedMs = Math.max(0, Math.round(nowMs - binding.activationStartedAt))
  if (elapsedMs < binding.nextReminderMs) return false
  const crossedIntervals = Math.max(1, Math.floor(elapsedMs / binding.reminderIntervalMs))
  binding.nextReminderMs = (crossedIntervals + 1) * binding.reminderIntervalMs
  const prior = binding.pendingReminder
  if (prior) {
    const replacement = runtimeReminderMessage(binding, prior.messageId, elapsedMs)
    if (binding.handle!.agent.inbox.replace(MessageId(prior.messageId), replacement)) {
      recordRuntimeReminder(binding, 'replaced', elapsedMs, crossedIntervals)
      return 'replaced'
    }
  }
  const pending = { messageId: randomUUID() }
  binding.handle!.agent.inject(runtimeReminderMessage(binding, pending.messageId, elapsedMs))
  binding.pendingReminder = pending
  const action = prior ? 'already_claimed' : 'inserted'
  recordRuntimeReminder(binding, action, elapsedMs, crossedIntervals)
  return action
}

function recordRuntimeReminder(
  binding: Binding,
  action: 'inserted' | 'replaced' | 'already_claimed',
  elapsedMs: number,
  crossedIntervals: number,
): void {
  binding.traceRevision += 1
  binding.records.push({
    trace_revision: binding.traceRevision,
    type: 'voice/runtime-reminder',
    data: { elapsed_ms: elapsedMs, crossed_intervals: crossedIntervals, action },
  })
  if (binding.records.length > MAX_OBSERVER_RECORDS) binding.records.splice(0, binding.records.length - MAX_OBSERVER_RECORDS)
  console.info('[voice-shadow-bridge] runtime reminder', {
    activation_id: binding.activationId, elapsed_ms: elapsedMs,
    crossed_intervals: crossedIntervals, action,
  })
}

export function stopRuntimeReminder(binding: Binding, discardPending = false): void {
  if (binding.reminderTimer !== undefined) clearTimeout(binding.reminderTimer)
  binding.reminderTimer = undefined
  binding.activationStartedAt = undefined
  binding.nextReminderMs = binding.reminderIntervalMs
  if (!discardPending || !binding.pendingReminder) return
  const messageId = binding.pendingReminder.messageId
  binding.pendingReminder = undefined
  queueMicrotask(() => {
    try { binding.handle?.agent?.inbox?.remove(MessageId(messageId)) } catch { /* session may be closing */ }
  })
}

function scheduleRuntimeReminder(binding: Binding, activationId: string): void {
  if (
    binding.state !== 'active' || binding.activationId !== activationId
    || binding.activationStartedAt === undefined
  ) return
  const dueAt = binding.activationStartedAt + binding.nextReminderMs
  const delayMs = Math.max(0, dueAt - Date.now())
  binding.reminderTimer = setTimeout(() => {
    binding.reminderTimer = undefined
    if (
      binding.state !== 'active' || binding.activationId !== activationId
    ) return
    deliverRuntimeReminder(binding)
    scheduleRuntimeReminder(binding, activationId)
  }, delayMs)
  ;(binding.reminderTimer as { unref?: () => void }).unref?.()
}

export function armRuntimeReminder(binding: Binding): void {
  stopRuntimeReminder(binding, true)
  // A disabled interval must never arm a timer: a 0 ms interval would reschedule itself on every tick.
  if (!(binding.reminderIntervalMs > 0)) return
  binding.activationStartedAt = Date.now()
  binding.nextReminderMs = binding.reminderIntervalMs
  scheduleRuntimeReminder(binding, String(binding.activationId ?? ''))
}

export function discardResumedAuthoritativeContext(binding: Binding): void {
  const pending = [...(binding.handle!.agent.inbox.nextStep ?? [])]
  let removed = 0
  for (const message of pending) {
    const source = message?.source
    const content = message?.content?.[0]
    if (
      source?.kind === `plugin:${name}`
      && content?.type === 'text'
      && content.text.startsWith('VOICE AUTHORITATIVE CONTEXT')
      && binding.handle!.agent.inbox.remove(message.id)
    ) removed += 1
  }
  if (removed) console.info('[voice-shadow-bridge] context merge', { action: 'resume_discarded', count: removed })
}

export function reassertContextAfterCompaction(binding: Binding): void {
  const since = binding.claimedRevision ?? 0
  // Persisted frame identity survives surface replacement. Queued deltas already have a producer.
  if (since >= binding.revision || binding.pendingContext) return
  const epoch = binding.epoch, voiceId = binding.voiceSessionId, through = binding.revision
  const current = () => binding.state === 'active' && !binding.callbacks?.signal.aborted
    && binding.epoch === epoch && binding.voiceSessionId === voiceId
  void bindingCallback(binding, '/api/internal/dsh-bridge/shadow.context.read', {
    request_id: randomUUID(), voice_session_id: voiceId, dsh_session_id: binding.dshSessionId, epoch, since_revision: since,
  }).then(async value => {
    if (!current() || value.result !== 'accepted' || !Array.isArray(value.frames)) return
    const frames = freshFrames(binding, value.frames.filter(frame => Number(record(frame).revision) <= through))
    if (!frames.length) return
    await prepareContextImages(binding, frames)
    if (current()) enqueueAuthoritativeContext(binding, {
      protocol_version: BRIDGE_PROTOCOL_VERSION, request_id: randomUUID(), voice_session_id: voiceId,
      dsh_session_id: binding.dshSessionId, epoch, from_revision: since,
      context_revision: Math.min(Number(value.revision ?? through), through), frames,
    }, 'delta')
  }).catch(() => undefined)
}
