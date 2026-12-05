import { ApprovalJobs } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/approval-jobs.js'
import { CallbackError } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/shared/callback.js'
import { approvalHarness } from '../fixtures/approval-harness.mjs'
import assert from 'node:assert/strict'
import test from 'node:test'
import { installDeviceTools } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/device-control/tools.js'

function fixture({ approval = 'allowed-once', online = true, lost = false, wrongReceipt = false, rejection, result } = {}) {
  const tools = new Map(), calls = [], approvals = []
  const agent = { id: 'root' }
  const binding = { handle: { agent }, state: 'active', activationId: 'active', dshSessionId: 'dsh', voiceSessionId: 'voice', epoch: 1, revision: 2 }
  const approvalJobs = approvalHarness(binding, async value => { approvals.push(value); return approval }, ApprovalJobs)
  let generation = 3, title = 'Editor'
  installDeviceTools({ tools: { register(tool) { tools.set(tool.name, tool) } }, get() { return { async request(value) { approvals.push(value); return approval } } } },
    binding, async (path, payload) => {
      calls.push({ path, payload })
      if (path.endsWith('/device.list')) return { devices: [{ device_id: 'remote', connected: online, connection_generation: generation, executor_generation: 4 }] }
      if (path.endsWith('/device.observe')) return { device_id: payload.device_id, connection_generation: generation, executor_generation: 4,
        snapshot: { windowId: 10, processId: 20, executablePath: 'C:\\editor.exe', title, className: 'Editor',
          rect: { x: 0, y: 0, width: 800, height: 600 }, foreground: true, treeHash: 'tree', shotHash: 'shot', elementCount: 0 }, elements: [] }
      if (path.endsWith('/device.task.query')) return { task: { request_id: payload.task_id, device_id: payload.device_id,
        operation: 'apps', status: 'succeeded', result } }
      assert.ok(path.endsWith('/device.auxiliary'))
      if (rejection) throw new CallbackError(rejection.status, rejection.detail)
      if (lost) throw new Error('回执丢失')
      return { task: { request_id: wrongReceipt ? 'other' : payload.request_id, device_id: payload.device_id,
        operation: payload.operation, status: 'succeeded', result: result ?? { text: '完整正文', cells: [['第一格']] } } }
    }, async () => { throw new Error('辅助工具不应调用附件接口') }, approvalJobs.submit)
  for (const tool of tools.values()) {
    const execute = tool.execute
    tool.rawExecute = execute
    tool.execute = async (args, exec) => approvalJobs.finish(await execute(args, exec), exec)
  }
  return { tools, calls, approvals, approvalJobs, binding, exec: { agent, callId: 'call', signal: new AbortController().signal },
    reconnect() { generation++ }, changeWindow() { title = 'Other' } }
}

test('只读辅助工具直接执行且固定远端及代次，截图工具不重复注册', async () => {
  const f = fixture()
  for (const [name, args, operation] of [
    ['device_apps', {}, 'apps'], ['device_displays', {}, 'displays'], ['device_cursor', {}, 'cursorPosition'],
    ['device_clipboard', { action: 'get' }, 'clipboard'], ['device_process', { action: 'list' }, 'process'],
  ]) {
    const result = await f.tools.get(name).execute({ device_id: 'remote', ...args }, f.exec)
    const call = f.calls.at(-1)
    assert.equal(call.payload.operation, operation)
    assert.equal(call.payload.device_id, 'remote')
    assert.equal(call.payload.connection_generation, 3)
    assert.equal(call.payload.executor_generation, 4)
    assert.equal(result.task.status, 'succeeded')
    assert.equal(result.fields.text, '文本正文')
  }
  assert.equal(f.approvals.length, 0)
  assert.equal(f.tools.has('capture_screen'), false)
  assert.equal(f.tools.size, 17)
  assert.ok(f.tools.has('device_audio'))
})

test('控件文本及表格读取复核原观察，拒绝跨设备、重连及窗口替换', async () => {
  const f = fixture()
  const observed = await f.tools.get('device_observe').execute({ device_id: 'remote', window_id: 10 }, f.exec)
  const args = { device_id: 'remote', based_on: observed.observation_id, element_id: '1.2.3' }
  for (const name of ['device_read_text', 'device_read_table']) {
    await f.tools.get(name).execute(args, f.exec)
    assert.equal(f.calls.at(-1).payload.arguments.windowId, 10)
    assert.equal(f.calls.at(-1).payload.arguments.elementId, '1.2.3')
  }
  assert.equal(f.approvals.length, 0)
  await assert.rejects(f.tools.get('device_read_text').execute({ ...args, device_id: 'local' }, f.exec), /不属于/)
  f.changeWindow()
  await assert.rejects(f.tools.get('device_read_text').execute(args, f.exec), /no longer matches/)
  f.reconnect()
  await assert.rejects(f.tools.get('device_read_table').execute(args, f.exec), /代次/)
  assert.equal(f.calls.filter(call => call.path.endsWith('/device.auxiliary')).length, 2)
})

