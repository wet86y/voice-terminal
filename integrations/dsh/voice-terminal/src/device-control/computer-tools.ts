import type { SubmitApprovalJob } from '../shared/approval-job.js'
import { installScreenCaptureTool } from './screenshot.js'
import { prepareDirectScreenCapture, renderImageParts } from '../shared/screen-images.js'
import type { ReadDeviceMaterials } from './types.js'
import type { DeviceToolBinding } from './types.js'
/** Computer tools（计算机操作入口）：仅在项目插件内装配模型接口，传输回执与观察校验留在执行层。 */
import { randomUUID } from 'node:crypto'
import { defineTool, type ToolDefinition, type ToolRunContext, type ParameterSchemaSpec } from '@deepseek-ai/dsh-tools'
import type { Context } from '../shared/services.js'
import type { Json } from '../shared/protocol.js'
import type { DeviceToolCallback, DeviceAttachmentCallback } from './types.js'
import { AsyncLocalStorage } from 'node:async_hooks'
import { contentBlocks, installDeviceTools, visibleWindows } from './tools.js'
import { ComputerViews, row, rows, taskData, type Row } from './computer-view.js'
import { DeviceActionError } from './executor.js'
import { actionParameter, computerAction } from './computer-action.js'

const device = { type: 'string', description: '设备列表中的编号；local 表示核心主机。' } as const
const target = { type: 'string', description: '上一次查看返回的短引用。' } as const
const resultSchema = { type: 'object', additionalProperties: true } as const
const STALE_ACTION_CODES = new Set(['EXPIRED', 'UNKNOWN_OBSERVATION', 'STALE_DEVICE',
  'STALE_IDENTITY', 'STALE_TREE', 'STALE_PIXELS'])

function explainStaleAction(error: unknown): Error | undefined {
  if (!(error instanceof DeviceActionError) || !STALE_ACTION_CODES.has(error.code)) return undefined
  return new Error(`设备观察复核失败（${error.code}）：${error.message} 原观察已失效，请重新观察后再操作。`, { cause: error })
}

function compactWindow(value: Row, ref: string): Row {
  return { ref, title: value.title!, ...(value.executable_path ? { app: String(value.executable_path).split(/[\\/]/).pop()! } : {}),
    ...(value.foreground === true ? { foreground: true } : {}), ...(value.minimized ? { minimized: true } : {}) }
}

function compactElement(value: Row, ref: string): Row {
  const patterns = Array.isArray(value.patterns) ? value.patterns : []
  const actions: string[] = []
  if (value.enabled) {
    actions.push('click')
    if (patterns.includes('value') || value.control_type === 'Edit') actions.push('type')
    if (patterns.includes('scroll')) actions.push('scroll')
    for (const name of ['toggle', 'invoke']) if (patterns.includes(name)) actions.push(name)
    if (patterns.includes('selection-item')) actions.push('select')
    if (patterns.includes('expand-collapse')) actions.push('expand', 'collapse')
  }
  if (patterns.includes('text')) actions.push('read_text')
  if (patterns.includes('grid') || patterns.includes('table')) actions.push('read_table')
  return { ref, role: value.control_type!, name: value.name!, ...(value.enabled ? {} : { disabled: true }), actions }
}

function taskSummary(task: Row): Row {
  if (task.status === 'failed') return { status: 'failed', detail: taskData(task.result ?? '操作失败') }
  if (task.operation === 'window.capture' || task.operation === 'tree' || task.operation === 'file.read') {
    return { status: task.status!, operation: task.operation }
  }
  return { status: task.status!, data: taskData(task.result ?? null) }
}

function imageResult(image: Row, original = false): Row {
  const annotated = !original && image.image_variant === 'annotated'
  return { image: { style: annotated ? '标尺图' : '原图', width: image.reference_width!, height: image.reference_height!,
    coordinates: image.coordinate_space ? '内容区左上角为 (0,0)，坐标不含外侧留白。' : '仅供查看，坐标映射不可用。',
    ...(image.annotation_error ? { notice: image.annotation_error } : {}) },
    attachment: original ? image.original_attachment! : image.attachment! }
}

