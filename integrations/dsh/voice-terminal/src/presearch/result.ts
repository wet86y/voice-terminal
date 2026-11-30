/** Published research（发布结果）：摘要必填，额外正文可选，不在资料槽裁剪内容。 */
export function researchResult(text: string): { summary: string; body: string } {
  const match = text.trim().match(/^摘要[：:][ \t]*([\s\S]*?)(?:\r?\n正文[：:][ \t]*([\s\S]*))?$/u)
  const summary = match?.[1]?.trim()
  if (!summary) throw new Error('研究结果缺少非空摘要；最终输出须以“摘要：”开头，可另起一行提供“正文：”。')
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
