import type { Agent } from '@deepseek-ai/dsh-agent'
import { resolve } from 'node:path'
import type { JobId, JobOutcome, JobHandle } from '@deepseek-ai/dsh-jobs'
import { NativeToolExecutor } from '@deepseek-ai/dsh-tool-executor-native'
import type { ResolvedToolSet, ToolBatchInput, ToolExecutionInput, ToolExecutionResult, ToolRunContext } from '@deepseek-ai/dsh-tools'
import { executeToolBatch, ToolExecutionPipeline, type ScheduledToolDispatch } from '@deepseek-ai/dsh-tools/pipeline'
import type { Context } from '../shared/services.js'
import { digest } from '../shared/protocol.js'
import { record } from '../shared/json-record.js'
import type { Binding } from './contracts.js'
import type { ExecutionTarget } from '../shared/execution.js'
import { executionPath } from './device-execution.js'

declare module '@deepseek-ai/dsh-jobs' {
  interface JobKindMap { 'voice-tool': 'voice-tool' }
}

const controls = new Set(['job_list', 'job_output', 'approval_job_result', 'wake_task_list'])
const terminals = new Set(['return_shadow_result', 'finish_shadow_no_action', 'request_user_input'])
const maxWait = 2_147_483_647 // The foreground waiter is withdrawn at the first event-loop boundary.
export function pendingWork(binding: Binding) {
  return { result: 'pending', status: binding.approvalJobs?.active ? 'approval_jobs_pending' : 'tool_jobs_pending',
    message: '仍有执行作业待结算。先处理独立工作或结束本轮，等作业通知后再报告整个任务终态。' }
}

export function nativeResource(ctx: Context, exec: ToolRunContext, target?: ExecutionTarget): string | undefined {
  if (!exec.agent) return
  if (exec.name === 'plugin_manager') return 'profile'
  const args = record(exec.arguments)
  if (['read', 'read_image', 'write', 'edit'].includes(exec.name) && typeof args.file_path === 'string') {
    const path = target ? executionPath(target, args.file_path) : resolve(ctx.get('workingDirectory')?.get(exec.agent.session) ?? '.', args.file_path)
    return 'file:' + (target?.device_id ?? 'local') + ':' + (process.platform === 'win32' ? path.toLowerCase() : path)
  }
  if ((exec.name === 'pwsh' || exec.name === 'bash') && target?.device_id !== 'local') return
  if (exec.name === 'pwsh' || exec.name === 'bash') return 'shell:' + exec.agent.id
}

function failure(message: string): ToolExecutionResult {
  return { isError: true, error: { message }, content: [{ type: 'text', text: message }] }
}

interface Invocation {
  handle?: JobHandle
  owner: Agent
  exec: ToolRunContext
  controller: AbortController
  jobId?: JobId
  status?: 'completed' | 'failed' | 'cancelled'
  result?: ToolExecutionResult
  receipt: Promise<ToolExecutionResult>
}

/** The Host owns jobs and completion delivery. The binding retains rich output and original call identity. */
export class VoiceToolJobs {
  private readonly calls = new Map<string, Invocation>()
  private readonly byId = new Map<string, Invocation>()
  private readonly running = new Set<Invocation>()
  private terminal: Invocation | undefined

  constructor(private readonly ctx: Context, private readonly binding: Binding) {}

  target(exec: ToolRunContext): ExecutionTarget | undefined { return this.binding.routedExecution?.target(exec) }

  progress(exec: ToolRunContext, event: Record<string, unknown>): boolean {
    const row = this.calls.get(JSON.stringify([exec.agent?.id, exec.callId]))
    if (!row?.handle || row.result) return false
    if (typeof event.text === 'string') {
      if (event.phase === 'output') row.handle.append(event.text, {channel: event.channel === 'stderr' ? 'stderr' : 'stdout'})
      else row.handle.updateProgress(event.text)
    }
    return true
  }

  active(except?: ToolRunContext): boolean {
    return this.running.size > (this.terminal?.exec === except && except !== undefined ? 1 : 0)
  }

  lookup(id: string, owner: Agent | undefined) {
    const row = this.byId.get(id)
    return row && row.owner === owner ? row : undefined
  }

  published(owner: Agent | undefined, callId: string): boolean {
    const row = this.calls.get(JSON.stringify([owner?.id, callId]))
    return row?.jobId !== undefined && this.byId.get(row.jobId) === row
  }

  cancel(): void {
    for (const row of this.running) {
      if (!row.result && row.jobId) {
        // The retiring activation has no reader for a later completion notice.
        void this.ctx.jobs.wait(row.jobId, maxWait, row.owner.id).catch(() => undefined)
        row.controller.abort()
      }
    }
    this.byId.clear()
    this.calls.clear()
    this.running.clear()
    this.terminal = undefined
  }

