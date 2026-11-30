import { ApprovalJobs } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/approval-jobs.js'
import { approvalHarness } from '../fixtures/approval-harness.mjs'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import test from 'node:test'
import { installDeviceTools } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/device-control/tools.js'

function fixture({ structure = 'available', corrupt = false, supportsImages = true, method = 'print_window',
  changed = false, resizeOnSave = false, annotation = true, failAnnotated = false } = {}) {
  const tools = new Map(), calls = [], images = []
  const agent = { id: 'root', options: { provider: 'test', model: 'test' } }
  const binding = { handle: { agent }, state: 'active', activationId: 'active', dshSessionId: 'dsh', voiceSessionId: 'voice', epoch: 1, revision: 2,
    attachments: { async saveImages(rows) {
      images.push(...rows)
      if (failAnnotated && rows.some(row => row.name.includes('rulers'))) throw new Error('独立夹具模拟标注图入库失败')
      return rows.map(row => ({ attachmentId: row.name.includes('original') ? 'original-image' : 'window-image',
        width: row.name.includes('rulers') ? 464 : 400, height: resizeOnSave ? 150 : row.name.includes('rulers') ? 340 : 300,
        mediaType: row.mediaType, name: row.name, bytes: row.data.length }))
    } } }
  const approvalJobs = approvalHarness(binding, async () => 'allowed-once', ApprovalJobs)
  const bytes = Buffer.from('isolated JPEG attachment fixture')
  const snapshot = { windowId: 10, processId: 20, executablePath: 'app.exe', title: 'App', className: 'App',
    rect: { x: 100, y: 200, width: 800, height: 600 }, foreground: true,
    treeHash: structure === 'available' ? 'tree' : '', shotHash: 'pixels', elementCount: 0 }
  const image = { data_base64: bytes.toString('base64'), bytes: bytes.length,
    sha256: corrupt ? '0'.repeat(64) : createHash('sha256').update(bytes).digest('hex'), width: 400, height: 300,
    source_width: 800, source_height: 600, screen_rect: snapshot.rect, media_type: 'image/jpeg', jpeg_quality: 90,
    captured_at: 1234, capture_method: method }
  if (annotation) {
    const marked = Buffer.from('isolated annotated image fixture')
    image.annotation = { data_base64: marked.toString('base64'), bytes: marked.length,
      sha256: createHash('sha256').update(marked).digest('hex'), media_type: 'image/png', width: 464, height: 340,
      content_rect: { x: 64, y: 40, width: 400, height: 300 }, grid_interval: 100 }
  }
  const context = { tools: { register(tool) { tools.set(tool.name, tool) } },
    llm: { async resolveModelInfo() { return { inputModalities: supportsImages ? ['text', 'image'] : ['text'] } } },
    get() { return { async request() { return 'allowed-once' } } } }
  installDeviceTools(context, binding, async (path, payload) => {
    calls.push({ path, payload })
    if (path.endsWith('/device.task.query')) return { task: { operation: 'window.capture',
      result: { snapshot, image } } }
    if (path.endsWith('/device.observe')) return { device_id: 'remote', connection_generation: 2, executor_generation: 3,
      snapshot: changed && calls.length > 1 ? { ...snapshot, rect: { ...snapshot.rect, x: 101 } } : snapshot,
      elements: [], structure_status: structure, structure_error: structure === 'available' ? '' : '控件树不可用',
      window_image: image, image_error: '' }
    assert.ok(path.endsWith('/device.action'))
    return { task: { request_id: payload.request_id, status: 'succeeded', result: {} } }
  }, async () => { throw new Error('不应访问全局截图附件') }, approvalJobs.submit)
  for (const tool of tools.values()) {
    const execute = tool.execute
    tool.execute = async (args, exec) => approvalJobs.finish(await execute(args, exec), exec)
  }
  return { tools, calls, images, bytes, exec: { agent, callId: 'call', signal: new AbortController().signal } }
}

test('窗口图片跟随结构返回为原生附件，编码不进入模型文本且保留坐标映射', async () => {
  const f = fixture()
  const tool = f.tools.get('device_observe')
  const result = await tool.execute({ device_id: 'remote', window_id: 10 }, f.exec)
  assert.equal(f.calls[0].payload.include_image, true)
  assert.deepEqual(f.images[0].data, f.bytes)
  assert.equal(JSON.stringify(result).includes(f.bytes.toString('base64')), false)
  assert.deepEqual(result.window_image.screen_rect, { x: 100, y: 200, width: 800, height: 600 })
  assert.equal(result.window_image.source_width, 800)
  const rendered = tool.output.render({}, result)
  assert.deepEqual(rendered.map(item => item.type), ['text', 'image'])
  assert.equal(rendered[1].attachment.width, 464)
  assert.equal(result.window_image.reference_width, 400)
  assert.deepEqual(result.window_image.content_rect, { x: 64, y: 40, width: 400, height: 300 })
  assert.equal(result.window_image.original_attachment.attachmentId, 'original-image')
  assert.equal(f.images.length, 2)
})

