/** 每个受管 Agent 的执行目标；从不切换进程全局文件系统或 Shell。 */
import { AsyncLocalStorage } from 'node:async_hooks'
import { stat } from 'node:fs/promises'
import { defineTool, type ToolRunContext } from '@deepseek-ai/dsh-tools'
import type { Agent } from '@deepseek-ai/dsh-agent'
import type { Context } from '../shared/services.js'
import type {} from '@deepseek-ai/dsh-working-directory'
import { record } from '../shared/json-record.js'
import type { Json } from '../shared/protocol.js'
import type { ExecutionDevice, ExecutionTarget, ExecutionWorkspace } from '../shared/execution.js'

interface Scope {
  activation: string; device_id: string; workspace_id: string; path: string; scope_id: string; cwd: string; cwd_scope_id?: string
  source: 'session_default' | 'agent_explicit' | 'inherited'; confirmed: boolean; revision: number; reason?: string
}

export class ExecutionScopeError extends Error {
  constructor(readonly value: Record<string, Json>) { super(JSON.stringify(value)) }
}

export class ExecutionContexts {
  private devices = new Map<string, ExecutionDevice>()
  private scopes = new Map<Agent, Scope>()
  private directories = new Map<Agent, string>()
  private directoryIdentities = new Map<Agent, {path:string; identity:string}>()
  private detached = new WeakSet<Agent>()
  private activeDevice: string | undefined
  private local: ExecutionWorkspace | undefined
  private revision = 0
  private snapshotSequence = -1
  private authority: string | undefined
  private retired = new Set<string>()
  readonly invocation = new AsyncLocalStorage<ExecutionTarget>()

  setLocal(workspace_id: string, path: string, scopeId = path): void {
    const previous = this.local
    this.local = { workspace_id, path, default: true, scope_id: scopeId, temporary_path: '' }
    const old = this.devices.get('local')
    this.devices.set('local', { device_id: 'local', connection_generation: 1,
      executor_generation: 1, capabilities: [], ...old, connected: old?.connected ?? true, workspaces: [this.local] })
    if (previous && (previous.path !== path || previous.workspace_id !== workspace_id || previous.scope_id !== scopeId)) this.refresh('本机工作区发生变化')
  }

  /** 只接受现有桥接上下文携带的就绪快照，不在工具调用中遍历或探测设备。 */
  update(raw: unknown): void {
    const value = record(raw)
    if (!Array.isArray(value.devices)) return
    if (typeof value.core_session_id === 'string' && value.core_session_id && value.core_session_id !== this.authority) {
      if (this.retired.has(value.core_session_id)) return
      if (this.authority) this.retired.add(this.authority)
      this.authority = value.core_session_id; this.snapshotSequence = -1
    }
    if (typeof value.sequence === 'number' && Number.isSafeInteger(value.sequence)) {
      if (value.sequence < this.snapshotSequence) return
      this.snapshotSequence = value.sequence
    }
    const devices = new Map<string, ExecutionDevice>()
    for (const item of value.devices) {
      const row = record(item)
      if (typeof row.device_id !== 'string' || typeof row.connected !== 'boolean'
        || !Number.isSafeInteger(row.connection_generation) || !Number.isSafeInteger(row.executor_generation)
        || !Array.isArray(row.capabilities) || !Array.isArray(row.workspaces)) continue
      const workspaces: ExecutionWorkspace[] = []
      for (const entry of row.workspaces) {
        const workspace = record(entry)
        if (typeof workspace.workspace_id !== 'string' || typeof workspace.path !== 'string'
          || typeof workspace.default !== 'boolean' || typeof workspace.scope_id !== 'string' || typeof workspace.temporary_path !== 'string') continue
        workspaces.push({ workspace_id: workspace.workspace_id, path: workspace.path, default: workspace.default, scope_id: workspace.scope_id, temporary_path: workspace.temporary_path })
      }
      devices.set(row.device_id, { device_id: row.device_id, connected: row.connected,
        connection_generation: Number(row.connection_generation), executor_generation: Number(row.executor_generation),
        capabilities: row.capabilities.filter((item): item is string => typeof item === 'string'), workspaces })
    }
    if (this.local) {
      const local = devices.get('local')
      devices.set('local', { device_id: 'local', connection_generation: 1,
        executor_generation: 1, capabilities: [], ...local, connected: local?.connected ?? true, workspaces: [this.local] })
    }
    this.devices = devices
    this.activeDevice = typeof value.active_device_id === 'string' ? value.active_device_id : undefined
    this.refresh('交互设备或执行工作区发生变化')
  }

