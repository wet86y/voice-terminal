/** Historical JSON record（历史结构化记录）：读取旧版和新版日志的可选字段。 */
export function record(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
}

/** 只为模型呈现已有列完全匹配的大页；缺列或新增字段时整页沿用原对象。 */
export function compactModelRows(items: unknown, columns: readonly string[]) {
  if (!Array.isArray(items) || items.length < 8) return
  const rows: unknown[][] = []
  for (const item of items) {
    const fields = record(item)
    if (Object.keys(fields).length !== columns.length || !columns.every(key => Object.hasOwn(fields, key))) return
    rows.push(columns.map(key => fields[key]))
  }
  return { columns, rows }
}