  private settled(row: Invocation, result: ToolExecutionResult) {
    row.result = result
    row.status = row.exec.signal.aborted ? 'cancelled' : result.isError ? 'failed' : 'completed'
    this.running.delete(row)
    if (this.terminal === row) this.terminal = undefined
  }

  run(exec: ToolRunContext, controller: AbortController, execute: () => Promise<ToolExecutionResult>): Promise<ToolExecutionResult> {
    const owner = exec.agent!
    const key = JSON.stringify([owner.id, exec.callId])
    const prior = this.calls.get(key)
    if (prior) return prior.exec.name === exec.name && digest(prior.exec.arguments) === digest(exec.arguments)
      ? (prior.result ? Promise.resolve(prior.result) : prior.receipt) : Promise.resolve(failure('同一调用编号不能更换工具或参数。'))
    if (this.terminal) return Promise.resolve(failure('原激活的终态正在投递，请等候该回执。'))
    if (terminals.has(exec.name) && hasPendingWork(this.binding)) {
      const value = pendingWork(this.binding)
      return Promise.resolve({ isError: false, value, content: [{ type: 'text', text: JSON.stringify(value) }] })
    }
    const receipt = Promise.withResolvers<ToolExecutionResult>()
    const row: Invocation = { owner, exec, controller, receipt: receipt.promise }
    this.calls.set(key, row)
    this.running.add(row)
    if (terminals.has(exec.name)) this.terminal = row
    void this.start(row, execute).then(receipt.resolve, (error: unknown) => {
      const result = failure(error instanceof Error ? error.message : String(error))
      this.settled(row, result)
      receipt.resolve(result)
    })
    return row.receipt
  }

  private async start(row: Invocation, invoke: () => Promise<ToolExecutionResult>): Promise<ToolExecutionResult> {
    const { owner, exec, controller } = row
    const jobs = this.ctx.jobs
    const activation = this.binding.activationId
    let published = false
    const id = jobs.start({
      kind: 'voice-tool', owner: owner.id, label: exec.name, toolCall: { callId: exec.callId, rootCallId: exec.rootCallId },
      run: job => { row.handle = job; return ({
        cancel: () => controller.abort(),
        done: Promise.resolve().then(invoke).then((result): JobOutcome => {
          if (exec.signal.aborted) {
            this.settled(row, failure('原工具作业已取消。'))
            return { status: 'killed' }
          }
          this.settled(row, result)
          if (published && !result.isError && result.concludesTurn && this.binding.terminalActivationId === activation) {
            // The real Voice receipt closed this activation; its successful delivery needs no new model turn.
            void jobs.wait(job.id, maxWait, owner.id).catch(() => undefined)
          }
          if (published && this.binding.activationId === activation) {
            for (const message of result.additionalContexts ?? []) owner.inject(message)
          }
          if (result.isError) return { status: 'failed', detail: result.error.message }
          const text = result.content.map(block => block.type === 'text' ? block.text : '').filter(Boolean).join('\n')
          const rich = result.content.some(block => block.type !== 'text')
          return { status: 'completed', result: rich ? `原始图文已就绪，请用 approval_job_result 读取 ${job.id}。` : text }
        }).catch((error: unknown): JobOutcome => {
          const message = error instanceof Error ? error.message : String(error)
          this.settled(row, failure(message))
          return exec.signal.aborted ? { status: 'killed' } : { status: 'failed', detail: message }
        }),
      }) },
    })
    row.jobId = id
    const foreground = new AbortController()
    const yieldToIO = setImmediate(() => foreground.abort())
    try {
      // A ready result is returned exactly once. The Host suppresses its notification when this wait collected it.
      try { await jobs.wait(id, maxWait, owner.id, foreground.signal) }
      catch (error) { if (!foreground.signal.aborted) throw error }
      if (row.result && !foreground.signal.aborted) {
        jobs.remove(id, owner.id)
        return row.result
      }
      if (controller.signal.aborted) return failure('原工具作业已取消。')
      published = true
      this.byId.set(id, row)
      const target = this.binding.routedExecution?.target(exec)
      const value = { status: 'running', job_id: id, tool: exec.name,
        ...(target ? {device_id: target.device_id, workspace_id: target.workspace_id} : {}) }
      return { isError: false, value, content: [{ type: 'text', text: JSON.stringify(value) }],
        ...(terminals.has(exec.name) ? { concludesTurn: true as const } : {}) }
    } finally { clearImmediate(yieldToIO) }
  }
}

export function hasPendingWork(binding: Binding, except?: ToolRunContext): boolean {
  return Boolean(binding.approvalJobs?.active || binding.toolJobs?.active(except) || binding.nativeJobs?.size)
}

