/** Computer action（代理动作）：公开动作参数均指向当前观察内的控件或图片内容点。 */
import type { ValueSchemaSpec } from '@deepseek-ai/dsh-tools'
import { ComputerViews, row, type Row } from './computer-view.js'
import type { Json } from '../shared/protocol.js'

const point = { type: 'object', description: '标尺图的内容区坐标，原点在截图左上角。', additionalProperties: false, properties: {
  x: { type: 'integer', required: true, description: '横坐标。' },
  y: { type: 'integer', required: true, description: '纵坐标。' },
} } as const
const reference = { type: 'string', description: '同一观察中的控件引用。' } as const
const destination = { oneOf: [reference, point] } as const
const directions = { type: 'string', enum: ['up', 'down', 'page-up', 'page-down'], description: '上、下、上一页、下一页。' } as const
const simple = ['click', 'right_click', 'move', 'minimize', 'maximize', 'restore', 'close', 'toggle', 'invoke',
  'expand', 'collapse', 'select', 'addToSelection', 'removeFromSelection', 'scrollIntoView'] as const
const actionFields = {
  type: { type: 'string', description: '输入到目标控件的文本。' }, key: { type: 'string', description: '按键组合；target 必须使用同次 device_observe 返回的 window.ref。' },
  click: point, right_click: point, move: point, drag_to: reference, scroll: directions,
  setValue: { type: 'string', description: '设置控件文本值。' }, setRangeValue: { type: 'number', description: '设置控件数值。' },
  move_window: { ...point, description: '窗口的新屏幕位置，单位为物理像素。' },
  resize: { type: 'object', additionalProperties: false, properties: {
    width: { type: 'integer', required: true, description: '窗口宽度。' }, height: { type: 'integer', required: true, description: '窗口高度。' },
  } },
  drag: { type: 'object', additionalProperties: false, properties: {
    from: { ...point, required: true, description: '截图上的起点。' }, to: { ...point, required: true, description: '截图上的终点。' },
  } },
  batch: { type: 'array', description: '同一窗口内顺序执行的点击或输入，最多 32 步。', items: {
    type: 'object', additionalProperties: false, properties: {
      click: destination, target: reference, text: { type: 'string', description: '向目标控件输入的文本。' },
      button: { type: 'string', enum: ['left', 'right'], description: '点击的鼠标键。' },
    },
  } },
} as const
export const actionParameter = { required: true, oneOf: [
  { type: 'string', enum: simple, description: '点击、移动到控件、窗口管理或调用控件模式。' },
  { type: 'object', description: '仅选择一项，例如 {"type":"你好"} 或 {"click":{"x":120,"y":80}}。', properties: actionFields, additionalProperties: false },
] } as const satisfies ValueSchemaSpec & { required: true }

export function computerAction(views: ComputerViews, target: string, input: Json, options: Row): Row {
  const { page, index, windowRef } = views.resolve(target)
  if (page.kind !== 'observation') throw new Error('请先用 device_observe 查看窗口，再按动作要求使用返回的 window.ref 或 controls[].ref。')
  const element = index === undefined ? undefined : page.elements[index]
  if (element && !element.enabled) throw new Error('控件已禁用，请重新查看。')
  const elementArgs = element ? { elementId: element.element_id! } : {}
  const requireElement = () => {
    if (!element) throw new Error('该动作需要观察中的控件引用。')
    return { elementId: element.element_id! }
  }
  const requireWindow = () => {
    if (element) {
      const example = windowRef ? ` 按键示例：{"target":"${windowRef}","action":{"key":"ENTER"}}。` : ''
      throw new Error(`该动作需要 window.ref；请把 target 改为同次 device_observe 返回的 ${windowRef ?? 'window.ref'}。${example}`)
    }
  }
  function otherElement(ref: string): string {
    const other = views.resolve(ref)
    if (other.page.kind !== 'observation' || other.page !== page || other.index === undefined || !page.elements[other.index]?.enabled) {
      throw new Error('目标控件须属于同一观察且可用。')
    }
    return String(page.elements[other.index]!.element_id)
  }
  const fields = typeof input === 'string' ? [] : Object.entries(row(input))
  if (typeof input !== 'string' && fields.length !== 1) throw new Error('每次请选择一个动作。')
  const [name, detail] = typeof input === 'string' ? [input, undefined] as const : fields[0]!
  let operation = name
  let args: Row
  if (name === 'click' || name === 'right_click' || name === 'move') {
    if (detail !== undefined) requireWindow()
    args = detail === undefined ? requireElement() : { ...row(detail), coordinate_space: 'image_content' }
    if (name === 'right_click') { operation = 'click'; args.button = 'right' }
  } else if (name === 'drag' || name === 'drag_to') {
    operation = 'move'
    if (name === 'drag') {
      requireWindow()
      const drag = row(detail), to = row(drag.to)
      args = { ...row(drag.from), coordinate_space: 'image_content', drag: { toX: to.x!, toY: to.y! } }
    } else {
      if (typeof detail !== 'string') throw new Error('从控件拖动时请使用目标控件引用；按截图拖动使用 drag 的起点和终点。')
      args = { ...requireElement(), drag: { toElementId: otherElement(detail) } }
    }
  } else if (name === 'type') args = { ...requireElement(), text: detail! }
  else if (name === 'key') { requireWindow(); args = { keys: detail! } }
  else if (name === 'scroll') args = { ...elementArgs, direction: detail!, ...(options.amount !== undefined ? { amount: options.amount } : {}) }
  else if (['minimize', 'maximize', 'restore', 'close', 'resize', 'move_window'].includes(name)) {
    requireWindow()
    operation = 'window_control'
    args = { action: name === 'move_window' ? 'move' : name, ...(detail === undefined ? {} : row(detail)) }
  } else if (name === 'batch') {
    requireWindow()
    if (!Array.isArray(detail)) throw new Error('批量动作需要步骤列表。')
    operation = 'multi_action'
    args = { continueOnError: options.continue_on_error === true, steps: detail.map(item => {
      const step = row(item)
      if (step.click !== undefined && step.target === undefined && step.text === undefined) return { kind: 'click',
        ...(typeof step.click === 'string' ? { elementId: otherElement(step.click) } : { ...row(step.click), coordinate_space: 'image_content' }),
        ...(step.button ? { button: step.button } : {}) } as Row
      if (typeof step.target === 'string' && typeof step.text === 'string' && step.click === undefined && step.button === undefined) {
        return { kind: 'type', elementId: otherElement(step.target), text: step.text } as Row
      }
      throw new Error('每个步骤要求一个点击目标，或一个输入控件及文本。')
    }) }
  } else {
    operation = 'invoke'
    args = { ...requireElement(), pattern: name, ...(detail === undefined ? {} : { value: detail }) }
  }
  if (options.amount !== undefined && operation !== 'scroll' || options.continue_on_error !== undefined && operation !== 'multi_action') {
    throw new Error('滚动量仅限滚动，继续执行仅限批量动作。')
  }
  return { device_id: page.route.device_id!, based_on: page.observation, action: operation, arguments: args }
}
