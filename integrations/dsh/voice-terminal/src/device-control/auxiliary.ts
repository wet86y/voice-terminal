/** Auxiliary tools（辅助工具）：公开原生观察与管理能力，截图继续使用既有入口。 */
import { defineTool } from '@deepseek-ai/dsh-tools'
import type { ToolDefinition, ToolRunContext } from '@deepseek-ai/dsh-tools'
import type { Json } from '../shared/protocol.js'

// NOTIFICATION_APP_ID（系统通知来源）：沿用固定上游的 Windows PowerShell（系统脚本环境）应用标识。
const NOTIFICATION_APP_ID = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'

/** AuxiliaryRequest（辅助请求）：设备、观察依据和原生参数均由工具严格整理。 */
export interface AuxiliaryRequest {
  deviceId: string // deviceId（明确执行设备编号）。
  operation: string // operation（固定原生操作名称）。
  arguments: Record<string, Json> // arguments（已校验的原生参数）。
  basedOn?: string // basedOn（控件读取使用的观察编号）。
  approval: boolean // approval（是否沿用一次性操作审批）。
}

/** AuxiliaryRunner（辅助执行入口）：复用根代理绑定、设备代次及任务台账。 */
export type AuxiliaryRunner = (request: AuxiliaryRequest, toolName: string, exec: ToolRunContext) => Promise<Record<string, Json>>

function args(value: unknown, allowed: string[], required: string[] = []): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('辅助工具参数必须是对象。')
  const row = value as Record<string, unknown>
  if (Object.keys(row).some(key => !['device_id', ...allowed].includes(key))
    || ['device_id', ...required].some(key => !(key in row))) throw new Error('辅助工具字段缺失或包含未知字段。')
  text(row.device_id, 'device_id（设备编号）', 128)
  if (row.device_id !== String(row.device_id).trim()) throw new Error('设备编号不能包含首尾空白。')
  return row
}

function text(value: unknown, label: string, maximum: number, allowEmpty = false): string {
  if (typeof value !== 'string' || (!allowEmpty && !value) || value.length > maximum || value.includes('\0')) {
    throw new Error(`${label}必须是${allowEmpty ? '最多' : '非空且最多'} ${maximum} 字符的文本，不能包含空字符。`)
  }
  return value
}

function integer(value: unknown, label: string, maximum: number, minimum = 1): number {
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < minimum || value > maximum) throw new Error(`${label}超出允许范围。`)
  return value
}

