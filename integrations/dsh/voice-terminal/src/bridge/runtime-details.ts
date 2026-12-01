/** Runtime details（运行详情）：当前 Voice 根代理及所属子代理的输出和权限。 */
import type { Agent } from '@deepseek-ai/dsh-agent'
import type { SessionId } from '@deepseek-ai/dsh-session'
import type { JobId, JobEvent, JobView } from '@deepseek-ai/dsh-jobs'
import type { Context } from '../shared/services.js'
import type { Binding } from './contracts.js'
import { record } from '../shared/json-record.js'
import { redactSensitive } from '../shared/protocol.js'
import { LeadingSignatureFilter } from '../shared/signature-filter.js'
import { queueActivityCallback, sendRuntimeActivity } from './events.js'
import { hasPendingWork } from './tool-jobs.js'
import type { NativeApprovalTools } from './native-approval-tools.js'
import { isPrivateResearchAgent } from '../shared/voice-session-context.js'

/** ownedBinding（运行归属）：逐层验证实时所有权，排除其他独立会话和会话分叉。 */
export function ownedBinding(ctx: Context, bindings: Map<string, Binding>, agent: Agent): Binding | undefined {
  if (!ctx.agents.list().includes(agent)) return undefined
  if (isPrivateResearchAgent(agent)) return undefined
  const direct = bindings.get(String(agent.id))
  if (direct?.state === 'active' && direct.handle?.agent === agent) return direct
  try {
    const root = ctx.subagents.rootOf(agent)
    if (isPrivateResearchAgent(root)) return undefined
    const binding = bindings.get(String(root.id))
    return binding?.state === 'active' && binding.handle?.agent === root ? binding : undefined
  } catch { return undefined }

}

/** hasRunningOwnedWork（所属后台工作仍活跃）：静默交接等待子代理与命令作业结算。 */
export function hasRunningOwnedWork(ctx: Context, bindings: Map<string, Binding>, binding: Binding): boolean {
  const owners = new Set<SessionId>([binding.handle!.agent.session.id])
  for (const agent of ctx.agents.list?.() ?? []) {
    if (ownedBinding(ctx, bindings, agent) !== binding) continue
    owners.add(agent.id)
    if (agent.status === 'running') return true
  }
  const jobs = ctx.get('jobs')
  return [...owners].some(owner => jobs?.list(owner).some(job => job.owner === owner
    && (job.status === 'running' || job.status === 'stopping')))
}

function display(value: unknown): string {
  return redactSensitive(typeof value === 'string' ? value : JSON.stringify(value ?? {}, null, 2)).slice(-12000)
}

