import { randomUUID } from 'node:crypto'
import { nativeResource, VoiceToolExecutor, VoiceToolJobs } from './tool-jobs.js'
import type { Agent } from '@deepseek-ai/dsh-agent'
import { ToolCallId, type ContentBlock } from '@deepseek-ai/dsh-llm'
import type { PreToolDecision, ResolvedToolSet, ToolDefinition, ToolExecution, ToolExecutionResult } from '@deepseek-ai/dsh-tools'
import type {} from '@deepseek-ai/dsh-sandbox-policy'
import type {} from '@deepseek-ai/dsh-working-directory'
import type { Context } from '../shared/services.js'
import { record } from '../shared/json-record.js'
import { digest, type Json } from '../shared/protocol.js'
import type { Binding } from './contracts.js'
import { createBridgeUserMessage } from './messages.js'
import { DeviceExecution, ROUTED_TOOLS } from './device-execution.js'
import type { ExecutionTarget } from '../shared/execution.js'

const STOCK_APPROVAL_TOOLS = ['bash', 'pwsh', 'write', 'edit', 'plugin_manager']
const SANDBOX_LEVELS = ['read-only', 'workspace-write', 'danger-full-access']
const JOB_PROPERTIES = {
  job_id: { type: 'string' }, approval_id: { type: 'string' },
  request_id: { type: 'string' }, status: { type: 'string' },
} as const
type ToolAsk = Extract<PreToolDecision, { kind: 'ask' }>

interface ApprovedCall {
  target?: ExecutionTarget
  agent: Agent
  name: string
  args: Json
  authority: string
  policyAsk?: ToolAsk
  expectedReasons: (string | undefined)[]
  binding: Binding
  activationId: string
  signal: AbortSignal
  consumed: number
  resolve: (result: ToolExecutionResult) => void
  reject: (error: unknown) => void
}

function isApprovalJob(value: unknown): boolean {
  const row = record(value)
  return typeof row.approval_id === 'string' && typeof row.job_id === 'string'
}

export class NativeApprovalTools {
  private readonly installed = new WeakMap<Agent, Set<string>>()
  private readonly bindings = new WeakMap<Agent, Binding>()
  private readonly originals = new WeakMap<ToolDefinition, ToolDefinition>()
  private readonly pendingGates = new WeakMap<ToolExecution, ToolAsk>()
  private readonly ready = new Map<Agent, ApprovedCall[]>()
  private readonly dispatched = new Map<string, ApprovedCall>()
  private readonly leased = new Map<string, {agent: Agent; name: string; binding: Binding; token: number;
    category: 'file_write' | 'elevated_run'; reasons: (string | undefined)[]; consumed: number}>()

  constructor(private readonly ctx: Context) {
    ctx.on('tools/pre-execute', async (exec, next) => {
      const binding = exec.agent && this.bindings.get(exec.agent)
      if (binding?.routedExecution && ROUTED_TOOLS.includes(exec.name)) {
        const target = await binding.routedExecution.prepare(exec)
        if (target.device_id !== 'local') return { kind: 'allow' }
      }
      const verdict = await next()
      const agent = exec.agent
      if (!agent || !this.installed.get(agent)?.has(exec.name)) return verdict
      const resumed = this.dispatched.get(exec.callId)
      if (resumed) {
        const policyNow = verdict.kind === 'ask' ? verdict : undefined
        return digest(policyNow ?? null) === digest(resumed.policyAsk ?? null) ? verdict
          : { kind: 'deny', reason: '权限策略已经变化，请根据当前目标重新申请。' }
      }
      if (verdict.kind !== 'ask') return verdict
      this.pendingGates.set(exec, verdict)
      // 仍经工具守卫。替代工具读取此前置决定并登记作业，当前调用只返回待批状态。
      return { kind: 'allow' }
    }, { prepend: true })
    ctx.on('agent/pre-step', async ({ agent, signal }, next) => {
      const calls = this.ready.get(agent) ?? []
      for (const call of calls) void this.resume(call, signal)
      if (this.ready.get(agent) === calls) this.ready.delete(agent)
      return next()
    }, { prepend: true })
  }

