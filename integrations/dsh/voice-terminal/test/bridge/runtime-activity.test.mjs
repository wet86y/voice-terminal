import assert from 'node:assert/strict'
import test from 'node:test'
import { registerSessionEvents, sendApprovalActivity, sendRuntimeActivity, stopRuntimeActivity } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/events.js'
import { installRootTools } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/tools.js'
import { stopRuntimeReminder } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/context.js'
import { clearActivationIfCurrent } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/messages.js'

function fixture(t) {
  const listeners = new Map()
  const received = []
  const session = { id: 'dsh-root', snapshotEvents: () => [], requestContext: () => ({}) }
  const agent = { id: session.id, session }
  const controller = new AbortController()
  const binding = {
    voiceSessionId: 'voice-test', dshSessionId: session.id, epoch: 1, revision: 2,
    state: 'active', activationId: 'activation-a', handle: { agent },
    records: [], traceRevision: 0, agentState: 'running', committedSteps: 0,
    pendingTools: new Map(), pendingToolActivations: new Map(),
    actionSeq: 0, actionQueue: Promise.resolve(), assistantStreamRevision: 0,
    pendingThinkingDelta: '', queuedMessages: new Map(),
    callbacks: { signal: controller.signal, async send(path, payload) {
      received.push({ path, payload }); return { result: 'accepted' }
    } },
  }
  registerSessionEvents({ on(name, listener) { listeners.set(name, listener) }, get() {} }, new Map([[agent.id, binding]]))
  t.after(async () => { stopRuntimeActivity(binding); stopRuntimeReminder(binding, true); controller.abort(); await binding.actionQueue })
  let revision = 0
  const frame = (attemptId, value, owner = agent) => listeners.get('agent/assistant-stream')({ agent: owner, frame: { attemptId, revision: ++revision, ...value } })
  const start = (id = 'attempt-a') => frame(id, { type: 'start', turn: 1, step: 0 })
  const delta = (text, index = 0, id = 'attempt-a') => frame(id, { type: 'chunk', index: revision, time: Date.now(), chunk: { type: 'reasoning-delta', index, text } })
  const end = (id = 'attempt-a') => frame(id, { type: 'end', index: revision, outcome: { kind: 'abandoned' } })
  const event = (type, data, owner = session) => listeners.get('session/event')(owner, { type, data })
  const status = value => listeners.get('agent/status')({ agent, status: value })
  const callbacks = () => received.filter(value => value.path.endsWith('/shadow.activity')).map(value => value.payload)
  const claim = (source, owner = agent) => listeners.get('agent/inbox/claimed')({ agent: owner, message: { id: 'task-input', source: { kind: source } } })
  return { binding, received, frame, start, delta, end, event, status, callbacks, agent, controller, claim }
}

function blockActivity(f) {
  const send = f.binding.callbacks.send
  let release
  f.binding.callbacks.send = async (path, payload, signal) => {
    if (path.endsWith('/shadow.activity') && payload.activity?.stream !== 'approval') {
      await new Promise((resolve, reject) => {
        release = resolve
        signal?.addEventListener('abort', () => reject(signal.reason), { once: true })
      })
    }
    return send(path, payload, signal)
  }
  return { release: () => { f.binding.callbacks.send = send; release?.() } }
}

test('执行异常直接回传原始错误，不伪装为缺少结束工具或重复恢复执行', async t => {
  const f = fixture(t)
  f.event('turn/end', { turn: 1, reason: { kind: 'error', error: {
    message: "Cannot read properties of undefined (reading 'assets')", code: 'UNKNOWN',
  } } })
  await new Promise(resolve => setImmediate(resolve))
  const rows = f.received.filter(row => row.path.endsWith('/shadow.event'))
  assert.equal(rows.length, 1)
  assert.equal(rows[0].payload.event.code, 'agent_execution_error')
  assert.match(rows[0].payload.event.message, /reading 'assets'/)
  assert.equal(rows[0].payload.event.infrastructure, true)
  assert.equal(f.binding.activationId, undefined)
  assert.equal(Boolean(f.binding.protocolRecoveryPending), false)
})

