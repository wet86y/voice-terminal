import { renderImageParts } from '../shared/screen-images.js'
/** Images（图片上下文）：程序加载并收纳附件，模型无需再次调用读图工具。 */
import { randomUUID } from 'node:crypto'
import type { ContentBlock } from '@deepseek-ai/dsh-llm'
import type { ImageMediaType } from '@deepseek-ai/dsh-attachment'
import type { Json } from '../shared/protocol.js'
import { digest } from '../shared/protocol.js'
import { record } from '../shared/json-record.js'
import { bindingAttachment, bindingCallback } from './callbacks.js'
import type { Binding } from './contracts.js'
import type { Context } from '../shared/services.js'
import { LlmError, IMAGE_OFFLOAD_REQUIRED_CODE } from '@deepseek-ai/dsh-llm'
import { observationReference, parseObservationReference, OBSERVATION_PROVIDER } from './observation-reference.js'
import { renderContextFrame } from '../shared/voice-context-rendering.js'

const hasObservation = (part: ContentBlock) => part.type === 'text' && parseObservationReference(part.text) !== undefined

/** 最终请求按实际路由检查能力，阻止模型切换后把既有图片静默降为文字占位。 */
export function installImageCapabilityGuard(ctx: Context, binding: Binding): void {
  // 根代理上下文中的图片都必须按最终模型路由核对视觉能力，覆盖截图工具的直接结果。
  const ownsImages = (messages: readonly { role: string; source: unknown; content: readonly ContentBlock[] }[]) =>
    messages.some(message => message.content.some(part => part.type === 'image' || hasObservation(part)))
  ctx.on('agent/request-error', async ({ agent, failure }, next) => {
    if (failure.code === IMAGE_OFFLOAD_REQUIRED_CODE && ownsImages(agent.session.deriveMessages())) {
      // 截止本次错误，保留原材料；整段上下文仍可走既有正常整理，不能单独卸载图片。
      console.warn('[voice-shadow-bridge] image budget exceeded; visual history retained')
      return undefined
    }
    return next()
  }, { prepend: true })
  ctx.on('llm/stream', async function* (options, next) {
    if (options.provider !== OBSERVATION_PROVIDER) {
      const references = options.messages.flatMap(message => message.role !== 'user' && message.role !== 'tool' ? []
        : message.content.flatMap(part => part.type === 'text' ? [parseObservationReference(part.text)].filter(value => value !== undefined) : []))
      if (references.length) {
        const state = await bindingCallback(binding, '/api/internal/dsh-bridge/observation.state', {
          request_id: randomUUID(), voice_session_id: binding.voiceSessionId,
          dsh_session_id: binding.dshSessionId, epoch: binding.epoch,
        }, options.signal)
        if (references.some(reference => reference.cycle_id === state.cycle_id)) {
          throw new LlmError('当前DSH路由不支持周期图片的官方附件，请选择DeepSeek官方视觉模型', 'UNSUPPORTED_CONTENT')
        }
      }
    }
    if (options.messages.some(message => message.content.some(part => part.type === 'image' && part.offloaded !== true))) {
      const info = await ctx.llm.resolveModelInfo(options.provider, options.model, options.signal)
      if (info.inputModalities !== undefined && !info.inputModalities.includes('image')) {
        throw new LlmError('当前 DSH 模型不支持图片，无法执行视觉上下文请求', 'UNSUPPORTED_CONTENT')
      }
    }
    yield* next()
  })
}

/** 全局整理回调未必处在根代理作用域，按实际会话绑定阻止图片单独卸载。 */
export function registerVoiceImageSummaryGuard(ctx: Context, bindings: Map<string, Binding>): void {
  ctx.on('compaction/summary-error', ({ session, error }, next) => {
    const binding = [...bindings.values()].find(item => item.handle?.agent.session === session)
    if (binding && error instanceof LlmError && error.code === IMAGE_OFFLOAD_REQUIRED_CODE
      && session.deriveMessages().some(message => message.content.some(part => part.type === 'image' || hasObservation(part)))) return false
    return next()
  }, { prepend: true })
}

