/** Computer view（代理视图）：短引用只在当前激活和原设备观察的有效期内解析。 */
import { randomBytes } from 'node:crypto'
import type { Json } from '../shared/protocol.js'
import type { DeviceToolBinding } from './types.js'
import type { ToolRunContext } from '@deepseek-ai/dsh-tools'

export type Row = Record<string, Json>
export function row(value: unknown): Row {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('设备回执缺少有效记录。')
  return value as Row
}
export function rows(value: unknown): Row[] {
  if (!Array.isArray(value)) throw new Error('设备回执缺少有效列表。')
  return value.map(row)
}

interface WindowPage {
  kind: 'windows'
  route: Row
  windows: Row[]
}
interface WindowView {
  kind: 'observation'
  route: Row
  window: Row
  observation: string
  elements: Row[]
}
type Page = WindowPage | WindowView

export class ComputerViews {
  private readonly entries = new Map<string, { page: Page; expires: number }>()
  private activation?: string
  private readonly prefix = randomBytes(7).toString('base64url')
  private sequence = 0

  constructor(private readonly binding: DeviceToolBinding) {}

  scope(exec: ToolRunContext): string {
    const id = this.binding.activationId
    const root = this.binding.handle?.agent?.id
    if (!id || !root || this.binding.state !== 'active' || exec.agent?.id !== root || exec.signal.aborted) {
      throw new Error('查看与操作仅供当前激活的根代理使用。')
    }
    if (id !== this.activation) {
      this.entries.clear()
      this.activation = id
    }
    return id
  }

  add(page: Page): string {
    const key = this.prefix + '-' + (++this.sequence).toString(36)
    this.entries.set(key, { page, expires: Date.now() + 30_000 })
    if (this.entries.size > 64) this.entries.delete(this.entries.keys().next().value!)
    return key
  }

  resolve(ref: string): { page: Page; index?: number; windowRef?: string } {
    const [key, suffix, extra] = ref.split('.')
    if (!key) throw new Error('目标引用无效，请重新查看这台电脑。')
    const entry = this.entries.get(key)
    if (!entry || Date.now() >= entry.expires || extra !== undefined) throw new Error('目标引用已失效，请重新查看这台电脑。')
    if (suffix === undefined && entry.page.kind === 'observation') return { page: entry.page, windowRef: key }
    const index = Number(suffix) - 1
    const items = entry.page.kind === 'windows' ? entry.page.windows : entry.page.elements
    if (!suffix || String(index + 1) !== suffix || !Number.isSafeInteger(index) || index < 0 || index >= items.length) {
      throw new Error('目标引用无效，请选择观察中列出的窗口或控件。')
    }
    return { page: entry.page, index, ...(entry.page.kind === 'observation' ? { windowRef: key } : {}) }
  }
}

/** Public task data（任务正文）：过滤设备协议元数据，保留操作所需的数据及截断标记。 */
export function taskData(value: Json): Json {
  if (Array.isArray(value)) return value.map(taskData)
  if (!value || typeof value !== 'object') return value
  const result: Row = {}
  for (const [key, child] of Object.entries(value)) {
    if (['fields', 'snapshot', 'data_base64', 'connection_generation', 'executor_generation', 'core_session_id',
      'transfer_id', 'sha256', 'treeHash', 'shotHash', 'processBefore', 'processAfter', 'windowId', 'elementId'].includes(key)) continue
    result[key] = taskData(child)
  }
  return result
}
