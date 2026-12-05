import assert from 'node:assert/strict'
import test from 'node:test'
import { randomUUID } from 'node:crypto'

process.env.VOICE_DSH_BRIDGE_TOKEN = 'isolated-request-lifecycle'
const build = '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib'
const { createBridgeRoute } = await import(`${build}/bridge/http.js`)
const { TOKEN } = await import(`${build}/shared/protocol.js`)
const { taskDeliveryProjection } = await import(`${build}/bridge/task-delivery.js`)
const { ApprovalJobs } = await import(`${build}/bridge/approval-jobs.js`)
const { ExecutionContexts } = await import(`${build}/bridge/execution-context.js`)

function deferred() {
  let resolve, reject
  const promise = new Promise((done, fail) => { resolve = done; reject = fail })
  return { promise, resolve, reject }
}

function fixture() {
  const bindings = new Map(), retired = new Map(), followups = [], events = [], archived = [], injected = []
  let createGate, flushGate, creates = 0
  const handle = { agent: { session: { id: 'dsh', snapshotEvents: () => events }, status: 'idle',
    inject(message) { injected.push(message) }, followup(message) {
      followups.push(message)
      events.push({ type: 'agent/inbox/spliced', data: { inserted: [message] } })
    }, cancel() {}, whenIdle: async () => {},
    inbox: { replace: () => false, remove: () => false } } }
  const workspace = { id: 'workspace', path: process.cwd(), status: async () => 'ok', attachSession: async () => {} }
  const ctx = {
    voiceProjections: { boundary: { stateOf: () => null }, deliveries: { stateOf: () => events.reduce((state, event) => taskDeliveryProjection.apply(state, event), taskDeliveryProjection.init()) } },
    agentPresets: { resolve: async () => ({ id: 'shadow-agent' }) },
    agentDefaultModel: { currentSelection: () => ({ provider: 'test', model: 'test' }) },
    agents: { create: async () => { creates++; if (createGate) await createGate; return handle } },
    workspaceRegistry: { resolveByPath: async () => workspace,
      archiveSession: async (id, options) => { assert.deepEqual(options, { stopActivity: true }); archived.push(id) } },
    sessionTitle: { rename() {} }, sessions: { flush: async () => { if (flushGate) await flushGate; return true } },
    get: () => undefined,
  }
  const route = createBridgeRoute(ctx, { routePrefix: '/bridge', maxBodyBytes: 1000000 }, bindings,
    Promise.resolve({ settings: { get: () => ({}), update: async () => {} } }), () => undefined, retired)
  const envelope = extra => ({ protocol_version: '2.0', control_generation: 0, request_id: randomUUID(),
    voice_session_id: 'voice', dsh_session_id: 'dsh', epoch: 1, ...extra })
  async function call(path, body = envelope()) {
    const request = { method: 'POST', url: `/bridge/${path}`, headers: { authorization: `Bearer ${TOKEN}`, 'content-type': 'application/json' },
      socket: { remoteAddress: '127.0.0.1' }, async *[Symbol.asyncIterator]() { yield Buffer.from(JSON.stringify(body)) } }
    const response = { statusCode: 200, setHeader() {}, end(value) { this.body = JSON.parse(value) } }
    await route.handler(request, response)
    return response
  }
  async function approvalFixture({ mode = 'workspace-write', approvalPolicy = 'ask' } = {}) {
    assert.equal((await call('session.open')).body.result, 'accepted')
    const binding = bindings.get('dsh')
    const runs = new Map(), executed = []
    const registry = { start(spec) {
      const id = String(runs.size + 1)
      runs.set(id, spec.run({ id, updateProgress() {} }))
      return id
    } }
    let executionMode = mode
    ctx.get = name => name === 'jobs' ? registry
      : name === 'approval' ? { config: { policy: approvalPolicy }, overrideOf() {} }
        : name === 'sandboxPolicy' ? { resolve: () => ({ mode: executionMode }) } : undefined
    binding.activationId = 'test-activation'
    binding.callbacks = { signal: new AbortController().signal, async send() { return { result: 'accepted' } } }
    const jobs = new ApprovalJobs(ctx, binding)
    return {
      binding, runs, executed,
      submit: (operation, callId = operation) => jobs.submit({ agent: handle.agent, callId, signal: new AbortController().signal },
        { operation, toolName: 'test', reason: operation, async execute() { executed.push(operation); return { operation } } }),
      setMode: value => { executionMode = value },
      decide: async (row, decision) => (await call('approval.decide', envelope({
        activation_id: binding.activationId, approval_id: row.approval_id, decision,
      }))).body.result,
    }
  }
  return { bindings, retired, followups, events, archived, injected, handle, envelope, call, approvalFixture,
    createGate(value) { createGate = value }, flushGate(value) { flushGate = value }, creates: () => creates }
}