/** The original preparation, guards, execution, rich projections and post-policy run once per real invocation. */
class SuspendedPipeline extends ToolExecutionPipeline {
  private readonly controllers = new WeakMap<ToolRunContext, AbortController>()
  private readonly delivered = new WeakSet<ToolRunContext>()
  private readonly stepView: ResolvedToolSet | undefined
  private owned: ResolvedToolSet | undefined
  private resolving: Promise<void> | undefined
  private producers = 0
  private closed = false

  constructor(private readonly host: Context, private readonly jobs: VoiceToolJobs, private readonly batch: ToolBatchInput,
    private readonly approvals: Binding['approvalJobs']) {
    super(host)
    const original = batch.toolSet
    if (!original) return
    const admitted = original.view(batch.agent)
    this.stepView = {
      dispose() {},
      view: scope => {
        const current = (this.owned ?? original).view(scope)
        return this.owned ? new Map([...current].filter(([name, tool]) => admitted.get(name) === tool)) : current
      },
    }
  }

  close() {
    this.closed = true
    if (!this.producers) this.owned?.dispose()
  }

  private async invoke(exec: ToolRunContext): Promise<ToolExecutionResult> {
    // A producer waiting for an earlier call on the same target still owns this batch's selection.
    this.producers++
    try {
      const resource = nativeResource(this.host, exec, this.jobs.target(exec))
      const execute = (queued: boolean) => this.executePrepared(exec, queued)
      return await (this.approvals && resource ? this.approvals.executeInOrder(resource, execute) : execute(false))
    } finally {
      if (--this.producers === 0 && this.closed) this.owned?.dispose()
    }
  }

  private async executePrepared(exec: ToolRunContext, queued: boolean): Promise<ToolExecutionResult> {
    if (this.stepView) {
      // The agent disposes its original admission as soon as the receipt batch ends.
      const agent = this.batch.agent!
      this.resolving ??= this.host.tools.resolve({ agent, modelSelection: agent.model.current()!, signal: this.batch.signal })
        .then(selection => { this.owned = selection })
      await this.resolving
    }
    let dispatch: ScheduledToolDispatch
    if (queued) {
      // A conflicting operation released its lane. Reapply current guards and approval to the frozen call.
      const prepared = await super.prepare(exec)
      exec = prepared.exec
      dispatch = prepared.kind === 'dispatch' ? await super.dispatch(exec) : prepared
    } else dispatch = await super.dispatch(exec)
    const result = await super.complete(exec, dispatch)
    // DSH suppresses its settlement notice after a model-issued kill. Deliver the actual
    // outcome through this invocation's own job if the target is still winding down.
    if (exec.name === 'job_kill' && !result.isError && record(result.value).outcome === 'cancellation-requested') {
      const id = record(record(result.value).job).id as JobId
      const target = await this.host.jobs.wait(id, maxWait, exec.agent!.id, exec.signal)
      return { ...result, content: [...result.content, { type: 'text', text: `作业 ${id} 的实际状态为 ${target.status}。` }] }
    }
    return result
  }

  override async prepare(input: ToolExecutionInput) {
    if (input.name === 'job_output' && record(input.arguments).wait === true) {
      input = { ...input, arguments: { ...record(input.arguments), wait: false } }
    }
    if (controls.has(input.name)) return super.prepare(input)
    const controller = new AbortController()
    const prepared = await super.prepare({ ...input, ...(this.stepView ? { toolSet: this.stepView } : {}),
      signal: AbortSignal.any([controller.signal, input.signal]) })
    if (prepared.kind === 'dispatch') this.controllers.set(prepared.exec, controller)
    return prepared
  }

  override async dispatch(exec: ToolRunContext): Promise<ScheduledToolDispatch> {
    const controller = this.controllers.get(exec)
    if (!controller) return super.dispatch(exec)
    this.delivered.add(exec)
    const result = await this.jobs.run(exec, controller, () => this.invoke(exec))
    return { kind: 'final-result', result }
  }

  override complete(exec: ToolRunContext, outcome: ScheduledToolDispatch): Promise<ToolExecutionResult> {
    return this.delivered.delete(exec) ? Promise.resolve(outcome.result) : super.complete(exec, outcome)
  }
}

export class VoiceToolExecutor extends NativeToolExecutor {
  constructor(private readonly host: Context, private readonly binding: Binding, private readonly jobs: VoiceToolJobs) {
    super(host)
  }
  override execute(input: ToolBatchInput) {
    // Internal native redispatch (including a granted call) already belongs to its original job.
    if (!input.log || !input.agent || this.binding.state !== 'active') return super.execute(input)
    const pipeline = new SuspendedPipeline(this.host, this.jobs, input, this.binding.approvalJobs)
    return executeToolBatch(input, pipeline, () => 10).finally(() => pipeline.close())
  }
}
