/** Window image（窗口参考图片）：分别保存同一帧原图与标注图，只向模型附带选定版本。 */
import { createHash } from 'node:crypto'
import type { Json } from '../shared/protocol.js'
import type { DeviceToolBinding, Rect, WindowSnapshot } from './types.js'
import type { ImageCoordinateMap } from './coordinates.js'
import { sanitizeVisible } from './sanitize.js'

const object = (value: unknown): Record<string, unknown> | undefined =>
  value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : undefined

function rectOf(value: unknown): Rect {
  const row = object(value)
  if (!row || Object.keys(row).length !== 4 || !['x', 'y', 'width', 'height'].every(key => Number.isSafeInteger(row[key]))
    || Number(row.width) < 1 || Number(row.height) < 1) throw new Error('窗口图像映射矩形无效。')
  return { x: Number(row.x), y: Number(row.y), width: Number(row.width), height: Number(row.height) }
}

function encodedImage(row: Record<string, unknown>, limit: number): Buffer {
  if (typeof row.data_base64 !== 'string' || row.data_base64.length > Math.ceil(limit / 3) * 4
    || !Number.isSafeInteger(row.bytes) || Number(row.bytes) < 1 || Number(row.bytes) > limit
    || typeof row.sha256 !== 'string' || !['width', 'height'].every(key => Number.isSafeInteger(row[key]) && Number(row[key]) > 0)) {
    throw new Error('窗口图像内部回执无效。')
  }
  const data = Buffer.from(row.data_base64, 'base64')
  if (data.toString('base64') !== row.data_base64 || data.length !== row.bytes
    || createHash('sha256').update(data).digest('hex') !== row.sha256) throw new Error('窗口图像内容摘要或长度不匹配。')
  return data
}

export interface PreparedWindowImage {
  value: Record<string, Json> // value（只含引用与事实，不含图像编码）。
  mapping: ImageCoordinateMap | null // mapping（动作使用的固定参考图映射；入库改变原图尺寸时禁用）。
}

