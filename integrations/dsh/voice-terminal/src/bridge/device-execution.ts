import { randomUUID, createHash } from 'node:crypto'
import { win32, posix } from 'node:path'
import type { ToolDefinition, ToolExecution, ToolRunContext } from '@deepseek-ai/dsh-tools'
import { mkdtemp, rm, stat } from 'node:fs/promises'
import { createReadStream, createWriteStream } from 'node:fs'
import { statSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, basename } from 'node:path'
import { pipeline } from 'node:stream/promises'
import { Readable } from 'node:stream'
import { AttachmentId, type FileAttachmentRef } from '@deepseek-ai/dsh-attachment'
import type {} from '@deepseek-ai/dsh-skill'
import type {} from '@deepseek-ai/dsh-sandbox-policy'
import type {} from '@deepseek-ai/dsh-working-directory'
import type {} from '@deepseek-ai/dsh-shell'
import type { ExecutionTarget } from '../shared/execution.js'
import type { Json } from '../shared/protocol.js'
import { BRIDGE_PROTOCOL_VERSION } from '../shared/protocol.js'
import { record } from '../shared/json-record.js'
import type { Binding } from './contracts.js'
import { bindingCallback } from './callbacks.js'
import { streamCallback } from '../shared/callback.js'
import { ExecutionContexts, installExecutionContext } from './execution-context.js'
import type { Agent } from '@deepseek-ai/dsh-agent'
import type { Context } from '../shared/services.js'
import { researchFileProfile, type ResearchMaterial } from '../shared/research-materials.js'

export const ROUTED_TOOLS = ['read', 'read_image', 'write', 'edit', 'glob', 'grep', 'pwsh', 'bash',
  'office_render', 'office_convert', 'office_recalculate']

declare module '@deepseek-ai/dsh-jobs' {interface JobKindMap {'device-command':'device-command'}}

/** 每笔调用固定路由；代次、路径和授权归属不会随下一次默认目标变化而改变。 */
export class DeviceExecution {
  readonly contexts = new ExecutionContexts()
  private readonly targets = new WeakMap<ToolExecution, ExecutionTarget>()
  private readonly installed = new WeakSet<Agent>()
  private readonly installedIds = new Set<string>()
  private readonly documents = new Map<string, {directory: string; path: string; bytes: number; users: number; retired?: boolean}>()
  private readonly sourceVersions = new Map<string, {version: string; key: string}>()
  private documentGeneration = 0
  private readonly researchSources = new Map<string, ResearchMaterial>()
  constructor(private readonly binding: Binding, private readonly ctx: Context) {
    binding.execution = this.contexts
    binding.executionAgent = id => !!id && this.installedIds.has(id)
    binding.resolveExecutionDevice = (exec, deviceId, reference) => {
      if (!exec.agent || !binding.activationId) throw new Error('没有当前执行任务。')
      return this.contexts.deviceSelection(exec.agent, binding.activationId, deviceId, reference)
    }
    binding.executionTarget = (exec, deviceId) => {
      if (!exec.agent || !binding.activationId || !this.installed.has(exec.agent)) throw new Error('执行代理没有此设备作用域。')
      return this.contexts.deviceSelection(exec.agent, binding.activationId, deviceId)
    }
    binding.fileWriteNeedsApproval = (exec, deviceId, path) => {
      if (!exec.agent || !binding.activationId) throw new Error('没有当前执行任务。')
      let target: ExecutionTarget
      try { target = this.contexts.resolve(exec.agent, binding.activationId, deviceId) } catch { return true }
      const mode = exec.agent.ctx.get('sandboxPolicy')?.resolve({session: exec.agent.session}).mode
      return mode === 'read-only' || !insideWorkspace(target, path)
    }
  }

