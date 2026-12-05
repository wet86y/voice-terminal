import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import test from 'node:test'
import { AttachmentBody } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/shared/attachment-transport.js'
import { installDeviceTools } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/device-control/tools.js'
import { ApprovalJobs } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/approval-jobs.js'

const snapshot = { windowId: 10, processId: 20, executablePath: 'C:\\app.exe', title: 'App',
  className: 'Window', rect: { x: 0, y: 0, width: 800, height: 600 }, foreground: true,
  treeHash: 'tree-1', shotHash: 'pixels-1', elementCount: 0 }

function fixture(approvalResult = 'allowed-once', loseReceiptFor = '', refreshedSnapshot = snapshot, corruptRead = false) {
  const tools = new Map(), calls = [], approvals = [], jobs = new Map(), activities = []
  const remoteBytes = Buffer.alloc(3 * 1024 * 1024 + 7, 0x5a)
  const sourceFiles = new Map()
  let uploadedBytes = Buffer.alloc(0)
  let streamedSaves = 0
  let observations = 0
  const agent = { id: 'root' }
  const binding = { handle: { agent }, state: 'active', activationId: 'activation-1', dshSessionId: 'dsh-1',
    voiceSessionId: 'voice-1', epoch: 3, revision: 4, activationReady: Promise.resolve(), actionQueue: Promise.resolve(),
    actionSeq: 0, callbacks: { signal: new AbortController().signal, async send(_path, payload) {
      const activity = payload.activity
      activities.push(activity)
      if (activity.phase === 'started' && approvalResult !== null) {
        binding.pendingApprovals.get(activity.approval_id)?.settle(approvalResult === 'allowed-once' ? approvalResult : 'rejected')
      }
      return { result: 'accepted' }
    } } }
  const approval = { config: {}, overrideOf() {}, async request(value) { approvals.push(value); return approvalResult } }
  const registry = { start(spec) {
    const id = 'job-' + (jobs.size + 1)
    jobs.set(id, spec.run({ id, updateProgress() {} }))
    return id
  } }
  const callback = async (path, payload, signal) => {
    calls.push({ path, payload, signal })
    if (loseReceiptFor && path.endsWith(loseReceiptFor)) throw new Error('隔离测试丢失设备回执')
    if (path.endsWith('/device.list')) {
      return { result: 'accepted', devices: ['local', 'remote'].map(device_id => ({
        device_id, connected: true, connection_generation: 2, executor_generation: 5,
      })) }
    }
    if (path.endsWith('/device.observe')) {
      return { result: 'accepted', device_id: payload.device_id, connection_generation: 2,
        executor_generation: 5, snapshot: observations++ === 0 ? snapshot : refreshedSnapshot, elements: [], pixels: [] }
    }
    if (path.endsWith('/device.action')) {
      return { result: 'accepted', task: { request_id: payload.request_id, device_id: payload.device_id,
        operation: payload.operation, status: 'completed', result: { ok: true } } }
    }
    if (path.endsWith('/device.terminal')) {
      return { result: 'accepted', task: { request_id: payload.request_id, device_id: payload.device_id,
        operation: `terminal.${payload.action}`, status: 'succeeded',
        result: { terminal_id: payload.terminal_id, state: payload.action === 'create' ? 'ready' : 'completed' } } }
    }
    if (path.endsWith('/device.file')) {
      const taskResult = payload.action === 'list'
        ? { path: payload.path, entries: [{ name: 'report.bin', kind: 'file', bytes: 3 }], truncated: false }
        : payload.action === 'write'
          ? { transfer_id: 'f'.repeat(32), bytes: payload.attachment.bytes,
            sha256: String(payload.attachment.attachment_id).slice('sha256:'.length), name: payload.attachment.name,
            path: payload.path, connection_generation: 2, executor_generation: 5 }
          : payload.max_bytes > 128 * 1024
            ? { path: payload.path, name: 'large.bin', bytes: remoteBytes.length,
              sha256: createHash('sha256').update(remoteBytes).digest('hex'), transfer_id: 'e'.repeat(32),
              streamed: true, connection_generation: 2, executor_generation: 5 }
            : (() => {
          const data = Buffer.from([0, 255, 1])
          return { path: payload.path, name: 'report.bin', bytes: data.length,
            sha256: createHash('sha256').update(data).digest('hex'), data_base64: data.toString('base64') }
        })()
      return { result: 'accepted', task: { request_id: payload.request_id, device_id: payload.device_id,
        operation: `file.${payload.action}`, status: payload.action === 'write' ? 'receiving' : 'succeeded', result: taskResult } }
    }
    if (path.endsWith('/device.file.transfer')) {
      if (payload.action === 'upload_chunk') {
        if (payload.offset !== uploadedBytes.length) throw new Error('unexpected upload offset')
        uploadedBytes = Buffer.concat([uploadedBytes, Buffer.from(payload.data_base64, 'base64')])
        return { result: 'accepted', transfer: { transfer_id: payload.transfer_id, next_offset: uploadedBytes.length } }
      }
      if (payload.action === 'finish_upload') {
        if (uploadedBytes.length !== payload.expected_bytes
          || createHash('sha256').update(uploadedBytes).digest('hex') !== payload.expected_sha256) throw new Error('bad uploaded stream')
        return { result: 'accepted', task: { request_id: payload.parent_request_id, device_id: payload.device_id,
          operation: 'file.write', status: 'succeeded', result: { bytes: uploadedBytes.length, sha256: payload.expected_sha256 } } }
      }
      return { result: 'accepted', transfer: { closed: true } }
    }
    throw new Error(`unexpected tool callback: ${path}`)
  }
  const attachments = {
    imageLimits: { maxImageBytes: 1024, maxImagesPerMessage: 4, maxMessageImageBytes: 2048, maxImagePixels: 1024, maxImageDimension: 1024, mediaTypes: ['image/png'] },
    async saveImages(items) { return items.map(item => ({ attachmentId: createHash('sha256').update(item.data).digest('hex'),
      mediaType: item.mediaType, bytes: item.data.length, width: 1, height: 1, name: item.name })) },
    async saveFile(item) { return { attachmentId: createHash('sha256').update(item.data).digest('hex'), name: item.name ?? 'file.bin', bytes: item.data.length } },
    async saveFileStream(item) {
      streamedSaves += 1
      const chunks = []
      for await (const chunk of item.data) chunks.push(Buffer.from(chunk))
      const data = Buffer.concat(chunks)
      return { attachmentId: `sha256:${createHash('sha256').update(data).digest('hex')}`,
        name: item.name ?? 'file.bin', bytes: data.length }
    },
    async *readFileStream(ref) {
      const data = sourceFiles.get(ref.attachmentId)
      if (!data) throw new Error('attachment is not available')
      for (let offset = 0; offset < data.length; offset += 8192) yield new Uint8Array(data.subarray(offset, offset + 8192))
    },
  }
  binding.attachments = attachments
  const context = { tools: { register(tool) { tools.set(tool.name, tool) }, guard() {} },
    get(name) { return name === 'approval' ? approval : name === 'jobs' ? registry : undefined } }
  const receiveAttachment = async (path, payload, consume, signal) => {
    calls.push({ path, payload, signal })
    assert.equal(payload.action, 'read_stream')
    let offset = 0
    const body = new AttachmentBody(new ReadableStream({
      pull(controller) {
        const size = Math.min(113 * 1024, remoteBytes.length - offset)
        if (!size) { controller.close(); return }
        const chunk = Buffer.from(remoteBytes.subarray(offset, offset + size))
        if (corruptRead && offset === 0) chunk[0] = 0
        controller.enqueue(chunk)
        offset += size
      }
    }).getReader())
    try { return await consume(body, signal) } finally { await body.close() }
  }
  const exec = { agent, callId: 'call-1', signal: new AbortController().signal }
  let callSequence = 0
  const nextExec = () => ({ ...exec, callId: `call-${++callSequence}` })
  let lastApprovedCallId
  const approvalJobs = new ApprovalJobs(context, binding)
  approvalJobs.installResultTool(context)
  installDeviceTools(context, binding, callback, receiveAttachment, (execution, spec) => {
    approvals.push({ ...spec, agent: execution.agent, callId: execution.callId })
    return approvalJobs.submit(execution, spec)
  })
  async function waitForJob(result) {
    const job = await jobs.get(result.job_id).done
    if (job.status !== 'completed') throw new Error(job.detail)
    return (await tools.get('approval_job_result').execute({ job_id: result.job_id }, nextExec())).outcome
  }
  async function executeApproved(name, args) {
    const operationExec = nextExec()
    lastApprovedCallId = operationExec.callId
    const receipt = await tools.get(name).execute(args, operationExec)
    assert.equal(receipt.status, name === 'device_file' && args.action !== 'write' ? 'running' : 'waiting_approval')
    return waitForJob(receipt)
  }
  return { tools, calls, approvals, exec, nextExec, sourceFiles, remoteBytes, activities, binding, jobs, waitForJob, executeApproved,
    get lastApprovedCallId() { return lastApprovedCallId },
    get uploadedBytes() { return uploadedBytes },
    get streamedSaves() { return streamedSaves } }
}