test('首次快照先于激活时，激活消息仍携带客户端执行环境且不重发历史', async () => {
  const f = fixture()
  assert.equal((await f.call('session.open')).body.result, 'accepted')
  const binding = f.bindings.get('dsh')
  binding.execution = new ExecutionContexts()
  binding.contextFrames = new Map()
  binding.execution.setLocal('core', 'D:\\core')
  const snapshot = await f.call('context.snapshot', f.envelope({ context_revision: 1, frames: [
    { revision: 1, origin: 'user', kind: 'user_input', content: { turn_id: 'turn-1', transcript: '查看客户端文件。' } },
  ] }))
  assert.equal(snapshot.body.result, 'accepted', JSON.stringify(snapshot.body))
  const snapshots = f.injected.filter(message => message.content[0].text.startsWith('VOICE AUTHORITATIVE CONTEXT'))
  assert.equal(snapshots.length, 1)
  assert.doesNotMatch(snapshots[0].content[0].text, /当前执行环境/u)
  assert.equal((await f.call('wake', f.envelope({ activation_id: 'client-task', context_revision: 1,
    execution_snapshot: { active_device_id: 'client', devices: [{ device_id: 'client', connected: true,
      connection_generation: 1, executor_generation: 1, capabilities: ['execution_v1'], workspaces: [{
        workspace_id: 'client-workspace', path: 'D:\\client', default: true, scope_id: 'client-scope', temporary_path: 'D:\\tmp',
      }] }] },
  }))).body.result, 'accepted')
  assert.equal(f.followups.length, 1)
  const activation = f.followups[0].content[0].text
  const environment = JSON.parse(activation.split('\n').find(line => line.startsWith('当前执行环境：')).slice('当前执行环境：'.length))
  assert.equal(environment.device_id, 'client')
  assert.equal(environment.cwd, 'D:\\client')
  assert.equal(environment.workspace_id, 'client-workspace')
  assert.equal(f.injected.filter(message => message.content[0].text.startsWith('VOICE AUTHORITATIVE CONTEXT')).length, 1)
})

test('并发相反审批只结算一次，超时后的同意不能执行', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const f = await fixture().approvalFixture()
  for (const [first, second] of [['allowed-once', 'rejected'], ['rejected', 'allowed-once']]) {
    const row = f.submit('race-' + first)
    await Promise.resolve()
    const results = await Promise.all([f.decide(row, first), f.decide(row, second)])
    assert.deepEqual(results, ['accepted', 'stale'])
    assert.equal(await f.decide(row, first), 'duplicate')
    assert.equal((await f.runs.get(row.job_id).done).status, first === 'allowed-once' ? 'completed' : 'failed')
  }
  const row = f.submit('expired')
  await Promise.resolve()
  t.mock.timers.tick(119_999)
  assert.ok(f.binding.pendingApprovals.has(row.approval_id))
  t.mock.timers.tick(1)
  assert.equal(await f.decide(row, 'allowed-once'), 'stale')
  assert.equal((await f.runs.get(row.job_id).done).status, 'killed')
  assert.equal(f.executed.length, 1)
  assert.ok(!f.executed.includes('expired'))
  await f.binding.actionQueue
})

test('8 笔待批和 40 笔总作业达到上限时保留已有作业及回执', async () => {
  const f = await fixture().approvalFixture()
  for (let batch = 0; batch < 5; batch++) {
    const rows = Array.from({ length: 8 }, (_, index) => f.submit(`batch-${batch}-${index}`))
    await Promise.resolve()
    assert.equal(f.binding.pendingApprovals.size, 8)
    assert.deepEqual(f.submit(`batch-${batch}-0`), rows[0])
    assert.throws(() => f.submit('over-limit'), batch < 4 ? /达到上限，请先处理已有申请/u : /累计达到上限/u)
    const decisions = await Promise.all(rows.map(row => f.decide(row, 'allowed-once')))
    assert.deepEqual(decisions, Array(8).fill('accepted'))
    const outcomes = await Promise.all(rows.map(row => f.runs.get(row.job_id).done))
    assert.ok(outcomes.every(row => row.status === 'completed'))
    assert.equal(f.binding.pendingApprovals.size, 0)
  }
  assert.equal(f.runs.size, 40)
  assert.equal(new Set(f.executed).size, 40)
  assert.throws(() => f.submit('over-limit-after-settlement'), /累计达到上限，已有作业仍可查询/u)
  assert.equal(f.submit('batch-0-0').status, 'completed')
  await f.binding.actionQueue
})