  install(agent: Agent): void {
    if (this.installed.has(agent)) return
    this.installed.add(agent)
    this.installedIds.add(String(agent.id))
    if (agent.id === this.binding.dshSessionId) agent.ctx.effect(() => () => this.retireDocuments())
    const directory = agent.ctx.get('workingDirectory')?.get(agent.session)
    if (directory) {
      this.contexts.directoryChanged(agent, directory)
      try {const info=statSync(directory,{bigint:true});this.contexts.directoryIdentity(agent,directory,`${info.dev}:${info.ino}`)} catch {this.contexts.directoryIdentity(agent,directory,'unavailable')}
    }
    if (directory && agent.id === this.binding.dshSessionId) {
      const workspace = this.ctx.get('workspaceRegistry')?.list().find(workspace => workspace.path === (agent.session.header?.cwd ?? directory))
      const root = workspace?.path ?? agent.session.header?.cwd ?? directory
      const info = statSync(root,{bigint:true})
      this.contexts.setLocal(String(workspace?.id ?? 'local'), root, `${info.dev}:${info.ino}`)
    }
    installExecutionContext(agent.ctx, agent, this.contexts, () => this.binding.activationId)
    agent.ctx.on('session/event', (session, event) => {
      if (session === agent.session && event.type === 'working-directory/change') {
        const path = agent.ctx.get('workingDirectory')?.get(session)
        if (path) this.contexts.directoryChanged(agent, path)
      }
    })
  }

  async prepare(exec: ToolExecution): Promise<ExecutionTarget> {
    const prior = this.targets.get(exec)
    if (prior) { this.contexts.validate(prior,exec.agent); return prior }
    if (!exec.agent || !this.binding.activationId) throw new Error('没有有效的执行任务。')
    const args = record(exec.arguments)
    let target = this.contexts.resolve(exec.agent, this.binding.activationId,
      typeof args.device_id === 'string' ? args.device_id : undefined)
    this.targets.set(exec, target)
    if (target.device_id === 'local') {
      await this.contexts.invocation.run(target, () => exec.agent!.ctx.get('workingDirectory')!.ensure(exec.agent!, exec.signal))
      target = this.contexts.resolve(exec.agent,this.binding.activationId,typeof args.device_id==='string'?args.device_id:undefined)
      this.targets.set(exec,target)
    } else if (!target.capabilities.includes('execution_v1')) throw new Error('该客户端未登记 execution_v1 执行能力，请更新客户端。')
    return target
  }

  target(exec: ToolExecution): ExecutionTarget | undefined { return this.targets.get(exec) }

  async captureResearchFiles(paths: string[], exec: ToolRunContext): Promise<ResearchMaterial[] | undefined> {
    if (paths.length > 20) throw new Error('单次研究最多 20 份文档。')
    const target = await this.prepare(exec)
    if (target.device_id === 'local') return undefined
    if (!this.binding.transferFile) throw new Error('设备文件通道未就绪。')
    const results = await Promise.allSettled(paths.map(async argument => {
      if (!insideWorkspace(target, argument)) throw new Error('预搜索指定文件必须位于所选设备的当前工作区。')
      const path = executionPath(target, argument), origin = JSON.stringify([target.device_id, target.workspace_id, path])
      const cached = this.researchSources.get(origin)
      const result = await this.binding.transferFile!({action: 'read', device_id: target.device_id, path,
        max_bytes: researchFileProfile(path).maximumBytes,
        _execution_context: {workspace_id: target.workspace_id, scope_id: target.scope_id},
        ...(cached ? {known_version: cached.version} : {})}, exec)
      if (result.code === 'EXECUTION_CONTEXT_CHANGED') {
        this.contexts.replaceWorkspace(target.device_id, result.workspace)
        throw this.contexts.confirmation(exec.agent!, this.binding.activationId!)
      }
      if (result.not_modified === true && cached) return {...cached, argument}
      const file = record(result.attachment)
      if (typeof file.attachmentId !== 'string' || typeof file.name !== 'string' || typeof file.bytes !== 'number') throw new Error('指定研究文档未交付有效的服务端附件。')
      const source: ResearchMaterial = {argument, source_path: path, device_id: target.device_id, workspace_id: target.workspace_id,
        version: typeof result.source_version === 'string' ? result.source_version : file.attachmentId,
        attachment: {attachmentId: AttachmentId(file.attachmentId), name: file.name, bytes: file.bytes}}
      this.researchSources.delete(origin); this.researchSources.set(origin, source)
      if (this.researchSources.size > 64) this.researchSources.delete(this.researchSources.keys().next().value!)
      return source
    }))
    const failed = results.find(row => row.status === 'rejected')
    if (failed?.status === 'rejected') throw failed.reason
    return results.map(row => (row as PromiseFulfilledResult<ResearchMaterial>).value)
  }

