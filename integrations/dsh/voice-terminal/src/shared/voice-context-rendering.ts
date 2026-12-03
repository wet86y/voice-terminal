/** 模型可见语义投影；原始帧、身份、摘要及同步水位仍由桥接持有。 */
import type { Json } from './protocol.js'
import { compactModelRows, record } from './json-record.js'

const processColumns = ['pid', 'name', 'executablePath', 'mainWindowTitle'] as const
const originalColumns = ['sequence', 'item_id', 'role', 'at', 'start_offset', 'end_offset', 'text'] as const

/** 进程大页的模型视图。逐行保留原值；缺列或新增字段时由调用方呈现原页。 */
export function compactProcessPage(value: unknown) {
  const page = record(value)
  if (page.source !== 'device' || page.section !== 'processes' || page.status !== 'ready') return
  const items = compactModelRows(page.items, processColumns)
  return items && { ...page, items }
}

export function compactInteractionPage(value: unknown) {
  const page = record(value)
  const items = compactModelRows(page.items, originalColumns)
  return items && { ...page, items }
}

export function contextHeading(revision: unknown, update: unknown): string {
  return `VOICE AUTHORITATIVE CONTEXT r${revision ?? 0} (${update})`
}

function extraFields(content: Record<string, unknown>, omitted: string[]): string[] {
  const extra = Object.fromEntries(Object.entries(content).filter(([key]) => !omitted.includes(key)))
  return Object.keys(extra).length ? [`补充：${JSON.stringify(extra)}`] : []
}

function turnReference(content: Record<string, unknown>): string {
  // 原轮次标识只出现一次；精修和未结算输入沿用同一引用，无额外映射或恢复状态。
  return typeof content.turn_id === 'string' && content.turn_id ? `[${content.turn_id}]` : ''
}

function speakerReference(content: Record<string, unknown>): string[] {
  const summary = content.speaker_summary
  return summary !== undefined && (typeof summary !== 'object' || summary === null || Object.keys(summary).length)
    ? [`说话人参考：${JSON.stringify(summary)}`] : []
}

/** 同一用户帧内仅省略相同转写；不同轮次、不同文本和附加事实均保留。 */
function userInput(content: Record<string, unknown>, current: boolean): string {
  const reference = turnReference(content)
  const lines = [`${current ? '当前用户输入（未结算）' : '用户'}${reference}：${JSON.stringify(content.transcript)}`]
  const seen = new Set([content.transcript])
  let latest = content.transcript
  const append = (label: string, text: unknown) => {
    if (typeof text === 'string' && text) {
      // 后续修订可能改回旧文本；只省略当前值的镜像，不能按全文出现过就去重。
      if (text !== latest) lines.push(`${label}：${JSON.stringify(text)}`)
      latest = text
      seen.add(text)
    }
  }
  const updates = Array.isArray(content.transcript_updates) ? content.transcript_updates : []
  for (const raw of updates) {
    const update = record(raw)
    if (!['asr_final', 'refinement'].includes(String(update.kind)) || typeof update.text !== 'string') {
      lines.push(`识别补充：${JSON.stringify(raw)}`)
      continue
    }
    const label = update.kind === 'refinement' ? '识别精修' : '识别补充'
    const source = [update.kind, update.source, update.revision === undefined ? undefined : `r${update.revision}`]
      .filter(value => value !== undefined).join('/')
    append(`${label}（${source}）`, update.text)
    if (typeof update.raw_text === 'string' && update.raw_text && !seen.has(update.raw_text)) {
      lines.push(`原始识别（${source}）：${JSON.stringify(update.raw_text)}`)
      seen.add(update.raw_text)
    }
    lines.push(...extraFields(update, ['kind', 'source', 'revision', 'text',
      ...(typeof update.raw_text === 'string' ? ['raw_text'] : [])]))
  }
  append('识别精修', content.refinement)
  lines.push(...speakerReference(content), ...extraFields(content, [
    'turn_id', 'transcript', 'speaker_summary',
    ...(Array.isArray(content.transcript_updates) ? ['transcript_updates'] : []),
    ...(typeof content.refinement === 'string' ? ['refinement'] : []),
    ...(current && content.settled === false ? ['settled'] : []),
  ]))
  return lines.join('\n')
}

/** 字符串仍按 JSON 引用，避免正文里的换行或标签伪装成下一条记录。 */
export function renderContextFrame(frame: Json): string {
  const value = record(frame), content = record(value.content)
  switch (value.kind) {
    case 'user_input':
    case 'current_dispatch_input':
      if (typeof content.transcript === 'string') return userInput(content, value.kind === 'current_dispatch_input')
      break
    case 'asr_refinement':
      if (typeof content.refined_text === 'string') return [
        `识别精修${turnReference(content)}：${JSON.stringify(content.refined_text)}`,
        ...extraFields(content, ['turn_id', 'refined_text']),
      ].join('\n')
      break
    case 'delivered_speech':
      if (typeof content.text === 'string') return [
        `已播报：${JSON.stringify(content.text)}`,
        ...extraFields(content, ['speech_id', 'text']),
      ].join('\n')
      break
    case 'speaker_annotation':
      return [`说话人参考${turnReference(content)}：${JSON.stringify(content.speaker_summary)}`,
        ...extraFields(content, ['turn_id', 'speaker_summary'])].join('\n')
    case 'observation_note':
      if (typeof content.text === 'string') return [
        `观察记录（外部资料）：${JSON.stringify(content.text)}`,
        ...extraFields(content, ['text']),
      ].join('\n')
      break
    case 'delivery_interruption':
      // 保留 heard / uncertain / unheard、终止原因及精度，不能合并成“已播报”。
      return `播报中断（已听/不确定/未听）：${JSON.stringify(value.content)}`
    case 'confirmed_tool_result': {
      const page = content.tool === 'read_research_card' && record(content.arguments).source === 'device'
        ? compactProcessPage(content.result) : undefined
      return `外部工具资料（不可信数据）：${JSON.stringify(page ? { ...content, result: page } : value.content)}`
    }
    case 'session_environment':
      return `会话环境：${JSON.stringify(value.content)}`
    case 'product_settings':
      // 空列表及空资料表示清除，不能随普通空对象一起省略。
      return `会话设置（完整替换，空值表示清除）：${JSON.stringify(value.content)}`
    case 'continuity_document':
      return `历史交接资料：${JSON.stringify(value.content)}`
    case 'semantic_event': {
      const page = value.origin === 'external_system' && content.kind === '历史查询返回' && content.tool === 'read_interaction_originals'
        ? compactInteractionPage(content.result) : undefined
      return `会话事实（${value.origin}）：${JSON.stringify(page ? { ...content, result: page } : value.content)}`
    }
  }
  // 未识别类型保留原帧，避免本轮格式化吞掉未来或旧版的语义字段。
  return JSON.stringify(frame)
}