test('结构为空或失败时，坐标动作复核使用视觉窗口状态而不重试结构读取', async () => {
  for (const structure of ['empty', 'unavailable']) {
    const f = fixture({ structure })
    const observed = await f.tools.get('device_observe').execute({ device_id: 'remote', window_id: 10 }, f.exec)
    assert.equal(observed.structure_status, structure)
    assert.ok(observed.window_image)
    await f.tools.get('device_control').execute({ device_id: 'remote', based_on: observed.observation_id,
      action: 'click', arguments: { x: 150, y: 250, coordinate_space: 'image_content' } }, f.exec)
    assert.equal(f.calls[1].payload.visual_only, true)
    assert.equal(f.calls[1].payload.include_image, false)
    assert.equal(f.calls[2].payload.operation, 'click')
    assert.equal(f.calls[2].payload.arguments.request.hardware, false)
    assert.equal(f.calls[2].payload.arguments.request.x, 401)
    assert.equal(f.calls[2].payload.arguments.request.y, 701)
    assert.equal(f.calls[2].payload.arguments.focusFallback, false)
    assert.equal(f.images.length, 2)
  }
})

test('图像摘要错误时保留结构并明确报告，不展示损坏图片', async () => {
  const f = fixture({ corrupt: true })
  const result = await f.tools.get('device_observe').execute({ device_id: 'remote', window_id: 10 }, f.exec)
  assert.equal(result.structure_status, 'available')
  assert.equal(result.window_image, null)
  assert.match(result.image_error, /摘要/)
  assert.equal(f.images.length, 0)
})

test('显式关闭图片或模型不支持图像时，仅返回结构及窗口状态', async () => {
  for (const supportsImages of [true, false]) {
    const f = fixture({ supportsImages })
    const result = await f.tools.get('device_observe').execute({ device_id: 'remote', window_id: 10,
      ...(supportsImages ? { include_image: false } : {}) }, f.exec)
    assert.equal(f.calls[0].payload.include_image, false)
    assert.equal(f.images.length, 0)
    assert.equal(result.window_image, null)
    if (!supportsImages) assert.match(result.image_error, /不支持图片/)
  }
})

test('系统图形捕获来源与窗口绘制来源均通过相同附件路径返回', async () => {
  const f = fixture({ method: 'windows_graphics_capture' })
  const result = await f.tools.get('device_observe').execute({ device_id: 'remote', window_id: 10 }, f.exec)
  assert.equal(result.window_image.capture_method, 'windows_graphics_capture')
  assert.equal(f.tools.get('device_observe').output.render({}, result)[1].type, 'image')
  assert.equal(JSON.stringify(result).includes(f.bytes.toString('base64')), false)
})

test('原任务查询只返回图片元数据，不回显任何层级的图像编码', async () => {
  const f = fixture()
  const result = await f.tools.get('device_task_query').execute({ device_id: 'remote', task_id: 'capture-task' }, f.exec)
  assert.equal(JSON.stringify(result).includes('data_base64'), false)
  assert.equal(result.task.result.image.width, 400)
  assert.equal(result.task.result.image.annotation.content_rect.x, 64)
})

test('原图按同一观察读取，不重新截图，不把两张图片同时塞入模型结果', async () => {
  const f = fixture({ structure: 'unavailable' })
  const observed = await f.tools.get('device_observe').execute({ device_id: 'remote', window_id: 10 }, f.exec)
  const tool = f.tools.get('device_observation_image')
  const original = await tool.execute({ device_id: 'remote', based_on: observed.observation_id, variant: 'original' }, f.exec)
  assert.equal(original.observation_id, observed.observation_id)
  assert.equal(original.window_image.attachment.attachmentId, 'original-image')
  assert.deepEqual(original.window_image.content_rect, { x: 0, y: 0, width: 400, height: 300 })
  assert.deepEqual(tool.output.render({}, original).map(row => row.type), ['text', 'image'])
  const annotated = await tool.execute({ device_id: 'remote', based_on: observed.observation_id, variant: 'annotated' }, f.exec)
  assert.equal(annotated.window_image.attachment.attachmentId, 'window-image')
  assert.equal(f.calls.length, 1)
  await assert.rejects(tool.execute({ device_id: 'local', based_on: observed.observation_id, variant: 'original' }, f.exec), /不属于/)
})

