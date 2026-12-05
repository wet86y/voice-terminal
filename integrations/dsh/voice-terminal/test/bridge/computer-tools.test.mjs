import { installMaterialReader } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/material-reader.js'
import { executeTool } from '../fixtures/execute-tool.mjs'
import { ApprovalJobs } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/approval-jobs.js'
import { approvalHarness } from '../fixtures/approval-harness.mjs'
import { fileURLToPath } from 'node:url'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { createRequire } from 'node:module'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import test from 'node:test'
import { apply } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/device-control/plugin.js'

function fixture({ structure = 'available', capture = true, images = true, denied = false, lost = false, replaceHelper = false, finishApprovals = true } = {}) {
  const tools = new Map(), calls = [], approvals = [], contents = new WeakMap()
  const agent = { id: 'root', options: { provider: 'fixture', model: 'isolated' } }
  const binding = { handle: { agent }, state: 'active', activationId: 'first', dshSessionId: 'dsh',
    voiceSessionId: 'voice', epoch: 1, revision: 1, attachments: { async saveImages(items) {
      return items.map(item => {
        const annotated = item.name.includes('rulers')
        return { name: item.name, attachmentId: annotated ? 'marked' : 'original', mediaType: item.mediaType,
          width: annotated ? 164 : 100, height: annotated ? 90 : 50, bytes: item.data.length }
      })
    } } }
  const approvalJobs = approvalHarness(binding, async value => { approvals.push(value); return denied ? 'rejected' : 'allowed-once' }, ApprovalJobs)
  const state = { generation: 2, executor: 5, title: '隔离测试窗口', x: -230, receipt: { delivered: 'posted' } }
  let callSequence = 0
  const element = { elementId: '42.5.9', controlType: 'Edit', name: '备注', automationId: 'private-control',
    enabled: true, patterns: ['value', 'text'], rect: { x: -200, y: 20, width: 40, height: 15 } }
  const original = Buffer.from('isolated-original'), annotated = Buffer.from('isolated-grid')
  function encode(bytes) {
    return { data_base64: bytes.toString('base64'), bytes: bytes.length, sha256: createHash('sha256').update(bytes).digest('hex') }
  }
  const exec = { agent, callId: 'fixture', signal: new AbortController().signal }
  apply({ provide(name, service) {
    assert.equal(name, 'deviceControl')
    const readDevice = service.installAgentTools({ tools: { register(tool) { tools.set(tool.name, tool) } },
      llm: { async resolveModelInfo() { return { inputModalities: images ? ['text', 'image'] : ['text'] } } },
      get() { return { async request(value) { approvals.push(value); return denied ? 'rejected' : 'allowed-once' } } } },
    binding, async (path, payload) => {
      const op = path.split('/').pop()
      calls.push({ op, ...payload })
      const route = { device_id: payload.device_id, connection_generation: state.generation, executor_generation: state.executor }
      if (payload.connection_generation !== undefined && payload.connection_generation !== state.generation) throw new Error('设备连接已变化')
      if (op === 'observation.control') return { companion: { state: payload.operation === 'stop' ? 'idle' : 'running' } }
      if (op === 'device.list') return { devices: [{ ...route, device_id: 'remote', connected: true }] }
      if (op === 'device.file' && payload.action === 'list') return { task: { request_id: payload.request_id,
        device_id: route.device_id, operation: 'file.list', status: 'succeeded', result: { path: payload.path, ...state.directory } } }
      if (op === 'device.observe' && replaceHelper && !payload.visual_only) {
        state.executor++
        throw new Error('callback rejected (409): 动作复核期间设备代次变化。')
      }
      if (payload.executor_generation !== undefined && payload.executor_generation !== state.executor) throw new Error('执行器已变化')
      const snapshot = { windowId: 10, processId: 20, executablePath: 'sample.exe', title: state.title, className: 'Fixture',
        rect: { x: state.x, y: 10, width: 200, height: 100 }, foreground: true,
        treeHash: 'private-tree', shotHash: 'private-shot', elementCount: structure === 'available' ? 1 : 0 }
      if (op === 'device.materials') {
        if (payload.input.action === 'list') return { items: [{ id: 'remote', connected: true }] }
        if (payload.input.section === 'processes' && state.processPage) return state.processPage
        return { status: 'ready', id: payload.input.id, section: payload.input.section,
          connection_generation: state.generation, executor_generation: state.executor, revision: 5,
          items: [{ ...snapshot, visible: true }] }
      }
      if (op === 'device.windows') return { ...route, windows: [{ ...snapshot, visible: true }] }
      if (op === 'device.observe') return { ...route, snapshot, elements: structure === 'available' ? [element] : [],
        structure_status: structure, image_error: capture ? '' : '窗口拒绝捕获', window_image: !capture || !payload.include_image ? null : {
          ...encode(original), media_type: 'image/jpeg', capture_method: 'print_window', width: 100, height: 50,
          screen_rect: snapshot.rect, source_width: 200, source_height: 100, captured_at: 1, jpeg_quality: 90,
          annotation: { ...encode(annotated), media_type: 'image/png', width: 164, height: 90,
            content_rect: { x: 64, y: 40, width: 100, height: 50 }, grid_interval: 100 } } }
      if (op === 'device.action' && lost) throw new Error('模拟原任务已发出后断线')
      if (op === 'device.task.query') return { task: { request_id: payload.task_id, device_id: payload.device_id,
        operation: 'click', status: 'succeeded', result: { delivered: 'posted' } } }
      if (op === 'device.action' || op === 'device.auxiliary') return { task: { request_id: payload.request_id,
        device_id: route.device_id, operation: payload.operation, status: 'succeeded',
        result: op === 'device.auxiliary' ? { text: '读回内容', selectionText: '' } : state.receipt } }
      throw new Error('不应调用 ' + op)
    }, async () => { throw new Error('不应读取全局截图') }, approvalJobs.submit)
    installMaterialReader({ tools: { register(tool) { tools.set(tool.name, tool) } } }, binding, readDevice)
  } })
  if (finishApprovals) {
    for (const tool of tools.values()) {
      const execute = tool.execute
      tool.execute = async (args, exec) => approvalJobs.finish(await execute(args, exec), exec)
    }
  }
  return { tools, state, calls, approvals, binding, exec, contents, approvalJobs,
    nextCallId() { return 'fixture-call-' + (++callSequence) },
    async call(name, args, callId = this.nextCallId()) {
      const tool = tools.get(name), context = { ...exec, callId, arguments: args }
      const value = await tool.execute(args, context)
      const content = tool.output.render(args, value)
      contents.set(value, tool.projectContent?.(context, { isError: false, value, content }) ?? content)
      return value
    },
    async observe(device = 'remote', extra = {}) {
      const list = await this.call('device_observe', { device_id: device })
      return this.call('device_observe', { target: list.windows[0].ref, ...extra })
    } }
}

