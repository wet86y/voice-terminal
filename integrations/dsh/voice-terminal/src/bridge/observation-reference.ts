/** 周期观察引用只含元数据；真实ImageBlock（图片块）仅由请求适配器生成。 */
import type { ContentBlock } from '@deepseek-ai/dsh-llm'
import type { Json } from '../shared/protocol.js'
import { record } from '../shared/json-record.js'

export const OBSERVATION_MARKER = 'VOICE_SCREEN_OBSERVATION_REFERENCE\n'
export const OBSERVATION_PROVIDER = 'voice-observation-deepseek' // OBSERVATION_PROVIDER（语音专用官方附件路由）。

export function observationReference(content: Json): ContentBlock {
  return { type: 'text', text: OBSERVATION_MARKER + JSON.stringify(content) }
}

export interface ObservationAsset {
  readonly asset_id: string // asset_id（周期拼图标识）。
  readonly bytes: number // bytes（成品图片字节数）。
  readonly sha256: string // sha256（原件摘要）。
  readonly from: number // from（开始采集墙钟时间）。
  readonly to: number // to（结束采集墙钟时间）。
}
export interface ObservationReference {
  readonly cycle_id: string // cycle_id（运行周期）。
  readonly assets: readonly ObservationAsset[] // assets（已经封定的拼图）。
}

export function parseObservationReference(text: string): ObservationReference | undefined {
  if (!text.startsWith(OBSERVATION_MARKER)) return undefined
  const value = record(JSON.parse(text.slice(OBSERVATION_MARKER.length)))
  if (typeof value.cycle_id !== 'string' || !value.cycle_id || value.cycle_id.length > 128 || !Array.isArray(value.assets)) {
    throw new Error('周期观察引用无效')
  }
  const assets = value.assets.map(raw => {
    const row = record(raw)
    if (typeof row.asset_id !== 'string' || !row.asset_id || row.asset_id.length > 128
      || typeof row.bytes !== 'number' || !Number.isSafeInteger(row.bytes) || row.bytes <= 0 || row.bytes > 2 * 1024 ** 2
      || typeof row.sha256 !== 'string' || !/^[a-f0-9]{64}$/u.test(row.sha256)
      || typeof row.from !== 'number' || !Number.isFinite(row.from)
      || typeof row.to !== 'number' || !Number.isFinite(row.to) || row.from > row.to) throw new Error('周期拼图元数据无效')
    return { asset_id: row.asset_id, bytes: row.bytes, sha256: row.sha256, from: row.from, to: row.to }
  })
  return { cycle_id: value.cycle_id, assets }
}
