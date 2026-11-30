import assert from 'node:assert/strict'
import test from 'node:test'
import { registerExtendedActivity } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/runtime-details.js'
import { stopRuntimeActivity } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/events.js'

function fixture(t, { mode = 'workspace-write', nativeTools } = {}) {
  const listeners = new Map(), received = [], reads = []
  const root = { id: 'root', session: { id: 'root', header: {} } }
  const child = { id: 'child', session: { id: 'child', header: { parentSession: 'root' } } }
  const secondChild = { id: 'child-2', session: { id: 'child-2', header: { parentSession: 'root' } } }
  const unrelated = { id: 'other', session: { id: 'other', header: {} } }
  const binding = {
    voiceSessionId: 'voice', dshSessionId: 'root', epoch: 1, revision: 2,
    state: 'active', activationId: 'run-a', handle: { agent: root },
    actionSeq: 0, actionQueue: Promise.resolve(), pendingTools: new Map(), pendingToolActivations: new Map(),
    callbacks: { signal: new AbortController().signal, async send(path, payload) { received.push(payload); return { result: 'accepted' } } },
  }
  let receiveJob, dispose
  let executionMode = mode
  let chunks = []
  const ctx = {
    get(name) { return name === 'sandboxPolicy' ? { resolve: () => ({ mode: executionMode }) } : undefined },
    on(name, listener) { listeners.set(name, listener) },
    agents: { list: () => [root, child, secondChild, unrelated],  },
    subagents: { rootOf: agent => ['child', 'child-2'].includes(agent.id) ? root : agent },
    jobs: {
      events: { subscribe(_options, callback) { receiveJob = callback; return () => {} } },
      readAt(id, offset, owner) {
        reads.push({ id, offset, owner })
        return { chunks: chunks.filter(chunk => chunk.at >= offset), next: chunks.reduce((sum, chunk) => sum + chunk.text.length, 0), lossy: false }
      },
    },
    effect(callback) { dispose = callback() },
  }
  registerExtendedActivity(ctx, new Map([['root', binding]]), nativeTools)
  t.after(async () => { dispose(); stopRuntimeActivity(binding); await binding.actionQueue })
  const stream = (agent, frame) => listeners.get('agent/assistant-stream')({ agent, frame })
  const approval = (agent, extra = {}) => listeners.get('approval/request')({ agent, toolName: 'bash', callId: 'call', reason: '需要执行命令', ...extra }, () => Promise.resolve('fallback'))
  return { binding, root, child, secondChild, unrelated, stream, approval, receiveJob: event => receiveJob(event), received, reads,
    setMode: value => { executionMode = value },
    chunks: value => { chunks = value }, event: (agent, type, data) => listeners.get('session/event')(agent.session, { type, data }) }
}

test('所属子代理的正文与思考完成后结算，迟到尝试与无关会话不进入轨迹', async t => {
  const f = fixture(t)
  f.stream(f.child, { type: 'start', revision: 1, attemptId: 'a' })
  f.stream(f.child, { type: 'chunk', revision: 2, attemptId: 'a', chunk: { type: 'reasoning-delta', index: 0, text: '子代理分析' } })
  f.stream(f.child, { type: 'chunk', revision: 3, attemptId: 'a', chunk: { type: 'text-delta', index: 1, text: '子代理结果' } })
  f.stream(f.child, { type: 'chunk', revision: 2, attemptId: 'a', chunk: { type: 'text-delta', index: 1, text: '乱序' } })
  f.stream(f.child, { type: 'end', revision: 4, attemptId: 'a' })
  f.stream(f.child, { type: 'chunk', revision: 5, attemptId: 'a', chunk: { type: 'text-delta', index: 1, text: '结束后迟到' } })
  f.stream(f.unrelated, { type: 'start', revision: 1, attemptId: 'b' })
  f.stream(f.unrelated, { type: 'chunk', revision: 2, attemptId: 'b', chunk: { type: 'text-delta', index: 0, text: '无关' } })
  await f.binding.actionQueue
  assert.deepEqual(f.received.map(item => item.activity.phase), ['delta', 'delta', 'completed', 'completed'])
  assert.equal(JSON.stringify(f.received).includes('子代理结果'), true)
  assert.equal(JSON.stringify(f.received).includes('乱序'), false)
})

test('不同子代理的签名过滤状态隔离，流结束后未闭合内容丢弃', async t => {
  const f = fixture(t)
  f.stream(f.child, { type: 'start', revision: 1, attemptId: 'a' })
  f.stream(f.child, { type: 'chunk', revision: 2, attemptId: 'a', chunk: { type: 'reasoning-delta', index: 0, text: '<sig' } })
  f.stream(f.secondChild, { type: 'start', revision: 1, attemptId: 'b' })
  f.stream(f.secondChild, { type: 'chunk', revision: 2, attemptId: 'b', chunk: { type: 'reasoning-delta', index: 0, text: '独立子代理思考' } })
  f.stream(f.child, { type: 'chunk', revision: 3, attemptId: 'a', chunk: { type: 'reasoning-delta', index: 0, text: 'nature>隐藏签名</signature>子代理正文' } })
  f.stream(f.child, { type: 'end', revision: 4, attemptId: 'a' })
  f.stream(f.secondChild, { type: 'end', revision: 3, attemptId: 'b' })
  f.stream(f.child, { type: 'start', revision: 5, attemptId: 'c' })
  f.stream(f.child, { type: 'chunk', revision: 6, attemptId: 'c', chunk: { type: 'reasoning-delta', index: 0, text: '<signature>未闭合的签名' } })
  f.stream(f.child, { type: 'end', revision: 7, attemptId: 'c' })
  await f.binding.actionQueue
  const deltas = f.received.filter(value => value.activity?.delta).map(value => value.activity.delta)
  assert.deepEqual(deltas, ['独立子代理思考', '子代理正文'])
  assert.equal(JSON.stringify(f.received).includes('隐藏签名'), false)
  assert.equal(JSON.stringify(f.received).includes('未闭合的签名'), false)
})

