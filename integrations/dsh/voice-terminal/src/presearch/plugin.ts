/** Presearch module（预搜索独立模块）：默认关闭，独立配置、路由、存储和卸载。 */
import schema from '@deepseek-ai/schemastery'
import { credentialRef } from '@deepseek-ai/dsh-credentials'
import { resolve } from 'node:path'
import type { Volatile } from '@deepseek-ai/cordis'
import type { Context } from '../shared/services.js'
import { assertEnvelope, authorized, json, readBody, redactSensitive } from '../shared/protocol.js'
import type { Json } from '../shared/protocol.js'
import { PRESEARCH_SETTINGS_NAMESPACE } from '../shared/settings-contract.js'
import { ResearchStore } from './store.js'
import { RESEARCH_PROVIDER, ResearchAdapter } from './adapter.js'
import { PresearchService } from './service.js'
export const name = PRESEARCH_SETTINGS_NAMESPACE
export const inject = ['voiceSessionContexts', 'voiceProjections', 'agents', 'sessions', 'sessionPersistence', 'sessionProjections', 'sessionTitle', 'workspaceRegistry', 'webServer', 'llm', 'credentials', 'tools', 'systemPrompt', 'settings', 'subagents']
export const Config = schema.object({
  enabled: schema.boolean().default(false).description('独立预搜索：默认关闭，启停只回收本模块研究任务，不重启语音或代理宿主。').volatile(),
  baseUrl: schema.string().default('https://api.deepseek.com').description('baseUrl（官方接口根地址）：不含协议子路径。'),
  credentialRef: schema.string().default('DEEPSEEK_API_KEY').description('credentialRef（DSH 凭据引用）：逐请求解析，不保存密钥。'),
})
interface Config {
  enabled: Volatile<boolean> // enabled（正式设置服务持久化的实时模块开关）。
  baseUrl: string // baseUrl（接口根地址）。
  credentialRef: string // credentialRef（凭据引用）。
}
export async function apply(ctx: Context, config: Config): Promise<void> {
  interface Owner {
    service: PresearchService
    releaseAdapter: () => void
    unsubscribe?: () => void
    active: boolean
    ready: boolean
  }
  let owner: Owner | undefined, disposed = false, requested = false, changing: Promise<void> | undefined
  let startupError: string | undefined
  let options: { home: string; baseUrl: string; key: () => Promise<string> } | undefined
  const createOwner = (): Owner => {
    if (!options) {
      const home = process.env.DSH_HOME
      if (!home) throw new Error('独立研究模块需要 DSH_HOME（宿主资料目录）。')
      const baseUrl = config.baseUrl.replace(/\/+$/u, ''), address = new URL(baseUrl)
      if (address.protocol !== 'https:' || address.username || address.password || address.search || address.hash || address.pathname !== '/') throw new Error('研究接口必须使用 HTTPS 根地址。')
      const ref = credentialRef(config.credentialRef)
      const key = async () => {
        const value = await ctx.credentials.resolve(ref)
        if (!value?.value) throw new Error('研究模块尚未配置 DeepSeek（深度求索）凭据。')
        return value.value
      }
      options = { home, baseUrl, key }
    }
    const store = new ResearchStore(resolve(options.home, 'storages', 'voice-terminal-presearch.sqlite'))
    const adapter = new ResearchAdapter(options.baseUrl, options.key)
    const service = new PresearchService(ctx, store, adapter, options.baseUrl, options.key)
    try { return { service, releaseAdapter: ctx.llm.registerAdapter([RESEARCH_PROVIDER], adapter), active: true, ready: false } }
    catch (error) { store.close(); throw error }
  }
  const retire = (previous: Owner) => {
    previous.active = false; previous.ready = false; previous.unsubscribe?.()
    // close() revokes new work and cancels the old research agents before its
    // first await. No voice callback waits for the background disposal join.
    return previous.service.close()
  }
  const retireInBackground = (previous: Owner) => {
    void retire(previous).catch(error => console.error('[voice-presearch] 研究关闭失败：', redactSensitive(String(error))))
  }
  const refresh = async () => {
    if (owner && (!owner.active || !config.enabled.get())) {
      const previous = owner; owner = undefined
      try { await retire(previous) } finally { previous.releaseAdapter() }
    }
    if (disposed || !config.enabled.get() || owner) return
    const current = createOwner(); owner = current
    try {
      current.unsubscribe = await ctx.voiceSessionContexts.subscribe({
        opened: context => current.active ? current.service.opened(context) : Promise.resolve(),
        closing: (context, reason) => current.active ? current.service.closing(context, reason) : Promise.resolve(),
      })
      if (!current.active) current.unsubscribe()
      else current.ready = true
    } catch (error) {
      owner = undefined
      try { await retire(current) } finally { current.releaseAdapter() }
      throw error
    }
  }
  const schedule = () => {
    requested = true
    if (!config.enabled.get() && owner) retireInBackground(owner)
    if (changing) return
    changing = (async () => {
      while (requested && !disposed) {
        requested = false; startupError = undefined
        try { await refresh() }
        catch (error) { startupError = redactSensitive(String(error)).slice(0, 1000); console.error('[voice-presearch] 研究启停失败：', startupError) }
      }
    })().finally(() => { changing = undefined; if (requested && !disposed) schedule() })
  }
  let lastEnabled = config.enabled.get()
  ctx.on('loader/volatile-update', () => {
    const enabled = config.enabled.get()
    if (enabled === lastEnabled) return
    lastEnabled = enabled; schedule()
  })
  ctx.effect(() => async () => {
    disposed = true; requested = false
    if (owner) retireInBackground(owner)
    await changing
    if (owner) {
      const previous = owner; owner = undefined
      try { await retire(previous) } finally { previous.releaseAdapter() }
    }
  })
  ctx.effect(() => ctx.webServer.register({ kind: 'prefix', path: '/api/voice-terminal-presearch/v1', async handler(req, res) {
    if (!authorized(req)) { json(res, 401, { protocol_version: '2.0', result: 'unauthorized' }); return }
    const current = owner
    if (!config.enabled.get() || !current?.active || !current.ready) {
      if (config.enabled.get() && startupError) json(res, 422, { protocol_version: '2.0', result: 'conflict', message: startupError })
      else json(res, 200, { protocol_version: '2.0', result: 'accepted', enabled: false, value: { enabled: false, cards: [] } })
      return
    }
    if (req.method !== 'POST') { json(res, 405, { result: 'method_not_allowed' }); return }
    try {
      const body = await readBody(req, 262144); assertEnvelope(body)
      const path = new URL(req.url ?? '/', 'http://127.0.0.1').pathname.split('/').at(-1)
      if (path === 'health') { json(res, 200, { protocol_version: '2.0', result: 'accepted', enabled: true }); return }
      if (!ctx.voiceSessionContexts.current().some(context => context.rootId === body.dsh_session_id
          && context.voiceSessionId === body.voice_session_id && context.epoch === body.epoch)) throw new Error('研究会话身份或代次无效。')
      let value: unknown
      const service = current.service
      if (path === 'catalog') value = await service.execute(body.dsh_session_id, body.epoch, body.request_id, { action: 'list' })
      else if (path === 'opportunity') value = await service.notify(body.dsh_session_id, body.epoch, body.request_id,
        String(body.reason ?? 'voice_settled'), body.silent === true)
      else if (path === 'operation') value = await service.execute(body.dsh_session_id, body.epoch, body.request_id, body.input)
      else { json(res, 404, { protocol_version: '2.0', result: 'not_found' }); return }
      json(res, 200, { protocol_version: '2.0', result: 'accepted', value } as Json)
    } catch (error) { json(res, 422, { protocol_version: '2.0', result: 'conflict', message: redactSensitive(String(error)).slice(0, 1000) }) }
  } }))
  schedule()
  await changing
}
