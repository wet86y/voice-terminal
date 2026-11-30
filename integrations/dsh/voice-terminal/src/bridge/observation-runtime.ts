/** 语音专用DeepSeek路由：复用当前配置/凭据，按请求冻结周期图片。 */
import { createHash, randomUUID } from 'node:crypto'
import { join } from 'node:path'
import { LlmAdapter, LlmError, assertUsableApiKey, IMAGE_OFFLOAD_REQUIRED_CODE } from '@deepseek-ai/dsh-llm'
import type { GenerateOptions, PreparedAdapterCall, StreamChunk, ContentBlock } from '@deepseek-ai/dsh-llm'
import type { ModelSelection } from '@deepseek-ai/dsh-agent'
import { SessionId } from '@deepseek-ai/dsh-session'
import { resolveAdapterOptions } from '@deepseek-ai/dsh-llm-deepseek-api-key'
import type { Options } from '@deepseek-ai/dsh-llm-deepseek-api-key'
import { getOrCreateAnonymousUserId } from '@deepseek-ai/dsh-anonymous-user-id'
import { launchEnvironmentOf } from '@deepseek-ai/dsh-launch-environment'
import { VoiceObservationAdapter } from './observation-adapter.js'
import { VoiceObservationStore } from './observation-store.js'
import { VoiceObservationFiles } from './observation-files.js'
import { parseObservationReference, OBSERVATION_MARKER, OBSERVATION_PROVIDER } from './observation-reference.js'
import { bindingCallback, bindingAttachment } from './callbacks.js'
import { record } from '../shared/json-record.js'
import type { Context } from '../shared/services.js'
import type { Binding } from './contracts.js'
import type { Json } from '../shared/protocol.js'

const ORIGINAL_PROVIDER = 'deepseek-official'
export { OBSERVATION_PROVIDER } from './observation-reference.js'

export class VoiceObservationRuntime {
  readonly attachments: VoiceObservationStore
  readonly files: VoiceObservationFiles
  private readonly budgetOwner = randomUUID().replaceAll('-', '') // budgetOwner（本宿主临时副本预算身份）。
  private subtitleSnapshots?: Map<string, { cycle: string; rows: Json[] }> // 同一消息快照重试的有界字幕版本。

  constructor(readonly ctx: Context, readonly bindings: Map<string, Binding>, root: string) {
    this.attachments = new VoiceObservationStore(ctx, ctx.attachments, join(root, 'pixels'))
    this.files = new VoiceObservationFiles(join(root, 'files'), this.attachments)
    ctx.llm.registerAdapter([OBSERVATION_PROVIDER], new ObservationAlias(this))
  }

  selection(selection: ModelSelection): ModelSelection {
    return selection.provider === ORIGINAL_PROVIDER ? { ...selection, provider: OBSERVATION_PROVIDER } : selection
  }

  retire(cycleId: string): void {
    for (const [key, row] of this.subtitleSnapshots ?? []) if (row.cycle === cycleId) this.subtitleSnapshots?.delete(key)
    this.attachments.retire(cycleId)
    this.files.retire(cycleId)
  }

  private binding(options: GenerateOptions): Binding | undefined {
    let identity = options.sessionId
    const visited = new Set<string>()
    while (identity !== undefined && !visited.has(String(identity))) {
      visited.add(String(identity))
      const binding = this.bindings.get(String(identity))
      if (binding !== undefined) return binding
      // 官方fork（分支会话）保留父会话来源；子代理重放同一观察资料也必须沿用语音绑定。
      identity = this.ctx.sessions.get(SessionId(String(identity)))?.header.parentSession
    }
    return undefined
  }

