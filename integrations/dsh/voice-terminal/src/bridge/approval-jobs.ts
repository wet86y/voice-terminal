import { randomUUID } from 'node:crypto'
import { defineTool, type ToolRunContext } from '@deepseek-ai/dsh-tools'
import type {} from '@deepseek-ai/dsh-sandbox-policy'
import { approvalFingerprint, type ApprovalJob, type SubmitApprovalJob } from '../shared/approval-job.js'
import type { JobOutcome, JobHandle } from '@deepseek-ai/dsh-jobs'
import type { Context } from '../shared/services.js'
import { redactSensitive, type Json } from '../shared/protocol.js'
import { sendApprovalActivity } from './events.js'
import type { Binding } from './contracts.js'
import { RuntimeAuthorization } from './runtime-authorization.js'

declare module '@deepseek-ai/dsh-jobs' {
  interface JobKindMap { 'voice-approval': 'voice-approval' }
}

export type ApprovalOutcome = 'allowed-once' | 'rejected' | 'cancelled'
const MAX_PENDING = 8
const MAX_JOBS = 40
const WAIT_MS = 120_000

function askBridgeApproval(binding: Binding, activationId: string, toolName: string, reason: string,
  signal: AbortSignal, approvalId: string, voiceEligible = true, deviceId = 'local', category?: ApprovalJob['category']): Promise<{outcome: ApprovalOutcome; leaseToken?: number}> {
  if (binding.state !== 'active' || binding.activationId !== activationId
      || signal.aborted || (binding.pendingApprovals?.size ?? 0) >= MAX_PENDING) {
    return Promise.resolve({outcome: 'cancelled'})
  }
  const pending = binding.pendingApprovals ??= new Map()
  const text = redactSensitive(reason).slice(0, 12000)
  const activity = { stream: 'approval' as const, item_id: 'approval-' + approvalId, approval_id: approvalId, tool_name: toolName,
    device_id: deviceId, ...(category ? { category } : {}) }
  return new Promise(resolve => {
    const abort = () => settle('cancelled')
    const timer = setTimeout(abort, WAIT_MS)
    timer.unref()
    const settle = (outcome: ApprovalOutcome, leaseToken?: number) => {
      if (!pending.delete(approvalId)) return false
      clearTimeout(timer)
      signal.removeEventListener('abort', abort)
      const receipts = binding.approvalReceipts ??= new Map()
      receipts.set(approvalId, { activationId, outcome })
      if (receipts.size > 128) receipts.delete(receipts.keys().next().value!)
      const detail = outcome === 'allowed-once' ? '已同意本次操作' : outcome === 'rejected' ? '已拒绝本次操作' : '权限请求已取消或到期'
      void sendApprovalActivity(binding, activationId, {
        ...activity, phase: outcome === 'allowed-once' ? 'completed' : 'failed',
        text: (text + '\n\n' + detail).slice(-12000),
      }).catch(() => undefined)
      resolve({outcome, ...(leaseToken === undefined ? {} : {leaseToken})})
      return true
    }
    pending.set(approvalId, { activationId, settle, deviceId, ...(category ? { category } : {}) })
    signal.addEventListener('abort', abort, { once: true })
    void sendApprovalActivity(binding, activationId, { ...activity, phase: 'started', text,
      ...(binding.voiceApprovalBatches ? { voice_eligible: voiceEligible && text === reason } : {}) }, signal)
      .then(receipt => { if (!['accepted', 'duplicate'].includes(String(receipt.result))) settle('cancelled') }, () => settle('cancelled'))
  })
}

interface ApprovalJobRecord {
  deviceId?: string
  category?: ApprovalJob['category']
  handle?: JobHandle
  jobId: string
  approvalId: string
  requestId: string
  operationFingerprint: string
  owner: ToolRunContext['agent']
  status: 'waiting_approval' | 'running' | 'completed' | 'rejected' | 'cancelled' | 'failed'
  controller: AbortController
  result?: Record<string, Json>
  error?: string
  render?: ApprovalJob['render']
}

/** 待批作业沿用宿主的拥有者、取消、结果唤醒和作业审计。 */
export class ApprovalJobs {
  private readonly operations = new Map<string, ApprovalJobRecord>()
  private readonly jobs = new Map<string, ApprovalJobRecord>()
  private readonly executionLanes = new Map<string, Promise<unknown>>()

  constructor(private readonly ctx: Context, private readonly binding: Binding) { binding.authorization ??= new RuntimeAuthorization() }

