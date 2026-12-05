import { record } from './json-record.js'
import { digest, type Json } from './protocol.js'
import type { Agent } from '@deepseek-ai/dsh-agent'
import type { Context } from './services.js'

export interface VoiceContextMarker {
  epoch: number
  voice_session_id: string
  frames: Record<string, string>
}

/** 读取根代理已注册的持久身份投影，不扫描压缩后的模型表面。 */
export function voiceContextFramesOf(ctx: Context, session: Agent['session'], scope: { voiceSessionId: string; epoch: number }): Record<string, string> {
  const state = ctx.voiceProjections.context.stateOf(session)
  return state?.[`${scope.voiceSessionId}:${scope.epoch}`] ?? {}
}

/** 根代理与监控共用事实身份、不可变修订检查及增量选择。 */
export function contextFrameKey(epoch: number, frame: Json): string {
  const value = record(frame), messageId = record(value.content).message_id
  return value.kind === 'observation' && typeof messageId === 'string'
    ? `${epoch}:observation:${messageId}` : `${epoch}:${value.revision}`
}

export function freshContextFrames(epoch: number, frames: Json[], seen: (key: string) => string | undefined,
  queued?: ReadonlySet<string>): Json[] {
  return frames.filter(frame => {
    const key = contextFrameKey(epoch, frame), hash = digest(frame), prior = seen(key)
    if (prior && prior !== hash && Number(record(frame).revision) !== 0) throw new Error('共享历史消息摘要冲突')
    return !prior || prior !== hash || queued?.has(key)
  })
}

export function contextFrameHashes(epoch: number, frames: Json[]): Record<string, string> {
  return Object.fromEntries(frames.map(frame => [contextFrameKey(epoch, frame), digest(frame)]))
}