  install(agent: Agent, binding: Binding): void {
    if (this.installed.has(agent)) return
    const jobs = binding.approvalJobs
    if (!jobs) throw new Error('缺少语音审批作业服务。')
    const tools = agent.ctx.tools
    this.bindings.set(agent, binding)
    const routed = binding.routedExecution ??= new DeviceExecution(binding, this.ctx)
    routed.install(agent)
    // agent/created 安装时 handle 尚未交回桥接，使用已冻结的根会话身份。
    if (agent.id === binding.dshSessionId) {
      tools.guard(exec => {
        if (exec.agent !== agent || exec.name !== 'ask_user_question'
            || binding.state !== 'active' || !binding.activationId || binding.activationOrigin === 'schedule') return
        return '当前是 VOICE SHADOW ACTIVATION。ask_user_question 会等待 DSH UI 回答，不能把问题送回 Voice；请改用 request_user_input 将问题交给 Voice 主模型。'
      })
    }
    // 确保复合 PTC 程序不会在产生部分副作用后被当成单个可恢复的工具。
    const executionJobs = binding.toolJobs ??= new VoiceToolJobs(this.ctx, binding)
    agent.ctx.plugin({ name: 'voice-native-tool-executor', inject: ['tools', 'jobs'],
      apply(ctx: Context) { ctx.tools.setExecutor(new VoiceToolExecutor(ctx, binding, executionJobs)) } })
    const installed = new Set<string>()
    this.installed.set(agent, installed)
    const officeMarked = new WeakSet<Agent>()
    agent.ctx.on('tools/result', (exec, result) => {
      if (!result.isError && exec.agent && exec.name === 'skill' &&
          ['office', 'office-docx', 'office-xlsx', 'office-pptx'].includes(String(record(exec.arguments).name))) officeMarked.add(exec.agent)
    })
    agent.ctx.on('session/event', (session, event) => {
      if (session === agent.session && event.type === 'user/message' && event.data.source.kind === 'skill-invocation'
          && ['office', 'office-docx', 'office-xlsx', 'office-pptx'].includes(event.data.source.name)) officeMarked.add(agent)
    })
    for (const name of new Set([...STOCK_APPROVAL_TOOLS, ...ROUTED_TOOLS])) {
      const visible = tools.get(name, agent)
      if (!visible) continue
      const implementation = this.originals.get(visible) ?? visible
      const originalOutput = implementation.output
      const nativeMedia = name === 'read_image' || name.startsWith('office_')
      const approvalDescription = name === 'plugin_manager'
        ? ' 受限 DSH 执行权限下返回审批作业；获批后由官方插件管理工具执行。danger-full-access 沿用官方执行，不修改当前权限模式。使用 approval_job_result 读取结果。'
        : ' 使用已确认的任务环境；device_id 仅覆盖本次调用。核心主机保留官方管线；客户端命令以普通账户执行、无进程沙箱，也不提供管理员执行器。扩大已授权范围时按类别登记审批作业，使用 approval_job_result 读取结果；等待期间可继续独立工作。'
      const replacement: ToolDefinition = {
        ...implementation,
        parameters: ROUTED_TOOLS.includes(name) ? { ...implementation.parameters,
          properties: { ...record(implementation.parameters.properties),
            device_id: { type: 'string' as const, description: '仅本次调用的执行设备；省略使用已确认的任务环境，不改变默认绑定。' },
          },
        } : implementation.parameters,
        description: implementation.description + approvalDescription,
        output: {
          schema: { oneOf: [originalOutput.schema, { type: 'object', properties: { execution_device: { type: 'string' } }, required: ['execution_device'], additionalProperties: true }, { type: 'object', properties: JOB_PROPERTIES,
            required: Object.keys(JOB_PROPERTIES), additionalProperties: true }] },
          render: (args, value) => isApprovalJob(value) || !nativeMedia && typeof record(value).execution_device === 'string'
            ? [{ type: 'text', text: JSON.stringify(value) }]
            : [...(typeof record(value).execution_device === 'string' ? [{ type: 'text' as const, text: `执行设备：${String(record(value).execution_device)}；工作区：${String(record(value).workspace_id)}` }] : []), ...originalOutput.render(args, value)],
          ...(originalOutput.presentationMeta ? {
            presentationMeta: (args, value) => isApprovalJob(value) || !nativeMedia && typeof record(value).execution_device === 'string'
              ? null : originalOutput.presentationMeta!(args, value),
          } : {}),
        },
        projectContent: (exec, result) =>
          !result.isError && (isApprovalJob(result.value) || !nativeMedia && typeof record(result.value).execution_device === 'string') ? undefined : implementation.projectContent?.(exec, result),
        finalizeContent: (exec, result) =>
          !result.isError && (isApprovalJob(result.value) || !nativeMedia && typeof record(result.value).execution_device === 'string') ? undefined : implementation.finalizeContent?.(exec, result),
        execute: async (args, exec) => {
          if (exec.agent !== agent) throw new Error('审批工具只能由所属代理执行。')
          const target = ROUTED_TOOLS.includes(name) ? await routed.prepare(exec) : undefined
          const clean = Object.fromEntries(Object.entries(record(args)).filter(([key]) => key !== 'device_id')) as Record<string, Json>
          if (target && target.device_id !== 'local') return name === 'read_image' || name.startsWith('office_')
            ? routed.document(exec, clean, implementation) : routed.invoke(exec, clean,Object.hasOwn(record(implementation.parameters.properties),'run_in_background'))
          const runNative = () => target ? routed.contexts.invocation.run(target, () => implementation.execute(clean, exec))
            : implementation.execute(args, exec)
          const active = this.dispatched.get(exec.callId)
          if (active?.agent === agent && active.name === name && digest(active.args) === digest(args)) {
            if(active.target) routed.contexts.validate(active.target,agent)
            return runNative()
          }
          const request = record(args)
          const mode = request.sandbox_permissions
          const justification = request.justification
          const policy = this.ctx.get('sandboxPolicy')?.resolve({ session: agent.session })
          const widening = typeof mode === 'string' && typeof justification === 'string' && justification.trim()
            && policy && SANDBOX_LEVELS.indexOf(mode) > SANDBOX_LEVELS.indexOf(policy.mode)
          const pluginManagerApproval = name === 'plugin_manager' && policy?.mode !== 'danger-full-access'
          const gate = this.pendingGates.get(exec)
          if (!widening && !gate && !pluginManagerApproval) {
            return runNative()
          }
          const activationId = binding.activationId
          if (!activationId) throw new Error('当前 DSH 权限申请需要活动的语音后台任务。')
          const authority = this.authority(agent)
          const parameters = JSON.parse(JSON.stringify({...request, ...(target ? {device_id: target.device_id} : {})})) as Json
          const expectedReasons = gate ? [gate.reason] : []
          if (widening) expectedReasons.push('escalate sandbox to ' + mode + ': ' + justification)
          if (pluginManagerApproval) {
            const managerJustification = `plugin_manager ${JSON.stringify(args)}. Profile changes persist across sessions; installed Host code runs outside the workspace sandbox.`
            expectedReasons.push('escalate sandbox to danger-full-access: ' + managerJustification)
          }
          const operation = Object.fromEntries(Object.entries(request).filter(([key]) => key !== 'justification' && key !== 'description')) as Json
          const parametersText = JSON.stringify(operation)
          const path = request.file_path ?? request.path
          if (parametersText.length > 11_000 && typeof path !== 'string') {
            throw new Error('审批所需操作参数过长，请缩小本次操作范围后重试。')
          }
          const details = parametersText.length > 11_000
            ? '文件 ' + String(path) + '，修改参数长度 ' + parametersText.length + '，摘要 ' + digest(operation)
            : parametersText
          const category = name === 'write' || name === 'edit' ? 'file_write' : 'elevated_run'
          const token = binding.authorization?.token('local', category)
          if (token !== undefined) {
            this.leased.set(exec.callId, {agent, name, binding, token, category,
              reasons: gate ? expectedReasons.slice(1) : expectedReasons, consumed: 0})
            try { return await runNative() } finally { this.leased.delete(exec.callId) }
          }
          let content: ContentBlock[] = []
          const serialKey = nativeResource(this.ctx, exec, target)
          return jobs.submit(exec, {
            category: name === 'write' || name === 'edit' ? 'file_write' : 'elevated_run', deviceId: 'local',
            toolName: name, operation: [authority, operation, gate ? digest(gate) : null],
            ...(serialKey ? { serialKey } : {}),
            reason: (pluginManagerApproval
              ? '申请以 danger-full-access 权限执行插件管理操作 '
              : widening ? '申请以 ' + mode + ' 权限执行 ' : '请求批准执行 ') + name
              + '。执行目录：' + this.ctx.get('workingDirectory')?.get(agent.session)
              + '。操作参数：' + details
              + (pluginManagerApproval ? '。插件管理变更影响当前 Profile 的所有会话；安装包可能运行构建脚本。' : '')
              + (gate ? '。审批理由：' + (gate.displayReason?.['zh-CN'] ?? gate.reason ?? '执行策略要求确认') : ''),
            voiceEligible: parametersText.length <= 11_000,
            render: value => content.length ? content : [{ type: 'text', text: JSON.stringify(value) }],
            execute: async signal => {
              if (target) routed.contexts.validate(target)
              const result = await this.enqueue({ agent, name, args: parameters, authority, expectedReasons, binding,
                ...(target ? {target} : {}),
                ...(gate ? { policyAsk: gate } : {}), activationId, signal, consumed: 0 })
              if (result.isError) throw new Error(result.error.message)
              content = result.content
              return { tool: name, value: result.value }
            },
          })
        },
      }
      tools.register(replacement, name.startsWith('office_') ? { when: ({ agent: owner }) => officeMarked.has(owner)
        || owner.session.requestHeader()?.tools?.some(tool => tool.name.startsWith('office_')) === true } : {})
      this.originals.set(replacement, implementation)
      installed.add(name)
    }
  }