test('相同参数的新调用重新执行，原调用重试只读取原作业', async () => {
  const f = await fixture().approvalFixture()
  const first = f.submit('read-current-file', 'read-1')
  await Promise.resolve()
  assert.equal(await f.decide(first, 'allowed-once'), 'accepted')
  await f.runs.get(first.job_id).done
  const second = f.submit('read-current-file', 'read-2')
  assert.notEqual(second.job_id, first.job_id)
  assert.equal(second.status, 'waiting_approval')
  await Promise.resolve()
  assert.equal(await f.decide(second, 'allowed-once'), 'accepted')
  await f.runs.get(second.job_id).done
  assert.deepEqual(f.executed, ['read-current-file', 'read-current-file'])
  assert.equal(f.submit('read-current-file', 'read-1').job_id, first.job_id)
  assert.equal(f.submit('read-current-file', 'read-1').status, 'completed')
  assert.throws(() => f.submit('different-operation', 'read-1'), /同一工具调用编号/u)
  assert.equal(f.executed.length, 2)
  await f.binding.actionQueue
})

test('DSH 完全权限覆盖功能权限，禁止询问策略不再触发额外审批', async () => {
  const f = await fixture().approvalFixture({ mode: 'danger-full-access', approvalPolicy: 'never' })
  const a = f.submit('clipboard:A', 'set-a-1')
  assert.equal(a.status, 'running')
  await f.runs.get(a.job_id).done
  const b = f.submit('clipboard:B', 'set-b')
  await f.runs.get(b.job_id).done
  const again = f.submit('clipboard:A', 'set-a-2')
  await f.runs.get(again.job_id).done
  assert.notEqual(again.job_id, a.job_id)
  assert.deepEqual(f.executed, ['clipboard:A', 'clipboard:B', 'clipboard:A'])
  assert.equal(f.binding.pendingApprovals?.size ?? 0, 0)
  assert.equal(f.submit('clipboard:A', 'set-a-1').status, 'completed')
  assert.equal(f.executed.length, 3)
  await f.binding.actionQueue
})

test('完全权限在派发前撤回时不继续执行，受限且禁止询问时拒绝新申请', async () => {
  const f = await fixture().approvalFixture({ mode: 'danger-full-access', approvalPolicy: 'never' })
  const row = f.submit('clipboard:A')
  f.setMode('workspace-write')
  assert.equal((await f.runs.get(row.job_id).done).status, 'killed')
  assert.deepEqual(f.executed, [])
  assert.equal(f.binding.pendingApprovals?.size ?? 0, 0)
  assert.throws(() => f.submit('clipboard:B'), /当前 DSH 执行权限/u)
  await f.binding.actionQueue
})

test('已有待批申请满额不阻塞完全权限下的新操作', async () => {
  const f = await fixture().approvalFixture()
  const pending = Array.from({ length: 8 }, (_, index) => f.submit('pending-' + index))
  await Promise.resolve()
  assert.equal(f.binding.pendingApprovals.size, 8)
  f.setMode('danger-full-access')
  const direct = f.submit('full-access-operation')
  assert.equal(direct.status, 'running')
  assert.equal((await f.runs.get(direct.job_id).done).status, 'completed')
  assert.deepEqual(f.executed, ['full-access-operation'])
  assert.equal(f.binding.pendingApprovals.size, 8)
  await Promise.all(pending.map(row => f.decide(row, 'rejected')))
  await Promise.all(pending.map(row => f.runs.get(row.job_id).done))
  await f.binding.actionQueue
})

test('只读快照不累积响应，导出分页仍以同一导出编号冻结', async () => {
  const f = fixture()
  assert.equal((await f.call('session.open')).body.result, 'accepted')
  const binding = f.bindings.get('dsh'), baseline = binding.requests.size
  f.events.push({ seq: 1, type: 'user/message', data: { text: '原始归档' } })
  const exportBody = f.envelope({ export_id: 'archive', limit: 1 })
  const page = (await f.call('session.export', exportBody)).body
  f.events.push({ seq: 2, type: 'user/message', data: { text: '稍后新增' } })
  assert.deepEqual((await f.call('session.export', exportBody)).body, page)
  for (let index = 0; index < 200; index++) {
    assert.equal((await f.call('session.state')).body.result, 'accepted')
    assert.equal((await f.call('observer.snapshot', f.envelope({ trace_revision: 0 }))).body.result, 'accepted')
  }
  assert.equal(binding.requests.size, baseline)
})