export function installComputerTools(ctx: Context, binding: DeviceToolBinding, callback: DeviceToolCallback,
  receiveAttachment: DeviceAttachmentCallback, submitApproval: SubmitApprovalJob): ReadDeviceMaterials {
  const operations = new Map<string, ToolDefinition>()
  const transferring = new AsyncLocalStorage<boolean>()
  binding.rawFileTransfer = () => transferring.getStore() === true
  installDeviceTools(ctx, binding, callback, receiveAttachment, (exec, spec) => transferring.getStore()
    ? spec.execute(exec.signal, randomUUID()) : submitApproval(exec, {
    ...spec, execute: async (signal, id) => {
      try { return computerResult(spec.toolName, await spec.execute(signal, id)) }
      catch (error) {
        if (error instanceof DeviceActionError && error.code === 'OUTCOME_UNKNOWN' && error.task) {
          return { status: '待确认', ...error.task, detail: '请使用原任务查询确认结果。' }
        }
        const stale = explainStaleAction(error)
        if (stale) throw stale
        throw error
      }
    },
  }), tool => operations.set(tool.name, tool))
  const views = new ComputerViews(binding)
  const run = async (name: string, args: Row, exec: ToolRunContext) => row(await operations.get(name)!.execute(args, exec))
  binding.transferFile = (args, exec) => transferring.run(true, () => run('device_file', args, exec))

  function publish(name: string, description: string, parameters: ParameterSchemaSpec,
    execute: (args: Row, exec: ToolRunContext) => Promise<Row>) {
    parameters = {...parameters, device_id: device}
    // DSH 对每次调用冻结独立参数对象。原生图片只随该调用投影，持久回执和脚本可见值不含附件内部字段。
    const media = new WeakMap<object, Json>()
    const tool = defineTool({ name, description, parameters, output: { schema: resultSchema,
      render: (_args, value: Row) => [{ type: 'text', text: JSON.stringify(value) }] },
      async execute(args, exec) {
        const activation = views.scope(exec)
        const input = row(args)
        let callInput = input
        if (Object.keys(input).some(key => !Object.hasOwn(parameters, key))) throw new Error('工具包含未知参数。')
        if (binding.resolveExecutionDevice && !(name === 'screen_companion' && input.operation !== 'start')) {
          const reference = typeof input.target === 'string' && input.target !== 'desktop'
            ? String(views.resolve(input.target).page.route.device_id) : undefined
          const selected = binding.resolveExecutionDevice(exec, typeof input.device_id === 'string' ? input.device_id : undefined, reference)
          callInput = {...input, device_id: selected.deviceId}
        }
        try {
          const result = await execute(callInput, exec)
          if (views.scope(exec) !== activation) throw new Error('原操作所属激活已结束。')
          if (result.attachment) {
            const { attachment, ...summary } = result
            media.set(input, attachment)
            return summary
          }
          return result
        } catch (error) {
          if (error instanceof DeviceActionError && error.code === 'OUTCOME_UNKNOWN' && error.task
            && views.scope(exec) === activation) {
            return { status: '待确认', ...error.task, detail: '请使用原任务查询确认结果。' }
          }
          const stale = explainStaleAction(error)
          if (stale) throw stale
          throw error
        }
      } })
    ctx.tools.register({ ...tool, projectContent(exec, result) {
      if (!exec.arguments || typeof exec.arguments !== 'object') return undefined
      const attachment = media.get(exec.arguments)
      media.delete(exec.arguments)
      if (result.isError || !attachment) return undefined
      return [...result.content, ...contentBlocks({ presentation: 'image', attachment })]
    } })
  }

  async function overview(deviceId: Json, exec: ToolRunContext) {
    const result = await run('device_windows', { device_id: deviceId }, exec)
    const route = row(result.target), windows = rows(result.windows)
    if (route.device_id !== deviceId) throw new Error('窗口清单与所选设备不匹配。')
    windows.sort((a, b) => Number(b.foreground === true) - Number(a.foreground === true))
    const shown = windows.slice(0, 12)
    const group = views.add({ kind: 'windows', route, windows: shown })
    return { device_id: deviceId, windows: shown.map((win, i) => compactWindow(win, group + '.' + (i + 1))),
      ...(shown.length < windows.length ? { more: '完整窗口清单可用 research_cards 读取设备的 windows 分项。' } : {}) }
  }

  async function companion(operation: string, activation: string, exec: ToolRunContext, route?: Row, window?: Row, selection: Row = {}) {
    if (views.scope(exec) !== activation) throw new Error('原窗口观察所属激活已结束。')
    const result = await callback('/api/internal/dsh-bridge/observation.control', {
      request_id: randomUUID(), voice_session_id: binding.voiceSessionId, dsh_session_id: binding.dshSessionId,
      epoch: binding.epoch, context_revision: binding.revision, activation_id: activation, operation, ...selection,
      ...(route && window ? { route, window: { window_id: window.window_id!, process_id: window.process_id!,
        class_name: window.class_name! } } : operation === 'start' ? { target: 'desktop' } : {}),
    }, exec.signal)
    return row(result.companion)
  }

  function selectedWindow(ref: Json) {
    const { page, index } = views.resolve(String(ref))
    if (page.kind === 'observation' && index !== undefined) throw new Error('查看窗口时请使用窗口引用。')
    return { route: page.route, win: page.kind === 'windows' ? page.windows[index!]! : page.window }
  }

  installScreenCaptureTool(ctx, binding, (ref, exec) => {
    views.scope(exec)
    return selectedWindow(ref)
  }, receiveAttachment)

  publish('screen_companion', '在当前交互设备开启、切换或停止一个持续观察周期。整屏保留遮挡，指定窗口直接取帧。', {
    operation: { type: 'string', required: true, enum: ['start', 'status', 'stop'], description: 'start（开启或切换）、status（状态）、stop（停止）。' },
    region: { type: 'object', description: '参考图像内容区中的矩形，单位像素。',
      properties: Object.fromEntries(Object.entries({ x: '左边界', y: '上边界', width: '宽度', height: '高度',
        reference_width: '参考原图宽度', reference_height: '参考原图高度' }).map(([key, description]) =>
          [key, { type: 'integer', description, required: true }])), additionalProperties: false },
    monitor_id: { type: 'string', description: '整屏截图返回的显示器标识；省略时在开始时绑定焦点屏。' },
    target: { type: 'string', description: '开启时必填：desktop（焦点显示器整屏）或执行层的窗口短引用。' },
  }, async (args, exec) => {
    const activation = views.scope(exec)
    if (args.operation === 'status' || args.operation === 'stop') {
      if (Object.keys(args).length !== 1) throw new Error('状态和停止只使用当前观察周期。')
      return { companion: await companion(args.operation, activation, exec) }
    }
    if (args.operation !== 'start' || typeof args.target !== 'string') throw new Error('开启持续观察须选择整屏或窗口。')
    const selection = { ...(args.device_id === undefined ? {} : { device_id: args.device_id }), ...(args.region === undefined ? {} : { region: args.region }),
      ...(args.monitor_id === undefined ? {} : { monitor_id: args.monitor_id }) }
    if (args.target === 'desktop') return { companion: await companion('start', activation, exec, undefined, undefined, selection) }
    if (args.monitor_id !== undefined) throw new Error('显示器标识仅用于整屏观察')
    const { route, win } = selectedWindow(args.target)
    // 已有执行层清单/观察绑定设备代次。原生窗口会话建立即复核句柄、进程和窗口类。
    return { companion: await companion('start', activation, exec, route, win, selection) }
  })

  publish('device_observe', '只给设备即可快速看窗口；给 window.ref 可读控件，默认同步展示该窗口的标尺图。', {
    device_id: device, target: { ...target, description: '接受设备窗口资料或上次观察返回的 window.ref；不能传 controls[].ref。' },
    image: { type: 'boolean', description: '默认同时展示同次观察的窗口标尺图。' },
  }, async (args, exec) => {
    if (args.target === undefined) {
      if (typeof args.device_id !== 'string' || args.image !== undefined) throw new Error('查看概况需指定设备；查看图片请使用窗口引用。')
      return overview(args.device_id, exec)
    }
    const { route, win } = selectedWindow(args.target)
    if (args.device_id !== undefined && args.device_id !== route.device_id) throw new Error('引用不属于指定设备。')
    const result = await run('device_observe', { device_id: route.device_id!, window_id: win.window_id!,
      connection_generation: route.connection_generation!, executor_generation: route.executor_generation! }, exec)
    const snapshot = row(result.snapshot)
    if (['window_id', 'process_id', 'class_name'].some(key => win[key] !== snapshot[key])) {
      throw new Error('窗口句柄、进程或窗口类别已变化，请重新查看设备概况。')
    }
    const elements = result.structure_status === 'available' ? rows(result.elements) : []
    const image = result.window_image ? row(result.window_image) : null
    if (!elements.length && !image) throw new Error('目标窗口没有可读控件或可用图片。' + String(result.image_error || '请重新查看。'))
    const observedRoute = { device_id: result.device_id!, connection_generation: result.connection_generation!,
      executor_generation: result.executor_generation! }
    const view = views.add({ kind: 'observation', route: observedRoute, window: snapshot, observation: String(result.observation_id), elements })
    const summary: Row = { device_id: route.device_id!, window: compactWindow(snapshot, view) }
    if (elements.length) summary.controls = elements.map((el, i) => compactElement(el, view + '.' + (i + 1)))
    if (image && (args.image !== false || !elements.length)) Object.assign(summary, imageResult(image))
    else if (args.image !== false && result.image_error) summary.image_error = result.image_error
    if (!elements.length && result.structure_error) summary.structure_error = result.structure_error
    return summary
  })

  publish('device_observation_image', '读取同一次观察保留的窗口图片。默认标尺图，可选择同帧原图。', {
    target: { ...target, required: true, description: '已观察窗口的 window.ref，不接受 controls[].ref。' },
    original: { type: 'boolean', description: '查看未标注的同帧原图。' },
  }, async (args, exec) => {
    const { page, index } = views.resolve(String(args.target))
    if (page.kind !== 'observation' || index !== undefined) throw new Error('请使用已观察窗口的引用。')
    const pic = await run('device_observation_image', { device_id: page.route.device_id!, based_on: page.observation,
      variant: args.original ? 'original' : 'annotated' }, exec)
    return { target: args.target!, ...imageResult(row(pic.window_image), args.original === true) }
  })

  publish('device_control', '操作观察中的目标。控件动作使用 controls[].ref；按键和窗口管理使用同次 device_observe 返回的 window.ref。示例：{"target":"<window.ref>","action":{"key":"ENTER"}}。', {
    target: { ...target, required: true, description: '控件动作使用 controls[].ref；key 和窗口管理动作使用 window.ref。' }, action: actionParameter,
    amount: { type: 'integer', description: '滚动量：1～100；可省略，默认 3。' },
    continue_on_error: { type: 'boolean', description: '仅批量动作使用，默认遇错停止。' },
  }, async (args, exec) => {
    const input = computerAction(views, String(args.target), args.action!, args)
    const result = await run('device_control', input, exec)
    if (typeof result.job_id === 'string') return result
    return computerResult('device_control', result, input)
  })

  for (const name of ['device_read_text', 'device_read_table']) {
    const table = name === 'device_read_table'
    publish(name, table ? '读取目标控件的表头与单元格。' : '读取目标控件的正文与选区。', {
      target: { ...target, required: true, description: 'device_observe 返回的 controls[].ref。' },
      limit: { type: 'integer', description: table ? '单元格上限：1～2000；可省略，默认 500。' : '正文及选中文本字符上限：1～20000；可省略，默认 20000。' },
    }, async (args, exec) => {
      const { page, index } = views.resolve(String(args.target))
      if (page.kind !== 'observation' || index === undefined) throw new Error('请使用观察中的控件引用。')
      const value = await run(name, { device_id: page.route.device_id!, based_on: page.observation, element_id: page.elements[index]!.element_id!,
        ...(args.limit === undefined ? {} : { [table ? 'max_cells' : 'max_length']: args.limit }) }, exec)
      return taskSummary(row(value.task))
    })
  }

  publish('device_clipboard', '替换指定设备的文本剪贴板。读取剪贴板资料使用 research_cards。', {
    device_id: { ...device, required: true }, action: { type: 'string', enum: ['set'], required: true },
    text: { type: 'string', required: true, description: '替换正文，最多 20000 字符。' },
  }, async (args, exec) => {
    if (args.action !== 'set') throw new Error('剪贴板读取使用 research_cards。')
    return computerResult('device_clipboard', await run('device_clipboard', args, exec), args)
  })
  publish('device_process', '按进程编号终止进程。通过设备资料读取进程清单。', {
    device_id: { ...device, required: true }, action: { type: 'string', enum: ['kill'], required: true },
    pid: { type: 'integer', required: true, description: '要终止的进程编号。' },
    force: { type: 'boolean', description: '强制终止，默认关闭。' },
  }, async (args, exec) => {
    if (args.action !== 'kill') throw new Error('进程清单使用 research_cards。')
    return computerResult('device_process', await run('device_process', args, exec), args)
  })

  for (const tool of operations.values()) {
    if (tool.name === 'device_terminal') continue // 保留历史回执；新模型入口退役。
    if (['device_list', 'device_displays', 'device_cursor', 'device_clipboard', 'device_process', 'device_windows', 'device_observe', 'device_observation_image', 'device_control', 'device_read_text', 'device_read_table', 'device_apps'].includes(tool.name)) continue
    // 文件图片及文件流使用宿主原生附件呈现，其规范引用也是后续写入所需输入。
    ctx.tools.register({ ...tool, async execute(args, exec) {
      const value = row(await tool.execute(args, exec))
      return computerResult(tool.name, value, row(args))
    } })
  }
  return async (args, exec) => {
    const activation = views.scope(exec)
    const payload = { request_id: randomUUID(), voice_session_id: binding.voiceSessionId,
      dsh_session_id: binding.dshSessionId, epoch: binding.epoch, context_revision: binding.revision,
      activation_id: activation, input: args }
    const path = '/api/internal/dsh-bridge/device.materials'
    if (args.section === 'cursor' && args.action === 'read') {
      const model = exec.agent?.options
      if (model?.provider && model.model) {
        const info = await ctx.llm.resolveModelInfo(model.provider, model.model, exec.signal)
        if (info.inputModalities && !info.inputModalities.includes('image')) throw new Error('当前模型不支持光标图。')
      }
      const result = await receiveAttachment(path, payload, async (body, signal) => {
        const manifest = row(await body.readManifest())
        const value = row(manifest.material)
        if (value.status !== 'ready') { await body.expectEnd(); return { value } }
        const { frame } = await prepareDirectScreenCapture(binding, body, signal, 'cursor', manifest)
        return { value, content: renderImageParts(binding, row(row(frame).content).parts as Json[]) }
      }, exec.signal)
      if (views.scope(exec) !== activation) throw new Error('资料读取所属激活已结束。')
      return result
    }
    const value = row(await callback(path, payload, exec.signal))
    if (views.scope(exec) !== activation) throw new Error('资料读取所属激活已结束。')
    if (value.status === 'ready' && ['windows', 'apps', 'overview'].includes(String(args.section ?? 'overview'))) {
      const apps = args.section === 'apps' ? rows(value.items) : []
      const windows = args.section === 'apps' ? apps.flatMap(app => visibleWindows(app.windows))
        : args.section === 'windows' ? visibleWindows(value.items) : value.foreground ? visibleWindows([value.foreground]) : []
      const route = { device_id: value.id!, connection_generation: value.connection_generation!, executor_generation: value.executor_generation! }
      const group = views.add({ kind: 'windows', route, windows })
      const compact = windows.map((w, i) => compactWindow(w, group + '.' + (i + 1)))
      if (args.section === 'windows') value.items = compact
      else if (args.section === 'apps') {
        let index = 0
        value.items = apps.map(app => ({ name: app.name!, windows: rows(app.windows).map(() => compact[index++]!) }))
      } else value.foreground = compact[0] ?? null
      delete value.connection_generation
      delete value.executor_generation
    }
    return { value }
  }
}