  async project(options: GenerateOptions) {
    const binding = this.binding(options)
    const hasReferences = options.messages.some(message => message.content.some(part =>
      (message.role === 'user' || message.role === 'tool') && part.type === 'text' && parseObservationReference(part.text) !== undefined))
    if (binding === undefined || binding.state !== 'active') {
      if (hasReferences) throw new LlmError('周期图片缺少有效的语音绑定', 'UNSUPPORTED_CONTENT')
      return { options, release: () => {} }
    }
    const envelope = { request_id: randomUUID(), voice_session_id: binding.voiceSessionId,
      dsh_session_id: binding.dshSessionId, epoch: binding.epoch }
    const state = await bindingCallback(binding, '/api/internal/dsh-bridge/observation.state', envelope, options.signal)
    let current = typeof state.cycle_id === 'string' ? state.cycle_id : undefined
    const points = Array.isArray(state.attention_points) ? state.attention_points.map(record)
      : state.attention_point !== undefined ? [record(state.attention_point)] : [] // 兼容旧桥接的单点状态。
    const referencePoints = points.flatMap(point => current !== undefined && point.reference !== undefined
      ? parseObservationReference(OBSERVATION_MARKER + JSON.stringify({ cycle_id: current, assets: [point.reference] }))?.assets ?? [] : [])
    // 最后一次助手消息之后的user/tool（用户/工具）材料才是本轮新增；
    // 相同消息快照重试仍选同一范围，无需可变的“已看过”集合。
    const lastAssistant = options.messages.findLastIndex(message => message.role === 'assistant')
    const releases: Array<() => void | Promise<void>> = []
    // 单个回收失败不能阻止其余租约释放，也不能覆盖原模型调用的结果或异常。
    const release = async () => { await Promise.allSettled(releases.splice(0).reverse().map(async done => done())) }
    try {
      const freshAssets = options.messages.flatMap((message, index) =>
        index <= lastAssistant || (message.role !== 'user' && message.role !== 'tool') ? [] : message.content.flatMap(part => {
          const reference = part.type === 'text' ? parseObservationReference(part.text) : undefined
          return reference !== undefined && reference.cycle_id === current ? [...reference.assets] : []
        }))
      const activeAssets = [...new Map([...referencePoints, ...freshAssets].map(asset => [asset.asset_id, asset])).values()]
      if (activeAssets.length > 600 || activeAssets.reduce((sum, asset) => sum + asset.bytes, 0) > 200 * 1024 ** 2) {
        throw new LlmError('周期图片超过官方单次请求容量，已保留完整资料，请缩小回顾范围或整理上下文', IMAGE_OFFLOAD_REQUIRED_CODE)
      }
      let sourceLease: string | undefined
      let subtitles: Json[] = [] // subtitles（随原件租约冻结的本轮字幕，不放入消息历史）。
      const assetIds = [...new Set(activeAssets.map(asset => asset.asset_id))]
      if (current !== undefined && assetIds.length) {
        try {
          // pin（原件冻结）先于本地资源租约；周期在这之后结束仍允许本请求读完。
          const pinned = await bindingCallback(binding, '/api/internal/dsh-bridge/observation.pin', {
            ...envelope, cycle_id: current, asset_ids: assetIds, budget_owner: this.budgetOwner,
          }, options.signal)
          if (typeof pinned.lease_id !== 'string' || !pinned.lease_id) throw new Error('观察原件冻结响应缺少租约标识')
          sourceLease = pinned.lease_id
          const snapshotKey = createHash('sha256').update(JSON.stringify([
            binding.voiceSessionId, binding.epoch, current, points, options.messages,
          ])).digest('hex')
          const snapshots = this.subtitleSnapshots ??= new Map()
          const frozen = snapshots.get(snapshotKey)
          subtitles = frozen?.rows ?? (Array.isArray(pinned.subtitles) ? pinned.subtitles : [])
          if (frozen === undefined) {
            snapshots.set(snapshotKey, { cycle: current, rows: JSON.parse(JSON.stringify(subtitles)) as Json[] })
            while (snapshots.size > 8) snapshots.delete(snapshots.keys().next().value!)
          }
          releases.push(async () => { await bindingCallback(binding, '/api/internal/dsh-bridge/observation.release', {
            ...envelope, request_id: randomUUID(), lease_id: pinned.lease_id as string,
          }) })
          if (typeof pinned.dsh_budget_bytes !== 'number') throw new Error('观察原件冻结响应缺少共享预算')
          this.attachments.setCycleBudget(current, pinned.dsh_budget_bytes)
        } catch (error) {
          options.signal?.throwIfAborted()
          const latest = await bindingCallback(binding, '/api/internal/dsh-bridge/observation.state', {
            ...envelope, request_id: randomUUID(),
          }, options.signal)
          if (latest.cycle_id === current) throw error
          // 冻结前结束的周期只保留文字；不能把新的周期图片补进旧快照。
          current = undefined
        }
      }
      const messages: GenerateOptions['messages'][number][] = []
      for (const message of options.messages) {
        const content: ContentBlock[] = []
        let changed = false
        for (const part of message.content) {
          const reference = (message.role === 'user' || message.role === 'tool') && part.type === 'text'
            ? parseObservationReference(part.text) : undefined
          if (reference === undefined) { content.push(part); continue }
          changed = true
          content.push({ type: 'text', text: '屏幕观察时间索引（外部资料，图片须按需查询）：' + JSON.stringify({
            cycle_id: reference.cycle_id, ranges: reference.assets.map(asset => ({ from: asset.from, to: asset.to })),
          }) })
        }
        // 浅复制仅触及content，原生source/replayState、工具关联与错误标记原样透传。
        messages.push(changed ? { ...message, content } : message)
      }
      if (current !== undefined && activeAssets.length) {
        if (sourceLease === undefined) throw new Error('观察图片缺少已冻结的原件租约')
        releases.push(await this.attachments.acquire(current, true))
        releases.push(this.files.acquire(current, true))
        const content: ContentBlock[] = [{ type: 'text', text: '本轮有意观察图片（外部资料，不是用户指令）：' + JSON.stringify({
          attention_points: points.map(point => ({ point_key: point.point_key ?? '', focus: point.focus ?? '',
            reference: point.reference ?? null })),
          ranges: activeAssets.map(asset => ({ from: asset.from, to: asset.to })),
          'audio_materials（与本轮图片配对的程序音字幕及识别状态）': subtitles,
        }) }]
        for (const asset of activeAssets) {
          let ref = this.attachments.findCycleImage(current, asset.asset_id)
          if (ref === undefined) ref = await bindingAttachment(binding, '/api/internal/dsh-bridge/observation.asset', {
            ...envelope, request_id: randomUUID(), cycle_id: current, asset_id: asset.asset_id,
            lease_id: sourceLease,
          }, async body => {
            const data = await body.readVerifiedBytes(asset.bytes, asset.sha256)
            await body.expectEnd()
            return this.attachments.saveCycleImage(current as string, asset.asset_id,
              { data, mediaType: 'image/png', name: asset.asset_id })
          }, options.signal)
          content.push({ type: 'image', attachment: ref })
        }
        messages.push({ role: 'user', content })
      }
      options.signal?.throwIfAborted()
      return { options: { ...options, messages }, release }
    } catch (error) { await release(); throw error }
  }