  progress(exec: ToolRunContext, event: Record<string, unknown>): boolean {
    const row = this.operations.get(approvalFingerprint([exec.agent?.id ?? null, exec.callId, exec.name]))
    if (!row?.handle || row.status !== 'running') return false
    if (typeof event.text === 'string') {
      if (event.phase === 'output') row.handle.append(event.text, {channel: event.channel === 'stderr' ? 'stderr' : 'stdout'})
      else row.handle.updateProgress(event.text)
    }
    return true
  }

  get active(): boolean {
    return [...this.jobs.values()].some(row => row.status === 'waiting_approval' || row.status === 'running')
  }

  cancel(): void {
    for (const row of this.jobs.values()) row.controller.abort()
    this.jobs.clear()
    this.operations.clear()
  }

  submit: SubmitApprovalJob = (exec, spec) => {
    const { agent, signal } = exec
    const { activationId, epoch } = this.binding
    if (!agent || !activationId || this.binding.state !== 'active' || signal.aborted) {
      throw new Error('审批作业所属执行已经结束。')
    }
    const fullAccess = () => this.ctx.get('sandboxPolicy')?.resolve({ session: agent.session }).mode === 'danger-full-access'
    const allowedToAsk = () => {
      const policy = this.ctx.get('approval')
      return policy !== undefined && (policy.overrideOf(agent.session) ?? policy.config.policy ?? 'ask') === 'ask'
    }
    // 调用身份负责重试去重，参数摘要只防止同一调用换成另一项操作。
    // 同参的新调用必须重新执行，不能复用旧读取或旧写入的成功回执。
    const operation = approvalFingerprint([agent.id, exec.callId, spec.toolName])
    const operationFingerprint = approvalFingerprint(spec.operation)
    const previous = this.operations.get(operation)
    if (previous) {
      if (previous.operationFingerprint !== operationFingerprint) throw new Error('同一工具调用编号不能用于不同操作。')
      return this.project(previous)
    }
    const deviceId = spec.deviceId ?? 'local'
    const leaseToken = this.binding.authorization?.token(deviceId, spec.category)
    const unrestricted = fullAccess() || spec.requiresApproval === false || leaseToken !== undefined
    if (!unrestricted && !allowedToAsk()) throw new Error('当前 DSH 执行权限需要本次审批，但审批策略未允许发起申请。')
    if (this.jobs.size >= MAX_JOBS) throw new Error('本次后台运行登记的审批作业累计达到上限，已有作业仍可查询。')
    if (!unrestricted && ((this.binding.pendingApprovals?.size ?? 0) >= MAX_PENDING
        || [...this.jobs.values()].filter(row => row.status === 'waiting_approval').length >= MAX_PENDING)) {
      throw new Error('当前待批申请数量达到上限，请先处理已有申请。')
    }
    const registry = this.ctx.get('jobs')
    if (!registry) throw new Error('当前 DSH 会话没有可用的作业服务。')
    const controller = new AbortController()
    const row: ApprovalJobRecord = {
      jobId: '', approvalId: randomUUID(), requestId: spec.requestId ?? randomUUID(),
      operationFingerprint, owner: agent, status: unrestricted ? 'running' : 'waiting_approval', controller, render: spec.render,
      deviceId, ...(spec.category ? {category: spec.category} : {}),
    }
    row.jobId = registry.start({
      kind: 'voice-approval', owner: agent.id, label: spec.toolName + (unrestricted ? ' 执行作业' : ' 审批作业'),
      toolCall: { callId: exec.callId, rootCallId: exec.rootCallId },
      run: job => {
        row.handle = job
        job.updateProgress(unrestricted ? fullAccess() ? 'DSH 完全权限，正在执行' : spec.requiresApproval === false ? '普通权限，正在执行' : '本设备同类授权有效，正在执行' : '等待用户审批')
        const done = Promise.resolve().then(async (): Promise<JobOutcome> => {
          if (this.jobs.get(job.id) !== row || signal.aborted || !(unrestricted || allowedToAsk())) {
            row.status = 'cancelled'
            return { status: 'killed', detail: '审批作业已取消' }
          }
          const decision = unrestricted ? {outcome: 'allowed-once' as const, leaseToken} : await askBridgeApproval(this.binding, activationId, spec.toolName, spec.reason,
            controller.signal, row.approvalId, spec.voiceEligible, deviceId, spec.category)
          const {outcome} = decision
          if (outcome === 'rejected') {
            row.status = 'rejected'
            return { status: 'failed', detail: '用户已拒绝审批' }
          }
          const valid = () => !controller.signal.aborted && (fullAccess() || spec.requiresApproval === false || allowedToAsk() || decision.leaseToken !== undefined)
            && (decision.leaseToken === undefined || !!spec.category && this.binding.authorization?.valid(deviceId, spec.category, decision.leaseToken) === true)
            && this.binding.activationId === activationId && this.binding.epoch === epoch
            && this.binding.state === 'active'
          if (outcome !== 'allowed-once' || !valid()) {
            row.status = 'cancelled'
            return { status: 'killed', detail: '审批作业已取消、到期或失效' }
          }
          const execute = async () => {
            if (!valid()) return
            job.updateProgress('准入已确认，正在执行')
            return spec.execute(controller.signal, row.requestId)
          }
          row.status = 'running'
          const value = await this.executeInOrder(spec.serialKey, execute)
          if (!value) {
            row.status = 'cancelled'
            return { status: 'killed', detail: '派发前已取消或失效' }
          }
          row.result = value
          row.status = 'completed'
          const receipt = this.project(row)
          const noticeOutcome = spec.projectNoticeOutcome?.(value)
          return { status: 'completed', result: JSON.stringify(noticeOutcome ? { ...receipt, outcome: noticeOutcome } : receipt) }
        }).catch((error: unknown): JobOutcome => {
          row.status = 'failed'
          row.error = redactSensitive(error instanceof Error ? error.message : String(error)).slice(0, 3000)
          return { status: 'failed', detail: row.error }
        })
        return { done, cancel: () => controller.abort() }
      },
    })
    this.operations.set(operation, row)
    this.jobs.set(row.jobId, row)
    return this.project(row)
  }