/** installAuxiliaryTools（注册辅助工具）：只读查询直接执行；写入和管理遵循宿主 DSH 权限策略。 */
export function installAuxiliaryTools(register: (tool: ToolDefinition) => void, run: AuxiliaryRunner): void {
  const device = { type: 'string' as const, description: 'device_id（设备编号）：明确选择执行设备；local（本机）指核心主机。', required: true as const }
  const output = { schema: { type: 'object' as const, additionalProperties: true as const },
    render: (_args: unknown, value: Record<string, Json>) => [{ type: 'text' as const, text: JSON.stringify(value) }] }

  for (const item of [
    { name: 'device_apps', operation: 'apps', description: '按应用枚举指定设备当前具有可见窗口的程序及其窗口，不启动应用。' },
    { name: 'device_displays', operation: 'displays', description: '列出指定设备显示器的编号、屏幕坐标矩形和主显示器标记。' },
    { name: 'device_cursor', operation: 'cursorPosition', description: '读取指定设备真实鼠标光标的屏幕坐标；不移动光标。' },
  ]) {
    register(defineTool({ name: item.name, description: item.description, parameters: { device_id: device,
      ...(item.operation === 'apps' ? {
        offset: { type: 'integer' as const, description: 'offset（起始条目）：默认 0，继续读取使用 nextOffset（下一条目）。' },
        limit: { type: 'integer' as const, description: 'limit（条目上限）：1～200，默认 100；列表变化时分页可能变化。' },
      } : {}) }, output,
      async execute(value, exec: ToolRunContext) {
        const row = args(value, item.operation === 'apps' ? ['offset', 'limit'] : [])
        const input: Record<string, Json> = {}
        if (item.operation === 'apps') {
          input.offset = integer((row.offset as number ?? 0) + 1, 'offset（起始条目）', 2147483647) - 1
          input.limit = integer(row.limit ?? 100, 'limit（条目上限）', 200)
        }
        return run({ deviceId: row.device_id as string, operation: item.operation, arguments: input, approval: false }, item.name, exec)
      } }))
  }

  for (const table of [false, true]) {
    const name = table ? 'device_read_table' : 'device_read_text'
    register(defineTool({ name,
      description: table ? '读取已观察控件的表格行列、表头和有界单元格；要求控件支持界面自动化表格读取。'
        : '读取已观察控件的文档正文及选中文本；要求控件支持界面自动化文本读取，超出上限明确截断。',
      parameters: { device_id: device,
        based_on: { type: 'string', description: 'based_on（观察编号）：来自 device_observe（界面观察），固定设备和窗口。', required: true },
        element_id: { type: 'string', description: 'element_id（控件编号）：来自该观察的界面控件树。', required: true },
        ...(table ? { max_cells: { type: 'integer' as const, description: 'max_cells（最大单元格数）：1～2000，默认 500。' } }
          : { max_length: { type: 'integer' as const, description: 'max_length（正文及选中文本字符上限）：1～20000，默认 20000。' } }),
      }, output,
      async execute(value, exec: ToolRunContext) {
        const limit = table ? 'max_cells' : 'max_length'
        const row = args(value, ['based_on', 'element_id', limit], ['based_on', 'element_id'])
        const basedOn = text(row.based_on, 'based_on（观察编号）', 128)
        const elementId = text(row.element_id, 'element_id（控件编号）', 1024)
        const maximum = integer(row[limit] ?? (table ? 500 : 20000), `${limit}（读取上限）`, table ? 2000 : 20000)
        return run({ deviceId: row.device_id as string, basedOn, operation: table ? 'readTable' : 'readText',
          arguments: { elementId, [table ? 'maxCells' : 'maxLength']: maximum }, approval: false }, name, exec)
      },
    }))
  }

  register(defineTool({ name: 'device_clipboard', description: '读取或替换明确设备的文本剪贴板；读取直接执行。替换在 DSH danger-full-access（危险全权限）模式下直接执行，其他权限模式需本次审批；不会自动粘贴。',
    parameters: { device_id: device,
      action: { type: 'string', enum: ['get', 'set'], description: 'action（操作）：get（读取）或 set（替换）。', required: true },
      text: { type: 'string', description: 'text（替换正文）：仅 set（替换）使用，最多 20000 字符，可为空；读取超出上限会标记截断。' },
    }, output,
    async execute(value, exec: ToolRunContext) {
      const row = args(value, ['action', 'text'], ['action'])
      if (!['get', 'set'].includes(String(row.action)) || row.action === 'get' && 'text' in row) throw new Error('剪贴板操作或字段无效。')
      const input: Record<string, Json> = { action: row.action as string }
      if (row.action === 'set') input.text = text(row.text, 'text（剪贴板正文）', 20000, true)
      return run({ deviceId: row.device_id as string, operation: 'clipboard', arguments: input, approval: row.action === 'set' }, 'device_clipboard', exec)
    },
  }))

  register(defineTool({ name: 'device_process', description: '查询指定设备进程，或按明确进程编号终止进程；查询直接执行。终止在 DSH danger-full-access（危险全权限）模式下直接执行，其他权限模式需本次审批并保留原任务回执。',
    parameters: { device_id: device,
      action: { type: 'string', enum: ['list', 'kill'], description: 'action（操作）：list（查询）或 kill（终止）。', required: true },
      pid: { type: 'integer', description: 'pid（进程编号）：kill（终止）时必填，来自进程清单。' },
      force: { type: 'boolean', description: 'force（强制终止）：仅 kill（终止）可用，默认关闭。' },
      offset: { type: 'integer', description: 'offset（起始条目）：仅 list（查询）可用，默认 0，继续使用 nextOffset（下一条目）。' },
      limit: { type: 'integer', description: 'limit（条目上限）：仅 list（查询）可用，1～200，默认 100；列表变化时分页可能变化。' },
    }, output,
    async execute(value, exec: ToolRunContext) {
      const row = args(value, ['action', 'pid', 'force', 'offset', 'limit'], ['action'])
      if (!['list', 'kill'].includes(String(row.action)) || row.action === 'list' && ('pid' in row || 'force' in row)
        || row.action === 'kill' && ('offset' in row || 'limit' in row)
        || row.force !== undefined && typeof row.force !== 'boolean') throw new Error('进程操作或字段无效。')
      const input: Record<string, Json> = { action: row.action as string }
      if (row.action === 'kill') { input.pid = integer(row.pid, 'pid（进程编号）', 2147483647); input.force = row.force === true }
      else {
        input.offset = integer((row.offset as number ?? 0) + 1, 'offset（起始条目）', 2147483647) - 1
        input.limit = integer(row.limit ?? 100, 'limit（条目上限）', 200)
      }
      return run({ deviceId: row.device_id as string, operation: 'process', arguments: input, approval: row.action === 'kill' }, 'device_process', exec)
    },
  }))

  register(defineTool({ name: 'device_audio',
    description: '调整指定电脑的扬声器音量、静音，或打开 Windows 声音设置选择默认输出。设备和当前音量从 research_cards 的 audio_outputs 分项读取。写操作沿用 DSH 执行审批。',
    parameters: { device_id: device,
      action: { type: 'string', required: true, enum: ['set_volume', 'adjust_volume', 'set_mute', 'open_sound_settings'],
        description: '设置音量、相对调节、设置静音，或打开系统播放面板。用窗口观察和控制选中扬声器并点击“设为默认值”，再读 audio_outputs 确认 console 默认端点。' },
      endpoint_id: { type: 'string', description: '音量或静音的目标端点编号，来自本机或目标电脑的 audio_outputs。省略表示操作执行时的默认播放端点。' },
      percent: { type: 'integer', description: 'set_volume 使用，目标音量 0～100。' },
      delta_percent: { type: 'integer', description: 'adjust_volume 使用，增减 -100～100 个百分点，结果限制在 0～100。' },
      muted: { type: 'boolean', description: 'set_mute 使用，true 为静音，false 为解除静音。' },
    }, output,
    async execute(value, exec: ToolRunContext) {
      const input: Record<string, Json> = { action: value.action }
      switch (value.action) {
        case 'set_volume':
          args(value, ['action', 'endpoint_id', 'percent'], ['action', 'percent'])
          input.percent = integer(value.percent, '目标音量', 100, 0)
          break
        case 'adjust_volume':
          args(value, ['action', 'endpoint_id', 'delta_percent'], ['action', 'delta_percent'])
          input.delta_percent = integer(value.delta_percent, '音量变化', 100, -100)
          break
        case 'set_mute':
          args(value, ['action', 'endpoint_id', 'muted'], ['action', 'muted'])
          if (typeof value.muted !== 'boolean') throw new Error('muted 必须是布尔值。')
          input.muted = value.muted
          break
        case 'open_sound_settings':
          args(value, ['action'], ['action'])
          break
        default: throw new Error('未知的设备音频操作。')
      }
      if (value.endpoint_id !== undefined) input.endpoint_id = text(value.endpoint_id, '播放端点编号', 1024)
      return run({ deviceId: value.device_id, operation: 'audio', arguments: input, approval: true }, 'device_audio', exec)
    },
  }))

  register(defineTool({ name: 'device_notify', description: '向指定设备提交系统通知；DSH danger-full-access（危险全权限）模式下直接执行，其他权限模式需本次审批。提交成功不代表用户已经看到或阅读。',
    parameters: { device_id: device,
      title: { type: 'string', description: 'title（通知标题）：非空，最多 120 字符。', required: true },
      message: { type: 'string', description: 'message（通知正文）：非空，最多 2000 字符。', required: true },
    }, output,
    async execute(value, exec: ToolRunContext) {
      const row = args(value, ['title', 'message'], ['title', 'message'])
      return run({ deviceId: row.device_id as string, operation: 'notify', approval: true,
        arguments: { title: text(row.title, 'title（通知标题）', 120), message: text(row.message, 'message（通知正文）', 2000),
          appId: NOTIFICATION_APP_ID } }, 'device_notify', exec)
    },
  }))
}