/** frameKey（消息身份）：修订号标识观察事件，摘要只用于校验及字节去重。 */
export const frameKey = (binding: Binding, frame: Json) => {
  const value = record(frame), messageId = record(value.content).message_id
  return value.kind === 'observation' && typeof messageId === 'string'
    ? `${binding.epoch}:observation:${messageId}` : `${binding.epoch}:${value.revision}`
}
export function knownFrames(binding: Binding): Map<string, string> {
  if (binding.contextFrames) return binding.contextFrames
  const seen = binding.restoreContextFrames?.() ?? new Map<string, string>()
  for (const message of binding.handle?.agent.session?.deriveMessages?.() ?? []) {
    if (message.role !== 'user') continue
    const source = record(message.source)
    const marker = record(source.voice_context)
    if (marker.epoch !== binding.epoch) continue
    for (const [key, hash] of Object.entries(record(marker.frames))) if (typeof hash === 'string') seen.set(key, hash)
  }
  binding.contextFrames = seen
  return seen
}

export function freshFrames(binding: Binding, frames: Json[], allowPending = false): Json[] {
  const seen = knownFrames(binding)
  const queued = new Set(allowPending ? binding.pendingContext?.frames.map(f => frameKey(binding, f)) : [])
  return frames.filter(frame => {
    const key = frameKey(binding, frame), hash = digest(frame), prior = seen.get(key)
    if (prior && prior !== hash && Number(record(frame).revision) !== 0) throw new Error('共享历史消息摘要冲突')
    return !prior || prior !== hash || queued.has(key)
  })
}

export async function prepareContextImages(binding: Binding, frames: Json[]): Promise<void> {
  const epoch = binding.epoch
  for (const frame of freshFrames(binding, frames, true)) {
    const value = record(frame), content = record(value.content)
    if (value.kind !== 'observation' || !Array.isArray(content.parts)) continue
    for (const raw of content.parts) {
      const part = record(raw)
      if (part.type !== 'image') continue
      const aid = String(part.attachment_id), hash = String(part.sha256)
      binding.imageAttachments ??= new Map()
      if (binding.imageAttachments.has(aid)) {
        if (binding.imageAttachments.get(aid)!.hash !== hash) throw new Error('图片附件摘要冲突')
        continue
      }
      const sameBytes = [...binding.imageAttachments.values()].find(item => item.hash === hash)
      if (sameBytes) {
        binding.imageAttachments.set(aid, sameBytes)
        continue
      }
      const attachments = binding.attachments
      if (!attachments) throw new Error('DSH 图片附件服务未挂载')
      const size = part.bytes
      if (typeof size !== 'number' || !Number.isSafeInteger(size) || size < 1
        || size > attachments.imageLimits.maxImageBytes) throw new Error('共享图片附件长度无效')
      const ref = await bindingAttachment(binding, '/api/internal/dsh-bridge/attachment.read', {
        request_id: randomUUID(), voice_session_id: binding.voiceSessionId,
        dsh_session_id: binding.dshSessionId, epoch, attachment_id: aid,
      }, async (body, signal) => {
        const bytes = await body.readVerifiedBytes(size, hash)
        await body.expectEnd()
        signal?.throwIfAborted()
        const refs = await attachments.saveImages([{ data: bytes, mediaType: String(part.mime_type) as ImageMediaType, name: aid }])
        if (!refs[0]) throw new Error('图片附件收纳失败')
        return refs[0]
      })
      if (binding.state === 'retired' || binding.epoch !== epoch || binding.callbacks?.signal.aborted) throw new Error('图片所属会话已失效')
      binding.imageAttachments.set(aid, { hash, ref })
    }
  }
}

export function imageContent(binding: Binding, frames: Json[]): ContentBlock[] {
  const result: ContentBlock[] = []
  for (const frame of frames) {
    const value = record(frame), content = record(value.content)
    if (value.kind === 'screen_observation') {
      result.push(observationReference(value.content as Json)); continue
    }
    if (value.kind !== 'observation' || !Array.isArray(content.parts)) {
      result.push({ type: 'text', text: renderContextFrame(frame) }); continue
    }
    result.push(...renderImageParts(binding, content.parts))
  }
  return result
}

export function rememberFrames(binding: Binding, frames: Json[]): void {
  const seen = knownFrames(binding)
  for (const frame of frames) seen.set(frameKey(binding, frame), digest(frame))
}
