import assert from 'node:assert/strict'
import test from 'node:test'
import { createRequire } from 'node:module'
import { dependencyManifest } from '../bundle-paths.mjs'
import { randomUUID } from 'node:crypto'

process.env.VOICE_DSH_BRIDGE_TOKEN = 'isolated-persistent-session'
const build = '../../../../../.local/build/dsh/bundles/voice-terminal-test'
const require = createRequire(dependencyManifest)
const { Session, SessionId } = require('@deepseek-ai/dsh-session')
const { createBridgeRoute } = await import(`${build}/lib/bridge/http.js`)
const { voiceBoundaryProjection } = await import(`${build}/lib/bridge/session-lifecycle.js`)
const { voiceContextProjection } = await import(`${build}/lib/bridge/image-history.js`)
const { voiceScope } = await import(`${build}/lib/shared/voice-scope.js`)
const { markPrivateResearchAgent } = await import(`${build}/lib/shared/voice-session-context.js`)
const { TOKEN } = await import(`${build}/lib/shared/protocol.js`)

function fixture() {
  let session = Session.create(SessionId('dsh'))
  session.append('system/message', { turn: 1, step: 1, message: {
    id: 'system', role: 'system', source: { kind: 'system-prompt' }, content: [{ type: 'text', text: '保留系统指令' }],
  } }, { surfaceOp: 'append' })
  let flush = true, missing = false, statError, creates = 0, beforeMaintenance, disposed = 0, resumeError, descendants = []
  const agentsById = new Map()
  const archived = [], bindings = new Map()
  const agent = { get session() { return session }, status: 'idle',
    inject(message) { session.append('user/message', message, { surfaceOp: 'append' }) },
    cancel() {}, whenIdle: async () => {}, runMaintenance: async task => {
      await beforeMaintenance?.()
      return task(new AbortController().signal)
    },
    inbox: { replace: () => false, remove: () => false } }
  const handle = { agent, async dispose() { disposed++ } }
  const workspace = { id: 'workspace', path: process.cwd(), status: async () => 'ok', attachSession: async () => {} }
  const ctx = {
    agents: { get: id => agentsById.get(id), create: async () => { creates++; return handle }, resume: async () => {
      if (resumeError) throw resumeError
      return handle
    } },
    agentPresets: { resolve: async () => ({ id: 'shadow-agent' }) },
    agentDefaultModel: { currentSelection: () => ({ provider: 'test', model: 'test' }) },
    sessionTitle: { rename() {} }, sessions: { flush: async () => flush },
    voiceProjections: {
      boundary: { stateOf: () => session.snapshotEvents().reduce((state, event) => voiceBoundaryProjection.apply(state, event), null) },
      context: { stateOf: () => session.snapshotEvents().reduce((state, event) => voiceContextProjection.apply(state, event), voiceContextProjection.init()) },
    },
    workspaceRegistry: { archivedSessionIds: archived, resolveByPath: async () => workspace,
      archiveSession: async id => { if (!archived.includes(id)) archived.push(id) } },
    get: key => key === 'subagents' ? { listDescendants: async () => descendants } : key === 'sessionPersistence' ? { stat: async () => {
      if (statError) throw statError
      return missing ? undefined : { header: session.header }
    } } : undefined,
  }
  const route = createBridgeRoute(ctx, { routePrefix: '/bridge', maxBodyBytes: 1000000 }, bindings,
    Promise.resolve({ settings: { get: () => ({}), update: async () => {} } }), () => undefined)
  const envelope = extra => ({ protocol_version: '2.0', control_generation: 0, request_id: randomUUID(),
    voice_session_id: 'voice-old', dsh_session_id: 'dsh', epoch: 1, ...extra })
  async function call(path, body = envelope()) {
    const request = { method: 'POST', url: `/bridge/${path}`,
      headers: { authorization: `Bearer ${TOKEN}`, 'content-type': 'application/json' },
      socket: { remoteAddress: '127.0.0.1' }, async *[Symbol.asyncIterator]() { yield Buffer.from(JSON.stringify(body)) } }
    const response = { statusCode: 200, setHeader() {}, end(value) { this.body = JSON.parse(value) } }
    await route.handler(request, response)
    return response
  }
  return { agent, bindings, archived, envelope, call, creates: () => creates, disposed: () => disposed,
    setFlush(value) { flush = value }, setMissing() { missing = true }, setStatError(error) { statError = error },
    beforeMaintenance(action) { beforeMaintenance = action },
    setResumeError(error) { resumeError = error },
    setDescendants(value) { descendants = value },
    addAgent(value) { agentsById.set(value.id, value) },
    restore() { session = Session.create(session.id, JSON.parse(JSON.stringify(session.snapshotEvents())), session.header) } }
}