test('正常结束却遗漏终态工具时仍只允许一次协议恢复', async t => {
  const f = fixture(t)
  f.event('turn/end', { turn: 1, reason: { kind: 'completed' } })
  assert.equal(f.binding.protocolRecoveryAttempted, true)
  assert.equal(f.binding.protocolRecoveryPending, true)
  assert.equal(f.received.filter(row => row.path.endsWith('/shadow.event')).length, 0)
  f.binding.protocolRecoveryPending = false
  f.event('turn/end', { turn: 2, reason: { kind: 'completed' } })
  await new Promise(resolve => setImmediate(resolve))
  const rows = f.received.filter(row => row.path.endsWith('/shadow.event'))
  assert.equal(rows.length, 1)
  assert.equal(rows[0].payload.event.code, 'missing_terminal_tool')
  assert.match(rows[0].payload.event.message, /结束回合工具/)
})

test('空闲根代理领取定时任务后登记新激活，再按顺序回传思考、工具及终态', async t => {
  const f = fixture(t)
  delete f.binding.activationId
  f.binding.terminalActivationId = 'old-activation'
  f.binding.reminderIntervalMs = 60_000
  f.binding.nextReminderMs = 60_000
  f.claim('unrelated')
  assert.equal(f.binding.activationId, undefined)
  f.claim('schedule')
  const activation = f.binding.activationId
  assert.ok(activation && activation !== 'old-activation')
  f.claim('schedule')
  assert.equal(f.binding.activationId, activation)
  f.start(); f.delta('定时任务处理中'); f.end()
  f.event('tool/call', { callId: 'task-tool', name: 'read_file' })
  f.event('tool/result', { message: { source: { callId: 'task-tool' } } })
  await f.binding.actionQueue
  clearActivationIfCurrent(f.binding, activation)
  f.status('idle')
  await f.binding.actionQueue
  const rows = f.callbacks()
  assert.equal(rows[0].run_origin, 'schedule')
  assert.equal(rows[0].action_seq, 1)
  assert.ok(rows.every(row => row.activation_id === activation))
  assert.deepEqual(rows.map(row => row.action_seq), [1, 2, 3, 4, 5, 6])
  assert.equal(rows.at(-1).state, 'idle')
})

test('定时起始活动挂起时正式工具、审批和本轮结束直接交付并携带原生归属', async t => {
  const f = fixture(t)
  delete f.binding.activationId
  f.binding.reminderIntervalMs = 60_000
  f.binding.nextReminderMs = 60_000
  const blocked = blockActivity(f)
  f.claim('schedule')
  const activation = f.binding.activationId
  const tools = new Map()
  installRootTools({ tools: { register(tool) { tools.set(tool.name, tool) } } }, f.binding)
  let concluded = 0
  const exec = { agent: f.agent, callId: 'result-1', signal: f.controller.signal, concludeTurn() { concluded++ } }
  assert.equal((await sendApprovalActivity(f.binding, activation, {
    stream: 'approval', phase: 'started', item_id: 'approval-1', approval_id: 'approval-1', tool_name: 'bash', text: '审批',
  })).result, 'accepted')
  assert.equal((await tools.get('publish_progress').execute({ text: '任务进度' }, exec)).result, 'accepted')
  assert.equal((await tools.get('return_shadow_result').execute({ text: '任务完成' }, exec)).result, 'accepted')
  assert.equal(concluded, 1)
  assert.equal(f.binding.activationId, undefined)
  assert.equal(f.received.length, 3)
  assert.ok(f.received.every(row => row.payload.run_origin === 'schedule' && row.payload.activation_id === activation))
  blocked.release()
  await f.binding.actionQueue
  assert.equal(f.callbacks().filter(row => !row.activity).length, 1)
})

test('慢活动发送期间合并增量并限制积压，发送失败不重试也不影响后续通知', async t => {
  const f = fixture(t)
  const blocked = blockActivity(f)
  sendRuntimeActivity(f.binding, 'activation-a', { stream: 'tool', phase: 'started', item_id: 'blocked-first', tool_name: 'read_file' })
  for (let index = 0; index < 300; index++) {
    sendRuntimeActivity(f.binding, 'activation-a', { stream: 'tool', phase: 'started', item_id: `tool-${index}`, tool_name: 'read_file' })
  }
  blocked.release()
  await f.binding.actionQueue
  const tools = f.callbacks().filter(row => row.activity?.stream === 'tool')
  assert.equal(tools.length, 97)
  assert.equal(tools[0].activity.item_id, 'blocked-first')
  assert.equal(tools[1].activity.item_id, 'tool-204')
  assert.equal(tools.at(-1).activity.item_id, 'tool-299')
  const send = f.binding.callbacks.send
  let attempts = 0
  f.binding.callbacks.send = async () => { attempts++; throw new Error('发送失败') }
  sendRuntimeActivity(f.binding, 'activation-a', { stream: 'tool', phase: 'started', item_id: 'failed-once', tool_name: 'read_file' })
  await f.binding.actionQueue
  assert.equal(attempts, 1)
  f.binding.callbacks.send = send
  f.status('idle')
  await f.binding.actionQueue
  assert.equal(f.callbacks().at(-1).state, 'idle')
})

