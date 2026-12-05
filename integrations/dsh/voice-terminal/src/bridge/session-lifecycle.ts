/** Session lifecycle（会话生命周期）：稳定绑定、持久上下文边界及失效识别。 */
import { z } from 'zod'
import { SessionId } from '@deepseek-ai/dsh-session'
import { WorkspaceUnknownSessionError } from '@deepseek-ai/dsh-workspace'
import type { ProjectionDefinition } from '@deepseek-ai/dsh-session-projection'
import type { Context } from '../shared/services.js'
import type { Binding } from './contracts.js'
import { record } from '../shared/json-record.js'
import { createBridgeUserMessage } from './messages.js'
import { GENERATED_SHADOW_PROMPT } from '../shared/generated-prompt.js'
import type { Envelope, Json } from '../shared/protocol.js'
import { stopRuntimeReminder } from './context.js'
import { stopRuntimeActivity } from './events.js'
import { CallbackScope } from '../shared/callback.js'
import { registerVoiceScope } from '../shared/voice-scope.js'
import type { VoiceSessionBoundary as VoiceBoundary } from '../shared/voice-session-boundary.js'
import { isPrivateResearchAgent } from '../shared/voice-session-context.js'

const boundarySchema = z.object({
  voice_session_id: z.string().min(1), // voice_session_id（本轮语音身份）。
  epoch: z.number().int().positive(), // epoch（本轮上下文代次）。
  previous_voice_session_id: z.string(), // previous_voice_session_id（交接前的语音身份）。
  previous_epoch: z.number().int().nonnegative(), // previous_epoch（交接前的上下文代次）。
  request_id: z.string(), // request_id（上下文重置的幂等编号）。
  request_digest: z.string(), // request_digest（重置请求摘要）。
  record_start: z.number().int().nonnegative(), // record_start（本轮完整历史的起始水位）。
})
export const voiceBoundaryProjection = {
  key: 'voiceSessionBoundary', stateVersion: 2, stateSchema: boundarySchema.nullable(),
  init: (): VoiceBoundary | null => null,
  wire: {
    viewSchema: boundarySchema.pick({ voice_session_id: true, epoch: true, record_start: true }).nullable(),
    view: (state: VoiceBoundary | null) => state && ({ voice_session_id: state.voice_session_id,
      epoch: state.epoch, record_start: state.record_start }),
    summary: false,
  },
  apply(state, event) {
    if (event.type !== 'user/message') return state
    const parsed = boundarySchema.safeParse(record(event.data.source).voice_session_boundary)
    return parsed.success ? parsed.data : state
  },
} satisfies ProjectionDefinition<'voiceSessionBoundary', VoiceBoundary | null>

export function sessionBoundary(ctx: Context, binding: Binding): VoiceBoundary | null {
  const parsed = boundarySchema.safeParse(ctx.voiceProjections.boundary.stateOf(binding.handle!.agent.session))
  return parsed.success ? parsed.data : null
}

/** sessionUnavailable（原会话失效）：仅明确不存在或原生归档时允许创建替代会话。 */
export async function sessionUnavailable(ctx: Context, id: string): Promise<'session_missing' | 'session_archived' | undefined> {
  if (ctx.workspaceRegistry.archivedSessionIds?.includes(SessionId(id))) return 'session_archived'
  const persistence = ctx.get('sessionPersistence')
  if (persistence && !await persistence.stat(SessionId(id))) return 'session_missing'
  return undefined
}

/** releaseVoiceBinding（释放旧绑定）：不删除或恢复 DSH 原始记录和原生归档状态。 */
export async function releaseVoiceBinding(binding: Binding): Promise<void> {
  await binding.contextPort?.closing('retire')
  binding.state = 'retired'
  stopRuntimeActivity(binding)
  stopRuntimeReminder(binding, true)
  binding.handle!.agent.cancel({ kind: 'hook', reason: 'voice-terminal-binding-unavailable' }, { keepInbox: false })
  await binding.handle!.agent.whenIdle()
  await binding.callbacks?.dispose()
  binding.exportSnapshot = undefined
  binding.requests.clear()
  binding.records.length = 0
  binding.pendingTools.clear()
  binding.pendingToolActivations.clear()
  binding.contextFrames = undefined
  binding.imageAttachments = undefined
  binding.pendingContext = binding.heldContext = undefined
  binding.queuedMessages?.clear()
}

/** reopenVoiceRuntime（重建执行作用域）：后台任务和作业由官方所有者取消、结算并释放，持久编号不变。 */
export async function reopenVoiceRuntime(ctx: Context, binding: Binding): Promise<void> {
  if (!binding.reopenHandle) throw new Error('session resume capability unavailable（同会话恢复能力不可用）')
  binding.runtimePrepared = false
  binding.runtimeReopening = true
  const descendants = await ctx.get('subagents')?.listDescendants(SessionId(binding.dshSessionId)) ?? []
  const privateIds = new Set(descendants.filter(child => {
    const agent = ctx.agents.get(child.id)
    return agent && isPrivateResearchAgent(agent)
  }).map(child => child.id))
  await binding.contextPort?.closing('replace')
  await binding.handle!.dispose()
  // 普通旧子会话不再作为新代次的可继续执行上下文；插件私有分支由其生命周期统一重置。
  for (const child of descendants) {
    if (privateIds.has(child.id)) continue
    try { await ctx.workspaceRegistry.archiveSession(child.id, { stopActivity: true }) }
    catch (error) { if (!(error instanceof WorkspaceUnknownSessionError)) throw error }
  }
  binding.handle = await binding.reopenHandle()
  registerVoiceScope(binding.handle.agent, binding)
  binding.runtimePrepared = true
  binding.runtimeReopening = false
  await binding.handle.agent.whenIdle()
  // reset（重置）仍在进行时，由新边界提交后重新发布。
  if (binding.state === 'active') await binding.contextPort?.opened()
}