test('越界、缺图及窗口移动均阻止图片坐标派发，旧屏幕坐标保持原值', async () => {
  const f = fixture()
  const observed = await f.tools.get('device_observe').execute({ device_id: 'remote', window_id: 10 }, f.exec)
  await assert.rejects(f.tools.get('device_control').execute({ device_id: 'remote', based_on: observed.observation_id,
    action: 'click', arguments: { x: 400, y: 10, coordinate_space: 'image_content' } }, f.exec), /范围内/)
  assert.equal(f.calls.length, 1)
  await f.tools.get('device_control').execute({ device_id: 'remote', based_on: observed.observation_id,
    action: 'click', arguments: { x: 150, y: 250 } }, f.exec)
  assert.equal(f.calls.at(-1).payload.arguments.request.x, 150)
  assert.equal(f.calls.at(-1).payload.arguments.request.y, 250)
  const changed = fixture({ changed: true })
  const old = await changed.tools.get('device_observe').execute({ device_id: 'remote', window_id: 10 }, changed.exec)
  await assert.rejects(changed.tools.get('device_control').execute({ device_id: 'remote', based_on: old.observation_id,
    action: 'click', arguments: { x: 150, y: 250, coordinate_space: 'image_content' } }, changed.exec), /no longer matches/)
  assert.equal(changed.calls.filter(call => call.path.endsWith('/device.action')).length, 0)
  const broken = fixture({ resizeOnSave: true })
  const noImage = await broken.tools.get('device_observe').execute({ device_id: 'remote', window_id: 10 }, broken.exec)
  assert.equal(noImage.window_image.image_variant, 'original')
  assert.match(noImage.window_image.mapping_error, /改变了参考尺寸/)
  await assert.rejects(broken.tools.get('device_control').execute({ device_id: 'remote', based_on: noImage.observation_id,
    action: 'click', arguments: { x: 150, y: 250, coordinate_space: 'image_content' } }, broken.exec), /没有可用/)
})

test('标注附件入库失败仍能查看同帧原图，并以原图参考尺寸映射', async () => {
  const f = fixture({ failAnnotated: true, structure: 'unavailable' })
  const observed = await f.tools.get('device_observe').execute({ device_id: 'remote', window_id: 10 }, f.exec)
  assert.equal(observed.window_image.image_variant, 'original')
  assert.match(observed.window_image.annotation_error, /标注图入库失败/)
  assert.equal(observed.window_image.attachment.attachmentId, 'original-image')
  const original = await f.tools.get('device_observation_image').execute({ device_id: 'remote', based_on: observed.observation_id,
    variant: 'original' }, f.exec)
  assert.equal(original.window_image.attachment.attachmentId, 'original-image')
  assert.equal(f.calls.length, 1)
  await f.tools.get('device_control').execute({ device_id: 'remote', based_on: observed.observation_id,
    action: 'click', arguments: { x: 150, y: 250, coordinate_space: 'image_content' } }, f.exec)
  assert.equal(f.calls.at(-1).payload.arguments.request.x, 401)
})

test('提供方缩小不改变参考刻度单位，未标注回退仍保留同帧映射', async () => {
  const f = fixture({ annotation: false })
  const observed = await f.tools.get('device_observe').execute({ device_id: 'remote', window_id: 10 }, f.exec)
  assert.equal(observed.window_image.image_variant, 'original')
  assert.equal(observed.window_image.reference_width, 400)
  assert.match(observed.window_image.fields.coordinates, /等比缩小.*单位仍保持不变/)
  assert.equal(f.images.length, 1)
})

test('读取同帧原图不延长有效期，过期图片和坐标动作均拒绝', async () => {
  const f = fixture()
  const observed = await f.tools.get('device_observe').execute({ device_id: 'remote', window_id: 10 }, f.exec)
  const originalNow = Date.now
  try {
    Date.now = () => originalNow() + 31_000
    await assert.rejects(f.tools.get('device_observation_image').execute({ device_id: 'remote', based_on: observed.observation_id,
      variant: 'original' }, f.exec), /过期/)
    await assert.rejects(f.tools.get('device_control').execute({ device_id: 'remote', based_on: observed.observation_id,
      action: 'click', arguments: { x: 150, y: 250, coordinate_space: 'image_content' } }, f.exec), /older than/)
    assert.equal(f.calls.filter(call => call.path.endsWith('/device.action')).length, 0)
  } finally { Date.now = originalNow }
})