test('设备动作在用户一次性审批后固定本机目标并复核窗口身份', async () => {
  const f = fixture()
  const observed = await f.tools.get('device_observe').execute({ device_id: 'local', window_id: 10,
    max_elements: 3, max_depth: 2 }, f.nextExec())
  const result = await f.executeApproved('device_control', { device_id: 'local', based_on: observed.observation_id,
    action: 'click', arguments: { x: 12, y: 15 } })
  assert.equal(result.result, 'accepted')
  assert.equal(f.approvals.length, 1)
  assert.equal(f.approvals[0].toolName, 'device_control')
  assert.equal(f.approvals[0].agent, f.exec.agent)
  assert.equal(f.approvals[0].callId, f.lastApprovedCallId)
  const observations = f.calls.filter(item => item.path.endsWith('/device.observe'))
  assert.equal(observations.length, 2)
  assert.equal(observations[1].payload.max_elements, 3)
  assert.equal(observations[1].payload.max_depth, 2)
  const action = f.calls.find(item => item.path.endsWith('/device.action'))
  assert.equal(action.payload.device_id, 'local')
  assert.equal(action.payload.operation, 'click')
  assert.equal(action.payload.arguments.request.hardware, false)
  assert.equal(action.payload.arguments.focusFallback, false)
  await assert.rejects(f.executeApproved('device_control', { device_id: 'remote', based_on: observed.observation_id,
    action: 'click', arguments: { x: 12, y: 15 } }), /不属于指定设备/)
  assert.equal(f.calls.filter(item => item.path.endsWith('/device.action')).length, 1)
})

