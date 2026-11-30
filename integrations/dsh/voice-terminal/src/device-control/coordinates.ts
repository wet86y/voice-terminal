/** Image coordinates（图片坐标）：只按观察保存的参考内容区映射，不使用模型提交的几何参数。 */
import type { Rect } from './types.js'

export interface ImageCoordinateMap {
  attachmentId: string // attachmentId（标注参考图片编号）。
  contentRect: Rect // contentRect（参考画布中的原截图内容区；留白不可点击）。
  screenRect: Rect // screenRect（内容区对应的物理屏幕区域，已包含捕获裁剪偏移）。
}

/** imagePointToScreen（参考内容坐标转物理屏幕坐标）：像素中心映射并向下取整，越界直接拒绝。 */
export function imagePointToScreen(mapping: ImageCoordinateMap, x: unknown, y: unknown): { x: number; y: number } {
  const { contentRect: content, screenRect: screen } = mapping
  if (typeof x !== 'number' || typeof y !== 'number' || !Number.isSafeInteger(x) || !Number.isSafeInteger(y)
    || x < 0 || y < 0 || x >= content.width || y >= content.height) {
    throw new Error('截图内容坐标必须是内容区范围内的整数；不包含外侧留白，不会夹到边缘执行。')
  }
  return { x: screen.x + Math.floor((x + 0.5) * screen.width / content.width),
    y: screen.y + Math.floor((y + 0.5) * screen.height / content.height) }
}

/** mapImageArguments（转换图片动作参数）：仅点击、移动及拖动支持图片坐标，旧屏幕坐标保持原意。 */
export function mapImageArguments(name: string, args: Record<string, unknown>, mapping?: ImageCoordinateMap | null): Record<string, unknown> {
  if (name === 'multi_action') return { ...args, steps: (args.steps as Record<string, unknown>[]).map(step => ({
    kind: step.kind, ...mapImageArguments(String(step.kind), Object.fromEntries(Object.entries(step).filter(([key]) => key !== 'kind')), mapping),
  })) }
  const { coordinate_space: space, ...rest } = args
  if (space === undefined || space === 'screen') return rest
  if (space !== 'image_content') throw new Error('coordinate_space（坐标模式）仅支持 screen（物理屏幕）或 image_content（参考截图内容区）。')
  if ((name !== 'click' && name !== 'move') || args.elementId !== undefined || args.x === undefined || args.y === undefined) {
    throw new Error('截图内容坐标模式只用于明确的坐标点击或移动，不能混用元素编号。')
  }
  if (!mapping) throw new Error('该观察没有可用的参考图片映射，请附带图片重新观察。')
  const point = imagePointToScreen(mapping, args.x, args.y)
  const drag = args.drag as Record<string, unknown> | undefined
  if (drag) {
    if (drag.toElementId !== undefined) throw new Error('截图拖动终点必须使用同一参考图的 toX/toY（终点横纵坐标）。')
    const end = imagePointToScreen(mapping, drag.toX, drag.toY)
    return { ...rest, ...point, drag: { toX: end.x, toY: end.y } }
  }
  return { ...rest, ...point }
}