export function computerResult(name: string, value: Row, args: Row = {}): Row {
  if (typeof value.job_id === 'string') return value
  if (name === 'device_control' && value.outcome) {
    const task = row(value.outcome)
    const common = { device_id: value.device_id!, task_id: value.request_id! }
    if (task.status === 'failed') return { ...common, ...taskSummary(task) }
    if (!['succeeded', 'completed'].includes(String(task.status))) return { ...common, status: '待确认' }
    const data = row(task.result ?? {})
    if (data.textMatches === true) return { ...common, status: '已确认', detail: '控件读回文本与输入一致。' }
    if (data.textMatches === false) return { ...common, status: '尚未确认',
      detail: '动作后的即时控件读回与输入暂不一致；当前尚不能确认输入是否已生效，可用 device_read_text 再次读取核实。' }
    if (data.completed_steps) return { ...common, ...taskSummary(task) }
    return { ...common, status: '已执行', detail: '执行器已返回，界面效果待观察。' }
  }
      if (name === 'device_list') return { devices: rows(value.devices).map(item => ({
        device_id: item.device_id!, name: item.name ?? item.device_id!, connected: item.connected === true,
        capabilities: item.capabilities ?? [], ...(item.interaction_active ? { active: true } : {}) })) }
      if (name === 'device_file' && value.presentation) {
        if (value.presentation === 'text') return { presentation: 'text', text: value.text!, path: value.path! }
        return { presentation: value.presentation, path: value.path!, attachment: value.attachment! }
      }
      if (name === 'device_task_query' && !value.task) return { status: '未找到原任务' }
      if (value.task) return { device_id: value.device_id ?? args.device_id!, task_id: value.request_id ?? args.task_id!,
        ...(value.terminal_id ? { terminal_id: value.terminal_id } : {}), ...taskSummary(row(value.task)) }
      return row(taskData(value))
}