test('未获一次性审批时不派发桌面动作', async () => {
  const f = fixture('denied')
  const observed = await f.tools.get('device_observe').execute({ device_id: 'local', window_id: 10 }, f.nextExec())
  await assert.rejects(f.executeApproved('device_control', { device_id: 'local', based_on: observed.observation_id,
    action: 'click', arguments: { x: 12, y: 15 } }), /用户已拒绝审批/)
  assert.equal(f.calls.filter(item => item.path.endsWith('/device.action')).length, 0)
  assert.equal(f.calls.filter(item => item.path.endsWith('/device.observe')).length, 1)
  assert.equal(f.approvals.length, 1)
})

test('窗口内容变化时元素动作仍派发，坐标动作需要重新观察', async () => {
  const changed = { ...snapshot, treeHash: 'tree-2', shotHash: 'pixels-2' }
  for (const [args, shouldDispatch] of [[{ elementId: 'element-1' }, true], [{ x: 12, y: 15 }, false]]) {
    const f = fixture('allowed-once', '', changed)
    const observed = await f.tools.get('device_observe').execute({ device_id: 'local', window_id: 10 }, f.nextExec())
    const click = f.executeApproved('device_control', { device_id: 'local', based_on: observed.observation_id,
      action: 'click', arguments: args })
    if (shouldDispatch) assert.equal((await click).result, 'accepted')
    else await assert.rejects(click, /tree of window/)
    assert.equal(f.calls.filter(item => item.path.endsWith('/device.action')).length, shouldDispatch ? 1 : 0)
  }
})

test('桌面动作和终端回执丢失时保留原任务编号，且各派发一次', async () => {
  const desktop = fixture('allowed-once', '/device.action')
  const observed = await desktop.tools.get('device_observe').execute({ device_id: 'local', window_id: 10 }, desktop.exec)
  await assert.rejects(desktop.executeApproved('device_control', { device_id: 'local', based_on: observed.observation_id,
    action: 'click', arguments: { x: 12, y: 15 } }), error => {
    const sent = desktop.calls.filter(item => item.path.endsWith('/device.action'))
    return sent.length === 1 && error.message.includes(sent[0].payload.request_id)
  })

  const terminal = fixture('allowed-once', '/device.terminal')
  await assert.rejects(terminal.tools.get('device_terminal').execute({ action: 'create', device_id: 'remote' }, terminal.nextExec()), error => {
    const sent = terminal.calls.filter(item => item.path.endsWith('/device.terminal'))
    return sent.length === 1 && error.message.includes(sent[0].payload.request_id)
  })
})