test('子代理激活切换重新建立思考过滤状态', async t => {
  const f = fixture(t)
  f.stream(f.child, { type: 'start', revision: 1, attemptId: 'a' })
  f.stream(f.child, { type: 'chunk', revision: 2, attemptId: 'a', chunk: { type: 'reasoning-delta', index: 0, text: '<sig' } })
  f.binding.activationId = 'run-b'
  f.stream(f.child, { type: 'start', revision: 3, attemptId: 'b' })
  f.stream(f.child, { type: 'chunk', revision: 4, attemptId: 'b', chunk: { type: 'reasoning-delta', index: 0, text: '新激活思考' } })
  f.stream(f.child, { type: 'end', revision: 5, attemptId: 'b' })
  await f.binding.actionQueue
  const deltas = f.received.filter(value => value.activity?.delta).map(value => value.activity.delta)
  assert.deepEqual(deltas, ['新激活思考'])
  assert.ok(f.received.every(value => value.activation_id === 'run-b'))
})

test('子代理工具的参数和结果可展开且脱敏，参数缓存随结果清理', async t => {
  const f = fixture(t)
  f.event(f.child, 'tool/call', { callId: 'call', name: 'bash', arguments: { command: 'echo demo', password: 'private-password' } })
  f.event(f.child, 'tool/result', { message: { source: { callId: 'call' }, content: [{ type: 'text', text: 'demo' }] } })
  await f.binding.actionQueue
  assert.equal(f.received.length, 2)
  assert.ok(f.received[1].activity.text.includes('echo demo'))
  assert.equal(JSON.stringify(f.received).includes('private-password'), false)
  assert.equal(f.binding.toolArguments.size, 0)
  assert.equal(f.binding.pendingTools.size, 0)
})

test('受管根代理和子代理的同步审批立即结算，独立会话保留宿主审批', async t => {
  const f = fixture(t)
  assert.equal(await f.approval(f.unrelated), 'fallback')
  assert.equal(await f.approval(f.root), 'unavailable')
  assert.equal(await f.approval(f.child), 'unavailable')
  await f.binding.actionQueue
  assert.equal(f.received.length, 0)
  assert.equal(f.binding.pendingApprovals, undefined)
})

test('所有受管功能权限服从 DSH 完全权限，撤回后恢复受限审批边界', async t => {
  const f = fixture(t, { mode: 'danger-full-access' })
  assert.equal(await f.approval(f.root, { toolName: 'plugin_manager' }), 'allowed-once')
  assert.equal(await f.approval(f.child, { toolName: 'future_permission_tool' }), 'allowed-once')
  assert.equal(await f.approval(f.unrelated, { toolName: 'plugin_manager' }), 'fallback')
  f.setMode('read-only')
  assert.equal(await f.approval(f.root, { toolName: 'plugin_manager' }), 'unavailable')
  assert.equal(await f.approval(f.child, { toolName: 'future_permission_tool' }), 'unavailable')
  assert.equal(f.binding.pendingApprovals, undefined)
})

test('完全权限仍保留已撤销原生重派的取消结算', async t => {
  const f = fixture(t, { mode: 'danger-full-access', nativeTools: { decideNative: () => 'cancelled' } })
  assert.equal(await f.approval(f.root), 'cancelled')
  assert.equal(f.binding.pendingApprovals, undefined)
})

test('命令作业映射实时标准和错误输出，使用独立游标并在结束时结算', async t => {
  const f = fixture(t)
  const job = { id: 'bash-1', owner: 'root', label: 'echo demo', status: 'running' }
  f.chunks([{ at: 0, text: 'demo\n', channel: 'stdout' }])
  f.receiveJob({ type: 'registered', job })
  f.chunks([{ at: 0, text: 'demo\n', channel: 'stdout' }, { at: 5, text: 'warning\n', channel: 'stderr' }])
  f.receiveJob({ type: 'output', id: job.id })
  delete f.binding.activationId
  f.binding.terminalActivationId = 'run-a'
  f.receiveJob({ type: 'settled', job: { ...job, status: 'completed', detail: 'exit code: 0' } })
  await f.binding.actionQueue
  assert.deepEqual(f.reads.map(item => item.offset), [0, 5, 13])
  assert.equal(f.received[0].activity.phase, 'started')
  assert.ok(f.received.some(item => item.activity.delta?.includes('[错误输出] warning')))
  assert.equal(f.received.at(-1).activity.phase, 'completed')
  assert.ok(f.received.every(item => item.activation_id === 'run-a'))
})

test('旧作业不能因后续进度重新归属新运行', async t => {
  const f = fixture(t)
  const job = { id: 'bash-1', owner: 'root', label: 'old command', status: 'running' }
  f.receiveJob({ type: 'registered', job })
  await f.binding.actionQueue
  const count = f.received.length
  f.binding.activationId = 'run-b'
  f.receiveJob({ type: 'progress', job: { ...job, progress: 'old progress' } })
  f.receiveJob({ type: 'settled', job: { ...job, status: 'completed' } })
  await f.binding.actionQueue
  assert.equal(f.received.length, count)
})