function adoptBoundary(binding: Binding, boundary: VoiceBoundary): void {
  delete binding.resumeForInput
  binding.voiceSessionId = boundary.voice_session_id
  binding.epoch = boundary.epoch
  binding.authorization?.revoke()
  binding.archiveStart = boundary.record_start
  binding.revision = 0
  binding.state = 'resetting'
  binding.contextDigest = undefined
  binding.activationId = undefined
  binding.terminalActivationId = undefined
  binding.activationOrigin = undefined
  binding.pendingContext = undefined
  binding.heldContext = undefined
  binding.pendingReminder = undefined
  binding.deferredRevision = undefined
  binding.gateObserved = false
  binding.queuedRevision = 0
  binding.claimedRevision = 0
  binding.contextFrames = undefined
  binding.imageAttachments = undefined
  binding.queuedMessages?.clear()
  binding.requests.clear()
  binding.records.length = 0
  binding.traceRevision = 0
  binding.committedSteps = 0
  binding.agentState = 'idle'
  binding.pendingTools.clear()
  binding.pendingToolActivations.clear()
  binding.toolArguments?.clear()
  binding.actionSeq = 0
  binding.exportSnapshot = undefined
  binding.protocolRecoveryAttempted = false
  binding.protocolRecoveryPending = false
  binding.callbacks = new CallbackScope()
  binding.runtimePrepared = false
}

/** resetSessionContext（同会话上下文重置）：先持久替换模型表面，再提交新的绑定代次。 */
export async function resetSessionContext(ctx: Context, binding: Binding, body: Envelope, bodyDigest: string): Promise<Record<string, Json>> {
  const targetId = body.target_voice_session_id, targetEpoch = body.target_epoch
  if (typeof targetId !== 'string' || !targetId || targetId.length > 160
    || !Number.isSafeInteger(targetEpoch) || Number(targetEpoch) <= body.epoch) throw new Error('invalid reset target（重置目标无效）')
  const previous = sessionBoundary(ctx, binding)
  if (previous?.request_id === body.request_id) {
    if (previous.request_digest !== bodyDigest) throw new Error('reset conflict（重置正文冲突）')
    if (!await ctx.sessions.flush(binding.handle!.agent.session)) throw new Error('context reset persistence failed（上下文重置落盘失败）')
    if (binding.state !== 'active' || binding.voiceSessionId !== previous.voice_session_id || binding.epoch !== previous.epoch) {
      adoptBoundary(binding, previous)
      await binding.contextPort?.opened(true)
      binding.state = 'active'
    }
    return { result: 'duplicate', dsh_session_id: binding.dshSessionId, record_start: previous.record_start }
  }
  if (binding.voiceSessionId !== body.voice_session_id || binding.epoch !== body.epoch
    || previous && (previous.voice_session_id !== body.voice_session_id || previous.epoch !== body.epoch)) {
    throw new Error('stale reset（上下文重置代次已过期）')
  }
  await binding.contextPort?.closing('reset')
  binding.state = 'resetting'
  stopRuntimeActivity(binding)
  stopRuntimeReminder(binding, true)
  binding.handle!.agent.cancel({ kind: 'hook', reason: 'voice-terminal-context-reset' }, { keepInbox: false })
  await binding.handle!.agent.whenIdle()
  await binding.callbacks?.dispose()
  let unavailableDuringReset: 'session_missing' | 'session_archived' | undefined // unavailableDuringReset（结算期间发生的外部移除）。
  // 官方执行作用域负责子代理和作业的停止、等待与通知释放；新执行实例继续使用相同持久会话编号。
  if (!binding.runtimePrepared) await reopenVoiceRuntime(ctx, binding)
  await binding.handle!.agent.runMaintenance(async () => {
    const unavailable = await sessionUnavailable(ctx, binding.dshSessionId)
    if (unavailable) { unavailableDuringReset = unavailable; return }
    const session = binding.handle!.agent.session
    const boundary: VoiceBoundary = {
      voice_session_id: targetId, epoch: Number(targetEpoch),
      previous_voice_session_id: body.voice_session_id, previous_epoch: body.epoch,
      request_id: body.request_id, request_digest: bodyDigest, record_start: Number(session.seq),
    }
    // 第一个系统节点由官方表面契约保护；其余业务消息整体退出下一次模型请求。
    const nodes = [...session.surface.nodes]
    if (nodes.length && session.eventAt(nodes[0]!)?.type === 'system/message') nodes.shift()
    const message = createBridgeUserMessage([{ type: 'text', text:
      `MANAGED VOICE SHADOW INSTRUCTIONS\nSource: config/shadow_agent/instructions.md\n\n${GENERATED_SHADOW_PROMPT}\n\n上下文已重置。仅根据本代次后续同步的语音上下文处理请求；旧完整记录作为历史证据保留。`,
    }], body.request_id)
    session.append('user/message', { ...message, source: { kind: 'plugin:voice-terminal-shadow-bridge', voice_session_boundary: boundary } },
      nodes.length ? { surfaceOp: { op: 'replace', startSeq: nodes[0]!, endSeq: nodes.at(-1)! }, sourceEventSeqs: nodes }
        : { surfaceOp: 'append' })
    if (!await ctx.sessions.flush(session)) throw new Error('context reset persistence failed（上下文重置落盘失败）')
    adoptBoundary(binding, boundary)
  })
  if (unavailableDuringReset) return { result: 'not_found', reason: unavailableDuringReset }
  await binding.contextPort?.opened(true)
  binding.state = 'active'
  return { result: 'accepted', dsh_session_id: binding.dshSessionId, record_start: binding.archiveStart ?? 0 }
}