test('设备终端固定目标、会话编号和只读命令，并对每条命令请求一次性审批', async () => {
  const f = fixture()
  const created = await f.tools.get('device_terminal').execute({ action: 'create', device_id: 'remote' }, f.nextExec())
  assert.equal(created.result, 'accepted')
  assert.equal(created.task.result.state, 'ready')
  const pending = await f.tools.get('device_terminal').execute({ action: 'input', device_id: 'remote',
    terminal_id: created.terminal_id, command_id: 'hostname' }, f.nextExec())
  assert.equal(pending.status, 'waiting_approval')
  const run = await f.waitForJob(pending)
  assert.equal(run.task.operation, 'terminal.input')
  assert.equal(f.approvals.length, 1)
  assert.equal(f.approvals[0].toolName, 'device_terminal')
  assert.match(f.approvals[0].reason, /hostname/)
  const sent = f.calls.find(item => item.path.endsWith('/device.terminal') && item.payload.action === 'input')
  assert.equal(sent.payload.device_id, 'remote')
  assert.equal(sent.payload.command_id, 'hostname')
  assert.equal(typeof sent.payload.terminal_id, 'string')
  await assert.rejects(f.tools.get('device_terminal').execute({ action: 'input', device_id: 'remote',
    terminal_id: created.terminal_id, command_id: 'powershell' }, f.nextExec()), /command_id.*must be one of/)
  assert.equal(f.calls.filter(item => item.path.endsWith('/device.terminal')).length, 2)
})

test('拒绝终端命令时不向设备派发任务', async () => {
  const f = fixture('denied')
  const created = await f.tools.get('device_terminal').execute({ action: 'create', device_id: 'remote' }, f.nextExec())
  const pending = await f.tools.get('device_terminal').execute({ action: 'input', device_id: 'remote',
    terminal_id: created.terminal_id, command_id: 'processes' }, f.nextExec())
  await assert.rejects(f.waitForJob(pending), /用户已拒绝审批/)
  assert.equal(f.approvals.length, 1)
  assert.equal(f.calls.filter(item => item.path.endsWith('/device.terminal')).length, 1)
})

test('两笔终端申请并存，独立操作继续，重试与重复回执不重复执行', async () => {
  const f = fixture(null)
  const terminal = f.tools.get('device_terminal')
  const created = await terminal.execute({ action: 'create', device_id: 'remote' }, f.nextExec())
  const args = { action: 'input', device_id: 'remote', terminal_id: created.terminal_id, command_id: 'hostname' }
  const firstExec = f.nextExec()
  const first = await terminal.execute(args, firstExec)
  const next = await terminal.execute({ ...args, command_id: 'identity' }, f.nextExec())
  assert.equal((await terminal.execute(args, firstExec)).job_id, first.job_id)
  const status = await terminal.execute({ action: 'status', device_id: 'remote', terminal_id: created.terminal_id }, f.nextExec())
  assert.equal(status.result, 'accepted')
  await f.binding.actionQueue
  assert.equal(f.binding.pendingApprovals.size, 2)
  assert.equal(f.calls.filter(item => item.payload.action === 'input').length, 0)
  const decide = f.binding.pendingApprovals.get(first.approval_id).settle
  assert.equal(decide('allowed-once'), true)
  assert.equal(decide('allowed-once'), false)
  assert.equal((await f.waitForJob(first)).request_id, first.request_id)
  f.jobs.get(next.job_id).cancel()
  assert.equal((await f.jobs.get(next.job_id).done).status, 'killed')
  assert.equal(f.calls.filter(item => item.payload.action === 'input').length, 1)
})

test('设备文件列举和原始附件读取保持普通权限，内容进入 DSH 原生附件', async () => {
  const f = fixture()
  const listed = await f.executeApproved('device_file', { action: 'list', device_id: 'remote', path: 'C:\\data' })
  assert.equal(listed.entries.length, 1)
  assert.equal(f.approvals[0].requiresApproval, false)
  assert.equal(f.binding.pendingApprovals?.size ?? 0, 0)
  const pending = await f.tools.get('device_file').execute({ action: 'read', device_id: 'remote', path: 'C:\\data\\report.bin' }, f.nextExec())
  const read = await f.waitForJob(pending)
  assert.equal(read.presentation, 'file')
  const resultTool = f.tools.get('approval_job_result')
  const projection = await resultTool.execute({ job_id: pending.job_id }, f.nextExec())
  const content = resultTool.output.render({}, projection)
  assert.equal(content[1].type, 'file')
  assert.equal(content[1].attachment.bytes, 3)
  assert.ok(f.approvals.every(row => row.requiresApproval === false))
  assert.equal(f.binding.pendingApprovals?.size ?? 0, 0)
  const sent = f.calls.find(item => item.path.endsWith('/device.file') && item.payload.action === 'read')
  assert.equal(sent.payload.path, 'C:\\data\\report.bin')
  assert.equal(sent.payload.max_bytes, 128 * 1024)
})