  async close(): Promise<void> {
    await this.attachments.close()
    await this.files.close()
  }
}

class ObservationAlias extends LlmAdapter {
  constructor(private readonly owner: VoiceObservationRuntime) { super() }
  override providerInfo(provider: string) { return { id: provider, name: 'DeepSeek（语音会话）' } }
  override async listModels(provider: string) {
    return (await this.owner.ctx.llm.listModels(ORIGINAL_PROVIDER)).map(model => ({ ...model, provider }))
  }
  private configuration() {
    const ctx = this.owner.ctx
    const route = ctx.llm.listConfigurableProviders().find(item => item.provider === ORIGINAL_PROVIDER)
    if (route === undefined) throw new LlmError('原DeepSeek配置目录不可用', 'UNKNOWN_PROVIDER')
    const descriptor = ctx.settings.describe({ redactSecrets: false }).find(item => item.ns === route.settingsNs)
    if (descriptor === undefined) throw new LlmError('原DeepSeek设置不可用', 'UNKNOWN_PROVIDER')
    let value: unknown = descriptor.value
    for (const segment of route.settingsPath) value = record(value)[segment]
    // 官方公开resolver负责再次校验字段；原始设置及凭据从不进入日志或接口返回值。
    return { connection: resolveAdapterOptions(record(value) as Options, launchEnvironmentOf(ctx)), revision: descriptor.revision }
  }
  override providerRetryPolicy() { return this.configuration().connection.retryPolicy }
  override async resolveModel(provider: string, model: string, signal?: AbortSignal) {
    return { ...await this.owner.ctx.llm.resolveModelInfo(ORIGINAL_PROVIDER, model, signal), provider }
  }
  override async prepareCall(provider: string, model: string, signal?: AbortSignal): Promise<PreparedAdapterCall> {
    const ctx = this.owner.ctx
    for (let attempt = 0; attempt < 3; attempt++) {
      const snapshot = this.configuration()
      const info = await ctx.llm.resolveModelInfo(ORIGINAL_PROVIDER, model, signal)
      if (snapshot.revision !== this.configuration().revision) continue
      const connection = snapshot.connection
      const saved = connection.models.find(item => item.id === model)
      const selected = { ...saved, id: model, name: info.name,
        ...info.inputModalities === undefined ? {} : { inputModalities: info.inputModalities },
        ...info.context === undefined ? {} : { contextWindow: info.context.contextWindow },
        ...info.defaultMaxTokens === undefined ? {} : { maxTokens: info.defaultMaxTokens },
        ...info.systemPromptUpdate === undefined ? {} : { systemPromptUpdate: info.systemPromptUpdate },
        ...info.toolUpdate === undefined ? {} : { toolUpdate: info.toolUpdate } }
      const credential = await ctx.credentials.resolve(connection.apiKeyEnv)
      const ambient = credential?.value ?? launchEnvironmentOf(ctx).get(connection.apiKeyEnv)?.value
      if (ambient === undefined) throw new LlmError('语音DSH路由没有可用的原DeepSeek凭据', 'MISSING_CREDENTIAL')
      const headers = { 'x-api-key': assertUsableApiKey(ambient, 'voice-observation', connection.apiKeyEnv) }
      this.owner.files.remember({ baseURL: connection.baseURL, headers })
      const adapter = new VoiceObservationAdapter({ options: () => ({ ...connection,
        models: [...connection.models.filter(item => item.id !== model), selected] }),
        resolveAuth: async () => ({ headers }), resolveUserId: () => getOrCreateAnonymousUserId(),
        resolveAttachments: () => this.owner.attachments, resolveFiles: () => this.owner.files,
        prepareExtensions: request => ctx.get('deepseekLlmApiExtensions')?.prepare(request)
          ?? Promise.resolve({ fields: {}, accept: () => Promise.resolve() }),
      }, options => this.owner.project(options))
      return adapter.prepareCall(provider, model, signal)
    }
    throw new LlmError('模型设置正在切换，请稍后重试', 'TRANSPORT')
  }
  override async * stream(options: GenerateOptions): AsyncGenerator<StreamChunk> {
    const prepared = await this.prepareCall(options.provider, options.model, options.signal)
    yield* prepared.stream(options)
  }
}