test('同编号并发投递只执行一次，异正文重放仍冲突', async () => {
  const f = fixture()
  await f.call('session.open')
  const gate = deferred()
  f.flushGate(gate.promise)
  const body = f.envelope({ task_id: 'task', occurrence_id: 'occurrence', text: '任务正文' })
  const first = f.call('task.deliver', body), second = f.call('task.deliver', body)
  for (let tick = 0; tick < 12; tick++) await Promise.resolve()
  assert.equal(f.followups.length, 1)
  gate.resolve()
  assert.equal((await first).body.result, 'accepted')
  assert.equal((await second).body.result, 'duplicate')
  assert.equal((await f.call('task.deliver', { ...body, text: '不同正文' })).body.result, 'conflict')
  assert.equal(f.followups.length, 1)
})

test('同一会话并发打开不会创建两个官方执行实例', async () => {
  const f = fixture(), gate = deferred()
  f.createGate(gate.promise)
  const first = f.call('session.open')
  for (let tick = 0; tick < 16; tick++) await Promise.resolve()
  const other = await f.call('session.open')
  assert.equal(other.body.result, 'conflict')
  gate.resolve()
  assert.equal((await first).body.result, 'accepted')
  assert.equal(f.creates(), 1)
})

test('副作用已提交后持久化失败，并发与串行重试均不重复投递', async () => {
  const f = fixture()
  await f.call('session.open')
  const gate = deferred()
  f.flushGate(gate.promise)
  const body = f.envelope({ task_id: 'task', occurrence_id: 'occurrence', text: '只投递一次' })
  const first = f.call('task.deliver', body), second = f.call('task.deliver', body)
  for (let tick = 0; tick < 12; tick++) await Promise.resolve()
  assert.equal(f.followups.length, 1)
  gate.reject(new Error('持久化确认失败'))
  const responses = await Promise.all([first, second])
  assert.equal(responses[0].statusCode, 400)
  assert.deepEqual(responses[0].body, responses[1].body)
  assert.equal(f.followups.length, 1)
  assert.equal((await f.call('task.deliver', body)).statusCode, 400)
  assert.equal(f.followups.length, 1)
  f.flushGate(undefined)
  const retried = await f.call('task.deliver', body)
  assert.equal(retried.body.result, 'duplicate')
  assert.equal(retried.body.original.result, 'accepted')
  assert.equal(f.bindings.get('dsh').requests.get(body.request_id).flushPending, false)
  assert.equal(f.followups.length, 1)
})

test('退役开始即停止新工作准入，收尾失败后可重试完成', async () => {
  const f = fixture(), idle = deferred(), flush = deferred()
  await f.call('session.open')
  f.handle.agent.whenIdle = () => idle.promise
  f.flushGate(flush.promise)
  const body = f.envelope(), retiring = f.call('session.retire', body)
  for (let tick = 0; tick < 12; tick++) await Promise.resolve()
  assert.equal(f.bindings.get('dsh').state, 'retired')
  assert.equal((await f.call('wake', f.envelope({ context_revision: 0 }))).body.result, 'stale')
  assert.equal((await f.call('task.deliver', f.envelope({ task_id: 'task', occurrence_id: 'occurrence', text: '过期投递' }))).body.result, 'stale')
  assert.equal((await f.call('session.retire')).body.result, 'conflict')
  assert.equal(f.followups.length, 0)
  idle.resolve()
  flush.reject(new Error('退役落盘失败'))
  assert.equal((await retiring).statusCode, 400)
  assert.equal(f.bindings.size, 1)
  assert.equal(f.retired.size, 0)
  f.flushGate(undefined)
  assert.equal((await f.call('session.retire', body)).body.result, 'accepted')
  assert.equal(f.bindings.size, 0)
  assert.equal(f.retired.size, 1)
  assert.deepEqual(f.archived, ['dsh'], '退役确认包含原生归档，旧会话退出普通列表')
})

