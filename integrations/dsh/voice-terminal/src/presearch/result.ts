import { record } from '../shared/json-record.js'

export type ResearchErrorCode = 'search_not_used' | 'search_no_sources' | 'request_failed' | 'invalid_result'

export class ResearchError extends Error {
  constructor(readonly code: ResearchErrorCode, message: string) { super(message) }
}

/** 既有来源检查失败后，复用同一响应中的操作和计数说明失败阶段。 */
export function missingResearchSources(replay: Record<string, unknown>): ResearchError {
  const operations = Array.isArray(replay.operations) ? replay.operations : []
  const counters = record(record(replay.providerUsage).server_tool_use)
  const used = operations.some(value => {
    const operation = record(value)
    return operation.type === 'server_tool_use' && ['deepseek_web_search', 'deepseek_read_url'].includes(String(operation.name))
  }) || ['web_search_requests', 'web_fetch_requests', 'tool_search', 'tool_fetch', 'tool_image_search']
    .some(key => typeof counters[key] === 'number' && counters[key] > 0)
  return used
    ? new ResearchError('search_no_sources', '本轮已报告托管搜索或链接读取调用，但未获得可核验的网页来源，未发布卡片。')
    : new ResearchError('search_not_used', '本轮响应未报告实际执行已声明的托管搜索或链接读取，未取得可核验网页来源，未发布卡片。')
}

/** Published research（发布结果）：摘要必填，额外正文可选，不在资料槽裁剪内容。 */
export function researchResult(text: string): { summary: string; body: string } {
  const match = text.trim().match(/^摘要[：:][ \t]*([\s\S]*?)(?:\r?\n正文[：:][ \t]*([\s\S]*))?$/u)
  const summary = match?.[1]?.trim()
  if (!summary) throw new ResearchError('invalid_result', '研究结果缺少非空摘要；最终输出须以“摘要：”开头，可另起一行提供“正文：”。')
  return { summary, body: match?.[2]?.trim() ?? '' }
}

export function requireSummary(summary: string): string {
  if (typeof summary !== 'string' || !summary.trim()) throw new Error('卡片需要非空摘要。')
  return summary.trim()
}

/** 旧记录没有独立摘要时保留完整旧正文，不截断、不追加付费模型调用。 */
export function legacySummary(body: string): string {
  return body.trim() || '这条历史资料没有有效正文，尚无可用结论。'
}
