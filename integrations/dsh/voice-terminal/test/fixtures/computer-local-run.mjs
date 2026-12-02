import { executeTool } from './execute-tool.mjs'
import { approvalHarness } from './approval-harness.mjs'
// 本机端到端工具测试。固定宿主真实调度；目标窗口、附件库和任务台账均属于本轮夹具。
import assert from 'node:assert/strict'
import { spawn, spawnSync } from 'node:child_process'
import { once } from 'node:events'
import { mkdir, mkdtemp, open, readFile, writeFile, unlink } from 'node:fs/promises'
import { join } from 'node:path'
import { createInterface } from 'node:readline'
import { fileURLToPath } from 'node:url'
import { setTimeout as delay } from 'node:timers/promises'
import { parseArgs } from 'node:util'

const scenarioNames = new Map([
  ['devices', '设备、窗口、应用、进程、显示器和光标'],
  ['audio-outputs', '本机扬声器清单、默认角色、音量和静音状态'],
  ['controls', '控件观察、真实输入、独立读回、点击及原任务查询'],
  ['batch', '同窗批量操作共用一次审批，窗口独立确认输入及按钮计数'],
  ['table', '表格语义读取'],
  ['occluded-capture', '完全遮盖的窗口截图仍包含窗口自身的绿色标记'],
  ['canvas', '画布的自然观察'],
  ['visual-actions', '控件树不可用时标尺截图、同帧原图、视觉点击、过时引用'],
  ['latency', '连续取帧与热运行耗时（七轮）'],
  ['terminal-files', '受限终端全程与小文件双向传输'],
  ['file-receipt', '大文件经真实附件库存取，丢弃写入回执后按本机原号查证'],
  ['clipboard', '独立窗口站的系统剪贴板读写'],
  ['pending-approval', '真实观察在桌面操作待批期间继续，重复决定只执行一次'],
  ['notify-process', '正式审批后提交固定测试通知并终止本轮独立子进程'],
  ['denied-approval', '拒绝授权的点击、剪贴板写入、通知和进程终止均不派发'],
])
const { values: options } = parseArgs({ options: {
  scenario: { type: 'string', multiple: true }, benchmark: { type: 'boolean' },
  list: { type: 'boolean' }, help: { type: 'boolean' },
} })
if (options.help || options.list) {
  console.log('本机真实夹具：默认执行全部功能场景；--scenario table 可重复选择；--benchmark 单独执行七轮性能采样，或与 --scenario 组合。插件直接加载源码，原生夹具由 Cargo 增量构建。\n' +
    [...scenarioNames].map(([id, name]) => `${id}: ${name}`).join('\n'))
  process.exit(0)
}
const functionalScenarios = [...scenarioNames.keys()].filter(id => id !== 'latency')
const selected = new Set(options.scenario?.length ? options.scenario : options.benchmark ? ['latency'] : functionalScenarios)
if (options.benchmark) selected.add('latency')
for (const id of selected) if (!scenarioNames.has(id)) throw new Error(`未知场景：${id}；使用 --list 查看可选场景。`)
const complete = functionalScenarios.every(id => selected.has(id))
if (process.platform !== 'win32') throw new Error('需要本机 Windows 交互式会话')
await import('../source-register.mjs')
const root = fileURLToPath(new URL('../../../../../', import.meta.url))
const local = join(root, '.local'), plugin = join(root, 'integrations/dsh/voice-terminal')
const work = await mkdtemp(join(local, 'tmp/computer-local-'))
const reports = join(local, 'reports/computer-local')
await mkdir(reports, { recursive: true })
const reportDir = await mkdtemp(join(reports, 'run-'))
const files = join(work, 'files')
await mkdir(files)
const env = { ...process.env, TEMP: work, TMP: work, PYTHONUTF8: '1', PYTHONNOUSERSITE: '1', DSH_HOME: join(work, 'dsh'),
  CARGO_HOME: join(local, 'tools/rust/cargo'), RUSTUP_HOME: join(local, 'tools/rust/rustup'),
  CARGO_TARGET_DIR: join(local, 'build/desktop/product'), RUSTFLAGS: '-C target-feature=+crt-static' }