test('剪贴板及进程写操作沿用分类审批，拒绝后不派发', async () => {
  for (const decision of ['allowed-once', 'denied']) {
    const f = fixture({ approval: decision })
    for (const [name, args] of [
      ['device_clipboard', { action: 'set', text: '' }],
      ['device_process', { action: 'kill', pid: 123, force: true }],
    ]) {
      const call = f.tools.get(name).execute({ device_id: 'remote', ...args }, f.exec)
      if (decision === 'denied') await assert.rejects(call, /未获一次性批准/)
      else await call
      assert.equal(f.approvals.at(-1).toolName, name)
      if (decision === 'allowed-once' && name === 'device_audio') {
        const { operation, arguments: input, device_id } = f.calls.at(-1).payload
        assert.equal(operation, 'audio')
        assert.equal(device_id, 'remote')
        assert.deepEqual(input, args)
      }
      if (decision === 'allowed-once' && name === 'device_notify') assert.equal(f.calls.at(-1).payload.arguments.appId,
        '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe')
    }
    assert.equal(f.calls.filter(call => call.path.endsWith('/device.auxiliary')).length, decision === 'denied' ? 0 : 2)
  }
})

test('离线不回退、旧根代理不可用、回执丢失或错配不重放', async () => {
  const offline = fixture({ online: false })
  await assert.rejects(offline.tools.get('device_apps').execute({ device_id: 'remote' }, offline.exec), /不会改投本机/)
  assert.equal(offline.calls.length, 1)
  const f = fixture()
  await assert.rejects(f.tools.get('device_cursor').execute({ device_id: 'remote' }, { ...f.exec, agent: { id: 'child' } }), /根代理/)
  f.binding.state = 'retired'
  await assert.rejects(f.tools.get('device_cursor').execute({ device_id: 'remote' }, f.exec), /根代理/)
  assert.equal(f.calls.length, 0)
  for (const options of [{ lost: true }, { wrongReceipt: true }]) {
    const unknown = fixture(options)
    await assert.rejects(unknown.tools.get('device_clipboard').execute({ device_id: 'remote', action: 'set', text: '内容' }, unknown.exec), /原任务.*不要重放/)
    assert.equal(unknown.calls.filter(call => call.path.endsWith('/device.auxiliary')).length, 1)
  }
})

test('辅助工具保留明确拒绝原因；只将有明确未派发依据的409视为未执行', async () => {
  for (const rejection of [{ status: 403, detail: '设备没有剪贴板能力' },
    { status: 422, detail: '剪贴板参数无效' },
    { status: 409, detail: '设备辅助请求所属执行器代次已变化，未派发。' }]) {
    const f = fixture({ rejection })
    await assert.rejects(f.tools.get('device_clipboard').execute({ device_id: 'remote', action: 'get' }, f.exec), error =>
      error.message.includes(`callback rejected (${rejection.status})`) && error.message.includes(rejection.detail)
        && error.message.includes('未派发') && error.message.includes('重试'))
    assert.equal(f.calls.filter(call => call.path.endsWith('/device.auxiliary')).length, 1)
    assert.equal(f.calls.some(call => call.path.endsWith('/device.task.query')), false)
  }

  const uncertain = fixture({ rejection: { status: 409, detail: '任务返回期间 DSH 激活已结束。' } })
  await assert.rejects(uncertain.tools.get('device_clipboard').execute({ device_id: 'remote', action: 'get' }, uncertain.exec), error =>
    error.message.includes('callback rejected (409)') && error.message.includes('任务返回期间')
      && error.message.includes('查询设备 remote 的原任务') && !error.message.includes('未派发'))
})