for (const device of ['local', 'remote']) {
  test('实际插件入口使用同一界面在固定设备上查看、点击及读取正文：' + device, async () => {
    const f = fixture()
    const view = await f.observe(device)
    assert.equal([...f.tools.keys()].filter(n => n !== 'research_cards').length, 13)
    assert.equal(f.tools.has('device_terminal'), false)
    assert.ok(f.tools.has('device_audio'))
    for (const name of ['device_list','device_windows','device_apps','device_displays','device_cursor']) assert.ok(!f.tools.has(name))
    assert.equal(view.window.foreground, true)
    assert.deepEqual(view.controls[0].actions, ['click', 'type', 'read_text'])
    assert.equal(f.calls.length, 2)
    assert.equal(view.image.style, '标尺图')
    assert.deepEqual(f.contents.get(view).map(b => b.type), ['text', 'image'])
    for (const field of ['connection_generation', 'executor_generation', 'treeHash', 'element_id', 'private-control', 'data_base64']) {
      assert.equal(JSON.stringify(view).includes(field), false)
    }
    const target = view.controls[0].ref
    const retryCallId = f.nextCallId()
    const receipt = await f.call('device_control', { target, action: 'click' }, retryCallId)
    assert.equal(receipt.status, '已执行')
    assert.deepEqual(await f.call('device_control', { target, action: 'click' }, retryCallId), receipt)
    assert.equal(f.calls.filter(call => call.op === 'device.action').length, 1)
    assert.equal(f.calls.at(-1).arguments.request.elementId, '42.5.9')
    const read = await f.call('device_read_text', { target })
    assert.equal(read.data.text, '读回内容')
    assert.ok(f.calls.every(call => call.device_id === device))
    assert.equal(f.approvals.length, 1)
    f.state.receipt = { delivered: 'uia', textMatches: true }
    assert.equal((await f.call('device_control', { target, action: { type: 'A' } })).status, '已确认')
  })
}