export function registerExtendedActivity(ctx: Context, bindings: Map<string, Binding>, nativeTools?: NativeApprovalTools): void {
  ctx.on('session/event', (session, event) => {
    const agent = ctx.agents.list().find(value => value.session === session)
    const binding = agent && ownedBinding(ctx, bindings, agent)
    if (!binding || !agent || binding.handle?.agent === agent) return
    const data = record(event.data)
    const message = record(data.message)
    const first = record(Array.isArray(message.content) ? message.content[0] : undefined)
    const callId = String(data.callId ?? first.toolCallId ?? record(message.source).callId ?? '')
    const key = `${agent.id}:${callId}`
    if (event.type === 'tool/call') {
      if (!binding.activationId) return
      const name = display(data.name ?? '子代理工具').slice(0, 160)
      binding.pendingTools.set(key, name)
      binding.toolArguments ??= new Map()
      binding.toolArguments.set(key, display(data.arguments))
      if (binding.toolArguments.size > 96) binding.toolArguments.delete(binding.toolArguments.keys().next().value!)
      binding.pendingToolActivations.set(key, binding.activationId)
      sendRuntimeActivity(binding, binding.activationId, { stream: 'tool', phase: 'started', item_id: `child-${key}`.slice(0, 160), tool_name: `子代理 · ${name}`.slice(0, 160), tool_status: 'running', text: display(data.arguments) })
    } else if (event.type === 'tool/result') {
      if (binding.toolJobs?.published(agent, callId)) return
      const activationId = binding.pendingToolActivations.get(key)
      if (!activationId) return
      const failed = Boolean(data.error) || message.isError === true || first.isError === true
      sendRuntimeActivity(binding, activationId, { stream: 'tool', phase: failed ? 'failed' : 'completed', item_id: `child-${key}`.slice(0, 160), tool_name: `子代理 · ${binding.pendingTools.get(key) ?? '工具'}`.slice(0, 160), tool_status: failed ? 'failed' : 'completed', text: display(`参数：\n${binding.toolArguments?.get(key) ?? ''}\n\n结果：\n${display(message.content ?? data)}`) })
      binding.pendingTools.delete(key)
      binding.pendingToolActivations.delete(key)
      binding.toolArguments?.delete(key)
    }
  })

  // StreamState（流状态）：各代理独立校验修订、尝试和激活，拒收迟到帧。
  type StreamItem = { stream: 'thinking' | 'output'; filter?: LeadingSignatureFilter; visible: boolean }
  type StreamState = { revision: number; attemptId: string; activationId: string; items: Map<string, StreamItem> }
  const streams = new WeakMap<Agent, StreamState>()
  const finishStream = (agent: Agent, binding: Binding) => {
    const state = streams.get(agent)
    if (!state) return
    for (const [itemId, item] of state.items) {
      if (item.stream === 'thinking') {
        const trailing = display(item.filter?.finish() ?? '')
        if (trailing) {
          item.visible = true
          for (let offset = 0; offset < trailing.length; offset += 1800) {
            sendRuntimeActivity(binding, state.activationId, { stream: 'thinking', phase: 'delta', item_id: itemId, delta: trailing.slice(offset, offset + 1800) })
          }
        }
        if (item.visible) sendRuntimeActivity(binding, state.activationId, { stream: 'thinking', phase: 'completed', item_id: itemId })
      } else {
        sendRuntimeActivity(binding, state.activationId, { stream: 'output', phase: 'completed', item_id: itemId, tool_name: binding.handle?.agent === agent ? 'DSH 回复' : '子代理回复', tool_status: 'completed' })
      }
    }
    state.items.clear()
    state.attemptId = ''
  }
  ctx.on('agent/assistant-stream', ({ agent, frame }) => {
    const binding = ownedBinding(ctx, bindings, agent)
    if (!binding) return
    const previous = streams.get(agent)
    if (!Number.isSafeInteger(frame.revision) || frame.revision <= (previous?.revision ?? 0)) return
    if (previous) previous.revision = frame.revision
    if (frame.type === 'start') {
      finishStream(agent, binding)
      if (binding.activationId) streams.set(agent, { revision: frame.revision, attemptId: String(frame.attemptId), activationId: binding.activationId, items: new Map() })
      return
    }
    if (!previous || previous.attemptId !== String(frame.attemptId)
      || (binding.activationId ?? binding.terminalActivationId) !== previous.activationId) return
    if (frame.type === 'end') { finishStream(agent, binding); return }
    if (frame.type !== 'chunk') return
    const chunk = frame.chunk
    if (chunk.type !== 'text-delta' && chunk.type !== 'reasoning-delta') return
    const child = binding.handle?.agent !== agent
    if (!child && chunk.type === 'reasoning-delta') return
    const itemId = `${chunk.type === 'reasoning-delta' ? 'child-thinking' : 'message'}-${agent.id}-${frame.attemptId}-${chunk.index}`.slice(0, 160)
    let item = previous.items.get(itemId)
    if (!item) {
      item = { stream: chunk.type === 'reasoning-delta' ? 'thinking' : 'output', visible: false }
      if (chunk.type === 'reasoning-delta') item.filter = new LeadingSignatureFilter()
      previous.items.set(itemId, item)
    }
    const rawText = typeof chunk.text === 'string' ? chunk.text : JSON.stringify(chunk.text ?? {})
    const text = chunk.type === 'reasoning-delta'
      ? display(item.filter?.push(rawText) ?? '')
      : display(rawText)
    if (text) item.visible = true
    for (let offset = 0; offset < text.length; offset += 1800) {
      if (chunk.type === 'reasoning-delta') sendRuntimeActivity(binding, previous.activationId, { stream: 'thinking', phase: 'delta', item_id: itemId, delta: text.slice(offset, offset + 1800) })
      else sendRuntimeActivity(binding, previous.activationId, { stream: 'output', phase: 'delta', item_id: itemId, tool_name: child ? '子代理回复' : 'DSH 回复', tool_status: 'running', delta: text.slice(offset, offset + 1800) })
    }
  })
  ctx.on('agent/status', ({ agent, status }) => {
    const binding = ownedBinding(ctx, bindings, agent)
    if (binding && status === 'idle') finishStream(agent, binding)
  })

  ctx.on('approval/request', (request, next) => {
    const resumed = nativeTools?.decideNative(request.agent, String(request.callId ?? ''), request.toolName, request.reason)
    if (resumed) return Promise.resolve(resumed)
    const binding = ownedBinding(ctx, bindings, request.agent)
    if (!binding) return next()
    // DSH 的 danger-full-access 覆盖所有原生权限请求，不改变会话模式；受限模式只允许已登记的审批作业恢复。
    const policy = ctx.get('sandboxPolicy')?.resolve({ session: request.agent.session })
    const mode = policy?.mode
    return Promise.resolve(mode === 'danger-full-access' ? 'allowed-once' : 'unavailable')
  }, { prepend: true })

  const offsets = new Map<JobId, number>() // offsets（作业输出游标）：独立于模型消费游标。
  const owners = new Map<JobId, { binding: Binding; activationId: string; job: JobView }>()
  const receiveJob = (event: JobEvent) => {
    const job = event.type === 'output' ? undefined : event.job
    const id = event.type === 'output' ? event.id : event.job.id
    // 首次注册固定归属；进度和结束事件不得把旧作业重新绑定到新的运行。
    if (event.type === 'registered' && job?.owner && !owners.has(id)) {
      const agent = ctx.agents.list().find(value => value.id === job.owner)
      const binding = agent && ownedBinding(ctx, bindings, agent)
      if (binding?.activationId) owners.set(id, { binding, activationId: binding.activationId, job })
    }
    const owned = owners.get(id)
    if (!owned || owned.binding.state !== 'active' || (owned.binding.activationId ?? owned.binding.terminalActivationId) !== owned.activationId) {
      owned?.binding.nativeJobs?.delete(id)
      owners.delete(id)
      offsets.delete(id)
      return
    }
    if (event.type === 'registered' && owned.job.kind !== 'voice-tool' && owned.job.kind !== 'voice-approval') {
      const owner = owned.job.owner
      const active = owned.binding.nativeJobs ??= new Map()
      active.set(id, () => {
        void ctx.jobs.wait(id, 2_147_483_647, owner).catch(() => undefined)
        ctx.jobs.kill(id, owner, 'voice activation ended')
      })
    }
    if (event.type === 'settled' || event.type === 'removed') owned.binding.nativeJobs?.delete(id)
    if (job) owned.job = job
    const current = owned.job
    if (current.kind === 'voice-tool') {
      if (event.type === 'settled' || event.type === 'removed') {
        owners.delete(id)
        const agent = current.owner && ctx.agents.get(current.owner)
        const row = agent && owned.binding.toolJobs?.lookup(id, agent)
        if (row?.result && agent) {
          const root = agent === owned.binding.handle?.agent
          const key = root ? String(row.exec.callId) : `${agent.id}:${row.exec.callId}`
          const failed = row.result.isError || current.status !== 'completed'
          sendRuntimeActivity(owned.binding, owned.activationId, {
            stream: 'tool', phase: failed ? 'failed' : 'completed', tool_status: failed ? 'failed' : 'completed',
            item_id: (root ? `tool-${key}` : `child-${key}`).slice(0, 160), tool_name: display(row.exec.name),
            text: display({ arguments: row.exec.arguments, result: row.result.content }),
          })
          owned.binding.pendingTools.delete(key)
          owned.binding.pendingToolActivations.delete(key)
          owned.binding.toolArguments?.delete(key)
          if (root && owned.binding.terminalActivationId === owned.activationId && !hasPendingWork(owned.binding) && agent.status === 'idle') {
            void queueActivityCallback(owned.binding, owned.activationId, { state: 'idle', trace_revision: owned.binding.traceRevision })
          }
        }
      }
      return
    }
    const itemId = `job-${id}`.slice(0, 160)
    const toolName = display(current.label).slice(0, 160)
    if (event.type === 'registered') sendRuntimeActivity(owned.binding, owned.activationId, { stream: 'output', phase: 'started', item_id: itemId, tool_name: toolName, tool_status: 'running', text: `${display(current.label)}\n` })
    try {
      const output = ctx.jobs.readAt(id, offsets.get(id) ?? 0, current.owner)
      offsets.set(id, output.next)
      const text = `${output.lossy ? '\n[较早输出已截断]\n' : ''}${output.chunks.map(chunk => `${chunk.channel === 'stderr' ? '[错误输出] ' : ''}${chunk.gapBefore ? '[输出中断]\n' : ''}${chunk.text}`).join('')}`
      const safe = display(text)
      for (let offset = 0; offset < safe.length; offset += 1800) sendRuntimeActivity(owned.binding, owned.activationId, { stream: 'output', phase: 'delta', item_id: itemId, tool_name: toolName, tool_status: 'running', delta: safe.slice(offset, offset + 1800) })
    } catch { /* 作业已回收或所有权失效；不再读取输出。 */ }
    if (event.type === 'progress' || event.type === 'stopping' || current.detail) {
      const detail = display(current.detail ?? current.progress ?? '正在停止')
      sendRuntimeActivity(owned.binding, owned.activationId, { stream: 'output', phase: 'delta', item_id: itemId, tool_name: toolName, tool_status: 'running', delta: `\n${detail}\n`.slice(-2000) })
    }
    if (event.type === 'settled' || event.type === 'removed') {
      const failed = current.status === 'failed' || current.status === 'killed'
      sendRuntimeActivity(owned.binding, owned.activationId, { stream: 'output', phase: failed ? 'failed' : 'completed', item_id: itemId, tool_name: toolName, tool_status: failed ? 'failed' : 'completed' })
      owners.delete(id); offsets.delete(id)
    }
  }
  ctx.effect(() => {
    const dispose = ctx.jobs.events.subscribe({ owners: 'all' }, receiveJob)
    return () => { dispose(); owners.clear(); offsets.clear(); for (const binding of bindings.values()) for (const pending of binding.pendingApprovals?.values() ?? []) pending.settle('cancelled') }
  })
}
