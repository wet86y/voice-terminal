import { record } from '../shared/json-record.js'
import { syncMiniMax, MINIMAX_BOOTSTRAP_VERSION } from './minimax.js'
import { SessionId } from '@deepseek-ai/dsh-session'
import { restoreVoiceContextFrames } from './image-history.js'
import type { AgentHandle } from '@deepseek-ai/dsh-agent'
import type { Context } from '../shared/services.js'
import { bindingAttachment, bindingCallback } from './callbacks.js'
/** HTTP component（本机接口组件）：现有 Bridge 2.0 路由与会话操作。 */
import type { IncomingMessage, ServerResponse } from 'node:http'
import { BRIDGE_PROTOCOL_VERSION, json, result, authorized, readBody, digest, assertEnvelope } from '../shared/protocol.js'
import type { Json } from '../shared/protocol.js'
import { GENERATED_SHADOW_PROMPT } from '../shared/generated-prompt.js'
import { BUNDLE_VERSION } from '../shared/version.js'
import { CallbackScope } from '../shared/callback.js'
import { BRIDGE_NAME as name, MAX_OBSERVER_RECORDS } from '../shared/identity.js'
import { createAttachedVoiceSession } from './settings.js'
import { installRootTools } from './tools.js'
import { installMaterialReader } from './material-reader.js'
import { createUserMessage, createBridgeUserMessage } from './messages.js'
import { enqueueAuthoritativeContext, holdAuthoritativeContext, releaseHeldContext, enqueueDeferredActivation, armRuntimeReminder, stopRuntimeReminder, discardResumedAuthoritativeContext } from './context.js'
import { exportSessionPage, readSessionTelemetry } from './observer.js'
import type { Binding, Config, RetiredBinding } from './contracts.js'
import { stopRuntimeActivity } from './events.js'
import { prepareContextImages, installImageCapabilityGuard } from './images.js'
import { sessionUnavailable, releaseVoiceBinding, resetSessionContext, sessionBoundary, reopenVoiceRuntime } from './session-lifecycle.js'
import { registerVoiceScope } from '../shared/voice-scope.js'
import VoiceCompaction, { compactBoundSessions } from '../shared/compaction.js'
import { hasRunningOwnedWork } from './runtime-details.js'
import { ApprovalJobs } from './approval-jobs.js'
import { authorizationCategory } from '../shared/execution.js'
import type { NativeApprovalTools } from './native-approval-tools.js'
import type { VoiceObservationRuntime } from './observation-runtime.js'