test('根代理同一阅读入口在研究模块卸载时继续提供设备资料，其他代理无法继承设备读取', async () => {
  const f = fixture()
  const reader = f.tools.get('research_cards')
  const card = input => f.call('research_cards', {input: JSON.stringify(input)})
  assert.equal((await card({action:'list'})).enabled, false)
  assert.equal((await card({source:'device', action:'list'})).items[0].id, 'remote')
  f.binding.researchCards = { execute: async args => ({handled:JSON.parse(args.input)}) }
  assert.deepEqual((await card({action:'create',title:'fixture'})).handled, {action:'create',title:'fixture'})
  assert.deepEqual((await card({source:'research_card',action:'list'})).handled, {action:'list'})
  delete f.binding.researchCards
  assert.equal((await card({source:'device', action:'list'})).items[0].id, 'remote')
  await assert.rejects(reader.execute({input:'{"source":"device","action":"list"}'},
    {...f.exec, agent:{id:'private-worker'}}), /根代理/)
})

test('根代理按页呈现进程表，保留程序可读的对象、同名进程和续页依据', async () => {
  const f = fixture()
  const items = Array.from({ length: 8 }, (_, i) => ({
    name: 'editor', mainWindowTitle: i === 6 ? '目标报告' : '', pid: 300 + i, executablePath: null,
  }))
  const first = { source: 'device', section: 'processes', status: 'ready', id: 'remote',
    revision: 5, captured_at: 123, total: 9, next_offset: 8, items }
  const query = { source: 'device', action: 'read', id: 'remote', section: 'processes' }
  const read = async (page, paging) => {
    f.state.processPage = structuredClone(page)
    const value = await f.call('research_cards', { input: JSON.stringify({ ...query, ...paging }) })
    assert.deepEqual(value, page)
    return JSON.parse(f.contents.get(value)[0].text)
  }
  const projected = await read(first, {})
  const { columns, rows } = projected.items
  assert.deepEqual(columns, ['pid', 'name', 'executablePath', 'mainWindowTitle'])
  const restored = rows.map(cells => Object.fromEntries(columns.map((key, i) => [key, cells[i]])))
  assert.deepEqual({ ...projected, items: restored }, first)
  assert.equal(restored.find(item => item.mainWindowTitle === '目标报告').pid, 306)

  const { next_offset, ...last } = first
  last.items = [{ ...items[0], pid: 308 }]
  assert.deepEqual(await read(last, { revision: projected.revision, offset: projected.next_offset }), last)
  assert.deepEqual(f.calls.at(-1).input, { ...query, revision: first.revision, offset: next_offset })

  const render = page => JSON.parse(f.tools.get('research_cards').output.render({}, page)[0].text)
  for (const page of [
    { ...first, items: items.slice(0, 7) },
    { ...first, items: [...items.slice(0, 7), { ...items[7], cpu: 0 }] },
    { ...first, items: [...items.slice(0, 7), { pid: 307, name: 'editor', executablePath: null, other: '' }] },
    { ...first, status: 'preparing' }, { ...first, section: 'windows' }, { ...first, source: 'research_card' },
  ]) assert.deepEqual(render(page), page)
})