test('根代理思考保留空白并累加，新块与工具按同一动作序号发送', async t => {
  const f = fixture(t)
  f.start(); f.delta('正在'); f.delta(' 思考\n')
  f.frame('attempt-a', { type: 'chunk', chunk: { type: 'text-delta', index: 1, text: '助手正文不进入单槽' } })
  f.delta('新思考块', 2); f.end()
  f.event('assistant/message', { content: [{ type: 'text', text: '助手完整消息' }] })
  f.event('tool/call', { callId: 'tool-a', name: 'read_file', arguments: { path: '演示文件', api_key: 'private-test-key' } })
  f.event('tool/result', { message: { content: [{ toolCallId: 'tool-a', isError: true, content: ['可展开结果正文'] }] } })
  f.status('idle')
  await f.binding.actionQueue
  const rows = f.callbacks()
  assert.deepEqual(rows.map(value => value.action_seq), [1, 2, 3, 4, 5, 6, 7])
  assert.deepEqual(rows.filter(value => value.activity?.delta).map(value => value.activity.delta), ['正在 思考\n', '新思考块'])
  assert.equal(rows[4].activity.tool_status, 'running')
  assert.ok(rows[4].activity.text.includes('演示文件'))
  assert.equal(rows[5].activity.tool_status, 'failed')
  assert.ok(rows[5].activity.text.includes('演示文件'))
  assert.ok(rows[5].activity.text.includes('可展开结果正文'))
  assert.equal(rows[6].state, 'idle')
  assert.equal(JSON.stringify(rows).includes('private-test-key'), false)
  assert.equal(JSON.stringify(rows).includes('助手'), false)
})

test('根代理过滤跨分片前置签名块、清理换行并继续脱敏正文', async t => {
  const f = fixture(t)
  f.start()
  f.delta('<sig')
  f.delta('nature>内部签名内容</sign')
  f.delta('ature>\r')
  f.delta('\n\n正文 password=private-test-key')
  f.end()
  await f.binding.actionQueue
  const deltas = f.callbacks().filter(value => value.activity?.delta).map(value => value.activity.delta)
  assert.deepEqual(deltas, ['正文 password=[REDACTED]'])
  assert.equal(JSON.stringify(f.callbacks()).includes('内部签名内容'), false)
  assert.equal(JSON.stringify(f.callbacks()).includes('private-test-key'), false)
})

test('根代理保留普通前缀和正文中间标记，未闭合前置签名不会泄漏', async t => {
  const f = fixture(t)
  f.start()
  f.delta('普通文本 <signature>正文标记</signature> 保留')
  f.end()
  f.start('attempt-b')
  f.delta('<signature>未闭合的内部内容')
  f.end('attempt-b')
  await f.binding.actionQueue
  const deltas = f.callbacks().filter(value => value.activity?.delta).map(value => value.activity.delta)
  assert.deepEqual(deltas, ['普通文本 <signature>正文标记</signature> 保留'])
  assert.equal(JSON.stringify(f.callbacks()).includes('未闭合的内部内容'), false)
})

test('取消清理旧过滤状态，后续激活从新的普通正文开始', async t => {
  const f = fixture(t)
  f.start()
  f.delta('<sig')
  stopRuntimeActivity(f.binding)
  f.binding.activationId = 'activation-b'
  f.start('attempt-b')
  f.delta('新激活正文', 0, 'attempt-b')
  f.end('attempt-b')
  await f.binding.actionQueue
  const rows = f.callbacks().filter(value => value.activity?.delta)
  assert.deepEqual(rows.map(value => value.activity.delta), ['新激活正文'])
  assert.ok(rows.every(value => value.activation_id === 'activation-b'))
})