  private refresh(reason: string): void {
    for (const [agent, scope] of this.scopes) {
      const device = scope.source === 'session_default' ? this.activeDevice : scope.device_id
      const target = device && this.target(device, scope.source !== 'session_default' ? scope.workspace_id : undefined)
      // 离线、同作用域重连不撤销确认，也绝不改投其他设备。
      if (!target) {
        if (device !== scope.device_id || this.devices.get(scope.device_id)?.connected) this.invalidate(scope, reason)
        continue
      }
      if (target.device_id !== scope.device_id || target.workspace_id !== scope.workspace_id || target.path !== scope.path || target.scope_id !== scope.scope_id) {
        Object.assign(scope, { device_id: target.device_id, workspace_id: target.workspace_id, path: target.path, scope_id: target.scope_id,
          cwd: target.device_id === 'local' ? this.directories.get(agent) ?? target.path : target.path })
        this.invalidate(scope, reason)
      }
    }
  }

  private invalidate(scope: Scope, reason: string): void {
    scope.confirmed = false; scope.reason = reason; scope.revision = ++this.revision
  }

  private target(deviceId: string, workspaceId?: string): ExecutionTarget | undefined {
    const device = this.devices.get(deviceId)
    const candidates = device?.workspaces.filter(item => workspaceId ? item.workspace_id === workspaceId : item.default)
    if (!device || candidates?.length !== 1) return
    return { ...candidates[0]!, cwd: candidates[0]!.path, device_id: deviceId, connected: deviceId === 'local' || device.connected,
      connection_generation: deviceId === 'local' ? 1 : device.connection_generation, executor_generation: deviceId === 'local' ? 1 : device.executor_generation,
      capabilities: device.capabilities }
  }

  private state(agent: Agent, activation: string): Scope {
    const previous = this.scopes.get(agent)
    if (previous && (previous.activation === activation || this.detached.has(agent))) return previous
    const target = this.activeDevice && this.target(this.activeDevice)
    const scope: Scope = { activation, device_id: target ? target.device_id : '', workspace_id: target ? target.workspace_id : '',
      path: target ? target.path : '', scope_id: target ? target.scope_id : '', cwd: target ? target.device_id === 'local' ? this.directories.get(agent) ?? target.path : target.path : '',
      source: 'session_default', confirmed: !!target, revision: ++this.revision,
      ...(target ? {} : { reason: '没有可信的当前执行设备或已登记工作区' }) }
    const directoryIdentity=this.directoryIdentities.get(agent)
    if(target && target.device_id==='local' && directoryIdentity) scope.cwd_scope_id=directoryIdentity.identity
    this.scopes.set(agent, scope)
    return scope
  }

  inherit(parent: Agent, child: Agent, activation: string): void {
    this.detached.add(child)
    this.scopes.set(child, { ...this.state(parent, activation), source: 'inherited' })
    const inherited=this.scopes.get(child)!
    if(inherited.device_id==='local') {
      inherited.cwd=this.directories.get(child)??inherited.cwd
      const identity=this.directoryIdentities.get(child)
      if(identity) inherited.cwd_scope_id=identity.identity
    }
  }

  view(agent: Agent, activation: string): Record<string, Json> {
    const scope = this.state(agent, activation)
    return { ...scope, devices: [...this.devices.values()].map(device => ({ ...device, workspaces: device.workspaces.map(item => ({ ...item })) })),
      available: this.target(scope.device_id, scope.workspace_id)?.connected === true,
      confirmation_required: !scope.confirmed }
  }