test('普通权限设备目录的直接呈现、作业领取及完成通知共用列名，规范回执保留对象', async () => {
  const f = fixture({ finishApprovals: false })
  const entries = Array.from({ length: 8 }, (_, i) => ({
    name: '条目' + i, kind: ['file', 'directory', 'link', 'other'][i % 4], bytes: i % 4 === 0 ? 0 : null,
  }))
  f.state.directory = { entries, truncated: true }
  const args = { action: 'list', device_id: 'remote', path: 'C:\\fixture', limit: 8 }
  const tool = f.tools.get('device_file')
  const pending = await tool.execute(args, f.exec)
  assert.equal(pending.status, 'running')
  assert.deepEqual(JSON.parse(tool.output.render(args, pending)[0].text), pending)
  const completed = await f.approvalJobs.completion(pending.job_id)
  assert.equal(completed.status, 'completed')
  const lookup = { job_id: pending.job_id }
  const resultTool = f.approvalJobs.resultTool
  const receipt = await resultTool.execute(lookup, f.exec)
  assert.equal(receipt.status, 'completed')
  assert.deepEqual(receipt.outcome.entries, entries)
  assert.equal(receipt.outcome.path, args.path)
  assert.equal(receipt.outcome.truncated, true)
  const table = { columns: ['name', 'kind', 'bytes'], rows: entries.map(e => [e.name, e.kind, e.bytes]) }
  const shown = { ...receipt.outcome, entries: table }
  assert.deepEqual(JSON.parse(tool.output.render(args, receipt.outcome)[0].text), shown)
  assert.deepEqual(JSON.parse(resultTool.output.render(lookup, receipt)[0].text), shown)
  assert.deepEqual(JSON.parse(completed.result), { ...receipt, outcome: shown })
  assert.equal(f.calls.filter(call => call.op === 'device.file').length, 1)
  for (const page of [
    { ...receipt.outcome, entries: entries.slice(0, 7) },
    { ...receipt.outcome, entries: [...entries.slice(0, 7), { ...entries[7], modified: 1 }] },
    { ...receipt.outcome, action: 'write' }, { ...receipt.outcome, result: 'failed' },
  ]) assert.deepEqual(JSON.parse(tool.output.render(args, page)[0].text), page)
})

for (const structure of ['empty', 'unavailable']) {
  test('无结构时标尺图可直接点击，回执不暴露截图字节及坐标换算：' + structure, async () => {
    const f = fixture({ structure })
    const view = await f.observe()
    assert.equal(view.controls, undefined)
    assert.equal(view.image.style, '标尺图')
    const [summary, picture] = f.contents.get(view)
    assert.equal(picture.attachment.attachmentId, 'marked')
    assert.doesNotMatch(summary.text, /attachmentId|data_base64|screen_rect|tree_hash/)
    const target = view.window.ref
    const same = await f.call('device_observation_image', { target, original: true })
    assert.equal(f.contents.get(same)[1].attachment.attachmentId, 'original')
    assert.doesNotMatch(JSON.stringify(view), /attachmentId|private-tree|private-shot|data_base64/)
    assert.equal(f.calls.length, 2)
    await assert.rejects(f.call('device_control', { target, action: { click: { x: 100, y: 49 } } }), /范围/)
    assert.equal(f.approvals.length, 0)
    await f.call('device_control', { target, action: { click: { x: 0, y: 0 } } })
    assert.equal(f.calls.at(-2).visual_only, true)
    assert.equal(f.calls.at(-1).arguments.request.x, -229)
    assert.equal(f.calls.at(-1).arguments.request.y, 11)
    f.state.x++
    await assert.rejects(f.call('device_control', { target, action: { click: { x: 10, y: 2 } } }), /no longer matches|变化/)
    assert.equal(f.calls.filter(x => x.op === 'device.action').length, 1)
  })
}

test('无结构且没有可用图片时返回失败；有结构时允许纯文本模型读取', async () => {
  for (const options of [{ structure: 'empty', capture: false }, { structure: 'unavailable', images: false }]) {
    await assert.rejects(fixture(options).observe(), /没有可读控件/)
  }
  assert.ok((await fixture({ images: false }).observe()).controls.length)
})

test('键盘动作指出可直接使用的 window.ref，并且正确引用可执行', async () => {
  const f = fixture()
  const view = await f.observe()
  const before = f.calls.filter(call => call.op === 'device.action').length
  await assert.rejects(f.call('device_control', { target: view.controls[0].ref, action: { key: 'ENTER' } }), error =>
    error.message.includes(view.window.ref) && error.message.includes('"action":{"key":"ENTER"}'))
  assert.equal(f.calls.filter(call => call.op === 'device.action').length, before)
  const result = await f.call('device_control', { target: view.window.ref, action: { key: 'ENTER' } })
  assert.equal(result.status, '已执行')
  const dispatched = f.calls.findLast(call => call.op === 'device.action')
  assert.equal(dispatched.arguments.request.keys, 'ENTER')
})

