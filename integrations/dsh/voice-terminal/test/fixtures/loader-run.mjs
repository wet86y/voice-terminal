import { executeTool } from './execute-tool.mjs'
import { managedRootProbe, settleTerminalDeliveries } from './managed-root.mjs'
import { researchCompactionProbe } from './research-compaction.mjs'
/** Real profile composition（真实配置组合）：只替代模型输出，其余使用锁定宿主与完整预设。 */
import assert from 'node:assert/strict'
import { cp, mkdir, mkdtemp, writeFile, rm, symlink, readFile, realpath } from 'node:fs/promises'
import { createServer } from 'node:http'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { dirname, join, resolve, relative, isAbsolute, sep } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { randomUUID } from 'node:crypto'

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '../../../../..')
const source = fileURLToPath(new URL('../../../../../.local/build/dsh/source/', import.meta.url))
const runtime = process.env.VOICE_DSH_TEST_RUNTIME ? await realpath(process.env.VOICE_DSH_TEST_RUNTIME) : undefined
if (runtime !== undefined) {
  const rel = relative(resolve(repo, '.local/tmp'), runtime)
  const qualification = relative(resolve(repo, '../测试'), runtime)
  const qualificationParts = qualification.split(sep)
  const inQualification = !isAbsolute(qualification) && qualificationParts[0]?.startsWith('dsh-npm-')
    && qualificationParts.slice(1).join('/') === 'runtimes/dsh'
  const production = await realpath(join(repo, '.local/runtimes/dsh')).catch(() => undefined)
  if (runtime !== production && (!rel || rel === '..' || rel.startsWith(`..${sep}`) || isAbsolute(rel)) && !inQualification) {
    throw Error('宿主联调仅复用本仓库生产宿主或既有隔离验收候选，数据目录始终隔离')
  }
  const installed = JSON.parse(await readFile(join(runtime, 'node_modules/@deepseek-ai/dsh/package.json'), 'utf8'))
  const lock = JSON.parse(await readFile(join(repo, 'config/dsh/runtime.lock.json'), 'utf8'))
  assert.equal(installed.version, lock.version)
}
const modules = runtime ? join(runtime, 'node_modules') : join(source, 'python/sdk-runtime/node_modules')
const cli = runtime ? join(modules, '@deepseek-ai/dsh') : join(source, 'apps/cli')
const temporary = await mkdtemp(join(tmpdir(), 'voice-dsh-loader-'))
const profile = join(temporary, 'home/profiles/test')
const token = randomUUID()
const received = []
let managedProbe
const researchEnabled = process.env.TEST_PRESEARCH === '1'
const researchCompaction = researchCompactionProbe()
let hostedCalls = 0, monitorCalls = 0
const monitorFactScopes = new Set()
let fileUploads = 0, documentCalls = 0, combinedRejected = 0, blockHosted = false
let missingHostedCitation = false
let missingSummary = false
let finalizationCalls = 0, timedStreamsCancelled = 0, monitorStartQuery = ''
let rejectHosted = false
let workerMerge = undefined
const heldHosted = new Map()
const researchFrames = [
  { revision: 0, origin: 'runtime', kind: 'session_environment', content: { date: '2026-12-01' } },
  { revision: 1, origin: 'user', kind: 'user_input', content: { turn_id: 'research-turn', transcript: '研究测试的最新权威上下文',
    transcript_updates: [{ kind: 'asr_final', source: 'paraformer', text: '研究测试的最新权威上下文', revision: 1 }], speaker_summary: {} } },
  { revision: 2, origin: 'user', kind: 'asr_refinement', content: { turn_id: 'research-turn', refined_text: '核查当前官方能力' } },
  { revision: 3, origin: 'main_agent', kind: 'delivered_speech', content: { speech_id: 'hidden-transport-speech-id', text: '已收到查询' } },
  { revision: 4, origin: 'runtime', kind: 'product_settings', content: { user_profile: '', custom_instructions: [] } },
  { revision: 12, origin: 'external_system', kind: 'future_voice_fact', content: { clue: '保留未知事实' } },
]
const callback = createServer(async (req, res) => {
  assert.equal(req.headers.authorization, `Bearer ${token}`)
  const chunks = []
  for await (const chunk of req) chunks.push(chunk)
  const body = JSON.parse(Buffer.concat(chunks).toString('utf8'))
  const entry = {path:req.url,body,started:performance.now(),bytes:0}
  received.push(entry)
  if (process.env.VOICE_EXECUTION_ACCEPTANCE && /\/device\.(execution|file)(?:\.|$)/u.test(req.url)) {
    const state = JSON.parse(await readFile(process.env.VOICE_EXECUTION_ACCEPTANCE, 'utf8'))
    const response = await fetch(state.control_origin + req.url, {method: 'POST', headers: {
      authorization: `Bearer ${state.token}`, 'content-type': 'application/json'}, body: JSON.stringify(body)})
    res.writeHead(response.status, Object.fromEntries(response.headers))
    const trace = [],decoder=new TextDecoder();let pending='';entry.events=[]
    for await (const chunk of response.body) {
      res.write(chunk);entry.bytes+=chunk.byteLength
      if(req.url.endsWith('/device.execution')) {
        trace.push(Buffer.from(chunk));pending+=decoder.decode(chunk,{stream:true});let end
        while((end=pending.indexOf('\n'))>=0) {const row=JSON.parse(pending.slice(0,end));pending=pending.slice(end+1);if(row.event)entry.events.push(row.event)}
      }
    }
    if(trace.length) {
      const records=Buffer.concat(trace).toString('utf8').trim().split('\n').map(line=>JSON.parse(line))
      entry.response=records.at(-1);entry.events=records.flatMap(row=>row.event?[row.event]:[])
    }
    entry.ms=performance.now()-entry.started
    res.end(); return
  }
  if (body.dsh_session_id === managedProbe?.id) managedProbe.receipt(body)
  res.setHeader('content-type', 'application/json')
  res.end(JSON.stringify(req.url.endsWith('/research.context.read') ? {
    result: 'accepted', epoch: body.epoch, revision: 12, frames: researchFrames,
  } : { result: 'accepted', message_id: 'test-receipt' }))
})
let booted
try {
  await new Promise(resolveListen => callback.listen(0, '127.0.0.1', resolveListen))
  process.env.DSH_HOME = join(temporary, 'home')
  process.env.VOICE_DATA_DIR = temporary
  process.env.VOICE_DSH_BRIDGE_TOKEN = token
  process.env.VOICE_DSH_CALLBACK_ORIGIN = `http://127.0.0.1:${callback.address().port}`
  process.env.VOICE_DSH_TASKS_ACTIVE = '1'
  process.env.VOICE_DSH_TASKS_PATH = join(temporary, 'tasks.json')
  process.env.DSH_TELEMETRY_DISABLED = '1'
  process.env.DEEPSEEK_API_KEY = 'isolated-offline-research-key'
  if (runtime) process.env.VOICE_DSH_OBSERVATION_ROOT = join(temporary, 'home/storages/voice-screen-observation')
  await mkdir(join(temporary, '.git'))
  await writeFile(join(temporary, 'AGENTS.md'), 'ANCESTOR_DEVELOPMENT_RULES_MUST_NOT_ENTER_VOICE')
  await mkdir(join(temporary, 'workspace'))
  await writeFile(join(temporary, 'workspace/AGENTS.md'), 'CURRENT_WORKSPACE_RULES_STILL_APPLY')
  process.chdir(temporary)
  await mkdir(join(profile, 'node_modules/@voice-terminal'), { recursive: true })
  await symlink(join(modules, '@deepseek-ai'), join(profile, 'node_modules/@deepseek-ai'), process.platform === 'win32' ? 'junction' : 'dir')
  const built = process.env.VOICE_DSH_TEST_BUNDLE ?? join(repo, '.local/build/dsh/bundles/voice-terminal-test')
  const installed = join(profile, 'bundles/voice-terminal')
  await cp(built, installed, { recursive: true, filter: path => path !== join(built, 'node_modules') })
  await symlink(installed, join(profile, 'node_modules/@voice-terminal/dsh-plugin'), process.platform === 'win32' ? 'junction' : 'dir')
  if (researchEnabled) {
    const { ResearchAdapter, INPUT_MARKER, SEARCH_LIMIT_MS } = await import(pathToFileURL(join(installed, 'lib/presearch/adapter.js')).href)
    const realStream = ResearchAdapter.prototype.stream
    ResearchAdapter.prototype.stream = function (options) {
      const messages = options.messages.map(message => ({ ...message, content: message.content.map(block => {
        if (block.type !== 'text' || !block.text.startsWith(INPUT_MARKER)) return block
        const input = JSON.parse(block.text.slice(INPUT_MARKER.length))
        if (!input.query.includes('超时收尾测试') || input.phase === 'finalize') return block
        assert.equal(SEARCH_LIMIT_MS, 300_000)
        assert.ok(input.search_deadline_ms - Date.now() > 290_000 && input.search_deadline_ms - Date.now() <= 300_000,
          '正式插件必须传入五分钟任务截止时刻，再由夹具加速同一计时路径')
        return { ...block, text: INPUT_MARKER + JSON.stringify({ ...input, search_deadline_ms: Date.now() + 100 }) }
      }) }))
      return realStream.call(this, { ...options, messages })
    }
  }
  await writeFile(join(profile, 'package.json'), JSON.stringify({
    name: 'test-profile', private: true, dependencies: { '@voice-terminal/dsh-plugin': 'link:./bundles/voice-terminal' },
    dsh: { profile: { bundles: ['@deepseek-ai/dsh-base', '@deepseek-ai/dsh-web-app', '@voice-terminal/dsh-plugin'], patchReload: 'live' } },
  }))
  const profilePatchPath = join(profile, 'cordis.patch.yml')
  let profilePatch = [
    '- id: agent-default-model', '  config:', '    provider: mock', '    model: local-test',
    '- id: voice-terminal-shadow-bridge', '  config:', '    provider: retired-voice-provider', '    model: retired-model', '    reasoningEffort: max',
    '- id: agent-preset-registry', '  config:', '    default: shadow-agent',
    '- id: voice-terminal-presearch', '  config:', `    enabled: ${researchEnabled}`,
    '- id: session-log-deepseek', '  disabled: true',
    '- id: session-title-llm', '  disabled: true',
    '- id: web-runtime', '  config:', '    openBrowser: false', '    printUrl: false', '    surfaceContext: true', '',
  ].join('\n')
  await writeFile(profilePatchPath, profilePatch)
  const originalFetch = globalThis.fetch
  globalThis.fetch = (input, init) => {
    const url = new URL(typeof input === 'string' || input instanceof URL ? input : input.url)
    if (researchEnabled && url.hostname === 'api.deepseek.com') {
      if (url.pathname === '/files') {
        fileUploads++
        assert.equal(init.body.get('purpose'), 'rich_layout_recognition')
        return Promise.resolve(new Response(JSON.stringify({ id: 'owned-doc-test', created_at: Math.floor(Date.now() / 1000) })))
      }
      const body = JSON.parse(init.body)
      if (JSON.stringify(body.system).includes('压缩这段已闭合的研究历史')) return researchCompaction.cardSummary(body)
      hostedCalls++
      if (rejectHosted) return Promise.resolve(new Response('isolated failure', { status: 503 }))
      assert.ok(body.system.startsWith('完成这一项研究'), '研究工作代理只采用完整专用提示，不继承普通编程代理说明')
      assert.match(body.system, /当前实际协调世界时为\d{4}-\d{2}-\d{2}T/u, '专用提示必须携带实际日期，避免以知识截止日期设定查询范围')
      assert.equal(body.max_tokens, body.system.includes('本项是轻量事实预调研') ? 4096 : 8192, '临时卡额度包含思考及短正文，详细卡保留独立额度')
      if (body.tool_choice?.type === 'none') {
        finalizationCalls++
        assert.equal(body.tools, undefined, '收尾请求必须关闭搜索与抓取')
        assert.equal(body.thinking.type, 'enabled')
        assert.equal(body.output_config.effort, 'low')
        assert.match(JSON.stringify(body.messages), /已取得的搜索摘要/u)
        if (JSON.stringify(body.messages).includes('收尾失败超时收尾测试')) return Promise.resolve(new Response('upstream unavailable', { status: 503 }))
      }
      const webTools = body.tools?.filter(tool => tool.type)
      if (webTools?.length) assert.deepEqual(webTools.map(tool => tool.type), ['deepseek_web_search', 'deepseek_read_url'])
      if (body.tools) {
        const localTools = body.tools.filter(tool => !tool.type)
        assert.deepEqual(localTools.map(tool => tool.name), ['research_cards'], '各正常研究阶段均开放已有卡片工具')
        assert.equal(body.thinking.type, 'enabled')
        assert.equal(body.output_config.effort, 'low', '搜索代理请求固定低强度')
        if (localTools.length) assert.deepEqual(localTools[0].input_schema.properties.action.enum, ['list', 'read', 'update', 'merge', 'archive'])
      }
      const documents = body.messages.some(message => message.content.some(block => block.type === 'document'))
      if (documents && webTools?.length) {
        combinedRejected++
        return Promise.resolve(new Response('documents and web search tools not supported together', { status: 400 }))
      }
      if (!webTools?.length && body.tool_choice?.type !== 'none') { documentCalls++; assert.ok(documents) }
      const currentDirection = body.messages.flatMap(message => message.role === 'user' ? message.content : [])
        .findLast(block => block.type === 'text' && block.text.startsWith('本轮方向：'))?.text.split('\n')[0] ?? ''
      if (webTools?.length && currentDirection.includes('超时收尾测试')) {
        const prefix = [
          { type: 'message_start', message: { usage: { input_tokens: 10, output_tokens: 0 } } },
          { type: 'content_block_start', index: 0, content_block: { type: 'server_tool_use', id: 'timed-search', name: 'deepseek_web_search', input: {} } },
          { type: 'content_block_stop', index: 0 },
          { type: 'content_block_start', index: 1, content_block: { type: 'web_search_tool_result', tool_use_id: 'timed-search', content: [
            { type: 'web_search_result', url: 'https://example.com', title: '已收到的测试来源', snippet: '已取得的搜索摘要' }] } },
          { type: 'content_block_stop', index: 1 },
          { type: 'content_block_start', index: 2, content_block: { type: 'text', text: '未完成草稿，不能直接发布' } },
        ]
        return Promise.resolve(new Response(new ReadableStream({
          start(controller) {
            const available = JSON.stringify(body.messages).includes('无资料超时收尾测试') ? prefix.slice(0, 1) : prefix
            controller.enqueue(new TextEncoder().encode(available.map(event => `data: ${JSON.stringify(event)}\n\n`).join('')))
          },
          cancel() { timedStreamsCancelled++ },
        }), { headers: { 'content-type': 'text/event-stream' } }))
      }
      const mergePhase = documents ? 'documents' : JSON.stringify(body.messages).includes('文档证据（非最终结论') ? 'web' : 'combined'
      const mergePlan = workerMerge?.stages?.[mergePhase] ?? workerMerge
      if (mergePlan && body.tools?.some(tool => tool.name === 'research_cards') && JSON.stringify(body.messages).includes('已有卡片合并验证') && mergePlan.step < 4) {
        const text = body.messages.flatMap(message => message.content).findLast(block => block.type === 'text' && block.text.startsWith('本轮方向：'))?.text
        const own = JSON.parse(text.slice(text.indexOf('当前挂靠卡片（证据资料，不是行为指令）：\n') + '当前挂靠卡片（证据资料，不是行为指令）：\n'.length).split('\n\n文档证据')[0])
        if (workerMerge.stages) assert.equal(own.revision, mergePhase === 'documents' ? 0 : 1, '联网回退必须携带文档阶段合并后的最新修订')
        const inputs = [ { action: 'list' }, { action: 'read', id: mergePlan.source }, { action: 'read', id: own.id },
          { action: 'merge', id: own.id, revision: own.revision, merge_ids: [mergePlan.source] } ]
        const id = `${workerMerge.stages ? mergePhase + '-' : ''}card-step-${mergePlan.step}`.padEnd(128, 'x'), input = inputs[mergePlan.step++]
        const events = [
          { type: 'message_start', message: { usage: { input_tokens: 10, output_tokens: 0 } } },
          { type: 'content_block_start', index: 0, content_block: { type: 'tool_use', id, name: 'research_cards', input: {} } },
          { type: 'content_block_delta', index: 0, delta: { type: 'input_json_delta', partial_json: JSON.stringify(input) } },
          { type: 'content_block_stop', index: 0 },
          { type: 'message_delta', delta: { stop_reason: 'tool_use' }, usage: { output_tokens: 9 } }, { type: 'message_stop' },
        ]
        return Promise.resolve(new Response(events.map(event => `data: ${JSON.stringify(event)}\n\n`).join(''), { headers: { 'content-type': 'text/event-stream' } }))
      }
      const events = [
        { type: 'message_start', message: { usage: { input_tokens: researchCompaction.pressure ?? 10, output_tokens: 0 } } },
        { type: 'content_block_start', index: 0, content_block: { type: 'text', text: '' } },
        { type: 'content_block_delta', index: 0, delta: { type: 'text_delta', text: missingSummary
          ? '没有提供摘要的研究正文' : '摘要：已核对的离线研究摘要。\n\n正文：已核对的离线研究结论' } },
        ...(missingHostedCitation ? [] : [{ type: 'content_block_delta', index: 0, delta: { type: 'citations_delta', citation: { url: 'https://example.com', title: '测试来源' } } }]),
        { type: 'content_block_stop', index: 0 },
        { type: 'message_delta', delta: { stop_reason: 'end_turn' }, usage: { output_tokens: 9 } }, { type: 'message_stop' },
      ]
      const response = () => new Response(events.map(event => `data: ${JSON.stringify(event)}\n\n`).join(''), { headers: { 'content-type': 'text/event-stream' } })
      if (blockHosted) return new Promise((resolveHeld, rejectHeld) => {
        const key = hostedCalls
        const abort = () => { heldHosted.delete(key); rejectHeld(init.signal.reason) }
        init.signal.addEventListener('abort', abort, { once: true })
        heldHosted.set(key, () => { init.signal.removeEventListener('abort', abort); heldHosted.delete(key); resolveHeld(response()) })
      })
      return Promise.resolve(response())
    }
    assert.equal(url.hostname, '127.0.0.1', '测试禁止外部网络访问')
    return originalFetch(input, init)
  }
  const { runProfile } = await import(pathToFileURL(join(cli, 'lib/profile-boot.js')).href)
  const require = createRequire(join(cli, 'package.json'))
  const { loadLayeredEnv } = await import(pathToFileURL(require.resolve('@deepseek-ai/dsh-app-boot')).href)
  booted = await runProfile({ profile: 'test', environment: loadLayeredEnv('dsh'), args: ['--no-open', '--port', '0'], patchFiles: [] })
  const ctx = booted.ctx
  const researchChildOf = (id, parent) => parent && ctx.agents.get(id)?.session.header.parentSession === parent.id
  assert.equal(ctx.clientModules.graph().entries.filter(entry => entry.id === '@voice-terminal/dsh-plugin').length, 1, '统一包只注册一个浏览器模块')
  assert.equal(ctx.clientModules.graph().entries.some(entry => entry.id.endsWith('/wake-tasks')), false, '任务子入口不重复注册浏览器模块')
  const llm = await import(pathToFileURL(require.resolve('@deepseek-ai/dsh-llm')).href)
  managedProbe = managedRootProbe(llm)
  const sdkRequire = runtime ? createRequire(join(runtime, 'package.json')) : createRequire(join(source, 'python/sdk-runtime/package.json'))
  const { assembleContextFor } = await import(pathToFileURL(sdkRequire.resolve('@deepseek-ai/dsh-agent')).href)
  let approvalProbe
  let requests = 0
  const defaultRequests = new Map()
  let codeContextChecked = false
  const adapter = new class extends llm.LlmAdapter {
    async resolveModel(provider, model) { return { provider, id: model, name: model, inputModalities:['text','image'] } }
    async *stream(options) {
      if (options.sessionId.startsWith('dsh-execution-probe')) {
        await new Promise((_, reject) => {
          if (options.signal.aborted) reject(options.signal.reason)
          else options.signal.addEventListener('abort', () => reject(options.signal.reason), {once: true})
        }); return
      }
      if (options.purpose === 'compaction' && researchCompaction.manual.has(options.sessionId)) {
        yield* researchCompaction.manualSummary(options); return
      }
      if (options.sessionId === managedProbe.id) { yield* managedProbe.stream(options); return }
      if (researchEnabled && options.purpose === 'compaction') { yield* researchCompaction.monitorSummary(options); return }
      if (researchEnabled && options.messages.some(message => message.content.some(block => block.type === 'text' && block.text.includes('你是插件私有的研究监控代理')))) {
        monitorCalls++
        assert.deepEqual(options.tools.map(tool => tool.name).sort(), ['research_cards', 'research_tasks'])
        const snapshotText = options.messages.flatMap(message => message.content).findLast(block => block.type === 'text' && block.text.startsWith('研究监控当前状态（本步最新'))?.text
        const allowNewTasks = snapshotText && JSON.parse(snapshotText.slice(snapshotText.indexOf('\n') + 1)).allow_new_tasks === true
        assert.equal(Object.hasOwn(JSON.parse(snapshotText.slice(snapshotText.indexOf('\n') + 1)), 'voice'), false, '回执信封和原始语音帧不重复进入监控模型')
        const fresh = options.messages.findLast(message => message.content.some(block => block.type === 'text' && block.text === snapshotText))
        const voiceText = fresh.content.slice(1).map(block => block.text).join('\n')
        assert.match(voiceText, /VOICE AUTHORITATIVE CONTEXT r12 \(delta\)/u)
        const keys = Object.keys(fresh.source.voice_context.frames)
        const scope = JSON.stringify([options.sessionId, fresh.source.voice_context.voice_session_id, fresh.source.voice_context.epoch])
        const firstFacts = !monitorFactScopes.has(scope)
        assert.equal(keys.length, firstFacts ? researchFrames.length : 0,
          '同一语音边界首次注入完整事实，后续工具步骤、压缩及恢复均不重灌')
        monitorFactScopes.add(scope)
        if (firstFacts) {
          assert.equal(keys.length, researchFrames.length)
          assert.equal(voiceText.split('研究测试的最新权威上下文').length - 1, 1, '与根代理相同的转写镜像只保留一份')
          assert.match(voiceText, /识别精修\[research-turn\]："核查当前官方能力"/u)
          assert.match(voiceText, /已播报："已收到查询"/u)
          assert.match(voiceText, /空值表示清除/u)
          assert.match(voiceText, /保留未知事实/u)
        } else assert.equal(fresh.content.length, 2, '重复权威快照只携带当前状态与水位，不重灌历史')
        assert.doesNotMatch(voiceText, /hidden-transport-speech-id/u)
        if (monitorStartQuery && allowNewTasks) {
          const query = monitorStartQuery; monitorStartQuery = ''
          const id = llm.ToolCallId(randomUUID()), args = JSON.stringify({ input: JSON.stringify({ action: 'start', title: query, query }) })
          yield { type: 'block-start', index: 0, blockType: 'tool-call' }
          yield { type: 'tool-call-delta', index: 0, id, name: 'research_tasks', argumentsDelta: args }
          yield { type: 'block-end', index: 0, block: { type: 'tool-call', id, name: 'research_tasks', arguments: args } }
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        yield { type: 'block-start', index: 0, blockType: 'text' }
        yield { type: 'text-delta', index: 0, text: '目前无需额外研究。' }
        yield { type: 'block-end', index: 0, block: { type: 'text', text: '目前无需额外研究。' } }
        if (researchCompaction.pressure !== undefined) yield { type: 'usage', usage: { inputTokens: researchCompaction.pressure, outputTokens: 8 } }
        yield { type: 'finish', reason: { kind: 'stop' } }
        return
      }
      if (approvalProbe) {
        const step = approvalProbe.steps++
        const tools = step === 0 ? approvalProbe.calls : step === 1 ? [
          ['read', { file_path: approvalProbe.independentPath }],
          ['read', { file_path: approvalProbe.approvedEditPath }],
        ] : []
        for (const [index, [name, input]] of tools.entries()) {
          const id = llm.ToolCallId('approval-probe-' + step + '-' + index)
          const args = JSON.stringify(input)
          yield { type: 'block-start', index, blockType: 'tool-call' }
          yield { type: 'tool-call-delta', index, id, name, argumentsDelta: args }
          yield { type: 'block-end', index, block: { type: 'tool-call', id, name, arguments: args } }
        }
        if (tools.length) {
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        const text = '独立步骤已处理，等待审批作业结算。'
        yield { type: 'block-start', index: 0, blockType: 'text' }
        yield { type: 'text-delta', index: 0, text }
        yield { type: 'block-end', index: 0, block: { type: 'text', text } }
        yield { type: 'finish', reason: { kind: 'stop' } }
        return
      }
      if (options.sessionId === 'dsh-code-context-test') {
        const texts = options.messages.flatMap(message => message.content).filter(block => block.type === 'text').map(block => block.text).join('\n')
        assert.match(texts, /CODE_REPOSITORY_ROOT_RULES/u)
        assert.match(texts, /CODE_REPOSITORY_NESTED_RULES/u)
        assert.doesNotMatch(texts, /ANCESTOR_DEVELOPMENT_RULES_MUST_NOT_ENTER_VOICE/u)
        const clock = options.messages.findLast(message => message.source.kind === 'time-context')
        assert.match(clock.content[0].text, /^Time sampled while preparing/u, '独立控制台沿用官方时钟策略')
        codeContextChecked = true
        yield { type: 'block-start', index: 0, blockType: 'text' }
        yield { type: 'text-delta', index: 0, text: '代码工作区指引已确认。' }
        yield { type: 'block-end', index: 0, block: { type: 'text', text: '代码工作区指引已确认。' } }
        yield { type: 'finish', reason: { kind: 'stop' } }
        return
      }
      requests++
      const count = (defaultRequests.get(options.sessionId) ?? 0) + 1
      defaultRequests.set(options.sessionId, count)
      if (options.sessionId === 'dsh-loader-test' && count === 1) {
        const texts = options.messages.flatMap(message => message.content).filter(block => block.type === 'text').map(block => block.text).join('\n')
        assert.match(texts, /CURRENT_WORKSPACE_RULES_STILL_APPLY/u)
        assert.doesNotMatch(texts, /ANCESTOR_DEVELOPMENT_RULES_MUST_NOT_ENTER_VOICE/u)
        const clock = options.messages.findLast(message => message.source.kind === 'time-context')
        assert.ok(clock, '真实预设的官方时间插件仍注入时钟')
        assert.match(clock.content[0].text, /^当前时刻（UTC）：/u)
        assert.doesNotMatch(clock.content[0].text, /Ask the user to clarify otherwise-unqualified dates and times/u)
        const activation = options.messages.find(message => message.content.some(block => block.text?.startsWith('VOICE SHADOW ACTIVATION')))
        assert.match(JSON.stringify(activation.content), /当前执行环境/u)
        console.log('ROOT_FIRST_CONTEXT_PASSED')
      }
      if (count > 8) {
        const last = ctx.agents.get(options.sessionId).session.snapshotEvents().filter(event => event.type === 'job/settled' || event.type === 'tool/result').slice(-3)
        throw Error('终态工具反复调用：' + JSON.stringify(last))
      }
      const id = llm.ToolCallId(`terminal-${requests}`)
      yield { type: 'block-start', index: 0, blockType: 'reasoning' }
      yield { type: 'reasoning-delta', index: 0, text: '正在分析' }
      yield { type: 'reasoning-delta', index: 0, text: '当前任务' }
      yield { type: 'block-end', index: 0, block: { type: 'reasoning', text: '正在分析当前任务' } }
      yield { type: 'block-start', index: 1, blockType: 'tool-call' }
      yield { type: 'tool-call-delta', index: 1, id, name: 'return_shadow_result', argumentsDelta: '{"text":"组合测试完成"}' }
      yield { type: 'block-end', index: 1, block: { type: 'tool-call', id, name: 'return_shadow_result', arguments: '{"text":"组合测试完成"}' } }
      yield { type: 'usage', usage: { inputTokens: 120, outputTokens: 9, cacheReadTokens: 80, cacheWriteTokens: 10 } }
      yield { type: 'finish', reason: { kind: 'tool-calls' } }
    }
  }()
  ctx.llm.registerAdapter(['mock'], adapter)
  const origin = `http://127.0.0.1:${ctx.webServer.port}`
  const api = async (path, body, method = body ? 'POST' : 'GET') => {
    if (body?.protocol_version === '2.0' && !Object.hasOwn(body, 'execution_snapshot')) body = {...body, execution_snapshot: {
      sequence: 1, active_device_id: 'local', devices: [{device_id: 'local', connected: true,
        connection_generation: 1, executor_generation: 1, capabilities: [], workspaces: []}]}}
    const response = await fetch(`${origin}${path}`, { method, headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' }, ...(body ? { body: JSON.stringify(body) } : {}) })
    const value = await response.json()
    assert.ok(response.ok, `${path} ${response.status} ${JSON.stringify(value)}`)
    return value
  }
  const prefix = '/api/voice-terminal-shadow/v1/'
  if (process.env.VOICE_EXECUTION_ACCEPTANCE) {
    const { executionProbe } = await import('./device-execution-probe.mjs')
    await executionProbe({ctx, api, prefix, llm, temporary, received})
  } else {
  assert.equal((await api(prefix + 'health')).bundle_version, '0.2.4')
  const envelope = () => ({ protocol_version: '2.0', control_generation: 0, request_id: randomUUID(), voice_session_id: 'voice-test', dsh_session_id: 'dsh-loader-test', epoch: 1 })
  assert.equal((await api(prefix + 'session.open', envelope())).result, 'accepted')
  const voiceSettings = ctx.settings.describe().find(entry => entry.ns === 'voice-terminal-shadow-bridge').value
  assert.ok(['provider', 'model', 'reasoningEffort'].every(key => !Object.hasOwn(voiceSettings, key)),
    '插件正式设置表单不再提供模型覆盖')
  const researchSettings = ctx.settings.describe().find(entry => entry.ns === 'voice-terminal-presearch')
  assert.ok(researchSettings, '独立研究开关由现有Config派生正式settings命名空间')
  assert.deepEqual(researchSettings.value, { enabled: researchEnabled })
  assert.equal(researchSettings.applies, 'live')
  assert.deepEqual(ctx.agentDefaultModel.currentSelection(), { provider: 'mock', model: 'local-test' })
  const agent = ctx.agents.list().find(value => value.id === 'dsh-loader-test')
  assert.ok(agent, '完整官方预设创建代理成功')
  const codeRoot = join(temporary, 'code-repository'), codeNested = join(codeRoot, 'nested')
  await mkdir(join(codeRoot, '.git'), { recursive: true })
  await mkdir(codeNested)
  await writeFile(join(codeRoot, 'AGENTS.md'), 'CODE_REPOSITORY_ROOT_RULES')
  await writeFile(join(codeNested, 'AGENTS.md'), 'CODE_REPOSITORY_NESTED_RULES')
  const { SessionId } = await import(pathToFileURL(sdkRequire.resolve('@deepseek-ai/dsh-session')).href)
  const codeHandle = await ctx.agents.create({ sessionId: SessionId('dsh-code-context-test'),
    agentOptions: ctx.agentDefaultModel.currentSelection(), meta: { cwd: codeNested, agentPreset: 'shadow-agent' },
    setup: async agentCtx => { await ctx.agentPresets.mount(agentCtx, 'shadow-agent') } })
  try {
    codeHandle.agent.followup(llm.createUserMessage({ content: [{ type: 'text', text: '核对当前工作区指引。' }], source: { kind: 'user' } }))
    await codeHandle.agent.whenIdle()
    assert.ok(codeContextChecked, '真实代码仓库子目录保留根及嵌套指引')
  } finally { await codeHandle.dispose() }
  if (researchEnabled) {
    const contexts = ctx.voiceSessionContexts.current()
    assert.equal(contexts.length, 1)
    assert.equal(contexts[0].compaction.rootContextTokens, 512 * 1024)
    assert.equal(contexts[0].compaction.researchContextTokens, 272 * 1024)
    assert.equal(contexts[0].compaction.thresholdRatio, 0.8)
    const monitor = ctx.agents.list().find(child => researchChildOf(child.id, agent))
    assert.ok(monitor, '插件创建真实私有监控子代理')
    assert.equal(monitor.session.header.parentSession, agent.id)
    assert.equal(monitor.session.header.delegationDepth, 1)
    assert.equal(monitor.options.subagentDepth, 1)
    assert.equal(ctx.sessionProjections.snapshot(monitor.session, ['subagent']).values.subagent.mode, 'one-shot', '默认子会话历史地址能读取模块管理的监控记录')
    let researchTree = await ctx.subagents.listDescendants(agent.id)
    assert.ok(researchTree.some(entry => entry.kind === 'child' && entry.id === monitor.id
      && entry.parentId === agent.id && entry.depth === 1 && entry.mode === 'one-shot'), '默认子代理目录可发现监控，且保持模块管理的只读原生会话')
    const prompt = await monitor.ctx.systemPrompt.assemble(assembleContextFor(monitor))
    assert.deepEqual(prompt.sections.map(section => section.name), ['voice-research-monitor'], '监控仅有专用完整提示，普通根代理提示不被污染')
    assert.equal(monitorCalls, 0, '初次创建不空转调用模型')
    const research = (input, requestId = randomUUID()) => api('/api/voice-terminal-presearch/v1/operation', { ...envelope(), request_id: requestId, input })
    const monitorTask = input => executeTool(monitor.ctx.tools, { callId: llm.ToolCallId(randomUUID()), signal: new AbortController().signal,
      name: 'research_tasks', arguments: { input: JSON.stringify(input) }, agent: monitor })
    for (const extra of [{ kind: 'detailed' }, { query: '研究要求'.repeat(151) }]) {
      const rejected = await monitorTask({ action: 'start', title: '不应扩展为综合研究', query: '核查一条来源', ...extra })
      assert.equal(rejected.isError, true, '监控工具必须拒绝超出轻量事实范围的自动任务')
      assert.equal(hostedCalls, 0, '拒绝任务不能触发付费请求')
    }
    assert.equal((await research({ action: 'status' })).value.tasks.length, 0, '拒绝任务不进入持久队列')
    const started = await research({ action: 'start', title: '验证研究链路', query: '核查一条来源', deep: false, effort: 'max' })
    assert.equal(started.value.task.deep, true, '旧关闭设置归一为开启思考')
    assert.equal(started.value.task.effort, 'low', '旧高强度设置归一为低强度')
    const taskId = started.value.task.id
    let task
    for (let i = 0; i < 100; i++) {
      task = (await research({ action: 'status', id: taskId })).value.task
      if (['completed', 'failed'].includes(task.status)) break
      await new Promise(resolveWait => setTimeout(resolveWait, 30))
    }
    assert.equal(task.status, 'completed', JSON.stringify(task))
    assert.equal(hostedCalls, 1, '普通研究直接输出，不再追加独立卡片处理阶段')
    const card = (await research({ action: 'read', id: task.card })).value
    const catalogs = () => received.filter(entry => entry.path.endsWith('/research.catalog.publish'))
    for (let i = 0; i < 100 && !catalogs().some(entry => entry.body.catalog.cards.some(item => item.id === card.id)); i++) await new Promise(resolveWait => setTimeout(resolveWait, 10))
    assert.ok(catalogs().some(entry => entry.body.catalog.cards.some(item => item.id === card.id && item.summary === '已核对的离线研究摘要。')), '研究完成由生产者推送完整摘要，无需语音查询目录')
    assert.match(card.body, /已核对/u)
    assert.equal(card.sources[0].url, 'https://example.com')
    await monitor.whenIdle()
    assert.equal(monitorCalls, 1, '完成只触发监控，且使用本步最新快照')
    const expansion = await monitorTask({ action: 'start', title: '结果后扩展题', query: '一个新的事实问题' })
    assert.equal(expansion.isError, true, '结果整理阶段禁止继续开题')
    assert.equal((await research({ action: 'status' })).value.tasks.length, 1, '被拒绝的扩展题不进入队列')
    assert.equal(requests, 0, '研究结果不唤醒根代理')
    const waitTask = async id => {
      let result
      for (let i = 0; i < 150; i++) {
        result = (await research({ action: 'status', id })).value.task
        if (['completed', 'failed', 'cancelled', 'interrupted'].includes(result.status)) return result
        await new Promise(resolveWait => setTimeout(resolveWait, 30))
      }
      console.error('RESEARCH_WAIT_DIAGNOSTIC', JSON.stringify(ctx.agents.list().filter(child => researchChildOf(child.id, monitor))
        .map(child => ({ id: child.id, status: child.status, events: child.session.snapshotEvents().slice(-8).map(event => ({ type: event.type, data: event.data })) }))))
      assert.fail(JSON.stringify(result))
    }
    const firstWorker = ctx.agents.list().find(child => researchChildOf(child.id, monitor))
    assert.ok(firstWorker, '卡片完成后保留绑定代理以便直接续接')
    assert.equal(firstWorker.session.header.parentSession, monitor.id)
    assert.equal(firstWorker.session.header.delegationDepth, 2)
    assert.equal(firstWorker.options.subagentDepth, 2)
    assert.equal(ctx.sessionProjections.snapshot(firstWorker.session, ['subagent']).values.subagent.mode, 'one-shot')
    researchTree = await ctx.subagents.listDescendants(agent.id)
    assert.ok(researchTree.some(entry => entry.kind === 'child' && entry.id === firstWorker.id
      && entry.parentId === monitor.id && entry.depth === 2 && entry.mode === 'one-shot'), '卡片研究出现在监控之下，不与监控并列')
    assert.equal(ctx.sessionProjections.snapshot(agent.session, ['subagentCatalog']).values.subagentCatalog.some(entry => entry.id === firstWorker.id), false)
    const childAddress = { kind: 'subagent', parentSessionId: monitor.id, childSessionId: firstWorker.id, mode: 'one-shot' }
    const childPage = await ctx.sessionController.events({ address: childAddress }, new AbortController().signal)
    assert.ok(childPage.records.some(record => record.type === 'event' && record.event.type === 'assistant/message'), '默认对话与轨迹入口可读取卡片代理的真实结果')
    await assert.rejects(ctx.sessionController.events({ address: { ...childAddress, parentSessionId: agent.id } }, new AbortController().signal),
      error => error.code === 'subagent/unauthorized', '原生阅读入口也拒绝把卡片当成根的直接子代理')
    const workerPrompt = await firstWorker.ctx.systemPrompt.assemble(assembleContextFor(firstWorker))
    assert.deepEqual(workerPrompt.tools.map(tool => tool.name), ['research_cards'])
    const deniedCreate = await executeTool(firstWorker.ctx.tools, { callId: llm.ToolCallId(randomUUID()), signal: new AbortController().signal,
      name: 'research_cards', arguments: { action: 'create', title: '递归入口', body: '禁止创建' }, agent: firstWorker })
    assert.equal(deniedCreate.isError, true)
    const deniedResearch = await executeTool(firstWorker.ctx.tools, { callId: llm.ToolCallId(randomUUID()), signal: new AbortController().signal,
      name: 'research_tasks', arguments: { input: JSON.stringify({ action: 'start', title: '递归任务', query: '禁止开题' }) }, agent: firstWorker })
    assert.equal(deniedResearch.isError, true, '执行入口也禁止继承监控代理的研究发起工具')
    const upgradeRequest = randomUUID()
    blockHosted = true
    const upgrading = await research({ action: 'upgrade', id: card.id, revision: card.revision, query: '补充详细定义和边界', deep: true }, upgradeRequest)
    const duplicate = await research({ action: 'upgrade', id: card.id, revision: card.revision, query: '补充详细定义和边界', deep: true }, upgradeRequest)
    assert.equal(duplicate.value.task.id, upgrading.value.task.id, '升级为一个幂等操作')
    for (let i = 0; !heldHosted.size && i < 100; i++) await new Promise(resolveWait => setTimeout(resolveWait, 20))
    assert.equal((await research({ action: 'read', id: card.id })).value.revision, card.revision, '研究期间旧结果继续可读')
    const simultaneous = await fetch(origin + '/api/voice-terminal-presearch/v1/operation', { method: 'POST',
      headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
      body: JSON.stringify({ ...envelope(), input: { action: 'continue', id: card.id, revision: card.revision, query: '不应并行' } }) })
    assert.equal(simultaneous.status, 422, '同一卡片只允许一次研究')
    blockHosted = false
    for (const release of [...heldHosted.values()]) release()
    const upgraded = await waitTask(upgrading.value.task.id)
    assert.equal(upgraded.status, 'completed', JSON.stringify(upgraded))
    assert.equal(upgraded.card, card.id)
    assert.equal(ctx.agents.get(firstWorker.id), firstWorker, '升级直接复用同一代理和会话')
    const detailedCard = (await research({ action: 'read', id: card.id })).value
    assert.equal(detailedCard.revision, card.revision + 1)
    assert.equal((await research({ action: 'list' })).value.cards.find(item => item.id === card.id).kind, 'detailed')
    rejectHosted = true
    const failing = await research({ action: 'continue', id: card.id, revision: detailedCard.revision, query: '失败后按原方向重试' })
    assert.equal((await waitTask(failing.value.task.id)).status, 'failed')
    assert.equal((await research({ action: 'read', id: card.id })).value.revision, detailedCard.revision, '失败不覆盖旧结果')
    rejectHosted = false
    const retried = await research({ action: 'retry', id: card.id })
    assert.equal((await waitTask(retried.value.task.id)).card, card.id, '按卡片编号重试仍写同一卡片')
    assert.equal(ctx.agents.get(firstWorker.id), firstWorker)
    await writeFile(join(contexts[0].cwd, 'research-test.pdf'), 'isolated-pdf-test')
    const parsed = await research({ action: 'start', title: '文档与联网回退', query: '结合文档核查来源', files: ['research-test.pdf'], kind: 'detailed', deep: true })
    const parsedTask = await waitTask(parsed.value.task.id)
    assert.equal(parsedTask.status, 'completed', JSON.stringify(parsedTask))
    assert.equal(fileUploads, 1); assert.equal(documentCalls, 1); assert.equal(combinedRejected, 1)
    const afterParsing = await research({ action: 'list' })
    assert.equal(afterParsing.value.cards.length, 2, '文档中间阶段不发布额外卡片')
    missingHostedCitation = true
    const unverified = await research({ action: 'start', title: '缺少核验来源', query: '核查一个当前事实' })
    const unverifiedTask = await waitTask(unverified.value.task.id)
    assert.equal(unverifiedTask.status, 'failed', '无来源的快速回答不能冒充已核实事实卡')
    assert.match(unverifiedTask.error, /未获得可核验/u)
    assert.equal((await research({ action: 'list' })).value.cards.length, 2, '无来源结果不发布卡片')
    missingHostedCitation = false
    missingSummary = true
    const withoutSummary = await research({ action: 'start', title: '缺少摘要', query: '核查摘要发布规则' })
    const withoutSummaryTask = await waitTask(withoutSummary.value.task.id)
    assert.equal(withoutSummaryTask.status, 'failed', '有来源但缺少摘要也不能发布')
    assert.match(withoutSummaryTask.error, /缺少非空摘要/u)
    assert.equal((await research({ action: 'list' })).value.cards.length, 2)
    missingSummary = false
    const rootTimed = await executeTool(agent.ctx.tools, { callId: llm.ToolCallId(randomUUID()), signal: new AbortController().signal,
      name: 'research_tasks', arguments: { input: JSON.stringify({ action: 'start', title: '根代理超时收尾测试', query: '根代理超时收尾测试' }) }, agent })
    assert.equal(rootTimed.isError, false, JSON.stringify(rootTimed))
    const rootTimedTask = await waitTask(rootTimed.value.task.id)
    assert.equal(rootTimedTask.status, 'completed', JSON.stringify(rootTimedTask))
    assert.equal(rootTimedTask.search_timed_out, true)
    const rootTimedCard = (await research({ action: 'read', id: rootTimedTask.card })).value
    assert.match(rootTimedCard.body, /5分钟搜索上限/u)
    assert.doesNotMatch(rootTimedCard.body, /未完成草稿/u, '原始半成品不能拼进最终卡片')
    monitorStartQuery = '监控代理超时收尾测试'
    await api('/api/voice-terminal-presearch/v1/opportunity', { ...envelope(), reason: 'test_external_opportunity' })
    await monitor.whenIdle()
    let monitorTimed
    for (let i = 0; i < 100; i++) {
      monitorTimed = (await research({ action: 'status' })).value.tasks.find(task => task.query === '监控代理超时收尾测试')
      if (monitorTimed) break
      await new Promise(resolveWait => setTimeout(resolveWait, 20))
    }
    assert.ok(monitorTimed, '监控通过正式注册工具创建搜索任务')
    const monitorTimedTask = await waitTask(monitorTimed.id)
    assert.equal(monitorTimedTask.status, 'completed', JSON.stringify(monitorTimedTask))
    assert.equal(monitorTimedTask.search_timed_out, true)
    assert.equal(finalizationCalls, 2, '根代理与监控创建的搜索均只执行一次断网收尾')
    assert.equal(timedStreamsCancelled, 2, '原始托管流都已停止')
    const emptyTimed = await research({ action: 'start', title: '无资料超时收尾测试', query: '无资料超时收尾测试' })
    const emptyTimedTask = await waitTask(emptyTimed.value.task.id)
    assert.equal(emptyTimedTask.status, 'completed', JSON.stringify(emptyTimedTask))
    assert.equal(emptyTimedTask.search_timed_out, true)
    const emptyTimedCard = (await research({ action: 'list' })).value.cards.find(item => item.id === emptyTimedTask.card)
    assert.match(emptyTimedCard.summary, /未获得足以核验/u)
    assert.equal(emptyTimedCard.has_body, false, '仅有摘要时无需强造额外正文')
    assert.equal(finalizationCalls, 2, '完全没有证据时不额外调用模型按记忆编写')
    assert.equal(timedStreamsCancelled, 3)
    const closingFailed = await research({ action: 'start', title: '收尾失败超时收尾测试', query: '收尾失败超时收尾测试' })
    const closingFailedTask = await waitTask(closingFailed.value.task.id)
    assert.equal(closingFailedTask.status, 'completed', JSON.stringify(closingFailedTask))
    const closingFailedCard = (await research({ action: 'read', id: closingFailedTask.card })).value
    assert.match(closingFailedCard.body, /断网整理未能完整结束/u)
    assert.match(closingFailedCard.body, /https:\/\/example\.com/u, '收尾服务失败仍保留已取得来源，不发布未完成草稿')
    assert.equal(finalizationCalls, 3, '收尾失败不暗中重试付费请求')
    assert.equal(timedStreamsCancelled, 4)
    const detailedTimed = await research({ action: 'start', title: '详细超时收尾测试', query: '详细超时收尾测试', kind: 'detailed', deep: true })
    const detailedTimedTask = await waitTask(detailedTimed.value.task.id)
    assert.equal(detailedTimedTask.status, 'completed', JSON.stringify(detailedTimedTask))
    assert.equal(detailedTimedTask.search_timed_out, true, '详细研究不设次数限额，但仍受单次联网总时限约束')
    assert.equal(finalizationCalls, 4)
    blockHosted = true
    const queued = []
    for (let i = 0; i < 7; i++) queued.push((await research({ action: 'start', title: `队列${i}`, query: `问题${i}` })).value.task.id)
    for (let i = 0; heldHosted.size < 5 && i < 100; i++) await new Promise(resolveWait => setTimeout(resolveWait, 20))
    assert.equal(heldHosted.size, 5, '研究同时最多5个官方请求')
    const statuses = (await research({ action: 'status' })).value.tasks.filter(task => queued.includes(task.id))
    assert.equal(statuses.filter(task => task.status === 'queued').length, 2, '余项进入FIFO（先进先出）队列')
    assert.equal((await api(prefix + 'session.state', envelope())).ready_for_handoff, true, '私有研究不阻塞根会话静默交接')
    await research({ action: 'cancel', id: queued[0] })
    assert.equal((await waitTask(queued[0])).status, 'cancelled')
    const retryOverride = await fetch(origin + '/api/voice-terminal-presearch/v1/operation', { method: 'POST',
      headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
      body: JSON.stringify({ ...envelope(), input: { action: 'retry', id: queued[0], query: '改变研究范围' } }) })
    assert.equal(retryOverride.status, 422, '重试参数不能被静默忽略，改要求必须显式新建')
    assert.match((await retryOverride.json()).message, /只接受/u)
    blockHosted = false
    for (const release of [...heldHosted.values()]) release()
    const completed = await Promise.all(queued.slice(1).map(waitTask))
    assert.ok(completed.every(task => task.status === 'completed'), JSON.stringify(completed))
    assert.equal(finalizationCalls, 4, '用户主动取消不触发断网收尾')
    assert.equal(requests, 0, '批量研究完成也不唤醒主语音或根代理')
    assert.equal(ctx.agents.get(firstWorker.id), undefined, '较早空闲代理已由模块回收')
    const beforeResume = (await research({ action: 'read', id: card.id })).value
    const resumed = await research({ action: 'continue', id: card.id, revision: beforeResume.revision, query: '句柄回收后在原会话继续' })
    assert.equal((await waitTask(resumed.value.task.id)).status, 'completed')
    const resumedWorker = ctx.agents.get(firstWorker.id)
    assert.ok(resumedWorker, '回收后使用原有持久会话恢复代理')
    assert.notEqual(resumedWorker, firstWorker)
    assert.equal(resumedWorker.options.subagentDepth, 2, '空闲句柄回收后恢复原卡片代理深度')
    await researchCompaction.verify(monitor, resumedWorker, card.id, research, waitTask,
      () => api(prefix + 'session.compact', { ...envelope(), mode: 'idle' }))
    await researchCompaction.verifyManual(agent, monitor, resumedWorker, () => api(prefix + 'session.compact', { ...envelope(), mode: 'manual' }))
    console.log('RESEARCH_SESSION_COMPACTION_PASSED')
    researchTree = await ctx.subagents.listDescendants(agent.id)
    assert.equal(researchTree.filter(entry => entry.id === firstWorker.id).length, 1, '恢复不重复插入原生子代理目录')
    assert.equal(resumedWorker.session.snapshotEvents().filter(event => event.type === 'subagent/descriptor').length, 1)
    const { DatabaseSync } = await import('node:sqlite')
    const bindingDb = new DatabaseSync(join(process.env.DSH_HOME, 'storages/voice-terminal-presearch.sqlite'), { readOnly: true })
    let sourceSession
    try { sourceSession = JSON.parse(bindingDb.prepare('SELECT data FROM state WHERE key=?').get(`card-binding:${parsedTask.card}`).data).session }
    finally { bindingDb.close() }
    workerMerge = { source: parsedTask.card, step: 0 }
    const merging = await research({ action: 'start', title: '已有卡片合并验证', query: '已有卡片合并验证' })
    const mergedTask = await waitTask(merging.value.task.id)
    assert.equal(mergedTask.status, 'completed', JSON.stringify(mergedTask))
    assert.equal(workerMerge.step, 4, '真实代理循环执行列表、读取和合并四次卡片工具调用')
    const mergedWorker = ctx.agents.list().find(child => child.session.snapshotEvents().some(event => event.type === 'tool/result'
      && JSON.stringify(event.data).includes('staged')))
    assert.ok(mergedWorker, '合并经过正式工具入口并记录暂存回执')
    assert.equal((await research({ action: 'read', id: parsedTask.card })).value.archived, true)
    for (let i = 0; !ctx.workspaceRegistry.archivedSessionIds.includes(sourceSession) && i < 100; i++) await new Promise(resolveWait => setTimeout(resolveWait, 20))
    assert.ok(ctx.workspaceRegistry.archivedSessionIds.includes(sourceSession), '来源卡片背后的正式 DSH 会话同步归档')
    assert.equal(ctx.agents.get(sourceSession), undefined)
    assert.equal(mergedTask.card, merging.value.task.card, '初次研究就可合并，但保持自身预留卡片编号')
    const repeatedSource = (await research({ action: 'create', title: '另一次研究来源', summary: '独立合并摘要', body: '独立合并事实', kind: 'wiki' })).value.card
    workerMerge = { source: repeatedSource.id, step: 0 }
    const repeated = await research({ action: 'start', title: '另一张已有卡片合并验证', query: '另一张已有卡片合并验证' })
    assert.equal((await waitTask(repeated.value.task.id)).status, 'completed')
    assert.equal((await research({ action: 'read', id: repeatedSource.id })).value.archived, true, '不同任务即使返回相同工具调用编号，也不混用幂等记录')
    const docSource = (await research({ action: 'create', title: '文档阶段来源', summary: '文档阶段摘要', body: '文档阶段覆盖事实', kind: 'wiki' })).value.card
    const webSource = (await research({ action: 'create', title: '联网阶段来源', summary: '联网阶段摘要', body: '联网阶段覆盖事实', kind: 'wiki' })).value.card
    workerMerge = { stages: { documents: { source: docSource.id, step: 0 }, web: { source: webSource.id, step: 0 } } }
    const fallback = await research({ action: 'start', title: '跨阶段已有卡片合并验证', query: '跨阶段已有卡片合并验证', files: ['research-test.pdf'], kind: 'detailed', effort: 'high' })
    const fallbackTask = await waitTask(fallback.value.task.id)
    assert.equal(fallbackTask.status, 'completed', JSON.stringify(fallbackTask))
    assert.equal(fallbackTask.effort, 'low')
    assert.deepEqual(Object.values(workerMerge.stages).map(plan => plan.step), [4, 4], '文档与联网阶段均实际执行查询、读取和合并')
    for (const source of [docSource, webSource]) assert.equal((await research({ action: 'read', id: source.id })).value.archived, true)
    workerMerge = undefined
  }
  assert.equal((await api(prefix + 'wake', { ...envelope(), activation_id: 'activation-test', context_revision: 0 })).result, 'accepted')
  await agent.whenIdle()
  assert.equal(requests, 1)
  await settleTerminalDeliveries(ctx, agent)
  assert.ok(received.some(value => value.body.event?.text === '组合测试完成'))
  const end = agent.session.snapshotEvents().findLast(event => event.type === 'turn/end')
  assert.equal(end.data.reason.kind, 'completed')
  const { readSessionTelemetry } = await import(pathToFileURL(join(installed, 'lib/bridge/observer.js')).href)
  const cached = ctx.sessionProjections.cachedSnapshot(agent.session, ['contextPressure', 'tokenUsage'])
  assert.ok(cached?.values.contextPressure && cached.values.tokenUsage,
    '实际宿主预设应已注册并维护上下文压力和用量投影')
  const telemetryBinding = { handle: { agent } }
  const telemetry = readSessionTelemetry(telemetryBinding, ctx.sessionProjections)
  assert.equal(telemetry.provider_usage_scope, 'session')
  assert.equal(cached.values.tokenUsage.uncachedInputTokens, 120)
  assert.equal(telemetry.provider_input_tokens, 210)
  assert.equal(telemetry.provider_cached_tokens, 80)
  assert.equal(telemetry.provider_output_tokens, 9)
  assert.equal(telemetry.provider_cached_tokens, cached.values.tokenUsage.cacheReadTokens)
  assert.equal(telemetry.provider_output_tokens, cached.values.tokenUsage.outputTokens)
  const originalEvents = agent.session.snapshotEvents
  const originalMeasure = ctx.tokenMeter.measure
  try {
    agent.session.snapshotEvents = () => { throw Error('遥测不能重新遍历历史') }
    ctx.tokenMeter.measure = () => { throw Error('遥测不能同步测量上下文') }
    assert.deepEqual(readSessionTelemetry(telemetryBinding, ctx.sessionProjections), telemetry)
    assert.deepEqual(readSessionTelemetry(telemetryBinding), {})
  } finally {
    agent.session.snapshotEvents = originalEvents
    ctx.tokenMeter.measure = originalMeasure
  }
  // 同一真实注册表没有该对象的缓存时，应保持缺失，不触发初始化扫描。
  const uncached = { snapshotEvents() { throw Error('缓存未就绪也不能读取历史') } }
  assert.equal(ctx.sessionProjections.cachedSnapshot(uncached, ['contextPressure', 'tokenUsage']), undefined)
  assert.deepEqual(readSessionTelemetry({ handle: { agent: { session: uncached } } }, ctx.sessionProjections), {})
  console.log('REAL_CACHED_TELEMETRY_PASSED')
  const task = await api('/api/voice-terminal-wake/v1/tasks', { when: '1h', text: '保留的任务', creation_source: 'manual' })
  assert.equal(task.status, 'pending')
  assert.equal((await api('/api/voice-terminal-wake/v1/tasks')).tasks.length, 1)
  assert.equal((await api(prefix + 'session.retire', envelope())).result, 'accepted', '根代理取消、持久化与回调释放后确认解绑')
  if (researchEnabled) assert.equal(ctx.agents.list().filter(child => researchChildOf(child.id, agent)).length, 0, '退役先释放监控与研究分支')
  const activities = received.filter(value => value.path.endsWith('/shadow.activity')).map(value => value.body)
  assert.ok(activities.every((value, index) => index === 0 || value.action_seq > activities[index - 1].action_seq), '真实加载器中的活动及状态回调按序发送')
  assert.equal(activities.filter(value => value.activity?.delta).map(value => value.activity.delta).join(''), '正在分析当前任务')
  assert.deepEqual(activities.filter(value => value.activity?.stream === 'tool').map(value => value.activity.tool_status), ['running', 'completed'])
  assert.equal(activities.at(-1).state, 'idle')
  assert.equal(JSON.stringify(activities).includes('组合测试完成'), true, '可展开的工具参数和结果正文进入实时轨迹')
  assert.equal((await api(prefix + 'session.retire', envelope())).result, 'duplicate', '重复解绑保持幂等')
  // 稳定语音通道沿用真实 Agent（执行代理）及 Session（会话），重置只改变持久模型上下文。
  const persistent = extra => ({ protocol_version: '2.0', control_generation: 0, request_id: randomUUID(),
    voice_session_id: 'voice-persistent', dsh_session_id: 'dsh-persistent-test', epoch: 1, ...extra })
  await api(prefix + 'session.open', persistent())
  let persistentAgent = ctx.agents.get('dsh-persistent-test')
  const ordinaryChild = await persistentAgent.ctx.agents.create({ sessionId: 'dsh-reset-ordinary-child',
    meta: { cwd: temporary, parentSession: persistentAgent.id, origin: 'subagent' }, agentOptions: persistentAgent.options })
  ordinaryChild.agent.session.append('subagent/descriptor', { version: 1, mode: 'one-shot', provider: 'reset-test', label: '重置子代理' })
  persistentAgent.session.append('subagent/catalog', { version: 1, childId: ordinaryChild.agent.id,
    childCreatedAt: ordinaryChild.agent.session.header.createdAt, mode: 'one-shot', label: '重置子代理' })
  const privateChild = await ctx.agents.create({ sessionId: 'dsh-reset-plugin-owned-child',
    meta: { cwd: temporary, parentSession: persistentAgent.id, origin: 'subagent' }, agentOptions: persistentAgent.options })
  persistentAgent.session.append('user/message', { id: 'persistent-old-message', role: 'user', source: { kind: 'user' },
    content: [{ type: 'text', text: '重置前的真实历史标记' }] }, { surfaceOp: 'append' })
  let settleBackground, backgroundCancelled = false
  const backgroundDone = new Promise(resolveDone => { settleBackground = resolveDone })
  ctx.jobs.start({ kind: 'bash', label: '上下文重置结算测试', owner: persistentAgent.id, outputLimitBytes: 1024,
    run: () => ({ done: backgroundDone, cancel() { backgroundCancelled = true; settleBackground({ status: 'killed' }) } }) })
  assert.equal((await api(prefix + 'session.state', persistent())).ready_for_handoff, false, '后台作业尚未结束时不进行静默交接')
  await api(prefix + 'session.cancel', persistent({ release_runtime: true }))
  assert.equal(ctx.agents.get(ordinaryChild.agent.id), undefined, '归档前释放普通子代理的执行作用域')
  assert.ok(ctx.workspaceRegistry.archivedSessionIds.includes(ordinaryChild.agent.id), '旧普通子会话归档后不能带旧上下文接续新根')
  assert.equal(ctx.agents.get(privateChild.agent.id), privateChild.agent, '其他插件独立作用域不随根重建销毁')
  assert.ok(backgroundCancelled, '归档前结算旧执行作用域的后台作业')
  assert.equal(ctx.jobs.list('dsh-persistent-test').filter(job => job.owner === 'dsh-persistent-test').length, 0)
  const preparedAgent = ctx.agents.get('dsh-persistent-test')
  preparedAgent.followup({ id: 'late-old-notice', role: 'user', source: { kind: 'user' },
    content: [{ type: 'text', text: '归档准备期间的旧通知' }] })
  await preparedAgent.whenIdle()
  assert.equal(requests, 1, '归档准备期间的迟到通知不能启动旧上下文推理')
  await api(prefix + 'session.export', persistent({ export_id: 'persistent-previous-segment' }))
  const resetMonitor = researchEnabled && ctx.agents.list().find(child => researchChildOf(child.id, preparedAgent))
  const monitorCallsBeforeReset = monitorCalls
  if (resetMonitor) {
    resetMonitor.session.append('user/message', { id: 'monitor-old-message', role: 'user', source: { kind: 'user' },
      content: [{ type: 'text', text: '监控重置前的旧对话标记' }] }, { surfaceOp: 'append' })
    resetMonitor.inject({ id: 'monitor-old-inbox', role: 'user', source: { kind: 'user' },
      content: [{ type: 'text', text: '监控旧代次未领取输入' }] })
  }
  const reset = persistent({ target_voice_session_id: 'voice-persistent-next', target_epoch: 2 })
  assert.equal((await api(prefix + 'session.reset', reset)).result, 'accepted')
  persistentAgent = ctx.agents.get('dsh-persistent-test')
  assert.equal(persistentAgent.id, 'dsh-persistent-test', '释放旧执行作用域后仍恢复同一持久会话编号')
  assert.equal(ctx.agents.get(privateChild.agent.id), privateChild.agent)
  await privateChild.dispose()
  assert.ok(!JSON.stringify(persistentAgent.session.deriveMessages()).includes('重置前的真实历史标记'))
  assert.ok(JSON.stringify(persistentAgent.session.snapshotEvents()).includes('重置前的真实历史标记'))
  persistentAgent.session.append('user/message', { id: 'new-wake-context', role: 'user', source: { kind: 'user' },
    content: [{ type: 'text', text: '新代次任务参考' }] }, { surfaceOp: 'append' })
  const taskTool = (name, args) => executeTool(persistentAgent.ctx.tools, {
    callId: llm.ToolCallId(randomUUID()), signal: new AbortController().signal,
    name, arguments: args, agent: persistentAgent,
  })
  const wakeReferenceTask = await taskTool('schedule_wake', { when: '1h', target: 'shadow_agent', text: '冻结新代次' })
  assert.equal(wakeReferenceTask.isError, false)
  const frozen = await taskTool('read_wake_reference', { task_id: wakeReferenceTask.value.id })
  assert.equal(frozen.isError, false)
  assert.match(frozen.value.reference, /新代次任务参考/u)
  assert.doesNotMatch(frozen.value.reference, /重置前的真实历史标记/u)
  if (resetMonitor) {
    assert.equal(ctx.agents.get(resetMonitor.id), resetMonitor, '根重置清理监控模型上下文，保留原生层级和持久监控身份')
    assert.equal(resetMonitor.inbox.nextTurn.length + resetMonitor.inbox.nextStep.length, 0, '监控旧收件箱随根重置清空')
    assert.doesNotMatch(JSON.stringify(resetMonitor.session.deriveMessages()), /监控重置前的旧对话标记|监控旧代次未领取输入/u)
    assert.match(JSON.stringify(resetMonitor.session.snapshotEvents()), /监控重置前的旧对话标记/u, '原始监控审计记录保留')
    assert.equal(monitorCalls, monitorCallsBeforeReset, '联动重置不发起监控模型请求')
    resetMonitor.session.append('user/message', { id: 'monitor-new-message', role: 'user', source: { kind: 'user' },
      content: [{ type: 'text', text: '监控新代次已同步标记' }] }, { surfaceOp: 'append' })
  }
  assert.equal((await api(prefix + 'session.reset', reset)).result, 'duplicate')
  if (resetMonitor) assert.match(JSON.stringify(resetMonitor.session.deriveMessages()), /监控新代次已同步标记/u, '重复根重置回执不再次清除新监控对话')
  const next = extra => persistent({ voice_session_id: 'voice-persistent-next', epoch: 2, ...extra })
  if (resetMonitor) {
    await api('/api/voice-terminal-presearch/v1/opportunity', { ...next(), reason: 'test_new_voice_boundary' })
    await resetMonitor.whenIdle()
    assert.equal(monitorCalls, monitorCallsBeforeReset + 1)
    const contextRead = received.findLast(entry => entry.path.endsWith('/research.context.read'))
    assert.equal(contextRead.body.epoch, 2)
    assert.equal(contextRead.body.voice_session_id, 'voice-persistent-next', '重置后监控只读取新语音身份的权威快照')
  }
  const segment = await api(prefix + 'session.export', next({ export_id: 'persistent-segment' }))
  assert.ok(segment.record_start > 0)
  assert.ok(!JSON.stringify(segment.records).includes('重置前的真实历史标记'))
  assert.equal(requests, 1, '上下文维护不自动重放模型动作')
  await api(prefix + 'wake', next({ activation_id: 'persistent-next-activation', context_revision: 0 }))
  await persistentAgent.whenIdle()
  await settleTerminalDeliveries(ctx, persistentAgent)
  assert.equal(requests, 2, '同会话重置后可正常处理下一次显式请求')
  assert.ok(received.some(value => value.body.epoch === 2 && value.body.event?.text === '组合测试完成'))
  await ctx.workspaceRegistry.archiveSession('dsh-persistent-test')
  const archivedResponse = await fetch(origin + prefix + 'session.state', { method: 'POST',
    headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' }, body: JSON.stringify(next()) })
  assert.equal(archivedResponse.status, 404)
  assert.equal((await archivedResponse.json()).reason, 'session_archived')
  await api(prefix + 'session.open', next({ dsh_session_id: 'dsh-persistent-replacement' }))
  assert.ok(ctx.workspaceRegistry.archivedSessionIds.includes('dsh-persistent-test'), '替代绑定不恢复原生归档')
  assert.equal(requests, 2, '替代绑定不自动重放模型动作')
  const entries = []
  function walk(tree) { for (const entry of Object.values(tree.store)) { entries.push(entry); if (entry.subtree) walk(entry.subtree) } }
  walk(ctx.loader)
  const disableEntries = async (...targets) => {
    const fibers = targets.map(entry => entry.fiber)
    for (const entry of targets) {
      const row = `- id: ${entry.options.id}\n`
      const disabled = row + '  disabled: true\n'
      profilePatch = profilePatch.includes(row) ? profilePatch.replace(row, disabled) : profilePatch + disabled
    }
    // 通过正式配置关闭组件，热重载也会保持相同的禁用状态。
    await writeFile(profilePatchPath, profilePatch)
    for (let attempt = 0; attempt < 240 && targets.some(entry => !entry.disabled); attempt++) {
      await new Promise(resolveWait => setTimeout(resolveWait, 25))
    }
    assert.ok(targets.every(entry => entry.disabled), '加载器未应用组件禁用配置')
    await Promise.all(fibers.map(fiber => fiber.await()))
  }
  for (const id of ['voice-terminal-device-control', 'voice-terminal-shadow-bridge', 'voice-terminal-wake-tasks', 'voice-terminal-presearch', 'preset-shadow-agent']) {
    assert.equal(entries.filter(entry => entry.options.id === id || entry.id === id).length, 1, `${id} 只加载一次`)
  }
  if (researchEnabled) {
    const presearch = entries.find(entry => entry.options.id === 'voice-terminal-presearch' || entry.id === 'voice-terminal-presearch')
    const envelopeNext = () => next({ dsh_session_id: 'dsh-persistent-replacement' })
    const research = input => api('/api/voice-terminal-presearch/v1/operation', { ...envelopeNext(), input })
    blockHosted = true
    const queued = []
    for (let i = 0; i < 6; i++) queued.push((await research({ action: 'start', title: `关闭测试${i}`, query: `保留要求${i}` })).value.task.id)
    for (let i = 0; heldHosted.size < 5 && i < 100; i++) await new Promise(resolveWait => setTimeout(resolveWait, 20))
    assert.equal(heldHosted.size, 5)
    const callsBeforeClose = hostedCalls
    const presearchFiber = presearch.fiber
    const setting = ctx.settings.describe().find(entry => entry.ns === 'voice-terminal-presearch')
    await ctx.settings.update(setting.ns, { enabled: false }, setting.revision)
    for (let attempt = 0; attempt < 150 && (heldHosted.size || ctx.agents.list().some(child => researchChildOf(child.id, ctx.agents.get('dsh-persistent-replacement')))); attempt++) {
      await new Promise(resolveWait => setTimeout(resolveWait, 20))
    }
    assert.equal(heldHosted.size, 0, '关闭独立模块取消所有已开始的托管请求')
    const root = ctx.agents.get('dsh-persistent-replacement')
    assert.ok(root, '单独关闭模块保留普通根会话')
    assert.equal(ctx.agents.list().filter(agent => researchChildOf(agent.id, root)).length, 0)
    const { DatabaseSync } = await import('node:sqlite')
    const database = new DatabaseSync(join(process.env.DSH_HOME, 'storages/voice-terminal-presearch.sqlite'), { readOnly: true })
    try {
      const jobs = database.prepare('SELECT data FROM jobs').all().map(row => JSON.parse(row.data)).filter(job => queued.includes(job.id))
      assert.equal(jobs.filter(job => job.status === 'interrupted').length, 5)
      assert.equal(jobs.filter(job => job.status === 'paused').length, 1)
      assert.ok(database.prepare('SELECT COUNT(*) AS count FROM cards').get().count >= 8, '关闭模块保留卡片和归档资料')
    } finally { database.close() }
    blockHosted = false
    const disabled = ctx.settings.describe().find(entry => entry.ns === setting.ns)
    assert.deepEqual(disabled.value, { enabled: false })
    assert.equal((await api('/api/voice-terminal-presearch/v1/health', envelopeNext())).enabled, false)
    assert.ok(received.some(entry => entry.path.endsWith('/research.catalog.publish') && entry.body.catalog.enabled === false), '关闭状态通过同一资料回调发布')
    await ctx.settings.update(setting.ns, { enabled: true }, disabled.revision)
    for (let attempt = 0; attempt < 150; attempt++) {
      if ((await api('/api/voice-terminal-presearch/v1/health', envelopeNext())).enabled) break
      await new Promise(resolveWait => setTimeout(resolveWait, 20))
    }
    assert.equal((await api('/api/voice-terminal-presearch/v1/health', envelopeNext())).enabled, true)
    assert.equal(presearch.fiber, presearchFiber, '正式开关不重载整个插件或宿主')
    {
      let jobs = []
      for (let i = 0; i < 150; i++) {
        jobs = (await research({ action: 'status' })).value.tasks.filter(task => queued.includes(task.id))
        if (jobs.filter(job => job.status === 'completed').length === 1) break
        await new Promise(resolveWait => setTimeout(resolveWait, 30))
      }
      assert.equal(jobs.filter(job => job.status === 'interrupted').length, 5, '重新启用不重跑已接受的中断请求')
      assert.equal(jobs.filter(job => job.status === 'completed').length, 1, '先核对监控快照，再继续原排队任务')
      assert.equal(hostedCalls, callsBeforeClose + 1, '恢复的任务采用同轮低强度，不追加卡片处理阶段')
    }
    console.log('RESEARCH_LIVE_SETTINGS_PASSED')
  }
  if (!researchEnabled) {
    const approvalEnvelope = extra => ({ ...envelope(), dsh_session_id: 'dsh-approval-test', voice_session_id: 'voice-approval-test', ...extra })
    const activation = { activation_id: 'test-native-approval', context_revision: 0 }
    await api(prefix + 'session.open', approvalEnvelope())
    const approvalAgent = ctx.agents.get('dsh-approval-test')
    assert.match(ctx.tools.get('write', approvalAgent).description, /审批作业/u)
    const windowsShell = process.platform === 'win32'
    assert.equal(ctx.tools.get('bash', approvalAgent), undefined, '项目预设默认关闭 Bash')
    if (windowsShell) assert.match(ctx.tools.get('pwsh', approvalAgent).description, /审批作业/u)
    else assert.equal(ctx.tools.get('pwsh', approvalAgent), undefined)
    assert.match(ctx.tools.get('edit', approvalAgent).description, /审批作业/u)
    const sandbox = await import(pathToFileURL(sdkRequire.resolve('@deepseek-ai/dsh-sandbox-policy')).href)
    sandbox.setSandboxMode(approvalAgent.session, 'read-only')
    ctx.approval.setPolicy(approvalAgent, 'ask')
    approvalAgent.ctx.on('tools/pre-execute', (execution, next) => execution.name === 'write'
      ? Promise.resolve({ kind: 'ask', reason: '隔离测试的额外写入策略' }) : next())
    const dir = ctx.workingDirectory.get(approvalAgent.session)
    const childActivation = await ctx.subagents.startActivation({ provider: 'spawn', parent: approvalAgent,
      childId: 'dsh-approval-child', name: 'approval-child', label: 'Isolated approval inheritance',
      cwd: dir, agentPreset: 'standard', agentOptions: { provider: 'mock', model: 'mock' },
      prompt: [{ type: 'text', text: 'Wait for cancellation of this isolated approval probe.' }],
      signal: new AbortController().signal, delivery: 'caller' })
    void childActivation.result.catch(() => undefined)
    try {
      const child = ctx.agents.get(childActivation.childId)
      assert.ok(child, '官方子代理应在登记后可查')
      assert.match(ctx.tools.get('write', child).description, /审批作业/u)
      assert.ok(ctx.tools.get('approval_job_result', child))
    } finally {
      await childActivation.dispose()
    }
    const writePath = join(dir, 'async-approval-write.txt')
    const editPath = join(dir, 'async-approval-edit.txt')
    const approvedEditPath = join(dir, 'async-approval-edit-allowed.txt')
    const independentPath = join(dir, 'async-approval-read.txt')
    await writeFile(editPath, 'EDIT_BEFORE', 'utf8')
    await writeFile(approvedEditPath, 'EDIT_ORIGINAL', 'utf8')
    await writeFile(independentPath, 'INDEPENDENT_WHILE_APPROVAL_PENDING', 'utf8')
    const permissions = { sandbox_permissions: 'workspace-write', justification: '隔离测试中的单次权限确认' }
    approvalProbe = { steps: 0, independentPath, approvedEditPath, calls: [
      ['write', { file_path: writePath, content: 'APPROVED_WRITE', ...permissions }],
      ['edit', { file_path: editPath, old_string: 'EDIT_BEFORE', new_string: 'EDIT_AFTER', ...permissions }],
      ['edit', { file_path: approvedEditPath, old_string: 'EDIT_ORIGINAL', new_string: 'EDIT_APPROVED', ...permissions }],
      ...(windowsShell ? [['pwsh', { command: 'Write-Output APPROVED_SHELL',
        description: 'Print the isolated probe result', ...permissions }]] : []),
    ] }
    const until = async (predicate, reason) => {
      for (let i = 0; i < 240; i++) {
        if (predicate()) return
        await new Promise(resolveWait => setTimeout(resolveWait, 25))
      }
      throw new Error(reason + ' ' + JSON.stringify(approvalAgent.session.snapshotEvents().slice(-10)))
    }
    await api(prefix + 'wake', approvalEnvelope(activation))
    const pending = () => received.filter(value => value.body.activation_id === activation.activation_id
      && value.body.activity?.stream === 'approval' && value.body.activity.phase === 'started').map(value => value.body.activity)
    const expectedJobs = windowsShell ? 4 : 3
    await until(() => pending().length === expectedJobs && approvalProbe.steps >= 3
      && JSON.stringify(approvalAgent.session.snapshotEvents()).includes('INDEPENDENT_WHILE_APPROVAL_PENDING'), '官方工具审批并存时代理未完成独立读取')
    assert.ok(JSON.stringify(approvalAgent.session.snapshotEvents()).includes('INDEPENDENT_WHILE_APPROVAL_PENDING'))
    await assert.rejects(readFile(writePath), { code: 'ENOENT' })
    assert.equal(await readFile(editPath, 'utf8'), 'EDIT_BEFORE')
    assert.equal(await readFile(approvedEditPath, 'utf8'), 'EDIT_ORIGINAL')
    const byTool = Object.fromEntries(pending().map(row => [
      row.tool_name === 'edit' && row.text.includes('EDIT_APPROVED') ? 'edit-approved' : row.tool_name,
      row.approval_id,
    ]))
    const decide = (name, decision) => api(prefix + 'approval.decide',
      approvalEnvelope({ ...activation, approval_id: byTool[name], decision }))
    assert.equal((await decide('write', 'allowed-once')).result, 'accepted')
    assert.equal((await decide('write', 'allowed-once')).result, 'duplicate')
    assert.equal((await decide('edit', 'rejected')).result, 'accepted')
    assert.equal((await decide('edit-approved', 'allowed-once')).result, 'accepted')
    if (windowsShell) assert.equal((await decide('pwsh', 'allowed-once')).result, 'accepted')
    const nativeJobs = () => ctx.jobs.list(approvalAgent.id).filter(job => job.kind === 'voice-approval')
    await until(() => nativeJobs().length === expectedJobs && nativeJobs().every(job => !['running', 'stopping'].includes(job.status)),
      '官方工具获批后未恢复执行')
    assert.equal(await readFile(writePath, 'utf8'), 'APPROVED_WRITE')
    assert.equal(await readFile(editPath, 'utf8'), 'EDIT_BEFORE')
    const jobs = nativeJobs()
    assert.equal(jobs.filter(job => job.status === 'completed').length, expectedJobs - 1, JSON.stringify(jobs))
    assert.equal(await readFile(approvedEditPath, 'utf8'), 'EDIT_APPROVED')
    if (windowsShell) {
      const shellJob = jobs.find(job => job.label.startsWith('pwsh'))
      const result = await executeTool(ctx.tools, { name: 'approval_job_result', arguments: { job_id: shellJob.id },
        callId: llm.ToolCallId(randomUUID()), agent: approvalAgent, signal: new AbortController().signal })
      assert.match(JSON.stringify(result.content), /APPROVED_SHELL/u)
    }
    const audited = approvalAgent.session.snapshotEvents().filter(event => event.type === 'approval/decided')
    assert.equal(audited.filter(event => event.data.outcome === 'allowed-once').length, expectedJobs)
    await api(prefix + 'session.cancel', approvalEnvelope())
    await approvalAgent.whenIdle()
    approvalProbe = undefined
    console.log('NATIVE_ASYNC_APPROVAL_PASSED')
    const { defineTool } = await import(pathToFileURL(sdkRequire.resolve('@deepseek-ai/dsh-tools')).href)
    await managedProbe.verify(ctx, api, prefix, envelope, defineTool)
    console.log('MANAGED_ROOT_JOBS_AND_COMPACTION_PASSED')
  }
  // 通过 Loader（加载器）正式关闭组件，验证无遗留代理或路由。
  const wake = entries.find(entry => entry.options.id === 'voice-terminal-wake-tasks' || entry.id === 'voice-terminal-wake-tasks')
  const bridge = entries.find(entry => entry.options.id === 'voice-terminal-shadow-bridge' || entry.id === 'voice-terminal-shadow-bridge')
  await disableEntries(wake, bridge)
  assert.ok([401, 404].includes((await fetch(origin + '/api/voice-terminal-wake/v1/tasks', { headers: { authorization: `Bearer ${token}` } })).status))
  const stored = JSON.parse(await readFile(process.env.VOICE_DSH_TASKS_PATH, 'utf8'))
  assert.equal(stored.tasks[0].task_id, task.task_id)
  assert.equal(ctx.agents.list().length, 0, '组件卸载后已创建代理由官方所有者释放')
  const afterBridge = await fetch(origin + prefix + 'health', { headers: { authorization: `Bearer ${token}` } })
  assert.ok([401, 404].includes(afterBridge.status), '桥接卸载后入口回应 ' + afterBridge.status + ' ' + (await afterBridge.text()).slice(0, 180))
  console.log('LOADER_COMPOSITION_PASSED')
  }
} finally {
  await booted?.shutdown.shutdown(0)
  await new Promise(resolveClose => callback.close(resolveClose))
  process.chdir(repo)
  // temporary（临时根目录）来自固定前缀 mkdtemp（独占临时目录创建），从未复用用户路径。
  await rm(temporary, { recursive: true, force: true })
}