test('旧修订帧和旧尝试结束不能刷新或替换新思考块', async t => {
  const f = fixture(t)
  f.start(); f.delta('旧思考')
  f.start('attempt-b'); f.delta('新', 0, 'attempt-b')
  f.end('attempt-a')
  assert.equal(f.binding.pendingThinkingDelta, '新')
  f.delta('迟到旧思考', 0, 'attempt-a')
  f.frame('attempt-b', { type: 'chunk', revision: 2, chunk: { type: 'reasoning-delta', index: 0, text: '乱序' } })
  f.delta('思考', 0, 'attempt-b'); f.end('attempt-b')
  await f.binding.actionQueue
  assert.deepEqual(f.callbacks().filter(value => value.activity?.delta).map(value => value.activity.delta), ['旧思考', '新思考'])
})

test('激活替换丢弃旧缓冲与排队回调，旧工具结果不能进入新激活', async t => {
  const f = fixture(t)
  const blocked = blockActivity(f)
  f.start(); f.delta('尚未发送的旧思考')
  f.event('tool/call', { callId: 'old-tool', name: 'old_name' })
  stopRuntimeActivity(f.binding)
  blocked.release()
  f.binding.activationId = 'activation-b'; f.binding.actionSeq = 0
  f.delta('旧尝试在新激活内迟到')
  f.event('tool/result', { message: { source: { callId: 'old-tool' } } })
  f.start('attempt-b'); f.delta('当前思考', 0, 'attempt-b'); f.end('attempt-b')
  await f.binding.actionQueue
  assert.deepEqual(f.callbacks().map(value => value.activation_id), ['activation-b', 'activation-b'])
  assert.deepEqual(f.callbacks().map(value => value.action_seq), [1, 2])
  assert.equal(f.callbacks()[0].activity.delta, '当前思考')
})

test('相同标识的其他代理或会话对象没有实时投影权限', async t => {
  const f = fixture(t)
  f.frame('forged', { type: 'start' }, { ...f.agent })
  f.frame('forged', { type: 'chunk', chunk: { type: 'reasoning-delta', index: 0, text: '错误代理' } }, { ...f.agent })
  f.event('tool/call', { callId: 'forged', name: 'forged' }, { ...f.agent.session })
  await f.binding.actionQueue
  assert.equal(f.callbacks().length, 0)
})

test('终态工具结果仍绑定原激活，空闲回调排在结果之后', async t => {
  const f = fixture(t)
  f.event('tool/call', { callId: 'terminal', name: 'return_shadow_result' })
  assert.equal(clearActivationIfCurrent(f.binding, 'activation-a'), true)
  f.event('tool/result', { message: { source: { callId: 'terminal' } } })
  f.status('idle')
  await f.binding.actionQueue
  assert.deepEqual(f.callbacks().map(value => value.action_seq), [1, 2, 3])
  assert.equal(f.callbacks()[1].activity.tool_status, 'completed')
  assert.equal(f.callbacks()[2].state, 'idle')
  assert.ok(f.callbacks().every(value => value.activation_id === 'activation-a'))
})

test('长思考分片保留 Unicode（统一字符编码）且自动刷新缓冲', async t => {
  const f = fixture(t)
  const text = '思考🙂'.repeat(2000)
  f.start(); f.delta(text); f.end()
  await f.binding.actionQueue
  const pieces = f.callbacks().filter(value => value.activity?.delta).map(value => value.activity.delta)
  assert.equal(pieces.join(''), text)
  assert.ok(pieces.every(value => Array.from(value).length <= 1800))
  f.start('attempt-b'); f.delta('短思考', 0, 'attempt-b')
  await new Promise(resolve => setTimeout(resolve, 100))
  await f.binding.actionQueue
  assert.equal(f.callbacks().at(-1).activity.delta, '短思考')
  assert.equal(f.binding.thinkingTimer, undefined)
})

test('释放绑定后停止定时器，排队工作与后续事件不再发送', async t => {
  const f = fixture(t)
  const blocked = blockActivity(f)
  f.start(); f.delta('待清理')
  assert.ok(f.binding.thinkingTimer)
  f.event('tool/call', { callId: 'queued', name: 'queued_tool' })
  f.delta('已清理尝试')
  stopRuntimeActivity(f.binding); f.binding.state = 'retired'; f.controller.abort()
  blocked.release(); await f.binding.actionQueue
  f.start(); f.delta('卸载后'); f.event('tool/call', { callId: 'late', name: 'late' }); f.status('idle')
  await f.binding.actionQueue
  assert.equal(f.received.length, 0)
  assert.equal(f.binding.thinkingTimer, undefined)
  assert.equal(f.binding.pendingThinkingDelta, '')
})