test('标题变化可重新观察，但动作复核仍保留 STALE_IDENTITY 及原因', async () => {
  const f = fixture()
  const list = await f.call('device_observe', { device_id: 'remote' })
  f.state.title = '新标题'
  const view = await f.call('device_observe', { target: list.windows[0].ref })
  assert.equal(view.window.title, '新标题')
  f.state.title = '操作前再次变化'
  await assert.rejects(f.call('device_control', { target: view.controls[0].ref, action: 'click' }), error =>
    error.message.includes('STALE_IDENTITY') && error.message.includes('title/class/process or rect changed'))
  assert.equal(f.calls.filter(call => call.op === 'device.action').length, 0)
})

test('即时输入读回不匹配只标记尚未确认，后续读取仍能确认控件文本', async () => {
  const f = fixture()
  const view = await f.observe()
  f.state.receipt = { delivered: 'uia', textMatches: false }
  const result = await f.call('device_control', { target: view.controls[0].ref, action: { type: '稍后更新的内容' } })
  assert.equal(result.status, '尚未确认')
  assert.match(result.detail, /可用 device_read_text 再次读取/)
  assert.equal(f.calls.filter(call => call.op === 'device.action').length, 1)
  const read = await f.call('device_read_text', { target: view.controls[0].ref })
  assert.equal(read.data.text, '读回内容')
  assert.equal(f.calls.filter(call => call.op === 'device.action').length, 1)
})

test('模型可见参数说明列出包装器实际执行的范围与默认值', () => {
  const f = fixture()
  assert.match(f.tools.get('device_control').parameters.properties.amount.description, /1～100.*默认 3/)
  assert.match(f.tools.get('device_read_text').parameters.properties.limit.description, /1～20000.*默认 20000/)
  assert.match(f.tools.get('device_read_table').parameters.properties.limit.description, /1～2000.*默认 500/)
  assert.deepEqual(f.tools.get('device_process').parameters.properties.action.enum, ['kill'])
  assert.deepEqual(f.tools.get('device_clipboard').parameters.properties.action.enum, ['set'])
  assert.match(f.tools.get('research_cards').parameters.properties.input.description, /offset.*limit/)
})

test('过期引用、跨设备、跨激活、重连或审批拒绝均不派发动作', async t => {
  const f = fixture({ denied: true })
  const win = (await f.call('research_cards', { input: JSON.stringify({ source: 'device', action: 'read', id: 'remote', section: 'windows' }) })).items[0].ref
  await assert.rejects(f.call('device_observe', { device_id: 'local', target: win }), /不属于/)
  const view = await f.call('device_observe', { target: win })
  const action = { target: view.controls[0].ref, action: 'click' }
  await assert.rejects(f.call('device_control', action), /未获授权/)
  f.state.generation++
  await assert.rejects(f.call('device_observe', { target: win }), /连接已变化/)
  f.binding.activationId = 'second'
  await assert.rejects(f.call('device_control', action), /已失效/)
  const fresh = await f.observe()
  t.mock.method(Date, 'now', () => new Date().getTime() + 31_000)
  await assert.rejects(f.call('device_control', { ...action, target: fresh.controls[0].ref }), /已失效/)
  assert.ok(f.calls.every(x => x.op !== 'device.action'))
})