test('文件读取不创建审批，即使写操作的审批策略为拒绝', async () => {
  const f = fixture('denied')
  const result = await f.executeApproved('device_file', { action: 'read', device_id: 'remote', path: 'C:\\secret.txt' })
  assert.equal(result.presentation, 'file')
  assert.ok(f.approvals.every(row => row.requiresApproval === false))
  assert.equal(f.binding.pendingApprovals?.size ?? 0, 0)
  assert.equal(f.calls.filter(item => item.path.endsWith('/device.file')).length, 1)
})

test('设备文件只发一次内容请求，以二进制流入库并校验全文件摘要', async () => {
  const f = fixture()
  const read = await f.executeApproved('device_file', { action: 'read', device_id: 'remote',
    path: 'D:\\approved\\large.bin', max_bytes: 4 * 1024 * 1024 })
  assert.equal(read.presentation, 'file')
  assert.equal(read.bytes, f.remoteBytes.length)
  assert.equal(read.sha256, createHash('sha256').update(f.remoteBytes).digest('hex'))
  assert.equal(f.streamedSaves, 1)
  const parts = f.calls.filter(item => item.path.endsWith('/device.file.transfer'))
  assert.deepEqual(parts.map(item => item.payload.action), ['read_stream'])
  assert.equal(parts[0].payload.transfer_id, 'e'.repeat(32))
})

test('设备文件流长度正常但内容改变时拒绝完成入库', async () => {
  const f = fixture('allowed-once', '', snapshot, true)
  await assert.rejects(f.executeApproved('device_file', { action: 'read', device_id: 'remote',
    path: 'D:\\approved\\large.bin', max_bytes: 4 * 1024 * 1024 }), /摘要不匹配/)
})

test('设备文件写入只接受已登记附件、一次性审批并按序传送摘要匹配的分块', async () => {
  const f = fixture()
  const bytes = Buffer.from('approved DSH attachment with binary marker\0 and more bytes')
  const attachmentId = `sha256:${createHash('sha256').update(bytes).digest('hex')}`
  f.sourceFiles.set(attachmentId, bytes)
  const result = await f.executeApproved('device_file', { action: 'write', device_id: 'remote',
    path: 'D:\\approved\\created.bin', attachment: { attachmentId, name: 'created.bin', bytes: bytes.length } })
  assert.equal(result.task.status, 'succeeded')
  assert.equal(f.uploadedBytes.equals(bytes), true)
  assert.equal(f.approvals.length, 1)
  assert.equal(f.approvals[0].toolName, 'device_file')
  assert.ok(f.approvals[0].reason.includes('D:\\approved\\created.bin'))
  assert.match(f.approvals[0].reason, /SHA-256/)
  const sent = f.calls.find(item => item.path.endsWith('/device.file') && item.payload.action === 'write')
  assert.equal(sent.payload.attachment.attachment_id, attachmentId)
  const finished = f.calls.find(item => item.path.endsWith('/device.file.transfer') && item.payload.action === 'finish_upload')
  assert.equal(finished.payload.expected_bytes, bytes.length)
  assert.equal(finished.payload.expected_sha256, attachmentId.slice('sha256:'.length))
  assert.equal(f.calls.filter(item => item.path.endsWith('/device.file.transfer') && item.payload.action === 'close').length, 1)
})

test('拒绝文件写入授权时不建立附件传输', async () => {
  const f = fixture('denied')
  const bytes = Buffer.from('denied')
  const attachmentId = `sha256:${createHash('sha256').update(bytes).digest('hex')}`
  f.sourceFiles.set(attachmentId, bytes)
  await assert.rejects(f.executeApproved('device_file', { action: 'write', device_id: 'remote',
    path: 'D:\\approved\\denied.bin', attachment: { attachmentId, name: 'denied.bin', bytes: bytes.length } }), /用户已拒绝审批/)
  assert.equal(f.calls.filter(item => item.path.endsWith('/device.file')).length, 0)
  assert.equal(f.calls.filter(item => item.path.endsWith('/device.file.transfer')).length, 0)
})