for (const key of Object.keys(env)) {
  if (/^VOICE_|^DSH_(?!HOME$)|^PYTHONPATH$|^PYTHONHOME$|^CARGO_ENCODED_RUSTFLAGS$/i.test(key)) delete env[key]
}
env.PATH = join(env.CARGO_HOME, 'bin') + ';' + process.env.PATH
env.VOXLOCK_FIXTURE_DEVICE_HELPER = join(plugin, 'native/win32/device-helper.ps1')
env.VOXLOCK_FIXTURE_CONTENTION_DIR = work
env.VOXLOCK_FIXTURE_CLIPBOARD = 'VoxLock-' + work.split(/[\\/]/u).at(-1)
const preparation = {}
async function build(exe, args) {
  const start = performance.now()
  const log = join(reportDir, 'native-build.log')
  const handle = await open(log, 'w')
  let result
  try { result = spawnSync(exe, args, { cwd: root, env, stdio: ['ignore', handle.fd, handle.fd], windowsHide: true }) }
  finally { await handle.close() }
  preparation.native_build_ms = Math.round(performance.now() - start)
  if (result.error || result.status !== 0) throw result.error ?? new Error(`夹具构建失败；日志：${log}。软件源配置由 scripts/test-native.ps1 维护，缺少时请通过正式原生入口准备。`)
  console.log(`原生夹具增量构建：${preparation.native_build_ms} 毫秒；日志：${log}`)
}
const moduleStart = performance.now()
const { ApprovalJobs } = await import('../../src/bridge/approval-jobs.ts')
const native = join(env.CARGO_TARGET_DIR, 'release/examples/computer-fixture.exe')
const load = name => import('@deepseek-ai/' + name)
const [{ Context }, { default: SystemPrompt }, { default: Tools }, { default: Attachments }, devicePlugin] = await Promise.all([
  load('cordis'), load('dsh-system-prompt'), load('dsh-tools'), load('dsh-attachment-local'),
  import('../../src/device-control/plugin.ts'),
])
preparation.source_modules_ms = Math.round(performance.now() - moduleStart)
// 先加载当前源码；语法/依赖错误无需等原生编译。复用正式软件源身份及 target。
await build(join(env.CARGO_HOME, 'bin/cargo.exe'), ['--config', join(local, 'cache/cargo/source.toml'), 'build', '--locked', '--offline', '--release', '--manifest-path', 'apps/desktop/Cargo.toml',
  '-p', 'voice-desktop-common', '--features', 'ssh-device,native-audio', '--example', 'computer-fixture'])
const ctx = new Context()
const fixtureStart = performance.now()
const child = spawn(join(local, 'runtimes/python/python.exe'), ['-I', '-B', '-X', 'utf8', join(plugin, 'test/fixtures/computer-local-bridge.py'),
  work, native, plugin], { env, cwd: root, windowsHide: true, stdio: ['pipe', 'pipe', 'inherit'] })