test('固定宿主的真实工具调度向模型呈现标尺图，公开值仅含窗口引用和参考信息', async () => {
  const require = createRequire(join(fileURLToPath(new URL('../../../../../.local/build/dsh/source/', import.meta.url)), 'packages/core/tools/package.json'))
  const load = name => import(pathToFileURL(require.resolve('@deepseek-ai/' + name)).href)
  const [{ Context }, { default: SystemPrompt }] = await Promise.all([load('cordis'), load('dsh-system-prompt')])
  const { default: ToolRuntime } = await import(pathToFileURL(join(fileURLToPath(new URL('../../../../../.local/build/dsh/source/', import.meta.url)), 'packages/core/tools/lib/index.js')).href)
  const ctx = new Context()
  try {
    await ctx.plugin(SystemPrompt)
    await ctx.plugin(ToolRuntime)
    await ctx.plugin(await load('dsh-tool-executor-native'))
    const f = fixture({ structure: 'empty' })
    for (const tool of f.tools.values()) ctx.tools.register(tool)
    const agent = { ...f.exec.agent, model: { current: () => ({ provider: 'fixture', model: 'fixture' }) }, ctx, session: { id: 'fixture-session', header: { delegationDepth: 0 } } }
    let seq = 0
    const dispatch = async (name, args) => {
      const result = await executeTool(ctx.tools, { name, agent, arguments: args, signal: new AbortController().signal,
        callId: 'isolated-' + (++seq) })
      assert.equal(result.isError, false, JSON.stringify(result.content))
      return result
    }
    const visible = await dispatch('device_observe', { device_id: 'remote' })
    const observed = await dispatch('device_observe', { target: visible.value.windows[0].ref })
    assert.deepEqual(observed.content.map(block => block.type), ['text', 'image'])
    assert.equal(observed.content[1].attachment.attachmentId, 'marked')
    assert.doesNotMatch(JSON.stringify(observed.value), /attachmentId|connection_generation|screen_rect|based_on|sha256|elementId/)
    const click = await dispatch('device_control', { target: observed.value.window.ref, action: { click: { x: 20, y: 12 } } })
    assert.equal(click.value.status, '已执行')
    assert.equal(f.approvals.length, 1)
  } finally { await ctx.fiber.dispose() }
})

test('已提交动作断线后返回可直接查询的原任务编号，不再次投递', async () => {
  const f = fixture({ lost: true })
  const view = await f.observe()
  const result = await f.call('device_control', { target: view.controls[0].ref, action: 'click' })
  assert.equal(result.status, '待确认')
  assert.equal(result.task_id, f.calls.at(-1).request_id)
  const found = await f.call('device_task_query', { device_id: result.device_id, task_id: result.task_id })
  assert.equal(found.status, 'succeeded')
  assert.equal(f.calls.filter(entry => entry.op === 'device.action').length, 1)
})

test('控件提供方超时并更换执行器时，同一连接可取得标尺图并用新执行器复核', async () => {
  const f = fixture({ structure: 'unavailable', replaceHelper: true })
  const view = await f.observe()
  assert.equal(view.image.style, '标尺图')
  const probes = f.calls.filter(x => x.op === 'device.observe')
  assert.equal(probes.length, 2)
  assert.equal(probes[1].visual_only, true)
  assert.equal(probes[1].connection_generation, probes[0].connection_generation)
  assert.equal(probes[1].executor_generation, probes[0].executor_generation + 1)
  await f.call('device_control', { target: view.window.ref, action: { click: { x: 12, y: 10 } } })
  assert.equal(f.calls.at(-1).executor_generation, probes[1].executor_generation)
})

test('预览与清单不会启动陪伴，窗口观察复核后才绑定当前设备和窗口', async () => {
  const f = fixture()
  const list = await f.call('research_cards', { input: JSON.stringify({ source: 'device', action: 'read', id: 'remote', section: 'windows' }) })
  assert.deepEqual(f.calls.map(call => call.op), ['device.materials'])
  const target = list.items[0].ref
  const started = await f.call('screen_companion', { target, operation: 'start' })
  assert.equal(started.companion.state, 'running')
  assert.deepEqual(f.calls.map(call => call.op), ['device.materials', 'observation.control'])
  assert.deepEqual(f.calls.at(-1).window, { window_id: 10, process_id: 20, class_name: 'Fixture' })
  assert.deepEqual(f.calls.at(-1).route, { device_id: 'remote', connection_generation: 2, executor_generation: 5 })
  assert.deepEqual((await f.call('screen_companion', { operation: 'stop' })).companion, { state: 'idle' })
  await f.call('screen_companion', { operation: 'start', target: 'desktop' })
  assert.equal(f.calls.at(-1).target, 'desktop')
  assert.equal(f.calls.at(-1).window, undefined)
  await assert.rejects(f.call('screen_companion', { operation: 'start' }), /选择整屏或窗口/)
  await assert.rejects(f.call('device_observe', { target, companion: 'start' }), /未知参数/)
})