  /** 共用正式文件传输和官方文档处理；模型从不接触服务端暂存参数。 */
  async document(exec: ToolRunContext, args: Record<string, Json>, implementation: ToolDefinition): Promise<unknown> {
    const target = await this.prepare(exec)
    const source = executionPath(target, String(args.input ?? args.file_path))
    if (!this.binding.transferFile || !this.binding.attachments) throw new Error('设备文件传输或附件服务未就绪。')
    const origin = JSON.stringify([target.device_id, target.workspace_id, source])
    const known = this.sourceVersions.get(origin)
    const previous = known && this.documents.get(known.key)
    if (previous) ++previous.users
    let received: Record<string, Json>
    try { received = await this.binding.transferFile({action: 'read', device_id: target.device_id, path: source,
      max_bytes: 1024 * 1024 * 1024, _execution_context: {workspace_id: target.workspace_id, scope_id: target.scope_id},
      ...(previous && known ? {known_version: known.version} : {})}, exec) }
    finally { if (previous) --previous.users }
    if (received.code === 'EXECUTION_CONTEXT_CHANGED') {
      this.contexts.replaceWorkspace(target.device_id, received.workspace)
      throw this.contexts.confirmation(exec.agent!, this.binding.activationId!)
    }
    const attachment = record(received.attachment)
    if (received.not_modified !== true && (typeof attachment.attachmentId !== 'string' || typeof attachment.name !== 'string' || typeof attachment.bytes !== 'number')) throw new Error('文档取回未交付有效的原始文件附件。')
    const ref: FileAttachmentRef | undefined = received.not_modified === true ? undefined : {attachmentId: AttachmentId(String(attachment.attachmentId)), name: String(attachment.name), bytes: Number(attachment.bytes)}
    const key = ref ? JSON.stringify([target.device_id, target.workspace_id, source, ref.attachmentId]) : known!.key
    let cached = this.documents.get(key)
    if (!cached) {
      if (!ref) throw new Error('文档缓存已回收；本次未执行文档处理，请重新读取原文件。')
      const generation = this.documentGeneration
      const directory = await mkdtemp(join(tmpdir(), 'voice-device-'))
      const path = join(directory, (/^[A-Za-z]:|^\\\\/.test(target.path) ? win32 : posix).basename(source))
      try { await pipeline(Readable.from(this.binding.attachments.readFileStream(ref, exec.signal)), createWriteStream(path), {signal: exec.signal}) }
      catch (error) { await rm(directory, {recursive: true, force: true}); throw error }
      if (generation !== this.documentGeneration) { await rm(directory, {recursive: true, force: true}); throw new Error('文档处理作用域已经结束。') }
      const winner = this.documents.get(key)
      if (winner) {
        ++winner.users
        try { await rm(directory, {recursive: true, force: true}) } finally { --winner.users }
        cached = winner
      } else { cached = {directory, path, bytes: ref.bytes, users: 0}; this.documents.set(key, cached) }
    }
    if (typeof received.source_version === 'string') this.sourceVersions.set(origin, {version: received.source_version, key})
    this.documents.delete(key); this.documents.set(key, cached)
    ++cached.users
    try {
      exec.signal.throwIfAborted()
      const value = record(await implementation.execute({...args, [exec.name === 'read_image' ? 'file_path' : 'input']: cached.path}, exec))
      if (typeof value.file === 'string') {
        const bytes = (await stat(value.file)).size
        const file = await this.binding.attachments.saveFileStream({name: basename(value.file),
          data: createReadStream(value.file), signal: exec.signal})
        const paths = /^[A-Za-z]:|^\\\\/.test(target.path) ? win32 : posix
        const output = paths.join(target.temporary_path, `voice-output-${randomUUID()}-${basename(value.file)}`)
        await this.binding.transferFile({action: 'write', device_id: target.device_id, path: output,
          _execution_context: {workspace_id: target.workspace_id, scope_id: target.scope_id},
          attachment: {attachmentId: file.attachmentId, name: file.name, bytes}}, exec)
        value.file = output
      }
      return {...value, path: source, execution_device: target.device_id, workspace_id: target.workspace_id}
    } finally {
      --cached.users
      if (cached.retired && !cached.users) {
        this.documents.delete(key); if (this.sourceVersions.get(origin)?.key === key) this.sourceVersions.delete(origin)
        await rm(cached.directory, {recursive: true, force: true})
      }
      let bytes = [...this.documents.values()].reduce((n, row) => n + row.bytes, 0)
      for (const [key, row] of this.documents) {
        if (this.documents.size <= 8 && bytes <= 1024 * 1024 * 1024) break
        if (!row.users) {
          this.documents.delete(key); bytes -= row.bytes
          for (const [origin, value] of this.sourceVersions) if (value.key === key) this.sourceVersions.delete(origin)
          await rm(row.directory, {recursive: true, force: true})
        }
      }
    }
  }