const exited = once(child, 'exit')
const reader = createInterface({ input: child.stdout })[Symbol.asyncIterator]()
async function line() {
  let timer
  try {
    const next = await Promise.race([reader.next(), new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error('本机夹具管道超时')), 60000)
    })])
    if (next.done) throw new Error('本机夹具提前退出')
    return JSON.parse(next.value)
  } finally { clearTimeout(timer) }
}
async function rpc(request) {
  child.stdin.write(JSON.stringify(request) + '\n')
  const response = await line()
  if (!response.ok) throw new Error(response.error)
  return response
}
const cases = [], measurements = [], operations = [], approvals = [], latency = {}
let allow = true, holdApproval = false, dropFinishedWrite = false
async function scenario(id, run) {
  if (!selected.has(id)) return
  const name = scenarioNames.get(id)
  const start = performance.now()
  try { await run(); cases.push({ id, name, passed: true }) }
  catch (e) { cases.push({ id, name, passed: false, error: e.stack }); process.exitCode = 1 }
  cases.at(-1).ms = Math.round(performance.now() - start)
  console.log(JSON.stringify(cases.at(-1)))
}
try {
  const ready = await line()
  preparation.fixture_start_ms = Math.round(performance.now() - fixtureStart)
  assert.equal(ready.ready, true)
  await ctx.plugin(SystemPrompt)
  await ctx.plugin(Tools)
  await ctx.plugin(await load('dsh-tool-executor-native'))
  await ctx.plugin(Attachments, { dshHome: join(work, 'dsh') })
  await ctx.plugin(devicePlugin)
  const agent = { id: 'fixture-root', options: {}, model: { current: () => ({ provider: 'fixture', model: 'fixture' }) },
    ctx, session: { id: 'fixture-dsh', header: { delegationDepth: 0 } } }
  const binding = { handle: { agent }, state: 'active', activationId: 'fixture-active', dshSessionId: 'fixture-dsh',
    voiceSessionId: 'fixture-voice', epoch: 1, revision: 1, attachments: ctx.attachments }
  const approvalJobs = approvalHarness(binding, async request => { approvals.push(request.toolName); return holdApproval ? null : allow ? 'allowed-once' : 'rejected' }, ApprovalJobs)
  approvalJobs.jobs.installResultTool(ctx)
  const readDevice = ctx.deviceControl.installAgentTools(ctx, binding, async (path, body) => {
    const response = await rpc({ path, body })
    operations.push(...response.native)
    if (dropFinishedWrite && body.action === 'finish_upload') {
      dropFinishedWrite = false
      throw new Error('测试注入：文件完成回执在送回插件前丢失')
    }
    return response.result
  }, async (path, body, consume, signal) => {
    const { AttachmentBody } = await import('../../src/shared/attachment-transport.ts')
    const response = await rpc({ path, body })
    operations.push(...response.native)
    const contents = new AttachmentBody(new Response(Buffer.from(response.result.stream, 'base64')).body.getReader())
    try { return await consume(contents, signal) } finally { await contents.close() }
  }, approvalJobs.submit)
  const { installMaterialReader } = await import('../../src/bridge/material-reader.ts')
  installMaterialReader(ctx, binding, readDevice)
  let sequence = 0
  async function dispatch(name, args, expectedError, { waitForApproval = true } = {}) {
    const begin = performance.now(), cursor = operations.length
    let result = await executeTool(ctx.tools, { callId: 'local-' + (++sequence), name, arguments: args, agent, signal: AbortSignal.timeout(55000) })
    if (waitForApproval && !result.isError && result.value?.job_id) {
      try {
        await approvalJobs.finish(result.value, { agent, signal: AbortSignal.timeout(55000) })
        const completed = await executeTool(ctx.tools, { callId: 'result-' + sequence, name: 'approval_job_result',
          arguments: { job_id: result.value.job_id }, agent, signal: AbortSignal.timeout(55000) })
        result = { ...completed, value: completed.value?.outcome }
      } catch (error) { result = { ...result, isError: true, content: [{ type: 'text', text: String(error) }] } }
    }
    measurements.push({ tool: name, ms: Math.round(performance.now()-begin), native: operations.slice(cursor), failed: result.isError,
      ...(!waitForApproval && result.value?.job_id ? { waiting_approval: true } : {}) })
    if (expectedError) {
      assert.ok(result.isError, '预期拒绝却成功')
      assert.match(JSON.stringify(result.content), expectedError)
    } else assert.equal(result.isError, false, name + ' ' + JSON.stringify(result.content).slice(0,900))
    return result
  }
  const call = async (...args) => (await dispatch(...args)).value
  const localDevice = { device_id: 'local' }
  const materials = async (section, extra = {}) => call('research_cards', { input: JSON.stringify({
    action:'read', source:'device', id:'local', section, ...extra }) })
  async function readyMaterial(section, extra = {}) {
    const until = performance.now() + 15000
    for (;;) {
      const sample = await materials(section, extra)
      if (sample.status !== 'preparing') return sample
      assert.ok(performance.now() < until, section + ' 资料未就绪')
      await delay(60)
    }
  }
  async function view(kind, image = false) {
    const summary = await call('device_observe', localDevice)
    const win = summary.windows.find(w => w.title === 'VoxLock ' + kind + ' ' + ready.pid)
    assert.ok(win, '未找到自己的窗口 ' + kind)
    return dispatch('device_observe', { target: win.ref, ...(image ? { image } : {}) })
  }
  async function evidence(pattern) {
    const until = performance.now() + 3000
    do {
      const text = await readFile(join(work, 'window-events.txt'), 'utf8').catch(() => '')
      if (pattern.test(text)) return
      await delay(60)
    } while (performance.now() < until)
    throw new Error('目标窗口未产生预期事件 ' + pattern)
  }
  function control(view, name) {
    const item = view.value.controls?.find(el => el.name === name)
    assert.ok(item, '缺少控件 ' + name + '，实际控件：' + JSON.stringify(view.value.controls)?.slice(0,1400))
    return item.ref
  }
  await scenario('audio-outputs', async () => {
    const list = await readyMaterial('audio_outputs')
    assert.equal(list.id, 'local')
    assert.ok(list.captured_at > 0)
    assert.equal(list.total, list.items.length)
    for (const item of list.items) {
      assert.ok(item.endpoint_id && item.name)
      assert.ok(Array.isArray(item.default_roles))
      assert.ok(item.default_roles.every(role => ['console', 'multimedia', 'communications'].includes(role)))
      assert.ok(item.volume_percent === null ? item.volume_error :
        Number.isInteger(item.volume_percent) && item.volume_percent >= 0 && item.volume_percent <= 100)
      assert.ok(item.muted === null ? item.volume_error : typeof item.muted === 'boolean')
    }
  })
  await scenario('devices', async () => {
    const devices = await call('research_cards', {input:JSON.stringify({source:'device',action:'list'})})
    assert.ok(devices.items.some(d => d.id === 'local' && d.connected))
    const list = await readyMaterial('windows')
    const selected = list.items.find(w => w.title === 'VoxLock form ' + ready.pid)
    assert.ok(selected)
    const cursor = operations.length
    const screenshot = await dispatch('capture_screen', {target:selected.ref})
    const pictures = screenshot.content.filter(block => block.type === 'image')
    assert.equal(pictures.length, 1)
    assert.equal(screenshot.value.capture.reference_width, pictures[0].attachment.width)
    assert.equal(screenshot.value.capture.reference_height, pictures[0].attachment.height)
    assert.deepEqual(operations.slice(cursor), ['window.capture'])
    const region = { x: 10, y: 10, width: 40, height: 40, reference_width: 100, reference_height: 100 }
    const start = await call('screen_companion', { operation: 'start', target: selected.ref, region })
    assert.equal(start.companion.scope, '指定窗口')
    assert.deepEqual(start.companion.region, region)
    assert.equal((await call('screen_companion', { operation: 'status' })).companion.requested, true)
    assert.equal((await call('screen_companion', { operation: 'stop' })).companion.requested, false)
    assert.equal(list.items.filter(w => w.title.startsWith('VoxLock ')).length, 2)
    const apps = await readyMaterial('apps', {limit:200})
    assert.ok(apps.items.some(a => a.windows.some(w => w.title === 'VoxLock form ' + ready.pid)))
    let offset = 0, found = false, revision
    do {
      const p = await readyMaterial('processes', {offset, limit:200, revision})
      assert.equal(p.status, 'ready')
      revision = p.revision
      found = p.items.some(v => v.pid === ready.pid)
      offset = p.next_offset ?? 0
    } while (!found && offset)
    assert.ok(found, '进程清单缺少夹具进程')
    const displays = await readyMaterial('displays')
    const pointer = await readyMaterial('cursor')
    assert.equal(displays.status, 'ready')
    assert.equal(pointer.status, 'ready')
    const [x, y] = pointer.center_point
    assert.equal(pointer.width, 1280)
    assert.equal(pointer.height, 720)
    assert.ok(pointer.captured_at > 0)
    assert.ok(displays.items.some(d => d.primary && d.monitor_id))
    assert.ok(displays.items.some(({rect}) => x >= rect.x && x < rect.x + rect.width
      && y >= rect.y && y < rect.y + rect.height))
  })
  await scenario('controls', async () => {
    const v = await view('form')
    assert.equal(v.value.image.style, '标尺图')
    assert.equal(v.content.filter(block => block.type === 'image').length, 1)
    const field = control(v, 'Fixture note')
    const typed = await call('device_control', { target: field, action: { type: '夹具回读-42' } })
    assert.equal(typed.status, '已确认')
    await evidence(/text=夹具回读-42/)
    const read = await call('device_read_text', { target: field })
    assert.equal(read.status, 'succeeded')
    assert.ok(read.data.text.includes('夹具回读-42'))
    const clicked = await call('device_control', { target: control(v, 'Fixture submit'), action: 'click' })
    assert.equal(clicked.status, '已执行')
    await evidence(/button=clicked/)
    assert.equal((await call('device_task_query', { ...localDevice, task_id: clicked.task_id })).status, 'succeeded')
    await call('device_control', { target: control(v, 'Fixture check'), action: 'toggle' })
    await evidence(/flag=checked/)
  })
  await scenario('batch', async () => {
    const v = await view('form')
    const before = (await readFile(join(work,'window-events.txt'),'utf8').catch(()=>'' )).split('button=clicked').length
    const approved = approvals.length
    const result = await call('device_control',{ target:v.value.window.ref, action:{ batch:[
      { target:control(v,'Fixture note'), text:'batch-2718' }, { click:control(v,'Fixture submit') }] } })
    assert.equal(result.data.completed_count, 2)
    assert.equal(approvals.length, approved+1)
    await evidence(/text=batch-2718/)
    await evidence(new RegExp('(?:button=clicked[\\s\\S]*?){'+before+'}'))
  })
  await scenario('table', async () => {
    const v = await view('form')
    const result = await call('device_read_table', { target: control(v, 'Fixture table') })
    assert.equal(result.status, 'succeeded')
    assert.equal(result.data.rowCount, 2)
    assert.equal(result.data.columnCount, 2)
    assert.ok(JSON.stringify(result.data.cells).includes('Harbor'), JSON.stringify(result.data).slice(0,550))
  })
  await scenario('occluded-capture', async () => {
    const list = await readyMaterial('windows')
    const win = list.items.find(w => w.title === 'VoxLock canvas ' + ready.pid)
    assert.ok(win)
    const request = join(work, 'cover-request')
    await writeFile(request, 'cover')
    try {
      const until = performance.now() + 4000
      while (!await readFile(join(work, 'cover-ready'), 'utf8').catch(() => '')) {
        assert.ok(performance.now() < until, '遮挡窗口未就绪')
        await delay(50)
      }
      const result = await dispatch('capture_screen', {target:win.ref})
      const images = result.content.filter(b => b.type === 'image')
      assert.equal(images.length, 1)
      const image = images[0].attachment
      await writeFile(join(work, 'marked.png'), (await ctx.attachments.readImage(image)).data)
      const point = (await rpc({fixture:'point', width:image.width, height:image.height})).result
      assert.ok(point.x >= 72 && point.x < 154 && point.y >= 42 && point.y < 96)
    } finally { await unlink(request) }
  })
  await scenario('canvas', async () => {
    const v = await view('canvas')
    const visual = v.content.find(b => b.type === 'image')
    assert.ok(visual, '纯绘制窗口只返回结构外壳，未显示标尺图：' + JSON.stringify(v.value).slice(0,750))
  })
  await scenario('visual-actions', async () => {
    await rpc({ fixture: 'structure', empty: true })
    try {
      const v = await view('canvas')
      assert.equal(v.value.image.style, '标尺图')
      const marked = v.content.find(b => b.type === 'image').attachment
      await writeFile(join(work, 'marked.png'), (await ctx.attachments.readImage(marked)).data)
      const cursor = operations.length, target = v.value.window.ref
      const original = (await dispatch('device_observation_image', { target, original: true })).content.find(b => b.type === 'image')
      assert.ok(original && original.attachment.attachmentId !== marked.attachmentId)
      assert.equal(operations.length, cursor, '同帧原图不应重新捕获')
      const point = (await rpc({ fixture:'point', width:v.value.image.width, height:v.value.image.height })).result
      const before = operations.length
      await dispatch('device_control', { target, action: { click:{ x:-1, y:0 } } }, /范围/)
      assert.equal(operations.length, before)
      assert.equal((await call('device_control', { target, action:{ click:point } })).status, '已执行')
      await evidence(/canvas=\d+,\d+,True/)
      await call('device_control',{ target, action:{ drag:{ from:point, to:{ x:point.x+22, y:point.y+12 } } } })
      await evidence(new RegExp('release=' + (point.x+22) + ',' + (point.y+12)))
      await call('device_control',{ target, action:{ key:'F8' } })
      await evidence(/key=F8/)
      await call('device_control',{ target, action:{ scroll:'down' } })
      await evidence(/wheel=-\d+/)
      await call('device_control', { target, action:{ move_window:{ x:500, y:125 } } })
      await dispatch('device_control', { target, action:{ click:{ x:point.x+1, y:point.y } } }, /失效|变化/)
    } finally { await rpc({ fixture:'structure', empty:false }) }
  })
  await scenario('latency', async () => {
    const samples = { overview: [], controls: [], visual: [] }
    for (let i=0; i<7; i++) {
      let start = performance.now()
      const overview = await call('device_observe', localDevice)
      samples.overview.push(performance.now()-start)
      for (const [kind, label] of [['form','controls'],['canvas','visual']]) {
        const win = overview.windows.find(w => w.title === 'VoxLock ' + kind + ' ' + ready.pid)
        assert.ok(win)
        start = performance.now()
        const result = await dispatch('device_observe',{ target:win.ref })
        samples[label].push(performance.now()-start)
        if (kind === 'form') assert.ok(control(result, 'Fixture note'))
        else assert.ok(result.content.some(b => b.type === 'image'))
      }
    }
    for (const [label, values] of Object.entries(samples)) {
      values.sort((a,b)=>a-b)
      latency[label] = { n:values.length, median_ms:Math.round(values[3]), max_ms:Math.round(values.at(-1)) }
    }
  })
  await scenario('terminal-files', async () => {
    const created = await call('device_terminal', { ...localDevice, action:'create' })
    const session = { ...localDevice, terminal_id:created.terminal_id }
    try {
      assert.equal((await call('device_terminal', { ...session, action:'input', command_id:'hostname' })).status,'succeeded')
      let output
      for(let attempt=0; attempt<20; attempt++) {
        output = await call('device_terminal', { ...session, action:'output', offset:0 })
        if(output.data?.output?.trim()) break
        await delay(75)
      }
      assert.ok(output.data?.output?.trim(), '真实命令未输出')
    } finally { await call('device_terminal', { ...session, action:'close' }) }
    const input = join(files,'sample.txt'), out = join(files,'copy.bin')
    await writeFile(input,'你好 local fixture')
    assert.ok((await call('device_file',{...localDevice,action:'list',path:files})).entries.some(f=>f.name==='sample.txt'))
    assert.equal((await call('device_file',{...localDevice,action:'read',path:input})).text,'你好 local fixture')
    const bytes = Buffer.from([0,1,2,255])
    const attachment = await ctx.attachments.saveFile({ name:'copy.bin',data:bytes })
    const written = await call('device_file',{...localDevice,action:'write',path:out,attachment})
    assert.equal(written.status,'succeeded')
    assert.deepEqual(await readFile(out),bytes)
  })
  await scenario('file-receipt', async () => {
    const bytes = Buffer.alloc(256 * 1024)
    for(let i=0;i<bytes.length;i++) bytes[i] = i % 251
    const source = join(files,'larger.bin'), out = join(files,'larger-copy.bin')
    await writeFile(source, bytes)
    const received = await dispatch('device_file',{...localDevice,action:'read',path:source,max_bytes:bytes.length})
    assert.ok(received.content.some(b=>b.type==='file'))
    dropFinishedWrite = true
    const write = await call('device_file',{...localDevice,action:'write',path:out,attachment:received.value.attachment})
    assert.equal(write.status, 'unknown')
    assert.deepEqual(await readFile(out), bytes)
    const status = await call('device_task_query',{...localDevice,task_id:write.task_id})
    assert.equal(status.status, 'succeeded', '写入完成后按成功回执中的原任务编号查询')
  })
  await scenario('clipboard', async () => {
    const text = env.VOXLOCK_FIXTURE_CLIPBOARD
    const read = () => readyMaterial('clipboard')
    const empty = await read()
    assert.equal(empty.status, 'ready')
    assert.equal(empty.items.length, 0)
    assert.equal((await call('device_clipboard', { ...localDevice, action:'set', text })).status, 'succeeded')
    const request = join(work, 'hold-clipboard')
    const held = join(work, 'clipboard-held')
    async function waitForHolder(expected) {
      const deadline = performance.now() + 4000
      while (await readFile(held, 'utf8').catch(e => { if (e.code === 'ENOENT') return ''; throw e }) !== expected) {
        assert.ok(performance.now() < deadline, '未观察到预期的剪贴板占用状态')
        await delay(25)
      }
    }
    await writeFile(request, 'hold')
    try {
      await waitForHolder('held')
      let busy = await read()
      const deadline = performance.now() + 8000
      while (busy.refresh_pending && !busy.refresh_error && performance.now() < deadline) {
        await delay(60)
        busy = await read()
      }
      assert.equal(busy.status, 'ready', '即时刷新失败时沿用已保存的有效版本')
      assert.ok(busy.refresh_error)
    } finally { await unlink(request) }
    await waitForHolder('')
    const result = await read()
    assert.equal(result.status, 'ready')
    assert.equal(result.items.at(-1).text, text)
  })
  await scenario('pending-approval', async () => {
    const v = await view('form')
    holdApproval = true
    const args = { target: control(v, 'Fixture note'), action: { type: '待批后执行-73' } }
    try {
      const pending = await dispatch('device_control', args, undefined, { waitForApproval: false })
      assert.equal(pending.isError, false)
      assert.equal(pending.value.status, 'waiting_approval')
      const start = operations.length
      const observation = await call('screen_companion', { operation: 'start', target: v.value.window.ref })
      assert.equal(observation.companion.requested, true)
      assert.equal((await readyMaterial('cursor')).status, 'ready')
      await view('form')
      assert.equal(operations.slice(start).includes('type'), false)
      const request = binding.pendingApprovals.get(pending.value.approval_id)
      assert.ok(request)
      assert.equal(request.settle('allowed-once'), true)
      assert.equal(request.settle('allowed-once'), false)
      const completed = await approvalJobs.finish(pending.value, { agent, signal: AbortSignal.timeout(55000) })
      assert.equal(completed.status, '已确认')
      await evidence(/text=待批后执行-73/)
      assert.equal(operations.slice(start).filter(op => op === 'type').length, 1)
    } finally {
      holdApproval = false
      await call('screen_companion', { operation: 'stop' })
    }
  })
  await scenario('notify-process', async () => {
    const notice = await call('device_notify', { ...localDevice, title: 'Desktop merge fixture', message: 'Controlled notification acceptance' })
    assert.equal(notice.status, 'succeeded')
    const killed = await call('device_process', { ...localDevice, action: 'kill', pid: ready.kill_pid, force: true })
    assert.equal(killed.status, 'succeeded')
    assert.ok(killed.data.killedPids.includes(ready.kill_pid))
  })
  await scenario('denied-approval', async () => {
    const v = await view('form'), start = operations.length, approvalsBefore = approvals.length
    allow = false
    try {
      await dispatch('device_control',{target:control(v,'Fixture submit'),action:'click'}, /授权|批准/)
      await dispatch('device_clipboard',{...localDevice,action:'set',text:'fixture'}, /授权|批准/)
      await dispatch('device_notify',{...localDevice,title:'Fixture',message:'Fixture'}, /授权|批准/)
      await dispatch('device_audio',{...localDevice,action:'set_volume',percent:30}, /授权|批准/)
      await dispatch('device_process',{...localDevice,action:'kill',pid:ready.pid}, /授权|批准/)
      assert.equal(approvals.length - approvalsBefore,5)
      assert.deepEqual(operations.slice(start),[])
    } finally { allow = true }
  })
} catch (e) { cases.push({ name:'夹具启动或调度', passed:false, error:e.stack }); process.exitCode = 1 }
finally {
  child.stdin.end()
  const [exitCode, signal] = await exited
  if (exitCode !== 0) {
    cases.push({ name:'测试窗口及原生执行器回收', passed:false, error:'测试桥接退出 ' + (signal ?? exitCode) })
    process.exitCode = 1
  }
  await ctx.fiber.dispose()
  const used = new Set(measurements.map(r => r.tool))
  const executed = new Set(cases.filter(row => row.id).map(row => row.id))
  if (complete && used.size !== 15) { cases.push({ name:'14 项桌面执行工具与资料阅读入口覆盖', passed:false, error:'实际覆盖 ' + used.size + '/15' }); process.exitCode = 1 }
  const report = { 说明:'本机测试专用窗体，真实插件调度、接口、台账、原生截图及设备执行器；审批响应和控件树失败可控注入。耗时单位为毫秒。',
    模式: complete ? '完整功能' : '定向场景', 选择场景: [...selected], 已执行场景: [...executed], 未执行场景: [...selected].filter(id => !executed.has(id)),
    性能采样: selected.has('latency'), 准备耗时: preparation,
    字段说明: {id:'场景编号', name:'场景名称', passed:'是否通过', error:'失败原因', tool:'插件工具', ms:'耗时（毫秒）',
      native_build_ms:'原生夹具增量构建毫秒', source_modules_ms:'源码模块加载毫秒', fixture_start_ms:'隔离夹具启动毫秒',
      native:'本次调度的原生操作', failed:'工具是否返回错误，预期拒绝在所属场景单独断言', overview:'设备窗口概况',
      waiting_approval:'此调用耗时止于待批响应；获批后恢复执行由所属场景断言',
      controls:'结构化窗体观察', visual:'纯绘制画布观察及标尺图', n:'采样次数', median_ms:'中位耗时（毫秒）', max_ms:'最大耗时（毫秒）'},
    结果: cases, 覆盖工具数: used.size, 覆盖工具: [...used].sort(), 热运行耗时: latency, 调用: measurements, 审批: approvals, 工作目录: work }
  await writeFile(join(reportDir,'report.json'), JSON.stringify(report,null,2))
  console.log('本机测试报告 ' + join(reportDir,'report.json'))
}