  /** 只回应本次获批重派的匹配请求，正式 DSH 审批服务仍负责作用域、策略和审计。 */
  decideNative(agent: Agent, callId: string, toolName: string, reason?: string): 'allowed-once' | 'cancelled' | undefined {
    const leased = this.leased.get(callId)
    if (leased) {
      if (leased.agent !== agent || leased.name !== toolName || leased.binding.state !== 'active'
        || !leased.binding.authorization?.valid('local', leased.category, leased.token)
        || leased.reasons[leased.consumed] !== reason || leased.consumed >= leased.reasons.length) return 'cancelled'
      ++leased.consumed; return 'allowed-once'
    }
    const call = this.dispatched.get(callId)
    if (!call || call.agent !== agent || call.name !== toolName) return undefined
    if (call.consumed >= call.expectedReasons.length || call.expectedReasons[call.consumed] !== reason
        || call.signal.aborted || !this.valid(call)) return 'cancelled'
    call.consumed += 1
    return 'allowed-once'
  }

  private authority(agent: Agent): string {
    return digest({
      policy: this.ctx.get('sandboxPolicy')?.resolve({ session: agent.session }),
      directory: this.ctx.get('workingDirectory')?.get(agent.session),
    })
  }

  private valid(call: ApprovedCall): boolean {
    if (call.target) {
      try { call.binding.execution?.validate(call.target) } catch { return false }
    }
    return call.binding.state === 'active' && call.binding.activationId === call.activationId
      && this.ctx.agents.list().includes(call.agent) && this.authority(call.agent) === call.authority
  }