test('辅助工具拒绝未知字段、任意脚本、宽泛进程目标及超出读取上限', async () => {
  const f = fixture()
  for (const [name, args] of [
    ['device_apps', { script: 'Get-Process' }], ['device_process', { action: 'kill', name: '*' }],
    ['device_process', { action: 'kill', pid: 1, force: 'true' }], ['device_clipboard', { action: 'get', text: '注入' }],
    ['device_read_text', { based_on: 'x', element_id: '1', max_length: 20001 }],
    ['device_read_table', { based_on: 'x', element_id: '1', max_cells: 2001 }],
    ['device_notify', { title: '完成', message: '正文', appId: 'other' }],
    ['device_audio', { action: 'open_sound_settings', endpoint_id: 'speaker' }],
    ['device_audio', { action: 'set_volume', percent: 101 }],
    ['device_audio', { action: 'adjust_volume', delta_percent: -101 }],
    ['device_audio', { action: 'set_mute', muted: 'false' }],
    ['device_apps', { offset: -1 }], ['device_process', { action: 'list', limit: 201 }],
  ]) await assert.rejects(f.tools.get(name).execute({ device_id: 'remote', ...args }, f.exec))
  assert.equal(f.calls.length, 0)
})

test('应用及进程元数据脱敏，分页参数及截断信息保留', async () => {
  const f = fixture({ result: { action: 'list', processes: [{ pid: 10, mainWindowTitle: 'token=secret-title',
    executablePath: 'C:\\password=secret-path\\app.exe' }], apps: [{ name: 'app', windows: [{ title: 'Bearer abcdefghijk' }] }],
    truncated: true, nextOffset: 7 } })
  for (const [name, args] of [['device_apps', {}], ['device_process', { action: 'list' }]]) {
    const output = await f.tools.get(name).execute({ device_id: 'remote', offset: 3, limit: 4, ...args }, f.exec)
    assert.equal(f.calls.at(-1).payload.arguments.offset, 3)
    assert.equal(f.calls.at(-1).payload.arguments.limit, 4)
    const encoded = JSON.stringify(output.task.result)
    assert.equal(encoded.includes('secret-title'), false)
    assert.equal(encoded.includes('secret-path'), false)
    assert.equal(encoded.includes('abcdefghijk'), false)
    assert.equal(output.task.result.nextOffset, 7)
    assert.equal(output.task.result.truncated, true)
  }
  const queried = await f.tools.get('device_task_query').execute({ device_id: 'remote', task_id: 'old-app-list' }, f.exec)
  assert.equal(JSON.stringify(queried).includes('secret-title'), false)
  assert.equal(JSON.stringify(queried).includes('secret-path'), false)
})


for (const [name, args] of [
  ['device_clipboard', { device_id: 'remote', action: 'set', text: 'isolated value' }],
]) test(name + ' 立即挂起，等待期间只读工具继续，重复决定不重放', async () => {
  const f = fixture({ approval: null })
  const tool = f.tools.get(name)
  const pending = await tool.rawExecute(args, f.exec)
  assert.equal(pending.status, 'waiting_approval')
  assert.ok(pending.job_id && pending.approval_id && pending.request_id)
  await f.tools.get('device_cursor').execute({ device_id: 'remote' }, f.exec)
  assert.equal(f.calls.filter(c => c.payload.arguments?.action === args.action).length, 0)
  const duplicate = await tool.rawExecute(args, f.exec)
  assert.equal(duplicate.job_id, pending.job_id)
  await f.binding.actionQueue
  const decision = f.binding.pendingApprovals.get(pending.approval_id)
  assert.equal(decision.settle('allowed-once'), true)
  assert.equal(decision.settle('allowed-once'), false)
  assert.equal((await f.approvalJobs.finish(pending, f.exec)).task.status, 'succeeded')
  assert.equal(f.calls.filter(c => c.payload.arguments?.action === args.action).length, 1)
})

test('辅助工具说明遵循宿主完全权限和逐次审批策略', () => {
  const f = fixture()
  assert.match(f.tools.get('device_clipboard').description, /danger-full-access.*直接执行.*其他权限模式需本次审批/)
  assert.match(f.tools.get('device_process').description, /danger-full-access.*其他权限模式需本次审批/)
  assert.match(f.tools.get('device_notify').description, /无需单独审批/)
})

test('音量静音和系统通知在普通权限下不创建审批请求', async () => {
  const f = fixture({approval: null})
  await f.tools.get('device_audio').rawExecute({device_id: 'remote', action: 'set_mute', muted: true}, f.exec)
  await f.tools.get('device_notify').rawExecute({device_id: 'remote', title: '测试', message: '普通通知'}, f.exec)
  assert.equal(f.binding.pendingApprovals?.size ?? 0, 0)
  assert.equal(f.calls.filter(call => ['audio','notify'].includes(call.payload.operation)).length, 2)
})