test('同会话重置持久替换模型上下文，原始证据保留并按新边界分段导出', async () => {
  const f = fixture()
  assert.equal((await f.call('session.open')).body.result, 'accepted')
  f.agent.inject({ id: 'old-input', role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: '旧正文唯一标记' }] })
  const oldScope = voiceScope(f.agent)
  const body = f.envelope({ target_voice_session_id: 'voice-new', target_epoch: 2 })
  assert.equal((await f.call('session.reset', body)).body.result, 'accepted')
  assert.equal(f.creates(), 1)
  assert.equal(f.disposed(), 1, '释放旧执行作用域及其后台任务')
  assert.equal(f.agent.session.id, 'dsh')
  assert.ok(JSON.stringify(f.agent.session.snapshotEvents()).includes('旧正文唯一标记'))
  assert.ok(!JSON.stringify(f.agent.session.deriveMessages()).includes('旧正文唯一标记'))
  assert.ok(JSON.stringify(f.agent.session.deriveMessages()).includes('保留系统指令'))
  const boundary = f.agent.session.snapshotEvents().reduce((state, event) => voiceBoundaryProjection.apply(state, event), null)
  assert.deepEqual(voiceBoundaryProjection.wire.view(boundary), {
    voice_session_id: 'voice-new', epoch: 2, record_start: boundary.record_start,
  }, '沿原生投影发布界面重置边界，不暴露请求摘要')
  assert.equal(voiceBoundaryProjection.wire.summary, false, '边界不进入普通会话列表摘要')
  assert.deepEqual(oldScope, { voice_session_id: 'voice-old', epoch: 1 })
  assert.deepEqual(voiceScope(f.agent), { voice_session_id: 'voice-new', epoch: 2 })
  const current = extra => f.envelope({ voice_session_id: 'voice-new', epoch: 2, ...extra })
  const exported = await f.call('session.export', current({ export_id: 'segment-new' }))
  assert.ok(exported.body.record_start > 0)
  assert.ok(!JSON.stringify(exported.body.records).includes('旧正文唯一标记'))
  assert.equal(exported.body.record_end - exported.body.record_start, exported.body.total)
  assert.equal((await f.call('wake', f.envelope({ context_revision: 0 }))).body.result, 'not_found')
  f.restore()
  f.bindings.clear()
  assert.equal((await f.call('session.resume', current())).body.result, 'accepted')
  assert.ok(!JSON.stringify(f.agent.session.deriveMessages()).includes('旧正文唯一标记'))
  assert.equal((await f.call('session.export', current({ export_id: 'restored-segment' }))).body.record_start, exported.body.record_start)
})

test('普通旧子会话原生归档，插件持有的私有代理由生命周期统一重置', async () => {
  const f = fixture()
  await f.call('session.open')
  const monitor = { id: 'monitor-child' }
  markPrivateResearchAgent(monitor)
  f.addAgent(monitor)
  f.setDescendants([{ kind: 'child', id: 'ordinary-child' }, { kind: 'child', id: monitor.id }])
  const result = await f.call('session.reset', f.envelope({ target_voice_session_id: 'voice-new', target_epoch: 2 }))
  assert.equal(result.body.result, 'accepted')
  assert.deepEqual(f.archived, ['ordinary-child'])
})

test('扩展代理未确认上下文重置时不确认成功，同一边界可继续提交', async () => {
  const f = fixture()
  await f.call('session.open')
  let fail = true, opened = 0
  f.bindings.get('dsh').contextPort = { closing: async () => {}, opened: async strict => {
    assert.equal(strict, true); opened++
    if (fail) throw new Error('监控上下文落盘未确认')
  } }
  const body = f.envelope({ target_voice_session_id: 'voice-new', target_epoch: 2 })
  assert.equal((await f.call('session.reset', body)).statusCode, 400)
  assert.equal(f.bindings.get('dsh').state, 'resetting')
  fail = false
  assert.equal((await f.call('session.reset', body)).body.result, 'duplicate')
  assert.equal(f.bindings.get('dsh').state, 'active')
  assert.equal(opened, 2)
  assert.equal(f.agent.session.snapshotEvents().filter(event => event.data?.source?.voice_session_boundary).length, 1)
})

test('上下文替换落盘失败后可重试，同一边界只写一次且重复回执不清除新运行', async () => {
  const f = fixture()
  await f.call('session.open')
  const body = f.envelope({ target_voice_session_id: 'voice-new', target_epoch: 2 })
  f.setFlush(false)
  assert.equal((await f.call('session.reset', body)).statusCode, 400)
  assert.equal(f.bindings.get('dsh').state, 'resetting')
  const count = () => f.agent.session.snapshotEvents().filter(event => event.data?.source?.voice_session_boundary).length
  assert.equal(count(), 1)
  f.setFlush(true)
  assert.equal((await f.call('session.reset', body)).body.result, 'duplicate')
  assert.equal(count(), 1)
  const binding = f.bindings.get('dsh')
  binding.activationId = 'new-activation'
  binding.revision = 10
  assert.equal((await f.call('session.reset', body)).body.result, 'duplicate')
  assert.equal(binding.activationId, 'new-activation')
  assert.equal(binding.revision, 10)
  assert.equal((await f.call('session.reset', { ...body, target_voice_session_id: 'different' })).body.result, 'conflict')
})