  async retireDocuments(): Promise<void> {
    ++this.documentGeneration
    this.sourceVersions.clear()
    this.researchSources.clear()
    for (const [key, row] of this.documents) {
      row.retired = true
      if (!row.users) { this.documents.delete(key); await rm(row.directory, {recursive: true, force: true}) }
    }
  }

  async invoke(exec: ToolRunContext, args: Record<string, Json>, backgroundAllowed=true): Promise<Record<string, Json>> {
    const target = await this.prepare(exec)
    this.contexts.validate(target)
    const policy = exec.agent!.ctx.get('sandboxPolicy')!.resolve({ session: exec.agent!.session })
    const file = typeof args.file_path === 'string' ? executionPath(target, args.file_path) : undefined
    const cwd = executionPath(target, typeof args.workdir === 'string' ? args.workdir : '.')
    const paths = /^[A-Za-z]:|^\\\\/.test(target.path) ? win32 : posix
    const inside = (path: string) => { const relative = paths.relative(target.path, path); return !relative.startsWith('..' + paths.sep) && relative !== '..' && !paths.isAbsolute(relative) }
    const write = exec.name === 'write' || exec.name === 'edit'
    const command = exec.name === 'pwsh' || exec.name === 'bash'
    if(command && args.run_in_background===true && !backgroundAllowed) throw new Error('本部署未启用 run_in_background。')
    if (command && (typeof args.command !== 'string' || !args.command.trim() || typeof args.description !== 'string' || !args.description.trim()
      || args.timeoutMs !== undefined && (typeof args.timeoutMs !== 'number' || !Number.isFinite(args.timeoutMs) || args.timeoutMs <= 0)
      || args.sandbox_permissions !== undefined && (typeof args.justification !== 'string' || !args.justification.trim()))) {
      throw new Error('命令、说明、超时或扩权理由不符合原生 Shell 工具契约；本次未派发。')
    }
    const widened = command && (!inside(cwd) || ['read-only', 'workspace-write', 'danger-full-access'].indexOf(String(args.sandbox_permissions)) > ['read-only', 'workspace-write', 'danger-full-access'].indexOf(policy.mode))
    const needsApproval = write && (policy.mode === 'read-only' || !!file && !inside(file)) || widened
    const category = write ? 'file_write' as const : 'elevated_run' as const
    const execute = async (signal: AbortSignal, allowOutside: boolean): Promise<Record<string, Json>> => {
      this.contexts.validate(target)
      const values={ ...args, ...(file ? {file_path: file} : {}), ...(command ? {workdir: cwd} : {}) }
      return command ? this.command({...exec,signal},target,values,allowOutside) : this.dispatch(exec,target,values,signal,allowOutside)
    }
    if (needsApproval) return this.binding.approvalJobs!.submit(exec, { toolName: exec.name, category, deviceId: target.device_id,
      operation: { device: target.device_id, workspace: target.workspace_id, args },
      ...(file ? { serialKey: 'file:' + target.device_id + ':' + file.toLowerCase() } : {}),
      reason: `请求在设备 ${target.device_id} 的工作区 ${target.workspace_id} 执行 ${exec.name}，扩大${write ? '文件写入' : '命令目录或执行'}权限。`,
      execute: signal => execute(signal, true) })
    return execute(exec.signal, policy.mode === 'danger-full-access')
  }