export async function prepareWindowImage(binding: DeviceToolBinding, value: unknown, snapshot: WindowSnapshot): Promise<PreparedWindowImage | null> {
  const row = object(value)
  if (!row) return null
  if (!binding.attachments) throw new Error('窗口图像附件服务未挂载。')
  if (row.media_type !== 'image/jpeg' || !['print_window', 'windows_graphics_capture'].includes(String(row.capture_method))
    || Number(row.width) > 1600 || Number(row.height) > 1600) throw new Error('窗口图像格式或来源无效。')
  const originalData = encodedImage(row, 150 * 1024)
  const screenRect = rectOf(row.screen_rect)
  if (row.source_width !== screenRect.width || row.source_height !== screenRect.height
    || screenRect.x < snapshot.rect.x || screenRect.y < snapshot.rect.y
    || screenRect.x + screenRect.width > snapshot.rect.x + snapshot.rect.width
    || screenRect.y + screenRect.height > snapshot.rect.y + snapshot.rect.height) throw new Error('窗口图片区域与观察不匹配。')
  const original = (await binding.attachments.saveImages([{ data: originalData, mediaType: 'image/jpeg', name: 'observed-window-original.jpg' }]))[0]
  if (!original) throw new Error('原图未取得有效附件。')
  const mappingAllowed = original.width === row.width && original.height === row.height
  const mappingError = mappingAllowed ? '' : '原图入库改变了参考尺寸；保留图片查看，但截图内容坐标模式不可用，请重新观察。'
  let saved = original
  let contentRect = { x: 0, y: 0, width: original.width, height: original.height }
  const annotation = object(row.annotation)
  let annotated = false
  let annotationError = sanitizeVisible(String(row.annotation_error ?? ''), 240)
  if (annotation && mappingAllowed) {
    try {
      const annotatedData = encodedImage(annotation, 1024 * 1024)
      const proposed = rectOf(annotation.content_rect)
      if (!['image/png', 'image/jpeg'].includes(String(annotation.media_type))
        || proposed.x < 0 || proposed.x > 128 || proposed.y < 0 || proposed.y > 128
        || proposed.width !== row.width || proposed.height !== row.height
        || annotation.width !== proposed.x + proposed.width || annotation.height !== proposed.y + proposed.height
        || !Number.isSafeInteger(annotation.grid_interval) || Number(annotation.grid_interval) < 20 || Number(annotation.grid_interval) > 1000) {
        throw new Error('标注图片的内容区、刻度或画布尺寸无效。')
      }
      const marked = (await binding.attachments.saveImages([{ data: annotatedData,
        mediaType: annotation.media_type as 'image/png' | 'image/jpeg', name: `observed-window-rulers.${annotation.media_type === 'image/png' ? 'png' : 'jpg'}` }]))[0]
      if (!marked || marked.width !== annotation.width || marked.height !== annotation.height) {
        throw new Error('标注图片入库改变了参考尺寸。')
      }
      saved = marked; contentRect = proposed; annotated = true
    } catch (error) {
      annotationError = `标注图片不可用，已保留同帧原图：${sanitizeVisible(error instanceof Error ? error.message : '附件入库失败', 160)}`
    }
  }
  const ref = (image: typeof saved): Json => ({ attachmentId: image.attachmentId, mediaType: image.mediaType,
    name: image.name ?? 'observed-window.jpg', width: image.width, height: image.height, bytes: image.bytes })
  return { mapping: mappingAllowed ? { attachmentId: String(saved.attachmentId), contentRect, screenRect } : null, value: {
    attachment: ref(saved), original_attachment: ref(original), image_variant: annotated ? 'annotated' : 'original',
    coordinate_space: mappingAllowed ? 'image_content' : null, reference_width: contentRect.width, reference_height: contentRect.height,
    content_rect: { ...contentRect }, screen_rect: { ...screenRect },
    grid_interval: annotated ? Number(annotation?.grid_interval) : null,
    source_width: screenRect.width, source_height: screenRect.height,
    capture_method: String(row.capture_method), captured_at: row.captured_at as Json, jpeg_quality: row.jpeg_quality as Json,
    capture_fallback_reason: sanitizeVisible(String(row.capture_fallback_reason ?? ''), 240),
    annotation_error: annotationError, mapping_error: mappingError,
    fields: { attachment: '所选目标窗口图片引用，默认标注版；整张画布含外侧标尺留白',
      original_attachment: '同一帧未标注图片引用，必要时用 device_observation_image（观察图片读取）查看',
      image_variant: 'annotated（标注版）或 original（未标注版）', coordinate_space: '动作使用 image_content（参考内容坐标）',
      reference_width: '参考内容区宽度；有效横坐标为 0 至宽度减一', reference_height: '参考内容区高度；有效纵坐标为 0 至高度减一',
      content_rect: '原截图在参考画布中的位置及尺寸；新增留白不属于内容区', grid_interval: '参考内容坐标中的网格间距，单位像素',
      screen_rect: '原截图对应的物理屏幕区域，已包含裁剪偏移；由程序换算',
      source_width: '捕获区域原始物理宽度', source_height: '捕获区域原始物理高度',
      capture_method: '系统窗口图形捕获或窗口绘制回退', capture_fallback_reason: '窗口绘制回退原因',
      captured_at: '图像捕获时间', jpeg_quality: '原始 JPEG（图像编码）质量',
      annotation_error: '标注失败原因；存在时仍可使用已保留的未标注原图',
      mapping_error: '参考坐标映射不可用原因；存在时禁止使用截图内容坐标模式',
      attachmentId: '原生图片附件编号', mediaType: '图像媒体类型', name: '图片名称', bytes: '图片字节数',
      width: '附件参考画布宽度，包含留白；不承诺模型内部处理后的像素宽度', height: '附件参考画布高度，包含留白',
      coordinates: mappingAllowed ? '读取标尺数值，以原截图左上角为 (0,0)，向右和向下增加；不计入留白，不吸附网格。'
        + '使用 coordinate_space=image_content（参考内容坐标），由程序映射，勿自行计算屏幕坐标。'
        + '模型提供方可能等比缩小图片，刻度和参考宽高的单位仍保持不变。' : '该图片仅供查看，参考坐标映射不可用，请重新观察。' },
  } }
}