export function createBridgeRoute(ctx: Context, config: Config, bindings: Map<string, Binding>, settingsReady: ReturnType<typeof import('./settings.js').initializeVoiceTerminalSettings>, startupError: () => unknown, retiredBindings = new Map<string, RetiredBinding>(), nativeTools?: NativeApprovalTools, observations?: VoiceObservationRuntime) {
  // 只读结果随查询重新读取；导出分页仍由 export_id（导出编号）冻结的单份快照保证。
  const reads = new Set(['session.state', 'session.context', 'session.export', 'observer.snapshot', 'observer.update'])
  const inFlight = new Map<string, { digest: string; done: Promise<Json | undefined> }>() // inFlight（执行中写请求）：成功和失败均合并，避免未知结果被并发重做。
  return {
    kind: 'prefix' as const,
    path: config.routePrefix,
    async handler(req: IncomingMessage, res: ServerResponse) {
      if (!authorized(req)) { json(res, 401, result('unauthorized')); return }
      const path = new URL(req.url ?? '/', 'http://127.0.0.1').pathname.slice(config.routePrefix.length).replace(/^\//, '')
      if (req.method === 'GET' && path === 'health') {
        json(res, 200, { protocol_version: BRIDGE_PROTOCOL_VERSION, status: 'ok', bundle_version: BUNDLE_VERSION,
          capabilities: ['persistent_session_context'] }); return
      }
      if (req.method !== 'POST') { json(res, 404, result('not_found')); return }
      let releaseContext: (() => void) | undefined
      let releaseRequest: ((failure: Json | undefined) => void) | undefined
      let requestFailure: Json | undefined
      try {
        const body = await readBody(req, config.maxBodyBytes)
        if (path === 'host.minimax.sync') {
          if (Object.keys(body).some(key => !['api_key', 'initialize'].includes(key))
            || typeof body.api_key !== 'string' || !body.api_key.trim() || body.api_key.length > 4096
            || typeof body.initialize !== 'boolean') { json(res, 422, result('conflict')); return }
          try {
            await syncMiniMax(ctx, body.api_key, body.initialize)
            json(res, 200, result('accepted', { bootstrap_version: MINIMAX_BOOTSTRAP_VERSION }))
          } catch {
            // 凭据或供应方配置错误可能携带秘密，不返回原始异常。
            json(res, 503, result('conflict', { message: 'MiniMax 同步待重试' }))
          }
          return
        }
        if (path === 'host.observation.retire') {
          if (Object.keys(body).some(key => !['cycle_id'].includes(key)) || typeof body.cycle_id !== 'string'
            || !body.cycle_id || body.cycle_id.length > 128) { json(res, 422, result('conflict')); return }
          observations?.retire(body.cycle_id)
          json(res, 200, result('accepted')); return
        }
        assertEnvelope(body)
        const controls = path.startsWith('context.') || ['wake', 'session.cancel', 'session.retire', 'session.open', 'session.resume'].includes(path)
        if (controls && (!Number.isSafeInteger(body.control_generation) || Number(body.control_generation) < 0)) {
          json(res, 422, result('conflict')); return
        }
        const readOnly = reads.has(path)
        const bodyDigest = digest({ path, body })
        if (!readOnly) {
          const key = JSON.stringify(path === 'session.open' || path === 'session.resume'
            ? ['open', body.dsh_session_id] : path === 'session.retire'
              ? ['retire', body.dsh_session_id] : ['request', body.dsh_session_id, body.request_id])
          for (;;) {
            const pending = inFlight.get(key)
            if (pending) {
              if (pending.digest !== bodyDigest) { json(res, 409, result('conflict')); return }
              const failure = await pending.done
              if (failure !== undefined) { json(res, 400, failure); return }
              continue
            }
            let complete!: (failure: Json | undefined) => void
            inFlight.set(key, { digest: bodyDigest, done: new Promise<Json | undefined>(resolve => { complete = resolve }) })
            releaseRequest = failure => { inFlight.delete(key); complete(failure) }
            break
          }
        }
        const retired = retiredBindings.get(body.dsh_session_id)
        if (retired) {
          if (retired.voiceSessionId !== body.voice_session_id) { json(res, 404, result('not_found')); return }
          if (path === 'session.open' || path === 'session.resume') { json(res, 409, result('conflict')); return }
          if (path === 'session.retire' && retired.epoch === body.epoch) {
            const conflict = retired.requestId === body.request_id && retired.digest !== bodyDigest
            json(res, 200, result(conflict ? 'conflict' : 'duplicate')); return
          }
          json(res, 409, result('stale')); return
        }
        const existing = bindings.get(body.dsh_session_id)
        const archiveRead = body.archive_only === true && ['session.state', 'session.resume'].includes(path)
        if (path !== 'session.open' && !['session.export', 'session.cancel', 'session.retire'].includes(path)) {
          const unavailable = await sessionUnavailable(ctx, body.dsh_session_id)
          if (unavailable && (!archiveRead || unavailable === 'session_missing')) {
            if (existing) {
              await releaseVoiceBinding(existing)
              bindings.delete(body.dsh_session_id)
            }
            json(res, 404, result('not_found', { reason: unavailable })); return
          }
        }
        if (path === 'session.reset' && existing) {
          // 重置回执从完整历史投影恢复，跨进程重试仍用原请求和旧身份确认同一边界。
          const previous = existing.contextOperation ?? Promise.resolve()
          existing.contextOperation = new Promise<void>(resolve => { releaseContext = resolve })
          await previous
          let reset: Record<string, Json>
          try {
            reset = await resetSessionContext(ctx, existing, body, bodyDigest)
          } catch (error) {
            const unavailable = await sessionUnavailable(ctx, body.dsh_session_id)
            if (!unavailable) throw error
            reset = { result: 'not_found', reason: unavailable }
          }
          if (reset.result === 'not_found') {
            await releaseVoiceBinding(existing)
            bindings.delete(body.dsh_session_id)
            json(res, 404, result('not_found', reset)); return
          }
          json(res, 200, result(reset.result === 'duplicate' ? 'duplicate' : 'accepted', reset)); return
        }
        const prior = existing?.requests.get(body.request_id)
        if (prior) {
          if (prior.digest !== bodyDigest) { json(res, 200, result('conflict')); return }
          if (prior.flushPending) {
            if (!await ctx.sessions.flush(existing!.handle!.agent.session)) throw new Error('DSH session persistence did not confirm task delivery')
            prior.flushPending = false
          }
          json(res, 200, result('duplicate', { original: prior.response })); return
        }
        if (path === 'session.open' || path === 'session.resume') {
          if (existing) { json(res, 409, result('conflict')); return }
          const requestedReminderMs = Number(body.runtime_reminder_interval_ms)
          // Runtime reminder interval（运行提醒间隔）: 0 or less = disabled (no periodic advisory; the
          // managed one-time system prompt carries the only time-budget guidance), > 0 = advisory
          // every N ms. A missing or non-integral value keeps the disabled default.
          const reminderIntervalMs = Number.isSafeInteger(requestedReminderMs) && requestedReminderMs > 0
            ? requestedReminderMs : 0
          const binding: Binding = { voiceSessionId: body.voice_session_id, dshSessionId: body.dsh_session_id, epoch: body.epoch, controlGeneration: Number(body.control_generation), revision: 0, state: 'active', protocolRecoveryAttempted: false, protocolRecoveryPending: false, handle: undefined, requests: new Map(), records: [], traceRevision: 0, agentState: 'idle', committedSteps: 0, pendingTools: new Map(), pendingToolActivations: new Map(), actionSeq: 0, actionQueue: Promise.resolve(), assistantStreamRevision: 0, pendingThinkingDelta: '', queuedMessages: new Map(), reminderIntervalMs, nextReminderMs: reminderIntervalMs, queuedRevision: 0, claimedRevision: 0 }
          binding.voiceApprovalBatches = body.voice_approval_batches === true
          // 连接阶段准备的快照随既有上下文交付，不进入语音关键路径做探测。
          const preset = await ctx.agentPresets.resolve('shadow-agent')
          const modelSelection = ctx.agentDefaultModel.currentSelection()
          const setup = async (agentCtx: Context) => {
            await ctx.agentPresets.mount(agentCtx, preset.id)
            const compaction = ctx.agentPresets.serviceFor({ ctx: agentCtx }, 'compaction')
            if (compaction instanceof VoiceCompaction) binding.compaction = compaction.settings
            else delete binding.compaction
            installRootTools(agentCtx, binding)
            const approvalJobs = binding.approvalJobs ??= new ApprovalJobs(ctx, binding)
            approvalJobs.installResultTool(agentCtx)
            const readMaterials = ctx.deviceControl.installAgentTools(agentCtx, binding,
              (callbackPath, payload, signal) => bindingCallback(binding, callbackPath, payload, signal),
              (callbackPath, payload, consume, signal) => bindingAttachment(binding, callbackPath, payload, consume, signal),
              approvalJobs.submit)
            installMaterialReader(agentCtx, binding, readMaterials)
            installImageCapabilityGuard(agentCtx, binding)
            if (nativeTools) agentCtx.on('agent/created', ({ agent }) => {
              if (agent.id === binding.dshSessionId) nativeTools.install(agent, binding)
              return undefined
            })
          }
          let handle: AgentHandle
          if (path === 'session.resume') {
            // A resumed voice session keeps its persisted Session settings; plugin defaults
            // are resolved only for a newly opened session.
            try {
              handle = await ctx.agents.resume({ resumeSessionId: SessionId(body.dsh_session_id), agentOptions: observations?.selection(modelSelection) ?? modelSelection, setup })
            } catch (error) {
              // 首次检查后发生手动删除时仍只依据权威盘点分类；损坏、权限及占用错误继续上报。
              const unavailable = await sessionUnavailable(ctx, body.dsh_session_id)
              if (unavailable) { json(res, 404, result('not_found', { reason: unavailable })); return }
              throw error
            }
          } else {
            try {
              const initialized = await settingsReady
              const opened = await createAttachedVoiceSession({
                ctx,
                settings: initialized.settings,
                sessionId: body.dsh_session_id,
                presetId: preset.id,
                globalSelection: modelSelection,
                ...observations === undefined ? {} : { mapModelSelection: selection => observations.selection(selection) },
                setup,
              })
              handle = opened.handle
            } catch (error) {
              const message = String(error instanceof Error ? error.message : error).slice(0, 240)
              console.error('[voice-shadow-bridge] voice session startup failed', {
                session_id: body.dsh_session_id,
                startup_error: startupError() === undefined ? undefined : String(startupError()),
                error: message,
              })
              json(res, 503, result('conflict', { message: `voice session startup failed: ${message}` }))
              return
            }
          }
          binding.handle = handle
          binding.execution?.update(body.execution_snapshot)
          binding.authorization?.update(body.authorization_window, body.authorization_sequence, record(body.execution_snapshot).core_session_id)
          binding.reopenHandle = () => ctx.agents.resume({ resumeSessionId: SessionId(binding.dshSessionId),
            agentOptions: binding.handle!.agent.options, setup })
          binding.restoreContextFrames = () => restoreVoiceContextFrames(ctx, binding)
          binding.attachments = ctx.get('attachments')
          binding.callbacks = new CallbackScope()
          binding.runtimePrepared = body.archive_only === true
          const boundary = sessionBoundary(ctx, binding)
          if (boundary) {
            if (body.archive_only !== true && (boundary.voice_session_id !== body.voice_session_id || boundary.epoch !== body.epoch)) {
              json(res, 409, result('stale')); return
            }
            binding.archiveStart = boundary.record_start
          }
          // archive_only（仅恢复归档）：不注入提示或启动推理，保留原始持久记录。
          if (path === 'session.resume' && body.archive_only !== true) discardResumedAuthoritativeContext(binding)
          bindings.set(binding.dshSessionId, binding)
          registerVoiceScope(handle.agent, binding)
          const contexts = ctx.voiceSessionContexts
          if (contexts) {
            binding.contextPort = {
              async opened(strict = false) {
                // 使用根会话持久工作目录；设置变更不能把旧根的研究资料改挂到另一个工作区。
                const cwd = binding.handle!.agent.session.header.cwd
                const workspace = cwd ? await ctx.workspaceRegistry.resolveByPath(cwd) : undefined
                if (!workspace) {
                  if (strict) throw new Error('根会话工作区不可用，无法确认所有代理上下文重置。')
                  console.error('[voice-session-context] 根会话缺少已登记工作区，研究分支未开启。'); return
                }
                const workspaceId = String(workspace.id)
                await contexts.open({ root: binding.handle!.agent, rootId: binding.dshSessionId,
                  registerResearchCards: tool => {
                    binding.researchCards = tool
                    return () => { if (binding.researchCards === tool) delete binding.researchCards }
                  },
                  voiceSessionId: binding.voiceSessionId, epoch: binding.epoch, workspaceId, cwd: workspace.path,
                  captureResearchFiles: async (paths, exec) => binding.routedExecution?.captureResearchFiles(paths, exec),
                  ...(binding.compaction ? { compaction: binding.compaction } : {}) }, strict)
              },
              closing: reason => contexts.close(binding.dshSessionId, reason),
            }
          }
          const voiceLabel = binding.voiceSessionId.replace(/^conversation[-_]/, '').slice(0, 8)
          ctx.sessionTitle.rename(handle.agent.session, `Voice Shadow · ${voiceLabel} · epoch ${binding.epoch}`)
          if (body.archive_only !== true) {
            const activate = async () => {
              await binding.contextPort?.opened()
              handle.agent.inject(createBridgeUserMessage([
                { type: 'text', text: `MANAGED VOICE SHADOW INSTRUCTIONS\nSource: config/shadow_agent/instructions.md\n\n${GENERATED_SHADOW_PROMPT}` },
              ]))
            }
            if (path === 'session.resume' && body.compact_only === true) {
              // 压缩可恢复持久根记录。监控及输入只在下一次正式业务使用时启用。
              let starting: Promise<void> | undefined
              binding.resumeForInput = () => starting ??= activate().then(() => { delete binding.resumeForInput },
                error => { starting = undefined; throw error })
            } else await activate()
          }
          const response = result('accepted', { dsh_session_id: binding.dshSessionId })
          binding.requests.set(body.request_id, { digest: bodyDigest, response })
          json(res, 200, response); return
        }
        if (!existing || existing.voiceSessionId !== body.voice_session_id) { json(res, 404, result('not_found')); return }
        // 没有退役回执的 retired（已停止准入）绑定仍可能正在或等待重试收尾，不能提前确认完成。
        if (existing.epoch !== body.epoch || existing.state !== 'active' && path !== 'session.retire'
          && !(path === 'session.cancel' && body.release_runtime === true)
          && !(path === 'session.state' && body.archive_only === true)) { json(res, 409, result('stale')); return }
        if (controls) {
          if (Number(body.control_generation) < (existing.controlGeneration ?? 0)) { json(res, 409, result('stale')); return }
          existing.controlGeneration = Number(body.control_generation)
        }
        existing.execution?.update(body.execution_snapshot)
        existing.authorization?.update(body.authorization_window, body.authorization_sequence, record(body.execution_snapshot).core_session_id)
        if (path.startsWith('context.') || path === 'wake') {
          const previous = existing.contextOperation ?? Promise.resolve()
          existing.contextOperation = new Promise<void>(resolve => { releaseContext = resolve })
          await previous
          const replay = existing.requests.get(body.request_id)
          if (replay) { json(res, 200, replay.digest === bodyDigest ? result('duplicate', { original: replay.response }) : result('conflict')); return }
          if (record(existing).state === 'retired' || existing.epoch !== body.epoch || Number(body.control_generation) !== existing.controlGeneration) { json(res, 409, result('stale')); return }
        }
        if (existing.resumeForInput && ['wake', 'task.deliver', 'context.snapshot', 'context.update'].includes(path)) {
          await existing.resumeForInput()
        }
        let response: Json
        if (path === 'approval.decide') {
          const id = String(body.approval_id ?? '')
          const pending = existing.pendingApprovals?.get(id)
          const previous = existing.approvalReceipts?.get(id)
          const continuous = body.decision === 'allowed-until-silence'
          const decision = continuous ? 'allowed-once' : body.decision
          if (decision !== 'allowed-once' && decision !== 'rejected') response = result('conflict')
          else if (body.activation_id !== existing.activationId || !existing.activationId) response = result('stale')
          else if (previous?.activationId === existing.activationId) {
            response = result(previous.outcome === decision ? 'duplicate' : 'stale')
          } else if (pending?.activationId === existing.activationId) {
            if (continuous && (!pending.category || !pending.deviceId)) response = result('conflict')
            else {
              const token = continuous ? existing.authorization!.grant(pending.deviceId!, pending.category!) : undefined
              if (continuous && token === undefined) { json(res, 409, result('stale')); return }
              const accepted = pending.settle(decision, token)
              if (continuous && accepted) for (const row of existing.pendingApprovals?.values() ?? []) {
                if (row.deviceId === pending.deviceId && row.category === pending.category) row.settle('allowed-once', token)
              }
              response = result(accepted ? 'accepted' : 'stale', { authorization_leases: existing.authorization!.snapshot() })
            }
          }
          else response = result('stale')
        } else if (path === 'approval.revoke') {
          const category = authorizationCategory(body.category)
          if (body.category !== undefined && !category || body.device_id !== undefined && typeof body.device_id !== 'string') response = result('conflict')
          else {
            existing.authorization?.revoke(typeof body.device_id === 'string' ? body.device_id : undefined, category)
            response = result('accepted', { authorization_leases: existing.authorization?.snapshot() ?? [] })
          }
        } else if (path === 'approval.window') {
          response = result('accepted', { authorization_leases: existing.authorization?.snapshot() ?? [] })
        } else if (path === 'approval.policy') {
          // 保留原审批策略修订入口；分类租约只在服务端准入处生效。
          const policy = String(body.policy ?? '')
          const approval = ctx.get('approval')
          if (policy !== 'ask' && policy !== 'never') response = result('conflict')
          else if (body.activation_id !== existing.activationId) response = result('stale')
          else if (!approval || !existing.handle?.agent) response = result('conflict', { message: 'approval service unavailable' })
          else {
            approval.setPolicy(existing.handle.agent, policy)
            response = result('accepted')
          }
        } else if (path === 'context.snapshot' || path === 'context.update') {
          const revision = Number(body.context_revision)
          const isSnapshot = path.endsWith('snapshot')
          const contextDigest = digest({ revision, from_revision: body.from_revision, frames: body.frames })
          if (!Number.isSafeInteger(revision) || revision < 0) response = result('conflict')
          else if (!isSnapshot && Number(body.from_revision) !== existing.revision) response = result('resync_required')
          else if (!isSnapshot && revision <= Number(body.from_revision)) response = result('conflict')
          else if (revision < existing.revision) response = result('stale')
          else if (revision === existing.revision && existing.contextDigest === contextDigest) {
              console.info('[voice-shadow-bridge] context merge', {
                action: 'duplicate', context_revision: revision,
                frame_count: Array.isArray(body.frames) ? body.frames.length : 0,
              })
              response = result('duplicate')
          }
          else if (!isSnapshot && revision === existing.revision) response = result('conflict')
          else {
            await prepareContextImages(existing, (Array.isArray(body.frames) ? body.frames : []) as Json[])
            if (record(existing).state === 'retired' || existing.epoch !== body.epoch || Number(body.control_generation) !== existing.controlGeneration) { json(res, 409, result('stale')); return }
            if (body.guidance_delivery === 'hold') holdAuthoritativeContext(existing, body, isSnapshot ? 'snapshot' : 'delta')
            else {
              if (!existing.heldContext) existing.gateObserved = false
              enqueueAuthoritativeContext(existing, body, isSnapshot ? 'snapshot' : 'delta')
            }
            existing.revision = revision
            existing.contextDigest = contextDigest
            existing.traceRevision += 1
            existing.records.push({
              trace_revision: existing.traceRevision,
              type: 'voice/context',
              data: { source: 'Voice Terminal', epoch: existing.epoch, revision, update: isSnapshot ? 'snapshot' : 'delta' },
            })
            response = result('accepted', { context_revision: revision })
          }
        } else if (path === 'context.guidance') {
          const revision = Number(body.context_revision)
          const timing = String(body.timing ?? '')
          if (!existing.activationId || body.activation_id !== existing.activationId
              || !Number.isSafeInteger(revision) || revision > existing.revision
              || !['inject_now', 'defer_once'].includes(timing)
              || !existing.heldContext || existing.heldContext.fromRevision >= revision
              || existing.heldContext.revision < revision) response = result('conflict')
          else if (timing === 'defer_once') {
            existing.deferredRevision = revision
            console.info('[voice-shadow-bridge] context gate', {
              action: 'deferred', activation_id: existing.activationId,
              from_revision: existing.heldContext.fromRevision, context_revision: revision,
            })
            response = result('accepted', { queued_revision: existing.queuedRevision ?? 0, deferred_revision: revision })
          } else {
            const action = releaseHeldContext(existing, revision)
            response = result('accepted', { queued_revision: existing.queuedRevision ?? 0, merge_action: action })
          }
        } else if (path === 'wake') {
          const revision = Number(body.context_revision)
          if (revision !== existing.revision) response = revision < existing.revision ? result('stale') : result('resync_required')
          else {
            existing.runtimePrepared = false
            existing.activationId = String(body.activation_id ?? '')
            existing.execution?.view(existing.handle!.agent, existing.activationId)
            existing.activationOrigin = 'voice'
            existing.actionSeq = 0
            existing.terminalActivationId = undefined
            existing.pendingTools.clear()
            existing.pendingToolActivations.clear()
            stopRuntimeActivity(existing)
            existing.protocolRecoveryAttempted = false
            existing.protocolRecoveryPending = false
            existing.traceRevision += 1
            existing.records.push({ trace_revision: existing.traceRevision, type: 'voice/activation', data: { activation_id: existing.activationId } })
            if (existing.records.length > MAX_OBSERVER_RECORDS) existing.records.splice(0, existing.records.length - MAX_OBSERVER_RECORDS)
            if (body.guidance_delivery === 'deferred_next_turn') {
              if (!enqueueDeferredActivation(existing, existing.activationId)) throw new Error('deferred context missing')
            } else {
              const wake = createBridgeUserMessage([{ type: 'text', text: `VOICE SHADOW ACTIVATION\nActivation: ${existing.activationId}\nRevision: ${existing.revision}\nJudge and execute the current task. End only with a Voice Bridge terminal tool.` }])
              if (existing.handle!.agent.status === 'idle') existing.handle!.agent.followup(wake)
              else existing.handle!.agent.steer(wake)
            }
            armRuntimeReminder(existing)
            response = result('accepted')
          }
        } else if (path === 'task.deliver') {
          const taskId = String(body.task_id ?? '')
          const occurrenceId = String(body.occurrence_id ?? '')
          const text = String(body.text ?? '').trim()
          const target = String(body.target ?? 'shadow_agent')
          if (!taskId || !occurrenceId || !text) response = result('conflict')
          else {
            const message = createUserMessage({
              content: [{
                type: 'text',
                text: `定时任务 ${taskId} 已到期。请在当前主线会话中按普通消息处理。需要创建时的背景可调用 read_wake_reference(task_id) 按需读取。目标：${target}。若需向 Voice 汇报，请调用 publish_voice_event；目标为 voice_llm 或 both 时应主动投递语音事件。\n\n任务内容：${text}`,
              }],
              source: { kind: 'schedule' },
            }, occurrenceId)
            const deliveries = ctx.voiceProjections.deliveries.stateOf(existing.handle!.agent.session)
            const committed = deliveries && Object.hasOwn(deliveries, occurrenceId) ? deliveries[occurrenceId] : undefined
            if (committed !== undefined && committed !== digest(message.content)) {
              json(res, 200, result('conflict')); return
            }
            if (committed === undefined) {
              existing.runtimePrepared = false
              existing.handle!.agent.followup(message)
            }
            response = result(committed === undefined ? 'accepted' : 'duplicate', { dsh_session_id: existing.dshSessionId, message_id: occurrenceId })
            // 加入官方收件箱后即记录提交身份；磁盘确认失败时只补落盘，不再次执行副作用。
            const delivery = { digest: bodyDigest, response, flushPending: true }
            existing.requests.set(body.request_id, delivery)
            const flushed = await ctx.sessions.flush(existing.handle!.agent.session)
            if (!flushed) throw new Error('DSH session persistence did not confirm task delivery')
            delivery.flushPending = false
          }
        } else if (path === 'session.cancel') {
          if (body.release_runtime === true) existing.state = 'resetting'
          stopRuntimeActivity(existing)
          stopRuntimeReminder(existing, true); existing.handle!.agent.cancel({ kind: 'hook', reason: 'voice-terminal-cancel' }, { keepInbox: false }); existing.pendingContext = undefined; existing.queuedMessages?.clear(); existing.heldContext = undefined; existing.deferredRevision = undefined; existing.pendingReminder = undefined; delete existing.activationId
          // whenIdle（结算至空闲）包括工具取消与最终记录，不能只确认取消信号。
          await existing.handle!.agent.whenIdle()
          if (!existing.runtimeReopening && !await ctx.sessions.flush(existing.handle!.agent.session)) throw new Error('session cancel persistence failed')
          if (body.release_runtime === true) {
            await existing.callbacks?.dispose()
            try {
              await reopenVoiceRuntime(ctx, existing)
            } catch (error) {
              const unavailable = await sessionUnavailable(ctx, body.dsh_session_id)
              if (!unavailable) throw error
              await releaseVoiceBinding(existing)
              bindings.delete(body.dsh_session_id)
              json(res, 404, result('not_found', { reason: unavailable })); return
            }
            existing.callbacks = new CallbackScope()
            existing.state = 'active'
          }
          response = result('accepted')
        } else if (path === 'session.retire') {
          await existing.contextPort?.closing('retire')
          // 先关闭准入再等待空闲和落盘；失败仍保留绑定，允许退役重试完成收尾。
          existing.state = 'retired'
          stopRuntimeActivity(existing)
          stopRuntimeReminder(existing, true); existing.handle!.agent.cancel({ kind: 'hook', reason: 'voice-terminal-retire' }, { keepInbox: false }); existing.pendingContext = undefined; existing.queuedMessages?.clear(); existing.heldContext = undefined; existing.deferredRevision = undefined; existing.pendingReminder = undefined; delete existing.activationId
          await existing.handle!.agent.whenIdle()
          if (!await ctx.sessions.flush(existing.handle!.agent.session)) throw new Error('session retire persistence failed')
          // Retire（解绑归档）后的后台回执不再属于活跃会话，取消并等待释放。
          await existing.callbacks?.dispose()
          existing.exportSnapshot = undefined
          const voiceLabel = existing.voiceSessionId.replace(/^conversation[-_]/, '').slice(0, 8)
          ctx.sessionTitle.rename(existing.handle!.agent.session, `Voice Shadow · ${voiceLabel} · epoch ${existing.epoch} · retired`)
          // 旧事务的独立会话退役后同步退出普通列表，完整持久记录由原生归档保留。
          await ctx.workspaceRegistry.archiveSession(SessionId(existing.dshSessionId), { stopActivity: true })
          retiredBindings.set(existing.dshSessionId, {
            voiceSessionId: existing.voiceSessionId, dshSessionId: existing.dshSessionId,
            epoch: existing.epoch, requestId: body.request_id, digest: bodyDigest,
          })
          bindings.delete(existing.dshSessionId)
          // 官方 Agent（执行代理）及持久历史继续由 DSH（后台执行宿主）管理；仅释放桥接自有副本。
          existing.requests.clear()
          existing.records.length = 0
          existing.pendingTools.clear()
          existing.pendingToolActivations.clear()
          existing.toolArguments?.clear()
          response = result('accepted')
        } else if (path === 'session.compact') {
          if (body.mode !== 'manual' && body.mode !== 'idle') { json(res, 422, result('conflict')); return }
          const controller = new AbortController()
          const disconnect = () => controller.abort()
          res.once('close', disconnect)
          try {
            const { outcomes, errors } = await compactBoundSessions(ctx, existing.handle!.agent, body.mode, controller.signal)
            response = errors.length ? result('conflict', { outcomes, message: errors.join('；') }) : result('accepted', { outcomes })
          } finally { res.off('close', disconnect) }
        } else if (path === 'session.state') {
          response = result('accepted', {
            state: existing.state,
            control_generation: existing.controlGeneration ?? 0,
            context_revision: existing.revision,
            activation_id: existing.activationId ?? '',
            authorization_leases: existing.authorization?.snapshot() ?? [],
            activation_origin: existing.activationOrigin ?? 'voice',
            terminal: !existing.activationId,
            agent_state: existing.handle!.agent.status,
            ready_for_handoff: existing.state === 'active' && !existing.activationId && existing.handle!.agent.status === 'idle'
              && !hasRunningOwnedWork(ctx, bindings, existing),
            record_count: existing.handle!.agent.session.snapshotEvents().length - (existing.archiveStart ?? 0), // record_count（本轮归档记录数）。
            record_start: existing.archiveStart ?? 0, // record_start（本轮起始水位）。
            queued_revision: existing.queuedRevision ?? 0,
            claimed_revision: existing.claimedRevision ?? 0,
            deferred_revision: existing.deferredRevision ?? 0,
          })
        } else if (path === 'session.export') {
          if (!await ctx.sessions.flush(existing.handle!.agent.session)) throw new Error('session export persistence failed')
          response = result('accepted', exportSessionPage(existing, body))
        } else if (path === 'session.context') {
          const budget = { chars: 100_000 }
          const rows: Array<{ role: string; text: string }> = []
          for (const item of existing.handle!.agent.session.snapshotEvents().slice(-240).reverse()) {
            if (!['user/message', 'assistant/message', 'tool/result'].includes(String(item?.type))) continue
            const data = record(item.data)
            const message = record(data.message)
            if (item.type === 'user/message' && record(message.source).kind === 'plugin:' + name) continue
            const raw = message.content ?? data.content ?? data.message ?? data
            const rendered = typeof raw === 'string' ? raw : JSON.stringify(raw ?? '')
            const text = rendered.slice(0, budget.chars).trim()
            budget.chars -= text.length
            if (text) rows.unshift({ role: String(item.type), text })
            if (budget.chars <= 0) break
          }
          response = result('accepted', { rows: rows })
        } else if (path === 'observer.snapshot' || path === 'observer.update') {
          const since = Number(body.trace_revision ?? 0)
          const first = existing.records[0]?.trace_revision ?? existing.traceRevision
          if (!Number.isSafeInteger(since) || since < 0 || since > existing.traceRevision) response = result('resync_required')
          else if (since > 0 && since < first - 1) response = result('resync_required')
          else {
            const records = existing.records.filter(item => item.trace_revision > since)
            response = result('accepted', {
              mode: since === 0 ? 'snapshot' : (records.length ? 'update' : 'unchanged'),
              trace_revision: existing.traceRevision,
              agent_state: existing.agentState,
              committed_model_steps: existing.committedSteps,
              telemetry: readSessionTelemetry(existing, ctx.get('sessionProjections')),
              pending_tools: [...existing.pendingTools.entries()].map(([call_id, name]) => ({ call_id, name })),
              pending_subagents: [...existing.pendingTools.entries()]
                .filter(([, name]) => name.includes('subagent'))
                .map(([call_id, tool]) => ({ call_id, tool })),
              records: records.map(item => ({ ...item })),
            })
          }
        } else response = result('not_found')
        if (!readOnly && existing.state === 'active' && record(response).result !== 'not_found') {
          existing.requests.set(body.request_id, { digest: bodyDigest, response })
        }
        json(res, response && record(response).result === 'not_found' ? 404 : 200, response)
      } catch (error) {
        requestFailure = result('conflict', { message: String(error instanceof Error ? error.message : error).slice(0, 160) })
        json(res, 400, requestFailure)
      } finally {
        releaseContext?.()
        releaseRequest?.(requestFailure)
      }
    },
  }
}