  private async command(exec:ToolRunContext,target:ExecutionTarget,args:Record<string,Json>,allowOutside:boolean):Promise<Record<string,Json>> {
    const registry=this.ctx.get('jobs')
    if(!registry) throw new Error('客户端命令需要现有 DSH 作业注册表。')
    exec.signal.throwIfAborted()
    const timeoutMs=this.ctx.get('shell')?.resolve({command:String(args.command),workdir:String(args.workdir),
      ...(typeof args.timeoutMs==='number'?{timeoutMs:args.timeoutMs}:{}),onExpiry:'none'}).timeoutMs ?? Math.min(Number(args.timeoutMs??120_000),600_000)
    const controller=new AbortController(), terminal=Promise.withResolvers<Record<string,Json>>()
    void terminal.promise.catch(()=>undefined)
    let spawned=false
    const id=registry.start({kind:'device-command',owner:exec.agent!.id,label:exec.name+' · '+target.device_id+' · '+String(args.description),
      toolCall:{callId:exec.callId,rootCallId:exec.rootCallId},run:job=>({cancel:()=>controller.abort(),
        done:Promise.resolve().then(()=>this.dispatch(exec,target,{...args,timeoutMs},controller.signal,allowOutside,event=>{
          if(event.phase==='spawned') spawned=true
          if(typeof event.text==='string') {
            if(event.phase==='output') job.append(event.text,{channel:event.channel==='stderr'?'stderr':'stdout'})
            else job.updateProgress(event.text)
          }
        })).then(value=>{terminal.resolve(value);return value.aborted===true?{status:'killed' as const}:{status:'completed' as const,result:JSON.stringify(value)}})
          .catch((error:unknown)=>{terminal.reject(error);return controller.signal.aborted?{status:'killed' as const}:{status:'failed' as const,detail:error instanceof Error?error.message:String(error)}})})})
    const background={kind:'background',jobId:id,cwd:args.workdir!,execution_device:target.device_id,workspace_id:target.workspace_id}
    if(args.run_in_background===true) return background
    try {
      const view=await registry.wait(id,timeoutMs,exec.agent!.id,exec.signal)
      if(view.status==='running'||view.status==='stopping') {
        if(spawned) return {...background,kind:'promoted',timeoutMs,output:'命令继续在后台运行；使用 job_output 读取输出，job_kill 请求停止。'}
        registry.kill(id,exec.agent!.id,'timed out during preparation')
        const result=await terminal.promise
        registry.remove(id,exec.agent!.id)
        return {...result,timedOut:true,aborted:false,timeoutMs}
      }
      registry.remove(id,exec.agent!.id)
      return await terminal.promise
    } catch(error) {
      if(exec.signal.aborted) {
        registry.kill(id,exec.agent!.id,'tool call aborted')
        await terminal.promise.catch(()=>undefined)
        registry.remove(id,exec.agent!.id)
      }
      throw error
    }
  }

