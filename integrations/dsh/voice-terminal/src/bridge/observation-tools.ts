/** DSH（后台代理宿主）的观察与原文查询工具，与主语音共用服务端索引。 */
import { randomUUID } from 'node:crypto'
import { defineTool } from '@deepseek-ai/dsh-tools'
import type { ToolRunContext } from '@deepseek-ai/dsh-tools'
import type { Context } from '../shared/services.js'
import type { Binding } from './contracts.js'
import type { Json } from '../shared/protocol.js'
import { bindingCallback } from './callbacks.js'
import { observationReference, OBSERVATION_PROVIDER } from './observation-reference.js'
import { record } from '../shared/json-record.js'
import { compactInteractionPage } from '../shared/voice-context-rendering.js'

export function installObservationTools(ctx: Context, binding: Binding, ensure: (exec: ToolRunContext) => string): void {
  const text = (description: string) => ({ type: 'string' as const, description, required: true as const })
  const integer = (description: string) => ({ type: 'integer' as const, description, required: true as const })
  const queries = [
    { name: 'record_observation_point', query: 'observation_point', description: '管理观察点。按时间直接选择一张已封定拼图；同名替换，移除或清空解除图片保留，文字发现保留。',
      parameters: { operation: { ...text('set、remove或clear'), enum: ['set', 'remove', 'clear'] as const }, point_key: text('稳定名称；clear时为空'),
        at: text('完整带时区采集时间；文字关注点、remove或clear时为空'), focus: text('关注目标；remove或clear时为空') } },
    { name: 'recall_observation', query: 'observation', description: '按完整带时区的时间点或时间区间回顾当前语音运行周期的画面和已完成的程序音转写。',
      parameters: { at: text('时间点；区间查询时为空字符串'), start: text('完整起始时间；时间点查询时为空字符串'),
        end: text('完整结束时间；时间点查询时为空字符串'), offset: integer('拼图分页起点，首次0'), limit: integer('本页拼图上限，1至8；字幕随对应图片交付') } },
    { name: 'read_interaction_originals', query: 'interaction', description: '读取用户和助手的交互原文短条目，保留角色、完整时间、标识和原文偏移，支持条目标识或时间区间分页。',
      parameters: { item_id: text('原文条目标识；分页时为空字符串'), start: text('完整带时区起点；不筛选时为空字符串'),
        end: text('完整带时区终点；不筛选时为空字符串'), start_seq: integer('原文起始序号，首次1'),
        start_offset: integer('起始字符偏移，首次0'), limit: integer('原文页大小，1至32') } },
  ]
  for (const query of queries) ctx.tools.register(defineTool({
    name: query.name, description: query.description, parameters: query.parameters,
    output: { schema: { type: 'object', additionalProperties: true },
      render: (_args: unknown, value: Record<string, Json>) => {
        const result = record(value.query_result)
        if (query.query === 'observation_point') {
          const points = Array.isArray(result.attention_points) ? result.attention_points.map(raw => {
            const point = record(raw), reference = record(point.reference)
            return { point_key: point.point_key, focus: point.focus, at: point.at,
              matched_from: point.matched_from, matched_to: point.matched_to,
              ...(reference.asset_id ? { asset_id: reference.asset_id } : {}) }
          }) : []
          return [{ type: 'text' as const, text: JSON.stringify({ changed: result.changed, attention_points: points }) }]
        }
        if (query.query === 'observation' && typeof result.cycle_id === 'string') {
          // 原始字幕只从请求租约快照进入本轮；历史工具块仅保留时间索引。
          const assets = Array.isArray(result.assets) ? result.assets.map(raw => {
            const row = record(raw)
            return { asset_id: String(row.asset_id ?? ''), bytes: Number(row.bytes ?? 0), sha256: String(row.sha256 ?? ''),
              from: Number(row.from ?? 0), to: Number(row.to ?? 0) }
          }) : []
          const reference = { cycle_id: result.cycle_id, assets }
          return [{ type: 'text' as const, text: JSON.stringify({ cycle_id: result.cycle_id,
            next_offset: result.next_offset ?? null, images: assets.length }) }, observationReference(reference)]
        }
        const page = query.query === 'interaction' && value.result === 'accepted' ? compactInteractionPage(result) : undefined
        return [{ type: 'text' as const, text: JSON.stringify(page ? { ...value, query_result: page } : value) }]
      } },
    async execute(args, exec: ToolRunContext) {
      const activation = ensure(exec)
      if (query.query === 'observation' && exec.agent?.model.current()?.provider !== OBSERVATION_PROVIDER) {
        throw new Error('周期图片回顾需要 DeepSeek 官方视觉路由；请切换到 DeepSeek 官方视觉模型后重试。')
      }
      const parameters: Record<string, Json> = {}
      for (const [key, value] of Object.entries(args)) {
        if (typeof value !== 'string' && typeof value !== 'number') throw new Error('历史查询字段类型无效')
        parameters[key] = value
      }
      const result = await bindingCallback(binding, '/api/internal/dsh-bridge/observation.query', {
        request_id: randomUUID(), voice_session_id: binding.voiceSessionId,
        dsh_session_id: binding.dshSessionId, epoch: binding.epoch,
        activation_id: activation, query: query.query, parameters,
      }, exec.signal)
      ensure(exec)
      return result
    },
  }))
}