  select(agent: Agent, activation: string, deviceId: string, workspaceId?: string): Record<string, Json> {
    const target = this.target(deviceId, workspaceId)
    if (!target) throw new ExecutionScopeError({ code: 'EXECUTION_TARGET_UNAVAILABLE', executed: false,
      message: '设备或工作区没有唯一有效的登记，不能猜测执行位置。', device_id: deviceId })
    this.scopes.set(agent, { activation, device_id: deviceId, workspace_id: target.workspace_id, path: target.path, scope_id: target.scope_id,
      cwd: deviceId === 'local' ? this.directories.get(agent) ?? target.path : target.path,
      source: 'agent_explicit', confirmed: true, revision: ++this.revision })
    const identity=this.directoryIdentities.get(agent)
    if(deviceId==='local' && identity) this.scopes.get(agent)!.cwd_scope_id=identity.identity
    return this.view(agent, activation)
  }

  resolve(agent: Agent, activation: string, deviceId?: string, referenceDevice?: string): ExecutionTarget {
    if (deviceId && referenceDevice && deviceId !== referenceDevice) {
      throw new ExecutionScopeError({ code: 'EXECUTION_TARGET_CONFLICT', executed: false, message: '设备字段与原资源归属冲突。' })
    }
    const explicit = deviceId ?? referenceDevice
    const scope = this.state(agent, activation)
    if (!explicit && !scope.confirmed) throw this.confirmation(agent, activation)
    const target = explicit ? this.target(explicit,explicit===scope.device_id ? scope.workspace_id || undefined : undefined) : this.target(scope.device_id, scope.workspace_id)
    if (!target?.connected) throw new ExecutionScopeError({ code: 'EXECUTION_TARGET_UNAVAILABLE', executed: false,
      device_id: explicit ?? scope.device_id, message: '原执行设备或工作区不可用，不会改投其他设备。' })
    const cwd=explicit ? explicit === 'local' ? this.directories.get(agent) ?? target.path : target.path : scope.cwd
    const identity=this.directoryIdentities.get(agent)
    return { ...target, cwd, ...(target.device_id==='local' && identity?.path===cwd ? {cwd_scope_id:identity.identity}:{}), capabilities: [...target.capabilities] }
  }

  deviceSelection(agent: Agent, activation: string, deviceId?: string, reference?: string) {
    if (deviceId && reference && deviceId !== reference) throw new ExecutionScopeError({code: 'EXECUTION_TARGET_CONFLICT', executed: false, message: '设备字段与资源引用归属冲突。'})
    const explicit = deviceId ?? reference
    const device = this.devices.get(explicit ?? this.resolve(agent, activation).device_id)
    if (!device?.connected) throw new ExecutionScopeError({code: 'EXECUTION_TARGET_UNAVAILABLE', executed: false, message: '原执行设备不可用。'})
    return {deviceId: device.device_id, connectionGeneration: device.connection_generation, executorGeneration: device.executor_generation}
  }

  confirmation(agent: Agent, activation: string): ExecutionScopeError {
    return new ExecutionScopeError({ code: 'EXECUTION_CONTEXT_CONFIRMATION_REQUIRED', executed: false,
      context: this.view(agent, activation),
      message: '执行作用域发生非 Agent 显式变更。本次未执行；请先用 execution_context 明确选择设备，或在本次工具调用中填写 device_id。' })
  }

  directoryChanged(agent: Agent, path: string): void {
    this.directories.set(agent, path)
    const scope = this.scopes.get(agent)
    if (scope?.device_id === 'local' && scope.cwd !== path) { scope.cwd = path; this.invalidate(scope, '当前代理的工作目录已改变或被自动恢复') }
  }

  directoryIdentity(agent: Agent, path:string, identity:string): boolean {
    const previous=this.directoryIdentities.get(agent)
    this.directoryIdentities.set(agent,{path,identity})
    const scope=this.scopes.get(agent), changed=previous?.path===path && previous.identity!==identity
    if(scope?.device_id==='local') {
      scope.cwd_scope_id=identity
      if(changed) this.invalidate(scope,'当前工作目录的实际目录已被替换或恢复')
    }
    return changed
  }