  private async dispatch(exec: ToolRunContext, target: ExecutionTarget, args: Record<string, Json>, signal: AbortSignal,
    allowOutside: boolean, onProgress?: (event:Record<string,Json>)=>void): Promise<Record<string, Json>> {
    signal.throwIfAborted()
    const requestId = randomUUID()
    const encoded = Buffer.from(JSON.stringify(args), 'utf8')
    if (encoded.length > 16 * 1024 * 1024) throw new Error('本次工具参数超过 16 MiB 执行传输预算；本次未派发。')
    if (encoded.length > 32 * 1024) {
      if (!this.binding.transferFile || !this.binding.attachments) throw new Error('执行参数文件通道未就绪。')
      const file = await this.binding.attachments.saveFile({name: `parameters-${requestId}.json`, data: encoded})
      const paths = /^[A-Za-z]:|^\\\\/.test(target.path) ? win32 : posix
      const path = paths.join(target.temporary_path, `parameters-${requestId}.json`)
      await this.binding.transferFile({action: 'write', device_id: target.device_id, path,
        _execution_context: {workspace_id: target.workspace_id, scope_id: target.scope_id},
        attachment: {attachmentId: file.attachmentId, name: file.name, bytes: file.bytes}}, {...exec, signal})
      signal.throwIfAborted()
      args = {_parameters_file: {path, sha256: createHash('sha256').update(encoded).digest('hex')}}
    }
    const payload = {
      protocol_version: BRIDGE_PROTOCOL_VERSION, request_id: requestId,
      voice_session_id: this.binding.voiceSessionId, dsh_session_id: this.binding.dshSessionId,
      epoch: this.binding.epoch, context_revision: this.binding.revision, activation_id: this.binding.activationId!,
      ...(this.binding.activationOrigin === 'schedule' ? {run_origin: 'schedule'} : {}),
      device_id: target.device_id, workspace_id: target.workspace_id,
      workspace_scope_id: target.scope_id,
      connection_generation: target.connection_generation, executor_generation: target.executor_generation,
      tool: exec.name, arguments: args, allow_outside_write: allowOutside,
    }
    const cancel = () => { void bindingCallback(this.binding, '/api/internal/dsh-bridge/device.execution', {
      ...payload, request_id: randomUUID(), tool: 'cancel', arguments: {job_id: requestId},
    }).catch(() => undefined) }
    signal.throwIfAborted()
    this.contexts.validate(target)
    signal.addEventListener('abort', cancel, {once: true})
    // 取消发送到执行器，但原请求等待真实终态；请求已提交不等于进程已停止。
    let result: Record<string, Json>
    const progress = (event: Record<string, Json>) => {
      if(onProgress) {onProgress(event);return}
      if (!this.binding.approvalJobs?.progress(exec, event)) this.binding.toolJobs?.progress(exec, event)
    }
    try { result = await (this.binding.callbacks ? this.binding.callbacks.stream('/api/internal/dsh-bridge/device.execution', payload, progress)
      : streamCallback('/api/internal/dsh-bridge/device.execution', payload, progress)) }
    finally { signal.removeEventListener('abort', cancel) }
    const task = record(result.task)
    if (task.status !== 'succeeded') throw new Error(JSON.stringify({ ...result, execution_device: target.device_id }))
    if (record(task.result).code === 'EXECUTION_CONTEXT_CHANGED') {
      this.contexts.replaceWorkspace(target.device_id, record(task.result).workspace)
      throw this.contexts.confirmation(exec.agent!, this.binding.activationId!)
    }
    return { execution_device: target.device_id, workspace_id: target.workspace_id, ...record(task.result) } as Record<string, Json>
  }
}

export function executionPath(target: ExecutionTarget, path: string): string {
  const paths = /^[A-Za-z]:|^\\\\/.test(target.path) ? win32 : posix
  return paths.resolve(target.cwd, path)
}

export function insideWorkspace(target: ExecutionTarget, path: string): boolean {
  const paths = /^[A-Za-z]:|^\\\\/.test(target.path) ? win32 : posix
  const relative = paths.relative(target.path, executionPath(target, path))
  return relative !== '..' && !relative.startsWith('..' + paths.sep) && !paths.isAbsolute(relative)
}