test('远端完成重置后进程退出，可按旧身份恢复同一提交而不再次追加边界', async () => {
  const f = fixture()
  await f.call('session.open')
  const body = f.envelope({ target_voice_session_id: 'voice-new', target_epoch: 2 })
  await f.call('session.reset', body)
  f.restore()
  f.bindings.clear()
  assert.equal((await f.call('session.resume', f.envelope({ archive_only: true }))).body.result, 'accepted')
  assert.equal((await f.call('session.reset', body)).body.result, 'duplicate')
  assert.equal(f.bindings.get('dsh').voiceSessionId, 'voice-new')
  assert.equal(f.agent.session.snapshotEvents().filter(event => event.data?.source?.voice_session_boundary).length, 1)
})

test('明确消失和原生归档有独立失效原因，保留归档状态且不自动重建原身份', async () => {
  for (const reason of ['session_missing', 'session_archived']) {
    const f = fixture()
    await f.call('session.open')
    if (reason === 'session_missing') f.setMissing()
    else {
      f.archived.push('dsh')
      assert.equal((await f.call('session.state', f.envelope({ archive_only: true }))).body.result, 'accepted')
    }
    const response = await f.call('session.state')
    assert.equal(response.body.result, 'not_found')
    assert.equal(response.body.reason, reason)
    assert.equal(f.bindings.size, 0)
    assert.equal(f.creates(), 1)
    assert.equal((await f.call('session.resume')).body.reason, reason)
    assert.deepEqual(f.archived, reason === 'session_archived' ? ['dsh'] : [])
  }
})

test('持久记录的读取错误不伪装为会话消失，也不释放原绑定', async () => {
  const f = fixture()
  await f.call('session.open')
  f.setStatError(new Error('记录读取失败'))
  const response = await f.call('session.state')
  assert.equal(response.statusCode, 400)
  assert.equal(response.body.result, 'conflict')
  assert.equal(response.body.reason, undefined)
  assert.equal(f.bindings.size, 1)
})

test('结算期间手动归档时返回明确失效原因，不向原会话写入新上下文边界', async () => {
  const f = fixture()
  await f.call('session.open')
  f.beforeMaintenance(() => f.archived.push('dsh'))
  const response = await f.call('session.reset', f.envelope({ target_voice_session_id: 'voice-new', target_epoch: 2 }))
  assert.equal(response.body.reason, 'session_archived')
  assert.equal(f.bindings.size, 0)
  assert.equal(f.agent.session.snapshotEvents().filter(event => event.data?.source?.voice_session_boundary).length, 0)
  assert.deepEqual(f.archived, ['dsh'])
})

test('归档准备的执行作用域恢复失败后，可继续原准备请求且成功回执保持幂等', async () => {
  const f = fixture()
  await f.call('session.open')
  const body = f.envelope({ release_runtime: true })
  f.setResumeError(new Error('模拟执行作用域恢复失败'))
  assert.equal((await f.call('session.cancel', body)).statusCode, 400)
  assert.equal(f.bindings.get('dsh').state, 'resetting')
  assert.equal((await f.call('session.state', f.envelope({ archive_only: true }))).body.result, 'accepted')
  f.setResumeError(undefined)
  assert.equal((await f.call('session.cancel', body)).body.result, 'accepted')
  const disposals = f.disposed()
  assert.equal((await f.call('session.cancel', body)).body.result, 'duplicate')
  assert.equal(f.disposed(), disposals)
  assert.equal(f.bindings.get('dsh').runtimePrepared, true)
  assert.equal(f.creates(), 1)
})


test('压缩专用冷恢复只接回已有根，普通输入才激活正式上下文', async () => {
  const f = fixture()
  const managed = () => f.agent.session.snapshotEvents().filter(e => e.type === 'user/message'
    && JSON.stringify(e.data).includes('MANAGED VOICE SHADOW INSTRUCTIONS')).length
  assert.equal((await f.call('session.resume', f.envelope({ compact_only: true }))).body.result, 'accepted')
  assert.equal(managed(), 0)
  assert.equal(typeof f.bindings.get('dsh').resumeForInput, 'function')
  const input = f.envelope({ context_revision: 1, frames: [] })
  const accepted = (await f.call('context.snapshot', input)).body
  assert.equal(accepted.result, 'accepted', JSON.stringify(accepted))
  assert.equal(managed(), 1)
  assert.equal(f.bindings.get('dsh').resumeForInput, undefined)
  assert.equal((await f.call('context.snapshot', input)).body.result, 'duplicate')
  assert.equal(managed(), 1)
})