  localIdentity(scopeId: string): void {
    if (this.local) this.setLocal(this.local.workspace_id, this.local.path, scopeId)
  }

  validate(target: ExecutionTarget, agent?: Agent): void {
    const current = this.target(target.device_id, target.workspace_id)
    if (!current?.connected || current.path !== target.path || current.scope_id !== target.scope_id || current.connection_generation !== target.connection_generation
      || current.executor_generation !== target.executor_generation
      || agent && target.cwd_scope_id && this.directoryIdentities.get(agent)?.identity!==target.cwd_scope_id) throw new ExecutionScopeError({ executed: false,
      code: 'EXECUTION_TARGET_STALE', message: '原调用的执行设备、工作区或连接代次已经失效，不会重新路由。' })
  }

  forget(agent: Agent): void { this.scopes.delete(agent); this.directories.delete(agent); this.directoryIdentities.delete(agent); this.detached.delete(agent) }

  replaceWorkspace(deviceId: string, raw: unknown): void {
    const row = record(raw); const device = this.devices.get(deviceId)
    const workspace = device?.workspaces.find(item => item.workspace_id === row.workspace_id && item.path === row.path)
    if (workspace && typeof row.scope_id === 'string') { workspace.scope_id = row.scope_id; this.refresh('设备工作区的实际目录已被替换或恢复') }
  }
}

export function installExecutionContext(ctx: Context, agent: Agent, contexts: ExecutionContexts,
  activation: () => string | undefined): void {
  const scope = () => {
    const id = activation()
    if (!id) throw new Error('当前没有有效执行任务。')
    return id
  }
  ctx.tools.register(defineTool({ name: 'execution_context',
    description: '查看或明确选择本任务的执行设备与工作区。空参数只查询，不解除待确认；临时设备覆盖不会改变这里的默认。',
    parameters: { device_id: { type: 'string', description: '明确选择的已登记设备编号；local 表示核心主机。' },
      workspace_id: { type: 'string', description: '可选的已登记执行工作区编号。' } },
    output: { schema: { type: 'object', additionalProperties: true }, render: (_args, value: Record<string, Json>) =>
      [{ type: 'text', text: JSON.stringify(value) }] },
    async execute(args, exec: ToolRunContext) {
      if (exec.agent !== agent) throw new Error('执行上下文只能由所属 Agent 使用。')
      if (args.workspace_id !== undefined && args.device_id === undefined) throw new Error('选择工作区时必须明确设备。')
      if(args.device_id==='local') {
        const directory=await ctx.get('workingDirectory')!.ensure(agent,exec.signal)
        const info=await stat(directory,{bigint:true})
        contexts.directoryChanged(agent,directory);contexts.directoryIdentity(agent,directory,`${info.dev}:${info.ino}`)
        const target=contexts.resolve(agent,scope(),'local')
        if(directory===target.path) contexts.localIdentity(`${info.dev}:${info.ino}`)
      }
      return args.device_id === undefined ? contexts.view(agent, scope()) : contexts.select(agent, scope(), args.device_id, args.workspace_id)
    } }))
  ctx.on('working-directory/access', async (request, next) => {
    const target = contexts.invocation.getStore()
    const directory = await next()
    if (request.agent === agent && target?.device_id === 'local') {
      const info=await stat(directory,{bigint:true}), identity=`${info.dev}:${info.ino}`
      const changed=contexts.directoryIdentity(agent,directory,identity)
      if(directory===target.path) contexts.localIdentity(identity)
      if(directory !== target.cwd || changed || target.cwd_scope_id && target.cwd_scope_id!==identity) {
        contexts.directoryChanged(agent, directory)
        throw contexts.confirmation(agent, scope())
      }
    }
    return directory
  })
  ctx.on('agent/disposed', ({ agent: disposed }) => { if (disposed === agent) contexts.forget(agent) })
}