  private async enqueue(request: Omit<ApprovedCall, 'resolve' | 'reject'>): Promise<ToolExecutionResult> {
    request.signal.throwIfAborted()
    return new Promise((resolve, reject) => {
      const queue = this.ready.get(request.agent) ?? []
      const withdraw = (error: unknown) => {
        const index = queue.indexOf(call)
        if (index < 0) return
        queue.splice(index, 1)
        if (!queue.length && this.ready.get(request.agent) === queue) this.ready.delete(request.agent)
        call.reject(error)
      }
      const abort = () => withdraw(request.signal.reason)
      const timeout = setTimeout(() => withdraw(new Error('DSH 未在有效期内接续已批准的作业。')), 60_000)
      timeout.unref()
      const cleanup = () => { clearTimeout(timeout); request.signal.removeEventListener('abort', abort) }
      const call: ApprovedCall = {
        ...request,
        resolve: result => { cleanup(); resolve(result) },
        reject: error => { cleanup(); reject(error) },
      }
      queue.push(call)
      this.ready.set(request.agent, queue)
      request.signal.addEventListener('abort', abort, { once: true })
      try {
        request.agent.followup(createBridgeUserMessage([{ type: 'text',
          text: '已收到一笔待批作业的授权。执行由工具运行时负责，按原作业编号读取结果并继续。' }]))
      } catch (error) {
        withdraw(error)
      }
    })
  }

  private async resume(call: ApprovedCall, turnSignal: AbortSignal): Promise<void> {
    const signal = AbortSignal.any([call.signal, turnSignal])
    const callId = ToolCallId(randomUUID())
    let toolSet: ResolvedToolSet | undefined
    try {
      signal.throwIfAborted()
      toolSet = await call.agent.ctx.tools.resolve({ agent: call.agent, modelSelection: call.agent.model.current()!, signal })
      if (!this.valid(call)) throw new Error('本次审批的执行目标、工作目录或沙箱策略已变化。')
      this.dispatched.set(callId, call)
      const batch = await call.agent.ctx.tools.execute({ calls: [{ type: 'tool-call', name: call.name, arguments: JSON.stringify(call.args), id: callId }], agent: call.agent, signal, toolSet })
      const result = batch.results.find(item => item.callId === callId)!.result
      for (const context of batch.additionalContexts) {
        if (!signal.aborted) call.agent.inject(context)
      }
      call.resolve(result)
    } catch (error) {
      call.reject(error)
    } finally {
      toolSet?.dispose()
      this.dispatched.delete(callId)
    }
  }
}
