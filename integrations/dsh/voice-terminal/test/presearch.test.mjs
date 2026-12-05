/** Research invariants（研究不变量）：验证原子提交、重启、隔离路由和官方流协议。 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'
const build = new URL('../../../../.local/build/dsh/bundles/voice-terminal-test/lib/', import.meta.url)
const { ResearchStore } = await import(new URL('presearch/store.js', build))
const { researchResult, missingResearchSources } = await import(new URL('presearch/result.js', build))
const { ResearchAdapter, INPUT_MARKER, SEARCH_LIMIT_MS } = await import(new URL('presearch/adapter.js', build))
const { VoiceSessionContexts } = await import(new URL('shared/voice-session-context.js', build))
const { bindResearchCompaction } = await import(new URL('shared/compaction.js', build))
const { ResearchFiles } = await import(new URL('presearch/files.js', build))
const { PresearchService } = await import(new URL('presearch/service.js', build))
const { apply: applyPresearch } = await import(new URL('presearch/plugin.js', build))
const { publishResearchAgent, researchAgentOptions } = await import(new URL('presearch/agent-view.js', build))
const { cardCompactionRange } = await import(new URL('presearch/card-context.js', build))
const { contextFrameHashes, freshContextFrames, voiceContextFramesOf } = await import(new URL('shared/voice-context-frames.js', build))
const { voiceContextProjection } = await import(new URL('bridge/image-history.js', build))
const hostRequire = createRequire(new URL('../../../../.local/build/dsh/source/apps/cli/package.json', import.meta.url))
const { Session, SessionId } = hostRequire('@deepseek-ai/dsh-session')
const { createMessage, createToolResultMessage } = hostRequire('@deepseek-ai/dsh-llm')
const { voiceBoundaryProjection } = await import(new URL('bridge/session-lifecycle.js', build))

test('监控复用根事实身份：拒绝不消费，压缩冷恢复不重灌，修订及新代次保留', () => {
  const session = Session.create(SessionId('monitor-cache'))
  const scope = { voiceSessionId: 'voice', epoch: 1 }
  const frames = [{ revision: 0, kind: 'session_environment', content: { date: '2026-12-05' } },
    { revision: 1, kind: 'user_input', content: { transcript: '唯一用户事实'.repeat(2000) } }]
  const ctx = { voiceProjections: { context: { stateOf: () => session.snapshotEvents().reduce(
    (state, event) => voiceContextProjection.apply(state, event), voiceContextProjection.init()) } } }
  const select = (owner = scope, values = frames) => {
    const seen = voiceContextFramesOf(ctx, session, owner)
    return freshContextFrames(owner.epoch, values, key => seen[key])
  }
  const append = values => session.append('user/message', { id: `input-${session.seq}`, role: 'user',
    source: { kind: 'plugin:voice-terminal-presearch', voice_context: { epoch: scope.epoch,
      voice_session_id: scope.voiceSessionId, frames: contextFrameHashes(scope.epoch, values) } },
    content: values.map(frame => ({ type: 'text', text: JSON.stringify(frame) })) }, { surfaceOp: 'append' })
  const prepared = select()
  assert.deepEqual(prepared, frames)
  assert.deepEqual(select(), frames, '未提交选择不能提前推进投影')
  const original = append(prepared).seq
  for (let i = 0; i < 70; i++) assert.deepEqual(select(), [], '重复完整快照不能膨胀历史')
  session.append('user/message', { id: 'summary', role: 'user', source: { kind: 'user' },
    content: [{ type: 'text', text: '摘要保留唯一用户事实' }] },
    { surfaceOp: { op: 'replace', startSeq: original, endSeq: original }, sourceEventSeqs: [original] })
  assert.doesNotMatch(JSON.stringify(session.deriveMessages()), /唯一用户事实唯一用户事实/u)
  assert.deepEqual(select(), [], '从完整日志冷恢复身份，不能因模型表面已压缩而重灌')
  const changed = [{ ...frames[0], content: { date: '2026-12-06' } }, frames[1],
    { revision: 2, kind: 'asr_refinement', content: { refined_text: '保留精修修订' } }]
  assert.deepEqual(select(scope, changed), [changed[0], changed[2]])
  append(select(scope, changed))
  assert.deepEqual(select(scope, changed), [])
  assert.deepEqual(select({ ...scope, epoch: 2 }, changed), changed)
  assert.deepEqual(select({ ...scope, voiceSessionId: 'another' }, changed), changed)
  assert.throws(() => select(scope, [frames[0], { ...frames[1], content: { transcript: '改写旧修订' } }]), /摘要冲突/u)
})
const discoveryProjections = { snapshot(session) { return { values: session.nativeViews } } }
function discoveryAgent(id, parentSession, depth = 0) {
  const values = { subagent: null, subagentCatalog: [] }, events = []
  return { id, options: { subagentDepth: depth }, projections: { values }, session: {
    header: { id, parentSession, delegationDepth: depth, createdAt: 1 }, nativeViews: values,
    append(type, data) {
      events.push({ type, data })
      if (type === 'subagent/descriptor') values.subagent = data
      if (type === 'subagent/catalog') values.subagentCatalog.push({ id: data.childId })
    }, snapshotEvents() { return events },
  } }
}

test('原生研究树：监控与卡片逐级发现，恢复不重复登记，不把异父会话挂入当前树', () => {
  const root = discoveryAgent('root'), monitor = discoveryAgent('monitor', 'root', 1), card = discoveryAgent('card', 'monitor', 2)
  for (let i = 0; i < 2; i++) {
    publishResearchAgent(discoveryProjections, root, monitor, '预调研监控')
    publishResearchAgent(discoveryProjections, monitor, card, '调研卡片 · 定义')
  }
  assert.deepEqual(root.projections.values.subagentCatalog.map(entry => entry.id), ['monitor'])
  assert.deepEqual(monitor.projections.values.subagentCatalog.map(entry => entry.id), ['card'])
  assert.equal(card.projections.values.subagent.mode, 'one-shot', '原生页面只读，冷恢复仍由研究模块负责')
  assert.equal(card.session.snapshotEvents().filter(event => event.type === 'subagent/descriptor').length, 1)
  assert.throws(() => publishResearchAgent(discoveryProjections, root, card, '错误挂靠'), /父会话/u)
  assert.equal(researchAgentOptions(root, { model: 'monitor' }).subagentDepth, 1)
  assert.deepEqual(researchAgentOptions(monitor, { model: 'worker', maxTokens: 8192 }), { model: 'worker', maxTokens: 8192, subagentDepth: 2 })
  assert.equal(researchAgentOptions({ ...monitor, options: { subagentDepth: 0 } }, {}).subagentDepth, 2, '恢复不能把父会话已持久化的深度降为根')
})
const job = (extra = {}) => ({ id: 'job', workspace: 'w', root: 'r', epoch: 1, title: '测试', query: '问题', files: [],
  kind: 'temporary', deep: false, status: 'queued', session: '', card: '', error: '', ...extra })
const events = [
  { type: 'message_start', message: { usage: { input_tokens: 10, output_tokens: 0 } } },
  { type: 'content_block_start', index: 0, content_block: { type: 'server_tool_use', name: 'deepseek_web_search', input: {} } },
  { type: 'content_block_delta', index: 0, delta: { type: 'input_json_delta', partial_json: '{"query":"证据"}' } },
  { type: 'content_block_stop', index: 0 },
  { type: 'content_block_start', index: 1, content_block: { type: 'web_search_tool_result', content: [{ url: 'https://example.com' }] } },
  { type: 'content_block_stop', index: 1 },
  { type: 'content_block_start', index: 2, content_block: { type: 'thinking', thinking: '' } },
  { type: 'content_block_delta', index: 2, delta: { type: 'thinking_delta', thinking: '核对' } },
  { type: 'content_block_stop', index: 2 },
  { type: 'content_block_start', index: 3, content_block: { type: 'text', text: '' } },
  { type: 'content_block_delta', index: 3, delta: { type: 'text_delta', text: '最终结论' } },
  { type: 'content_block_delta', index: 3, delta: { type: 'citations_delta', citation: { url: 'https://example.com', title: '证据' } } },
  { type: 'content_block_stop', index: 3 },
  { type: 'message_delta', delta: { stop_reason: 'end_turn' }, usage: { input_tokens: 37, cache_read_input_tokens: 11, output_tokens: 8,
    output_tokens_details: { thinking_tokens: 3 }, server_tool_use: { tool_search: 1 } } },
  { type: 'message_stop' },
]
function stream(items) {
  const bytes = new TextEncoder().encode(items.map(event => `data: ${JSON.stringify(event)}\r\n\r\n`).join(''))
  // 按单字节切分，覆盖 UTF-8（统一字符编码）与 CRLF（回车换行）跨分片。
  return new Response(new ReadableStream({ start(controller) { for (const byte of bytes) controller.enqueue(Uint8Array.of(byte)); controller.close() } }),
    { headers: { 'content-type': 'text/event-stream' } })
}
function options(extra = {}) {
  return { provider: 'voice-presearch-deepseek', model: 'deepseek-flash', sessionId: 'worker', messages: [{ role: 'user', content: [{ type: 'text',
    text: INPUT_MARKER + JSON.stringify({ version: 1, task: 'job', query: '问题', phase: 'combined', deep: true, documents: [] }) }] }], ...extra }
}
function researchOptions(input, extra = {}) {
  const value = options(extra)
  value.messages[0].content[0].text = INPUT_MARKER + JSON.stringify({ version: 1, task: 'job', query: '问题', phase: 'combined', deep: false, documents: [], ...input })
  return value
}
function heldStream(items, cancelled, heartbeat = false) {
  let timer
  return new Response(new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(items.map(event => `data: ${JSON.stringify(event)}\n\n`).join('')))
      if (heartbeat) timer = setInterval(() => controller.enqueue(new TextEncoder().encode(': keep-alive\n\n')), 10)
    },
    cancel() { clearInterval(timer); cancelled?.() },
  }), { headers: { 'content-type': 'text/event-stream' } })
}

test('卡片正式入账钩子：首次和续研保留必需提醒，工具回传及已提交前缀不重排', async () => {
  const hooks = [], original = globalThis.fetch, requests = []
  const agentCtx = { tools: { restrict() {} }, systemPrompt: { suppressRuntimeContext() {} },
    on(name, callback) { assert.equal(name, 'agent/pre-step'); hooks.push(callback) } }
  const service = new PresearchService({}, undefined, undefined, '', async () => '')
  service.bindCompaction = async () => {}
  await service.configureResearchAgent(agentCtx, {}, { context: {} }, 'card')
  await service.configureResearchAgent(agentCtx, {}, { context: {} })
  assert.equal(hooks.length, 1, '只有卡片工作代理安装本轮排列钩子')
  const enter = async messages => (await hooks[0]({}, async () => ({ kind: 'enter', messages }))).messages
  const rejected = { kind: 'reject' }
  assert.equal(await hooks[0]({}, async () => rejected), rejected)
  const session = Session.create(SessionId('research-message-order'))
  session.append('user/message', createMessage({ role: 'user', source: { kind: 'user' },
    content: [{ type: 'text', text: '已提交的旧研究历史' }] }), { surfaceOp: 'append' })
  const historical = structuredClone(session.snapshotEvents())
  const input = (task, query) => createMessage({ role: 'user', source: { kind: 'plugin:voice-terminal-presearch' },
    content: [{ type: 'text', text: INPUT_MARKER + JSON.stringify({ version: 1, task, query, phase: 'combined', deep: true, documents: [] }) }] })
  const reminder = text => createMessage({ role: 'user', source: { kind: 'runtime-context', form: 'snapshot',
    sections: [{ name: 'working-directory:current', text }] }, content: [{ type: 'text', text }] })
  const commit = async messages => { for (const message of await enter(messages)) session.append('user/message', message, { surfaceOp: 'append' }) }
  const adapter = new ResearchAdapter('https://api.deepseek.com', async () => 'test')
  adapter.sessions.add('worker')
  const tools = [{ name: 'research_cards', description: '已有卡片', parameters: { type: 'object', properties: {} } }]
  globalThis.fetch = async (_url, init) => { requests.push(JSON.parse(init.body)); return stream(events) }
  const request = async () => { for await (const _ of adapter.stream(options({ messages: session.deriveMessages(), tools }))) {} }
  try {
    const first = input('first', '首次研究问题'), context = reminder('Current working directory: D:\\workspace.')
    const pending = [first, context]
    await commit(pending)
    assert.deepEqual(pending, [first, context], '不修改宿主持有的待提交容器')
    await request()
    assert.equal(requests[0].messages.at(-1).content.at(-1).text, '首次研究问题')
    assert.equal(requests[0].messages.at(-2).content[0].text, context.content[0].text)
    const callId = 'retained-card-call'
    session.append('assistant/message', { turn: 1, step: 1, stream: [], message: createMessage({ role: 'assistant',
      source: { kind: 'model', provider: 'voice-presearch-deepseek', model: 'deepseek-flash', replayState: { response: { content_blocks: [
        { type: 'thinking', thinking: '保留思考', signature: 'unchanged-signature' },
        { type: 'tool_use', id: callId, name: 'research_cards', input: { action: 'list' } },
      ] } } }, content: [{ type: 'tool-call', id: callId, name: 'research_cards', arguments: '{"action":"list"}' }] }) }, { surfaceOp: 'append' })
    session.append('tool/result', { turn: 1, step: 1, message: createToolResultMessage({ callId,
      content: [{ type: 'text', text: '{"cards":[]}' }], isError: false }) }, { surfaceOp: 'append' })
    const empty = []
    assert.equal(await enter(empty), empty, '本地工具后没有新研究输入时保持原回传顺序')
    await request()
    assert.deepEqual(requests[1].messages.slice(0, requests[0].messages.length), requests[0].messages)
    assert.equal(requests[1].messages.at(-2).content[0].signature, 'unchanged-signature')
    assert.equal(requests[1].messages.at(-2).content[1].id, callId)
    assert.equal(requests[1].messages.at(-1).content[0].tool_use_id, callId)
    session.append('assistant/message', { turn: 1, step: 2, stream: [], message: createMessage({ role: 'assistant',
      source: { kind: 'model', provider: 'voice-presearch-deepseek', model: 'deepseek-flash' },
      content: [{ type: 'text', text: '上轮已完成' }] }) }, { surfaceOp: 'append' })
    await commit([input('continue', '同卡继续研究问题'), reminder('Current working directory: D:\\new-workspace.')])
    await request()
    assert.deepEqual(requests[2].messages.slice(0, requests[1].messages.length), requests[1].messages)
    assert.equal(requests[2].messages.at(-1).content.at(-1).text, '同卡继续研究问题')
    assert.match(requests[2].messages.at(-2).content[0].text, /new-workspace/u)
    assert.deepEqual(session.snapshotEvents().slice(0, historical.length), historical)
  } finally { globalThis.fetch = original; adapter.release('worker') }
})

test('来源失败分类使用已有操作及供应商计数，不将检索失败说成工具未执行', () => {
  assert.equal(missingResearchSources({}).code, 'search_not_used')
  assert.equal(missingResearchSources({ operations: [{ type: 'server_tool_use', name: 'deepseek_web_search' }] }).code, 'search_no_sources')
  assert.equal(missingResearchSources({ providerUsage: { server_tool_use: { web_fetch_requests: 1 } } }).code, 'search_no_sources')
})

for (const scenario of [
  { code: 'search_not_used', response: {}, body: '摘要：本轮没有取得来源。', newCard: true },
  { code: 'search_no_sources', response: { operations: [{ type: 'server_tool_use', name: 'deepseek_web_search' }] }, body: '摘要：没有取得有效检索结果。' },
  { code: 'request_failed', response: {}, body: '', reason: { kind: 'error', error: { code: 'RESEARCH_HTTP_503', message: '官方研究接口失败（HTTP 503）。' } } },
  { code: 'invalid_result', response: { citations: [{ url: 'https://example.com' }] }, body: '没有按摘要协议返回。' },
]) test(`研究失败交接 ${scenario.code}：保留具体原因与原卡片，不发布失败占位`, async () => {
  const store = new ResearchStore(':memory:'), adapter = new ResearchAdapter('https://api.deepseek.com', async () => 'test')
  const card = store.createCard('w', '已发布卡片', '原摘要', '原正文', 'temporary')
  const task = job({ card: scenario.newCard ? 'unpublished' : card.id, base_revision: scenario.newCard ? 0 : card.revision,
    action: scenario.newCard ? 'start' : 'continue' })
  store.saveJob(task)
  const session = Session.create(SessionId('failure-' + scenario.code))
  session.append('user/message', createMessage({ role: 'user', source: { kind: 'user' },
    content: [{ type: 'text', text: '已提交研究历史' }] }), { surfaceOp: 'append' })
  let followups = 0
  const handle = { agent: { id: session.id, session, ctx: { systemPrompt: { section: () => () => {} } },
    cancel() {}, async whenIdle() {}, async runMaintenance(run) { return run() }, followup(message) {
      followups++
      session.append('user/message', message, { surfaceOp: 'append' })
      session.append('assistant/message', { turn: 1, step: 1, stream: [], message: createMessage({ role: 'assistant',
        source: { kind: 'model', provider: 'voice-presearch-deepseek', model: 'deepseek-flash', replayState: { response: scenario.response } },
        content: scenario.body ? [{ type: 'text', text: scenario.body }] : [] }) }, { surfaceOp: 'append' })
      session.append('turn/end', { turn: 1, reason: scenario.reason ?? { kind: 'completed' } })
    } } }
  const bound = { handle, used: 0 }, runtime = { context: { rootId: 'r', voiceSessionId: 'v', epoch: 1, workspaceId: 'w', cwd: 'D:\\workspace' },
    workers: new Map(), cardAgents: new Map([[task.card, bound]]), closing: false, detached: false }
  const service = new PresearchService({ sessions: { flush: async () => true }, sessionTitle: { rename() {} } }, store, adapter, '', async () => '')
  service.files = { prepare: async () => [] }
  service.cardAgent = async () => bound
  service.roots.set('r', runtime)
  let evaluated = 0
  service.evaluate = async () => { evaluated++ }
  try {
    await service.run(runtime, task, new AbortController().signal)
    const failed = store.job(task.id)
    assert.equal(failed.status, 'failed')
    assert.equal(failed.error_code, scenario.code)
    assert.ok(failed.error)
    if (scenario.reason) assert.match(failed.error, /RESEARCH_HTTP_503/u)
    const visible = JSON.stringify(session.deriveMessages())
    assert.match(visible, /已提交研究历史/u)
    assert.ok(visible.includes(scenario.code) && visible.includes(failed.error), '撤下失败草稿后仍传达确切失败分类和说明')
    assert.doesNotMatch(visible, /VOICE_RESEARCH_INPUT/u)
    assert.deepEqual(store.card(card.id, 'w'), card)
    if (scenario.newCard) assert.equal(store.findCard(task.card, 'w'), undefined)
    assert.equal(service.publicJob(failed).error_code, scenario.code)
    assert.equal(evaluated, 0, '失败交接不新增监控付费调用')
    assert.equal(followups, 1, '发布失败不隐式追加工作代理请求')
  } finally { store.close() }
})

test('资料发布：摘要必填、正文可选，额外正文和来源完整保留', () => {
  assert.deepEqual(researchResult('摘要：已确认的事实。'), { summary: '已确认的事实。', body: '' })
  const body = '完整资料与来源[1](https://example.com)\n'.repeat(300)
  assert.deepEqual(researchResult(`摘要：可独立理解的结论。\n\n正文：${body}`),
    { summary: '可独立理解的结论。', body: body.trim() })
  assert.throws(() => researchResult('只有未分离的正文'), /缺少非空摘要/u)
  assert.throws(() => researchResult('摘要：\n正文：有正文但没有摘要'), /缺少非空摘要/u)
  const store = new ResearchStore(':memory:')
  try {
    assert.throws(() => store.createCard('w', '无摘要', ' ', '正文', 'temporary'), /非空摘要/u)
    assert.equal(store.cards('w').length, 0)
    const card = store.createCard('w', '只有摘要', '完整结论', '', 'wiki')
    assert.equal(store.card(card.id, 'w').summary, '完整结论')
    assert.equal(store.card(card.id, 'w').body, '')
    assert.throws(() => store.saveCard({ ...card, summary: '' }, card.revision), /非空摘要/u)
    assert.equal(store.card(card.id, 'w').revision, card.revision)
  } finally { store.close() }
})

test('旧资料兼容：原正文补为摘要，修订、归档、来源和幂等回执不变', async () => {
  const base = new URL('../../../../.local/cache/tests/', import.meta.url)
  await mkdir(base, { recursive: true })
  const directory = await mkdtemp(join(fileURLToPath(base), 'presearch-summary-'))
  const path = join(directory, 'research.sqlite')
  let store = new ResearchStore(path)
  try {
    const body = '既有完整证据与结论。\n'.repeat(1000)
    const card = store.once('legacy-request', { operation: 'create' },
      () => store.createCard('w', '旧资料', '待移除的测试摘要', body, 'wiki', [{ url: 'https://example.com' }]))
    const { summary: _summary, ...legacy } = { ...card, archived: true }
    store.db.prepare('UPDATE cards SET data=? WHERE id=?').run(JSON.stringify(legacy), card.id)
    store.close(); store = new ResearchStore(path)
    assert.deepEqual(store.card(card.id, 'w'), { ...legacy, summary: body.trim() })
    assert.equal(store.once('legacy-request', { operation: 'create' }, () => assert.fail()).id, card.id)
    assert.equal(store.db.prepare('PRAGMA user_version').get().user_version, 1)
    store.close(); store = new ResearchStore(path)
    assert.deepEqual(store.card(card.id, 'w'), { ...legacy, summary: body.trim() }, '兼容补齐可重复打开')
  } finally { store.close(); await rm(directory, { recursive: true, force: true }) }
})

test('联网总时限：保留已收证据与签名、关闭原流，收尾请求强制禁用联网', async () => {
  assert.equal(SEARCH_LIMIT_MS, 300_000, '正式临时任务上限固定五分钟')
  const original = globalThis.fetch, adapter = new ResearchAdapter('https://api.deepseek.com', async () => 'test')
  adapter.sessions.add('worker')
  let cancelled = false
  const prefix = [
    { type: 'message_start', message: { usage: { input_tokens: 20, output_tokens: 0 } } },
    { type: 'content_block_start', index: 0, content_block: { type: 'server_tool_use', id: 'read', name: 'deepseek_read_url', input: { url: 'https://example.com' } } },
    { type: 'content_block_stop', index: 0 },
    { type: 'content_block_start', index: 1, content_block: { type: 'web_fetch_tool_result', tool_use_id: 'read', kind: 'read_link', signature: 'preserve-signature',
      content: { type: 'web_fetch_result', url: 'https://example.com', content: { title: '已读页面' } } } },
    { type: 'content_block_stop', index: 1 },
    { type: 'content_block_start', index: 2, content_block: { type: 'server_tool_use', id: 'unfinished', name: 'deepseek_web_search', input: {} } },
    { type: 'content_block_stop', index: 2 },
    { type: 'content_block_start', index: 3, content_block: { type: 'text', text: '未完成草稿' } },
  ]
  globalThis.fetch = async () => heldStream(prefix, () => { cancelled = true }, true)
  const chunks = []
  try {
    // 缩短截止时刻以验证同一条真实取消路径，不等待五分钟。
    await assert.rejects(async () => { for await (const chunk of adapter.stream(researchOptions({ search_deadline_ms: Date.now() + 100 }))) chunks.push(chunk) }, /5分钟/u)
    assert.equal(cancelled, true)
    assert.equal(adapter.searchTimeouts.has('worker'), true)
    assert.equal(chunks.some(chunk => chunk.type === 'finish'), false, '原始未完成回复不能作为成功结果')
    assert.equal(chunks.at(-1).usage.inputTokens, 20, '超时仍保留服务端已报告用量')
    const evidence = adapter.checkpoint('worker')
    assert.equal(evidence.draft, '未完成草稿')
    assert.equal(evidence.citations[0].url, 'https://example.com')
    assert.equal(evidence.blocks.find(block => block.type === 'web_fetch_tool_result').signature, 'preserve-signature')
    globalThis.fetch = async (_url, init) => {
      const body = JSON.parse(init.body)
      assert.equal(body.tools, undefined, '收尾请求没有联网工具声明')
      assert.deepEqual(body.tool_choice, { type: 'none' })
      assert.deepEqual(body.thinking, { type: 'enabled' })
      assert.deepEqual(body.output_config, { effort: 'low' })
      assert.match(body.system, /只根据上述已实际接收的资料/u)
      const replayed = body.messages.find(message => message.role === 'assistant').content
      assert.equal(replayed.some(block => block.id === 'unfinished'), false, '未匹配的工具调用不能回传')
      assert.equal(replayed.find(block => block.type === 'web_fetch_tool_result').signature, 'preserve-signature')
      assert.match(JSON.stringify(body.messages.at(-1)), /未完成草稿/u)
      return stream(events.filter(event => event.index === undefined || event.index === 3))
    }
    const final = []
    for await (const chunk of adapter.stream(researchOptions({ phase: 'finalize', deep: true, evidence }))) final.push(chunk)
    assert.equal(final.at(-1).reason.kind, 'stop')
    assert.equal(final.at(-1).replayState.response.citations[0].url, 'https://example.com')
    adapter.release('worker')
    assert.equal(adapter.checkpoint('worker').blocks.length, 0)
    assert.equal(adapter.searchTimeouts.size, 0)
  } finally { globalThis.fetch = original; adapter.release('worker') }
})
test('联网总时限：过期后不发新请求；主动取消不冒充搜索超时', async () => {
  const original = globalThis.fetch, adapter = new ResearchAdapter('https://api.deepseek.com', async () => 'test')
  adapter.sessions.add('worker')
  let calls = 0, cancelled = false
  globalThis.fetch = async () => { calls++; return heldStream([], () => { cancelled = true }) }
  try {
    await assert.rejects(async () => { for await (const _ of adapter.stream(researchOptions({ search_deadline_ms: Date.now() - 1 }))) {} }, /5分钟/u)
    assert.equal(calls, 0)
    adapter.searchTimeouts.clear()
    const abort = new AbortController()
    const timer = setTimeout(() => abort.abort(new Error('用户主动取消')), 30)
    try {
      await assert.rejects(async () => { for await (const _ of adapter.stream(researchOptions({ search_deadline_ms: Date.now() + 1000 }, { signal: abort.signal }))) {} }, /用户主动取消/u)
    } finally { clearTimeout(timer) }
    assert.equal(calls, 1)
    assert.equal(cancelled, true)
    assert.equal(adapter.searchTimeouts.has('worker'), false)
  } finally { globalThis.fetch = original; adapter.release('worker') }
})
test('资料库：幂等冲突、CAS（修订比较）、原子卡片及通知、重启不重跑、临时归档', async () => {
  const base = new URL('../../../../.local/cache/tests/', import.meta.url)
  await mkdir(base, { recursive: true })
  const directory = await mkdtemp(join(fileURLToPath(base), 'presearch-'))
  const path = join(directory, 'research.sqlite')
  let store = new ResearchStore(path)
  try {
    const card = store.once('create', { title: '临时' }, () => store.createCard('w', '临时', '临时摘要', '正文', 'temporary'))
    assert.equal(store.once('create', { title: '临时' }, () => assert.fail()).id, card.id)
    assert.throws(() => store.once('create', { title: '变更' }, () => ({})), /冲突/u)
    assert.throws(() => store.saveCard({ ...card, body: '错写' }, 7), /修订冲突/u)
    store.createCard('w', '长期', '长期摘要', '保留', 'wiki')
    store.saveJob(job({ status: 'running' }))
    const result = store.complete(store.job('job'), '研究摘要', '完整研究', [{ url: 'https://example.com' }])
    assert.equal(store.job('job').card, result.id)
    assert.equal(store.state('pending:r'), true)
    assert.throws(() => store.complete(store.job('job'), '重复摘要', '重复', []), /取消或失效/u)
    store.saveJob(job({ id: 'queued' })); store.saveJob(job({ id: 'active', status: 'preparing' }))
    store.close(); store = new ResearchStore(path)
    assert.equal(store.job('queued').status, 'queued')
    assert.equal(store.job('active').status, 'interrupted')
    assert.equal(store.job('job').status, 'completed')
    store.transaction(() => store.archiveTemporary('w'))
    assert.deepEqual(store.cards('w').map(card => card.kind), ['wiki'])
    assert.equal(store.cards('w', true).length, 2)
  } finally { store.close(); await rm(directory, { recursive: true, force: true }) }
})
test('专用适配器：托管工具、引用、思考和用量持久保留，普通会话无法调用', async () => {
  const original = globalThis.fetch
  let calls = 0
  globalThis.fetch = async (_url, init) => {
    calls++
    const body = JSON.parse(init.body)
    assert.equal(body.model, 'deepseek-flash')
    assert.deepEqual(body.tools.map(tool => tool.type), ['deepseek_web_search', 'deepseek_read_url'])
    assert.ok(init.headers['user-agent'])
    assert.equal(init.headers['x-api-key'], 'test-key')
    return stream(events)
  }
  const adapter = new ResearchAdapter('https://api.deepseek.com', async () => 'test-key')
  try {
    await assert.rejects(async () => { for await (const _ of adapter.stream(options())) {} }, /仅限研究/u)
    assert.equal(calls, 0)
    adapter.sessions.add('worker')
    const chunks = []; for await (const chunk of adapter.stream(options())) chunks.push(chunk)
    assert.equal(chunks.filter(chunk => chunk.type === 'block-start').length, 2)
    const finish = chunks.at(-1)
    assert.equal(finish.reason.kind, 'stop')
    assert.equal(finish.replayState.response.citations[0].url, 'https://example.com')
    assert.equal(finish.replayState.response.operations[0].input.query, '证据')
    assert.match(chunks.find(chunk => chunk.type === 'block-end' && chunk.block.type === 'text').block.text,
      /最终结论\[1\]\(https:\/\/example\.com\/\)/u, '正文引用位置必须能对应来源链接')
    assert.equal(chunks.at(-2).usage.outputTokens, 8)
    assert.equal(chunks.at(-2).usage.inputTokens, 37, '最终累计计费用量覆盖开始帧')
    assert.equal(chunks.at(-2).usage.totalTokens, 56)
    assert.equal(chunks.at(-2).usage.reasoningTokens, 3)
    assert.equal(finish.replayState.response.providerUsage.server_tool_use.tool_search, 1)
    assert.equal(calls, 1)
  } finally { globalThis.fetch = original }
})

test('同卡研究：升级保留编号；暂存合并成功后才归档来源；来源冲突原子回滚', () => {
  const store = new ResearchStore(':memory:')
  try {
    const first = job({ card: 'stable-card', base_revision: 0, status: 'running' })
    store.saveJob(first)
    assert.equal(store.cards('w').length, 0, '预留编号不是公开占位卡片')
    const original = store.complete(first, '原始摘要', '原始事实', [{ url: 'https://example.com/old' }])
    const source = store.createCard('w', '已覆盖资料', '来源摘要', '合并证据', 'wiki', [{ url: 'https://example.com/source' }])
    const upgrade = job({ id: 'upgrade', card: original.id, base_revision: original.revision, status: 'running', kind: 'detailed' })
    store.saveJob(upgrade)
    store.bind(source.id, { version: 1, root: 'r', epoch: 1, session: 'source-session' })
    store.transaction(() => {
      store.saveDraft(upgrade, { ...original, summary: '待提交合并摘要', body: '待提交合并', sources: [...original.sources, ...source.sources] }, original.revision)
      store.stageMerge(upgrade, 'merge-request', [source])
    })
    assert.equal(store.card(original.id, 'w').body, '原始事实')
    assert.equal(store.card(source.id, 'w').archived, false)
    assert.equal(store.pendingArchives().length, 0)
    const detailed = store.complete(upgrade, '完整详细摘要', '完整详细结论', [{ url: 'https://example.com/new' }])
    assert.equal(detailed.id, 'stable-card')
    assert.equal(detailed.kind, 'detailed')
    assert.equal(detailed.revision, original.revision + 1)
    assert.equal(detailed.sources.length, 3)
    assert.equal(detailed.summary, '完整详细摘要')
    assert.equal(store.card(source.id, 'w').archived, true)
    assert.deepEqual(store.pendingArchives(), [{ card: source.id, sessions: ['source-session'] }])
    assert.equal(store.state('merge:merge-request').target, original.id)
    const other = store.createCard('w', '竞争来源', '旧摘要', '旧正文', 'temporary')
    const next = job({ id: 'conflict', card: detailed.id, base_revision: detailed.revision, status: 'running', kind: 'detailed' })
    store.saveJob(next)
    store.stageMerge(next, 'conflicting-merge', [other])
    store.saveCard({ ...other, summary: '刚被修订的摘要', body: '刚被修订' }, other.revision)
    assert.throws(() => store.complete(next, '不应发布的摘要', '不应发布', []), /来源修订/u)
    assert.equal(store.card(detailed.id, 'w').body, '完整详细结论')
    assert.equal(store.card(detailed.id, 'w').summary, '完整详细摘要', '冲突不能部分覆盖摘要')
    assert.equal(store.card(other.id, 'w').archived, false)
    assert.equal(store.job(next.id).status, 'running')
    assert.equal(store.state('merge:conflicting-merge'), undefined)
  } finally { store.close() }
})

test('卡片工具回合：托管签名和本地调用完整回放，跨步骤保留证据且拒绝其他工具', async () => {
  const original = globalThis.fetch, adapter = new ResearchAdapter('https://api.deepseek.com', async () => 'test')
  adapter.sessions.add('worker')
  const tools = [{ name: 'research_cards', description: '已有卡片', parameters: { type: 'object', properties: { action: { enum: ['list', 'read', 'merge'] } } } }]
  const firstEvents = [
    ...events.filter(event => event.index === 0 || event.index === 1 || event.type === 'message_start'),
    { type: 'content_block_start', index: 4, content_block: { type: 'tool_use', id: 'card-call', name: 'research_cards', input: {} } },
    { type: 'content_block_delta', index: 4, delta: { type: 'input_json_delta', partial_json: '{"action":"list"}' } },
    { type: 'content_block_stop', index: 4 },
    { type: 'message_delta', delta: { stop_reason: 'tool_use' }, usage: { input_tokens: 12, output_tokens: 4 } },
    { type: 'message_stop' },
  ]
  firstEvents.find(event => event.content_block?.type === 'web_search_tool_result').content_block.signature = 'signed-web'
  let calls = 0
  globalThis.fetch = async (_url, init) => {
    const payload = JSON.parse(init.body)
    assert.deepEqual(payload.tools.map(tool => tool.name), ['deepseek_web_search', 'deepseek_read_url', 'research_cards'])
    if (++calls === 1) return stream(firstEvents)
    const replay = payload.messages.find(message => message.role === 'assistant').content
    assert.equal(replay.find(block => block.type === 'web_search_tool_result').signature, 'signed-web')
    assert.deepEqual(replay.find(block => block.type === 'tool_use').input, { action: 'list' })
    assert.deepEqual(payload.messages.at(-1).content[0], { type: 'tool_result', tool_use_id: 'card-call', is_error: false, content: '{"cards":[]}' })
    return stream(events.filter(event => event.index === 3 || event.index === undefined))
  }
  try {
    const first = []; for await (const chunk of adapter.stream(researchOptions({ deep: true }, { tools }))) first.push(chunk)
    assert.equal(first.at(-1).reason.kind, 'tool-calls')
    assert.deepEqual(first.find(chunk => chunk.type === 'block-end').block, { type: 'tool-call', id: 'card-call', name: 'research_cards', arguments: '{"action":"list"}' })
    const followup = researchOptions({ deep: true }, { tools })
    followup.messages.push({ role: 'assistant', source: { kind: 'model', provider: 'voice-presearch-deepseek', model: 'deepseek-flash', replayState: first.at(-1).replayState },
      content: [{ type: 'tool-call', id: 'card-call', name: 'research_cards', arguments: '{"action":"list"}' }] },
    { role: 'tool', source: { kind: 'tool', callId: 'card-call' }, toolCallId: 'card-call', content: [{ type: 'text', text: '{"cards":[]}' }] })
    const second = []; for await (const chunk of adapter.stream(followup)) second.push(chunk)
    assert.equal(second.at(-1).replayState.response.operations.length, 2, '第一次模型请求的检索记录不能丢失')
    assert.equal(second.at(-1).replayState.response.citations.length, 1)
    await assert.rejects(async () => { for await (const _ of adapter.stream(researchOptions({}, { tools: [{ ...tools[0], name: 'research_tasks' }] }))) {} }, /受限卡片/u)
    assert.equal(calls, 2)
  } finally { globalThis.fetch = original; adapter.release('worker') }
})

test('官方流失败也记录已报告的计费用量，不产出成功终态', async () => {
  const original = globalThis.fetch, adapter = new ResearchAdapter('https://api.deepseek.com', async () => 'test'), chunks = []
  adapter.sessions.add('worker')
  globalThis.fetch = async () => stream([{ type: 'error', error: { type: 'api_error' }, usage: { input_tokens: 100, output_tokens: 20 } }])
  try {
    await assert.rejects(async () => { for await (const chunk of adapter.stream(options())) chunks.push(chunk) }, /计费用量/u)
    assert.equal(chunks.at(-1).type, 'usage')
    assert.equal(chunks.at(-1).usage.totalTokens, 120)
    assert.equal(chunks.some(chunk => chunk.type === 'finish'), false)
  } finally { globalThis.fetch = original }
})

test('官方组合准入拒绝：关闭思考的搜索和本地工具组合保留明确原因，不暗中切换模式', async () => {
  const original = globalThis.fetch, adapter = new ResearchAdapter('https://api.deepseek.com', async () => 'test')
  adapter.sessions.add('worker')
  let calls = 0
  globalThis.fetch = async () => { calls++; return new Response(JSON.stringify({ type: 'error', error: { type: 'invalid_request_error',
    message: 'tools: client tools can only be used together with `deepseek_web_search` in thinking mode' } }), { status: 400 }) }
  try {
    await assert.rejects(async () => { for await (const _ of adapter.stream(researchOptions({}, { tools: [
      { name: 'research_cards', description: '卡片工具', parameters: { type: 'object', properties: {} } },
    ] }))) {} }, error => error.code === 'RESEARCH_CLIENT_TOOL_THINKING_REQUIRED')
    assert.equal(calls, 1, '接口拒绝不擅自开启思考或产生额外付费调用')
  } finally { globalThis.fetch = original; adapter.release('worker') }
})

test('统一低强度：旧开关不能改变思考策略，合并、文档和联网各阶段均保留卡片工具', async () => {
  const original = globalThis.fetch, adapter = new ResearchAdapter('https://api.deepseek.com', async () => 'test')
  adapter.sessions.add('worker')
  const tools = [{ name: 'research_cards', description: '已有卡片', parameters: { type: 'object', properties: {} } }]
  let calls = 0
  globalThis.fetch = async (_url, init) => {
    const body = JSON.parse(init.body)
    assert.equal(body.max_tokens, 4096, '临时卡额度同时容纳低强度思考和简短正文')
    assert.deepEqual(body.thinking, { type: 'enabled' })
    assert.deepEqual(body.output_config, { effort: 'low' }, '历史高强度或关闭设置不能覆盖模块策略')
    if (++calls === 3) {
      assert.deepEqual(body.tools.map(tool => tool.name), ['research_cards'])
    } else if (calls === 5) {
      assert.equal(body.tools, undefined, '到期收尾保持断网且关闭全部工具')
      assert.deepEqual(body.tool_choice, { type: 'none' })
    } else {
      assert.deepEqual(body.tools.map(tool => tool.name), ['deepseek_web_search', 'deepseek_read_url', 'research_cards'])
    }
    return stream(calls === 5 ? events.filter(event => event.index === undefined || event.index === 3) : events)
  }
  try {
    for (const input of [{ deep: false, effort: 'max' }, { deep: true, effort: 'high' },
      { phase: 'documents', deep: false }, { phase: 'web', deep: false }, { phase: 'finalize', deep: false }]) {
      for await (const _ of adapter.stream(researchOptions({ kind: 'temporary', ...input }, { tools }))) {}
    }
    assert.equal(calls, 5)
  } finally { globalThis.fetch = original; adapter.release('worker') }
})

test('混合工具来源：无引用增量时仍保留实际托管检索来源，不从正文链接制造检索证据', async () => {
  const original = globalThis.fetch, adapter = new ResearchAdapter('https://api.deepseek.com', async () => 'test')
  adapter.sessions.add('worker')
  globalThis.fetch = async () => stream(events.filter(event => event.delta?.type !== 'citations_delta'))
  try {
    const chunks = []; for await (const chunk of adapter.stream(researchOptions({ deep: true }))) chunks.push(chunk)
    const replay = chunks.at(-1).replayState.response
    assert.equal(replay.citations.length, 0, '结构化引用与检索来源保留各自原始含义')
    assert.equal(replay.retrieved_sources[0].url, 'https://example.com')
    globalThis.fetch = async () => stream(events.filter(event => event.index === undefined || event.index === 3).map(event => event.delta?.type === 'citations_delta'
      ? { ...event, delta: { type: 'text_delta', text: '自行写入https://example.com/fake' } } : event))
    const fabricated = []; for await (const chunk of adapter.stream(researchOptions({ task: 'different-task', deep: true }))) fabricated.push(chunk)
    assert.deepEqual(fabricated.at(-1).replayState.response.retrieved_sources, [], '正文链接不能冒充服务端检索结果')
  } finally { globalThis.fetch = original; adapter.release('worker') }
})

test('联网回退：持久会话中的历史文件不重新加入联网请求，保留文档证据和卡片工具', async () => {
  const original = globalThis.fetch, adapter = new ResearchAdapter('https://api.deepseek.com', async () => 'test')
  adapter.sessions.add('worker')
  const tools = [{ name: 'research_cards', description: '已有卡片', parameters: { type: 'object', properties: {} } }]
  const history = researchOptions({ task: 'old-task', phase: 'documents', documents: [{ file_id: 'old-file', sha256: 'old', expires: Date.now() + 100000 }] })
  const current = researchOptions({ phase: 'web', query: '文档证据：已有文件结论' }, { tools })
  current.messages.unshift(...history.messages)
  globalThis.fetch = async (_url, init) => {
    const body = JSON.parse(init.body)
    assert.equal(body.messages.some(message => message.content.some(block => block.type === 'document')), false)
    assert.match(JSON.stringify(body.messages), /已有文件结论/u)
    assert.deepEqual(body.tools.map(tool => tool.name), ['deepseek_web_search', 'deepseek_read_url', 'research_cards'])
    assert.deepEqual(body.output_config, { effort: 'low' })
    return stream(events)
  }
  try { for await (const _ of adapter.stream(current)) {} }
  finally { globalThis.fetch = original; adapter.release('worker') }
})

test('并行卡片读取：同一轮全部工具结果合并为一条用户消息，保持调用编号配对', async () => {
  const original = globalThis.fetch, adapter = new ResearchAdapter('https://api.deepseek.com', async () => 'test')
  adapter.sessions.add('worker')
  const tools = [{ name: 'research_cards', description: '已有卡片', parameters: { type: 'object', properties: {} } }]
  const parallel = [ { type: 'message_start', message: { usage: { input_tokens: 10 } } },
    ...['read-one', 'read-two'].flatMap((id, index) => [
      { type: 'content_block_start', index, content_block: { type: 'tool_use', id, name: 'research_cards', input: { action: 'read', id } } },
      { type: 'content_block_stop', index },
    ]), { type: 'message_delta', delta: { stop_reason: 'tool_use' } }, { type: 'message_stop' } ]
  let calls = 0
  globalThis.fetch = async (_url, init) => {
    const body = JSON.parse(init.body)
    if (++calls === 1) return stream(parallel)
    const results = body.messages.at(-1)
    assert.equal(results.role, 'user')
    assert.deepEqual(results.content.map(block => block.tool_use_id), ['read-one', 'read-two'])
    assert.ok(results.content.every(block => block.type === 'tool_result'))
    return stream(events)
  }
  try {
    const first = []; for await (const chunk of adapter.stream(researchOptions({}, { tools }))) first.push(chunk)
    const next = researchOptions({}, { tools })
    next.messages.push({ role: 'assistant', source: { kind: 'model', provider: 'voice-presearch-deepseek', model: 'deepseek-flash', replayState: first.at(-1).replayState },
      content: first.filter(chunk => chunk.type === 'block-end').map(chunk => chunk.block) })
    for (const id of ['read-one', 'read-two']) next.messages.push({ role: 'tool', source: { kind: 'tool', callId: id }, toolCallId: id,
      content: [{ type: 'text', text: '{"body":"已读资料"}' }] })
    for await (const _ of adapter.stream(next)) {}
    assert.equal(calls, 2)
  } finally { globalThis.fetch = original; adapter.release('worker') }
})
test('专用适配器：断流拒绝部分结论；明确组合不兼容只报告一次，不在适配器暗中重发', async () => {
  const original = globalThis.fetch, adapter = new ResearchAdapter('https://api.deepseek.com', async () => 'test')
  adapter.sessions.add('worker')
  try {
    globalThis.fetch = async () => stream(events.slice(0, -1))
    await assert.rejects(async () => { for await (const _ of adapter.stream(options())) {} }, /中断/u)
    let calls = 0
    globalThis.fetch = async () => { calls++; return new Response('documents and web search tools not supported together', { status: 400 }) }
    const input = options(); input.messages[0].content[0].text = INPUT_MARKER + JSON.stringify({ version: 1, task: 'job', query: '问', phase: 'combined', documents: [{ file_id: 'file-test' }] })
    await assert.rejects(async () => { for await (const _ of adapter.stream(input)) {} }, /不支持/u)
    assert.equal(adapter.combinedUnsupported.has('worker'), true)
    assert.equal(calls, 1)
  } finally { globalThis.fetch = original }
})
test('公开生命周期：扩展关闭先结算，普通根身份不可被扩展错误破坏', async () => {
  const service = new VoiceSessionContexts(), seen = [], context = { rootId: 'r', root: {}, voiceSessionId: 'v', epoch: 1, workspaceId: 'w', cwd: 'D:\\w' }
  await service.subscribe({ opened: async () => { seen.push('opened') }, closing: async () => { await Promise.resolve(); seen.push('closed') } })
  await service.open(context); await service.close('r', 'replace')
  assert.deepEqual(seen, ['opened', 'closed']); assert.equal(service.current().length, 0)
})

test('根重置同步清空监控上下文和旧机会，单纯执行作用域替换保留对话与卡片代理', async () => {
  const store = new ResearchStore(':memory:')
  let cancelled = 0, disposed = 0, oldToolsRemoved = 0, installed = 0
  const handle = { agent: { id: 'private-monitor', session: { header: { parentSession: 'r' } },
    cancel() { cancelled++ }, async whenIdle() {} }, async dispose() { disposed++ } }
  const worker = { ...handle, agent: { ...handle.agent, id: 'private-worker' } }
  const controller = new AbortController()
  const rootCtx = { systemPrompt: { section() { installed++; return () => {} } },
    tools: { register() { installed++; return () => {} } } }
  const context = { rootId: 'r', root: { id: 'r', session: {}, ctx: rootCtx, options: {} }, voiceSessionId: 'old', epoch: 1, workspaceId: 'w', cwd: 'D:\\w' }
  const service = new PresearchService({ sessionProjections: { snapshot: () => ({ values: {
    subagent: {}, subagentCatalog: [{ id: 'private-monitor' }],
  } }) } }, store, new ResearchAdapter('https://api.deepseek.com', async () => 'test'),
    'https://api.deepseek.com', async () => 'test')
  service.publishCatalog = () => {}
  const resets = []
  service.clearWorker = async (target, notice, _after, context) => { resets.push({ target, notice, context }) }
  const runtime = { context, monitor: handle, workers: new Map([['job', worker]]), cardAgents: new Map(),
    running: new Map(), controllers: new Map([['job', controller]]), disposeTools: [() => { oldToolsRemoved++ }],
    closing: false, detached: false, busy: false, pending: 3, evaluated: 1, silent: true, predictionPending: true, predictionAllowed: true }
  service.roots.set('r', runtime)
  store.saveJob(job({ status: 'queued' }))
  try {
    await service.closing(context, 'reset')
    await service.closing(context, 'reset')
    await service.closing(context, 'replace')
    assert.equal(oldToolsRemoved, 1)
    assert.equal(cancelled, 2); assert.equal(disposed, 0); assert.equal(controller.signal.aborted, true)
    assert.equal(resets.length, 0, '关闭阶段先结算，拿到新根代次后再统一提交上下文')
    assert.equal(store.job('job').status, 'cancelled')
    assert.equal(runtime.evaluated, runtime.pending)
    assert.equal(runtime.silent, false)
    assert.equal(runtime.predictionPending, false)
    assert.equal(store.state('pending:r'), false)
    assert.throws(() => service.root('r', 1), /失效/u, '换绑期间拒绝旧根的新操作')
    const next = { ...context, root: { id: 'r', session: {}, ctx: rootCtx, options: {} }, voiceSessionId: 'new', epoch: 2 }
    await service.opened(next)
    assert.equal(service.root('r', 2).monitor, handle)
    assert.equal(runtime.workers.get('job'), worker)
    assert.equal(runtime.context, next)
    assert.equal(runtime.detached, false)
    assert.equal(installed, 3)
    assert.equal(cancelled, 2); assert.equal(disposed, 0)
    assert.equal(resets.length, 2)
    assert.deepEqual(new Set(resets.map(item => item.target)), new Set([handle, worker]))
    assert.ok(resets.every(item => item.context.epoch === 2 && item.context.voiceSessionId === 'new'))
    await service.closing(next, 'replace')
    await service.opened({ ...next, root: { ...next.root } })
    assert.equal(resets.length, 2, '同一语音代次的普通执行作用域替换不重复清理上下文')
    assert.throws(() => service.root('r', 1), /失效/u)
    await service.closing(next, 'unload')
    assert.equal(cancelled, 4, '根重置结算全部私有代理，插件卸载仍按所有权收尾')
    assert.equal(disposed, 1)
  } finally { store.close() }
})

test('驻留研究角色随根预设换绑预算，同一配置只挂载一次，卸载回收原压缩器', async () => {
  const mounted = [], disposed = [], agent = {}, scope = { context: () => undefined }
  const ctx = { isolate(name) { assert.equal(name, 'compaction'); return { plugin(_engine, config) {
    mounted.push(config.researchContextTokens)
    return { async dispose() { disposed.push(config.researchContextTokens) } }
  } } } }
  const original = { rootContextTokens: 524288, researchContextTokens: 278528, thresholdRatio: 0.8 }
  const updated = { ...original, researchContextTokens: 200000 }
  await bindResearchCompaction(ctx, agent, original, scope)
  await bindResearchCompaction(ctx, agent, original, scope)
  await Promise.all([bindResearchCompaction(ctx, agent, updated, scope), bindResearchCompaction(ctx, agent, updated, scope)])
  assert.deepEqual(mounted, [278528, 200000])
  assert.deepEqual(disposed, [278528])
  await bindResearchCompaction(ctx, agent, undefined, scope)
  assert.deepEqual(disposed, mounted)
})

test('卡片长任务在阶段输入后压缩闭合工具对，保留托管签名；失败只回滚本任务检查点', async () => {
  const session = Session.create(SessionId('card-compaction-rollback'))
  const user = (text, source = { kind: 'user' }, options = { surfaceOp: 'append' }) => session.append('user/message', createMessage({
    role: 'user', content: [{ type: 'text', text }], source,
  }), options).seq
  const replace = (startSeq, endSeq, label) => user(label, { kind: 'compact-checkpoint', compactionId: label },
    { surfaceOp: { op: 'replace', startSeq, endSeq },
      sourceEventSeqs: session.surface.nodes.slice(session.surface.nodes.indexOf(startSeq), session.surface.nodes.indexOf(endSeq) + 1) })
  const closed = user('上轮已提交结论')
  const baseline = Number(session.seq) - 1
  const input = user(INPUT_MARKER + '{"version":1,"task":"current"}', { kind: 'plugin:voice-terminal-presearch' })
  const source = { kind: 'model', provider: 'voice-presearch-deepseek', model: 'deepseek-flash' }
  const signed = session.append('assistant/message', { turn: 1, step: 1, stream: [], message: createMessage({
    role: 'assistant', content: [{ type: 'text', text: '托管检索证据' }],
    source: { ...source, replayState: { response: { content_blocks: [{ type: 'web_fetch_tool_result', signature: 'keep-signed' }] } } },
  }) }, { surfaceOp: 'append' }).seq
  const callId = 'research-cards-read'
  const call = session.append('assistant/message', { turn: 1, step: 2, stream: [], message: createMessage({
    role: 'assistant', content: [{ type: 'tool-call', id: callId, name: 'research_cards', arguments: '{}' }], source,
  }) }, { surfaceOp: 'append' }).seq
  const result = session.append('tool/result', { turn: 1, step: 2, message: createToolResultMessage({ callId,
    content: [{ type: 'text', text: '已完成的本地读取' }], isError: false }) }, { surfaceOp: 'append' }).seq
  assert.deepEqual(cardCompactionRange(session, baseline, closed, result), { start: closed, end: closed })
  const oldCheckpoint = replace(closed, closed, '已提交历史检查点')
  assert.equal(cardCompactionRange(session, baseline, oldCheckpoint, call), undefined, '不能切开未回执的调用')
  assert.deepEqual(cardCompactionRange(session, baseline, oldCheckpoint, result), { start: call, end: result })
  replace(call, result, '本轮暂存检查点')
  assert.ok(session.surface.nodes.includes(input) && session.surface.nodes.includes(signed))
  const service = new PresearchService({ sessions: { flush: async () => true } }, undefined, undefined, '', async () => '')
  await service.clearWorker({ agent: { session, runMaintenance: run => run() } }, '本轮失败，按原卡片继续', baseline)
  const visible = JSON.stringify(session.deriveMessages())
  assert.match(visible, /已提交历史检查点/u)
  assert.doesNotMatch(visible, /本轮暂存检查点|keep-signed|VOICE_RESEARCH_INPUT/u)
  assert.match(JSON.stringify(session.snapshotEvents()), /keep-signed/u)
})

test('闲置卡片的摘要授权和进行中的联网研究分开结算', async () => {
  const adapter = new ResearchAdapter('https://api.deepseek.com', () => assert.fail('被拒绝的请求不能访问凭据'))
  const rejected = request => assert.rejects(adapter.stream(request).next(), error => error.code === 'RESEARCH_SCOPE_REJECTED')
  adapter.sessions.add('worker')
  await rejected(options({ purpose: 'compaction' }))
  adapter.summarySessions.add('worker')
  adapter.release('worker')
  await rejected(options())
  await rejected(options({ purpose: 'compaction', sessionId: 'another-card' }))
  await rejected(options({ purpose: 'compaction', model: 'another-model' }))
  adapter.summarySessions.delete('worker')
  await rejected(options({ purpose: 'compaction' }))
})

test('私有代理在同一语音边界替换真实模型表面，落盘失败重试不重复清除', async () => {
  const store = new ResearchStore(':memory:')
  const session = Session.create(SessionId('monitor-reset'))
  session.append('system/message', { turn: 1, step: 1, message: { id: 'system', role: 'system',
    source: { kind: 'system-prompt' }, content: [{ type: 'text', text: '保留监控系统角色' }] } }, { surfaceOp: 'append' })
  session.append('user/message', { id: 'old', role: 'user', source: { kind: 'user' },
    content: [{ type: 'text', text: '监控旧上下文唯一标记' }] }, { surfaceOp: 'append' })
  let flush = false
  const readBoundary = () => session.snapshotEvents().reduce((state, event) => voiceBoundaryProjection.apply(state, event), null)
  const service = new PresearchService({ sessions: { flush: async () => flush },
    sessionProjections: { snapshot: () => ({ values: { voiceSessionBoundary: readBoundary() } }) } },
    store, new ResearchAdapter('https://api.deepseek.com', async () => 'test'), 'https://api.deepseek.com', async () => 'test')
  const handle = { agent: { id: session.id, session, runMaintenance: async run => run() } }
  const context = { rootId: 'root', voiceSessionId: 'voice-new', epoch: 2 }
  try {
    await assert.rejects(service.clearWorker(handle, '仅处理新代次上下文', -1, context), /未落盘/u)
    const seq = session.seq
    flush = true
    await service.clearWorker(handle, '仅处理新代次上下文', -1, context)
    assert.equal(session.seq, seq)
    assert.equal(readBoundary().epoch, 2)
    assert.equal(readBoundary().voice_session_id, 'voice-new')
    assert.ok(!JSON.stringify(session.deriveMessages()).includes('监控旧上下文唯一标记'))
    assert.ok(JSON.stringify(session.deriveMessages()).includes('保留监控系统角色'))
    assert.ok(JSON.stringify(session.snapshotEvents()).includes('监控旧上下文唯一标记'))
  } finally { store.close() }
})

test('运行时关闭：撤销研究接纳后等待原在途opened，迟到监控句柄只回收一次', async () => {
  const store = new ResearchStore(':memory:')
  let begin, release, cancelled = 0, disposed = 0, removedTools = 0
  const started = new Promise(resolve => { begin = resolve })
  const held = new Promise(resolve => { release = resolve })
  const handle = { agent: { cancel() { cancelled++ }, async whenIdle() {} }, async dispose() { disposed++ } }
  const rootCtx = { systemPrompt: { section() { return () => { removedTools++ } } },
    tools: { register() { return () => { removedTools++ } } } }
  const ctx = { sessionPersistence: { async stat() { return undefined } },
    agents: { async create() { begin(); await held; return handle } },
    sessionTitle: { rename() { assert.fail('关闭后不能发布迟到监控身份') } } }
  const service = new PresearchService(ctx, store, new ResearchAdapter('https://api.deepseek.com', async () => 'test'),
    'https://api.deepseek.com', async () => 'test')
  const context = { rootId: 'late-root', root: { ...discoveryAgent('late-root'), ctx: rootCtx }, voiceSessionId: 'voice', epoch: 1, workspaceId: 'w', cwd: 'D:\\w' }
  const opening = service.opened(context)
  await started
  let finished = false
  const closing = service.close().then(() => { finished = true })
  assert.equal(removedTools, 3, '先撤根工具和提示，不等迟到句柄')
  await assert.rejects(service.execute('late-root', 1, 'after-close', { action: 'list' }), /未启用|失效/u)
  await Promise.resolve()
  assert.equal(finished, false, '只有该研究owner的后台清理等待原opened')
  assert.doesNotThrow(() => store.db.prepare('SELECT 1').get(), '原opened结束前不能先关闭其资料库')
  release()
  await Promise.all([opening, closing])
  await service.close()
  assert.equal(cancelled, 1)
  assert.equal(disposed, 1)
  assert.throws(() => store.db.prepare('SELECT 1'), /not open|closed/u)
})

test('实时开关on/off/on：旧opened未完成也不阻塞普通根关闭，后继只在原研究资源释放后挂载', async () => {
  const base = new URL('../../../../.local/cache/tests/', import.meta.url)
  await mkdir(base, { recursive: true })
  const home = await mkdtemp(join(fileURLToPath(base), 'presearch-live-setting-'))
  const previousHome = process.env.DSH_HOME
  process.env.DSH_HOME = home
  const contexts = new VoiceSessionContexts(), effects = [], listeners = new Map(), adapters = new Set(), handles = []
  let enabled = false, begin, release, renamed = 0, maxAdapters = 0
  const started = new Promise(resolve => { begin = resolve })
  const held = new Promise(resolve => { release = resolve })
  const rootCtx = { systemPrompt: { section() { return () => {} } }, tools: { register() { return () => {} } } }
  const root = id => ({ rootId: id, root: { ...discoveryAgent(id), ctx: rootCtx }, voiceSessionId: id, epoch: 1, workspaceId: 'w', cwd: home })
  const ctx = { voiceSessionContexts: contexts, sessionProjections: discoveryProjections, on(name, listener) { listeners.set(name, listener) },
    effect(setup) { effects.push(setup()) }, webServer: { register() { return () => {} } },
    llm: { registerAdapter(_providers, adapter) { adapters.add(adapter); maxAdapters = Math.max(maxAdapters, adapters.size); return () => adapters.delete(adapter) } },
    credentials: { async resolve() { return { value: 'isolated-test' } } },
    sessionPersistence: { async stat() { return undefined } }, sessionTitle: { rename() { renamed++ } },
    agents: { async create(options) {
      const row = { cancelled: 0, disposed: 0 }
      const handle = { agent: { ...discoveryAgent(String(options.sessionId), options.meta.parentSession, options.meta.delegationDepth),
        cancel() { row.cancelled++ }, async whenIdle() {} }, async dispose() { row.disposed++ } }
      handles.push(row)
      if (handles.length === 1) { begin(); await held }
      return handle
    } } }
  const change = value => { enabled = value; listeners.get('loader/volatile-update')() }
  try {
    await contexts.open(root('old-root'))
    await applyPresearch(ctx, { enabled: { get: () => enabled }, baseUrl: 'https://api.deepseek.com', credentialRef: 'DEEPSEEK_API_KEY' })
    assert.equal(handles.length, 0, '默认关闭不创建研究代理')
    change(true); await started
    change(false)
    let closed = false
    const closedVoice = contexts.close('old-root', 'replace').then(() => { closed = true })
    await new Promise(resolve => setImmediate(resolve))
    assert.equal(closed, true, '普通根关闭不能等待已撤监听的研究opened')
    await closedVoice
    await contexts.open(root('new-root'))
    change(true)
    assert.equal(handles.length, 1, '旧owner持有数据库时不创建第二个研究owner')
    release()
    for (let i = 0; i < 100 && renamed !== 1; i++) await new Promise(resolve => setImmediate(resolve))
    assert.equal(handles.length, 2)
    assert.equal(renamed, 1, '旧opened不得再发布监控身份，只有后继可以')
    assert.deepEqual(handles[0], { cancelled: 1, disposed: 1 })
    assert.equal(maxAdapters, 1)
    assert.equal(adapters.size, 1)
    change(false)
    for (let i = 0; i < 100 && adapters.size; i++) await new Promise(resolve => setImmediate(resolve))
    assert.equal(adapters.size, 0)
    assert.deepEqual(handles[1], { cancelled: 1, disposed: 1 })
  } finally {
    release()
    for (const dispose of effects.reverse()) await dispose()
    if (previousHome === undefined) delete process.env.DSH_HOME
    else process.env.DSH_HOME = previousHome
    await rm(home, { recursive: true, force: true })
  }
})

test('文档：图文解析、七日过期、并发上传合并、独立取消、凭据隔离与局部失效', async () => {
  const base = new URL('../../../../.local/cache/tests/', import.meta.url)
  await mkdir(base, { recursive: true })
  const directory = await mkdtemp(join(fileURLToPath(base), 'presearch-files-'))
  await writeFile(join(directory, 'report.pdf'), 'isolated-document-bytes')
  const store = new ResearchStore(':memory:'), shutdown = new AbortController(), cancel = new AbortController()
  let secret = 'one', uploads = 0, release, began
  const started = new Promise(resolveStarted => { began = resolveStarted })
  const held = new Promise(resolveHeld => { release = resolveHeld })
  const original = globalThis.fetch
  globalThis.fetch = async (_url, init) => {
    uploads++
    assert.equal(init.body.get('purpose'), 'rich_layout_recognition')
    assert.equal(init.body.get('expires_after[seconds]'), String(7 * 86400))
    assert.equal([...init.body.keys()][0], 'purpose')
    began(); await held
    return new Response(JSON.stringify({ id: `owned-${uploads}`, created_at: Math.floor(Date.now() / 1000) }))
  }
  const files = new ResearchFiles(store, 'https://api.deepseek.com', async () => secret, shutdown.signal)
  try {
    const first = files.prepare(['report.pdf'], directory, new AbortController().signal)
    await started
    const second = files.prepare(['report.pdf'], directory, cancel.signal)
    await new Promise(resolveWait => setTimeout(resolveWait, 20))
    cancel.abort(new Error('取消本任务'))
    await assert.rejects(second, /取消/u)
    assert.equal(uploads, 1, '一个调用者取消不重传或中止其他调用者的共享上传')
    release()
    const refs = await first
    assert.equal((await files.prepare(['report.pdf'], directory, new AbortController().signal))[0].file_id, refs[0].file_id)
    await writeFile(join(directory, '..meeting.pdf'), 'isolated-document-bytes')
    const [dotFile] = await files.prepare(['..meeting.pdf'], directory, shutdown.signal)
    assert.equal(dotFile.file_id, refs[0].file_id)
    assert.equal(dotFile.path, join(directory, '..meeting.pdf'))
    assert.equal(uploads, 1)
    assert.ok(refs[0].expires > Date.now() + 6 * 86400_000)
    store.forgetUploads([refs[0].file_id])
    await files.prepare(['report.pdf'], directory, new AbortController().signal)
    assert.equal(uploads, 2)
    secret = 'two'
    await files.prepare(['report.pdf'], directory, new AbortController().signal)
    assert.equal(uploads, 3, '换凭据不能复用别的凭据范围的文件编号')
    const child = join(directory, 'child')
    await mkdir(child)
    await assert.rejects(files.prepare(['../report.pdf'], child, shutdown.signal), /工作区内/u)
  } finally { globalThis.fetch = original; shutdown.abort(); await files.settled(); store.close(); await rm(directory, { recursive: true, force: true }) }
})