test('会话恢复后依据官方收件箱与历史身份去重，不重复投递或接受异正文', async () => {
  const f = fixture()
  await f.call('session.open')
  const body = f.envelope({ task_id: 'task', occurrence_id: 'occurrence', text: '已提交的任务' })
  assert.equal((await f.call('task.deliver', body)).body.result, 'accepted')
  const message = f.followups[0]
  for (const event of [
    { type: 'agent/inbox/spliced', data: { inserted: [message] } },
    { type: 'user/message', data: message },
  ]) {
    // 模拟插件重载丢失进程内回执，官方持久日志已恢复。
    f.bindings.get('dsh').requests.clear()
    f.events.splice(0, f.events.length, event)
    assert.equal((await f.call('task.deliver', body)).body.result, 'duplicate')
    assert.equal(f.followups.length, 1)
    f.bindings.get('dsh').requests.clear()
    assert.equal((await f.call('task.deliver', { ...body, text: '同编号的不同正文' })).body.result, 'conflict')
    assert.equal(f.followups.length, 1)
  }
})

test('任务身份投影只保存摘要，取消和历史整理不会抹掉已经提交的身份', () => {
  const empty = taskDeliveryProjection.init()
  const message = { id: 'occurrence', source: { kind: 'schedule' }, content: [{ type: 'text', text: '用户任务正文' }] }
  assert.equal(taskDeliveryProjection.apply(empty, { type: 'user/message', data: { ...message, source: { kind: 'user' } } }), empty)
  const stored = taskDeliveryProjection.apply(empty, { type: 'agent/inbox/spliced', data: { inserted: [message] } })
  assert.deepEqual(empty, {})
  assert.match(stored.occurrence, /^[a-f0-9]{64}$/)
  assert.ok(!JSON.stringify(stored).includes('用户任务正文'))
  for (const event of [
    { type: 'agent/inbox/spliced', data: { inserted: [], removedCount: 1, outcome: 'canceled' } },
    { type: 'user/message', data: message },
    { type: 'compaction/end', data: {} },
  ]) assert.equal(taskDeliveryProjection.apply(stored, event), stored)
  assert.ok(taskDeliveryProjection.stateSchema.safeParse(JSON.parse(JSON.stringify(stored))).success)
})

test('退役只留下身份回执，保留官方历史并拒绝旧会话活动', async () => {
  const f = fixture()
  await f.call('session.open')
  const binding = f.bindings.get('dsh')
  f.events.push({ seq: 1, type: 'user/message', data: { text: '需要保留的官方历史' } })
  binding.records.push({ trace_revision: 1, type: 'test', data: '桥接缓存' })
  await f.call('session.export', f.envelope({ export_id: 'archive' }))
  const body = f.envelope()
  assert.equal((await f.call('session.retire', body)).body.result, 'accepted')
  assert.equal(f.bindings.size, 0)
  assert.equal(f.retired.size, 1)
  assert.equal(binding.requests.size, 0)
  assert.equal(binding.records.length, 0)
  assert.equal(binding.exportSnapshot, undefined)
  assert.equal(f.handle.agent.session.snapshotEvents().length, 1)
  assert.equal((await f.call('session.retire', body)).body.result, 'duplicate')
  assert.equal((await f.call('session.retire')).body.result, 'duplicate')
  assert.equal((await f.call('session.retire', { ...body, context_revision: 99 })).body.result, 'conflict')
  assert.equal((await f.call('session.state')).body.result, 'stale')
  assert.equal((await f.call('session.export', f.envelope({ export_id: 'archive' }))).body.result, 'stale')
})


test('取消先到或在上下文队列等待时到达，旧 wake 都不能复活任务', async () => {
  const f = fixture()
  assert.equal((await f.call('session.open')).body.result, 'accepted')
  const binding = f.bindings.get('dsh')
  const oldWake = f.envelope({ activation_id: 'cancelled-wake', context_revision: 0 })
  const gate = deferred()
  binding.contextOperation = gate.promise
  const waiting = f.call('wake', oldWake)
  for (let tick = 0; tick < 16; tick++) await Promise.resolve()
  assert.equal((await f.call('session.cancel', f.envelope({ control_generation: 1 }))).body.result, 'accepted')
  gate.resolve()
  assert.equal((await waiting).body.result, 'stale')
  assert.equal((await f.call('wake', { ...oldWake, request_id: randomUUID() })).body.result, 'stale')
  assert.equal((await f.call('context.snapshot', f.envelope({ context_revision: 1, frames: [] }))).body.result, 'stale')
  assert.equal(f.followups.length, 0)
  assert.equal(binding.activationId, undefined)
  assert.equal((await f.call('session.state')).body.control_generation, 1)
})