  async executeInOrder<T>(key: string | undefined, execute: (queued: boolean) => Promise<T>): Promise<T> {
    if (!key) return execute(false)
    const previous = this.executionLanes.get(key)
    const current = previous ? previous.catch(() => undefined).then(() => execute(true)) : execute(false)
    this.executionLanes.set(key, current)
    try { return await current }
    finally { if (this.executionLanes.get(key) === current) this.executionLanes.delete(key) }
  }

  installResultTool(agentCtx: Context): void {
    agentCtx.tools.guard(exec => {
      const args = exec.arguments as { job_id?: string; wait?: boolean } | null
      if (exec.name !== 'job_output' || args?.wait !== true || typeof args.job_id !== 'string') return
      const row = this.jobs.get(args.job_id)
      if (row && row.owner === exec.agent && (row.status === 'waiting_approval' || row.status === 'running')) {
        return '执行作业结算后会通知当前代理。等待期间可继续独立任务，或用 approval_job_result 查看状态。'
      }
    })
    agentCtx.tools.register(defineTool({
      name: 'approval_job_result',
      description: '通过作业编号读取审批或异步工具状态与原始图文结果。待批或运行中可继续独立工作，完成时会收到通知。',
      parameters: { job_id: { type: 'string', required: true, description: '审批或异步工具返回的 job_id。' } },
      output: {
        schema: { type: 'object', additionalProperties: true },
        render: (_args: unknown, value: Record<string, Json>) => {
          const row = typeof value.job_id === 'string' ? this.jobs.get(value.job_id) : undefined
          return row?.result && row.render ? row.render(row.result)
            : [{ type: 'text' as const, text: JSON.stringify(value) }]
        },
      },
      projectContent: (exec, result) => {
        const id = (exec.arguments as { job_id?: unknown })?.job_id
        return !result.isError && typeof id === 'string' ? this.binding.toolJobs?.lookup(id, exec.agent)?.result?.content : undefined
      },
      execute: async (args, exec) => this.resultFor(args.job_id, exec),
    }))
  }

  private resultFor(jobId: string, exec: ToolRunContext): Record<string, Json> {
    const suspended = this.binding.toolJobs?.lookup(jobId, exec.agent)
    if (suspended) {
      const result = suspended.result
      const status = suspended.status ?? (suspended.exec.signal.aborted ? 'stopping' : 'running')
      return { job_id: jobId, status, ...(result ? { outcome: result.isError ? result.error.message : result.value } : {}) }
    }
    const row = this.jobs.get(jobId)
    if (!row || !exec.agent || row.owner !== exec.agent) throw new Error('未找到当前代理的审批作业。')
    return this.project(row)
  }

  private project(row: ApprovalJobRecord): Record<string, Json> {
    return {
      job_id: row.jobId, approval_id: row.approvalId, request_id: row.requestId, status: row.status,
      ...(row.deviceId ? {device_id: row.deviceId} : {}), ...(row.category ? {category: row.category} : {}),
      ...(row.result ? { outcome: row.result } : {}),
      ...(row.error ? { error: row.error } : {}),
    }
  }
}
