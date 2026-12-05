/** Voice callback（语音回调）：验证本机回执，不持有会话状态。 */
import { BRIDGE_PROTOCOL_VERSION } from './protocol.js'
import type { Json } from './protocol.js'
import { CALLBACK_ORIGIN } from './environment.js'
import { voiceFetch } from './transport.js'
import { AttachmentBody } from './attachment-transport.js'

async function callbackResponse(path: string, payload: Record<string, Json>, signal?: AbortSignal): Promise<Response> {
  if (!CALLBACK_ORIGIN || !CALLBACK_ORIGIN.startsWith('http://127.0.0.1:')) throw new Error('callback unavailable')
  return voiceFetch(path, {
    method: 'POST', signal,
    body: { protocol_version: BRIDGE_PROTOCOL_VERSION, ...payload },
  })
}

export class CallbackError extends Error {
  constructor(readonly status: number, readonly detail: string) {
    super(`callback rejected (${status})${detail ? `: ${detail}` : ''}`)
    this.name = 'CallbackError'
  }
}

function callbackError(response: Response, value: unknown): CallbackError {
  const details = value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined
  const message = typeof details?.detail === 'string' ? details.detail
    : typeof details?.reason === 'string' ? details.reason
    : typeof details?.status === 'string' ? details.status : ''
  return new CallbackError(response.status, message.slice(0, 320))
}

/**
 * Publish a Bridge callback（发送桥接回调并校验结构化回执）。
 * @param path - Callback route（回调路由）。
 * @param payload - Protocol fields（协议字段）。
 * @param signal - Caller cancellation（调用者取消信号）。
 * @returns Voice receipt（语音端回执对象）。
 */
export async function callback(path: string, payload: Record<string, Json>, signal?: AbortSignal): Promise<Record<string, Json>> {
  const response = await callbackResponse(path, payload, signal)
  const value: unknown = await response.json()
  if (!response.ok || value === null || typeof value !== 'object' || Array.isArray(value)) {
    throw callbackError(response, value)
  }
  return value as Record<string, Json>
}

/** 同一逻辑作业的事件及真实终态；没有定时查询。 */
export async function streamCallback(path: string, payload: Record<string, Json>, event: (value: Record<string, Json>) => void,
  signal?: AbortSignal): Promise<Record<string, Json>> {
  const response = await callbackResponse(path, payload, signal)
  if (!response.ok || !response.body) throw callbackError(response, await response.json())
  const reader = response.body.getReader(); const decoder = new TextDecoder(); let pending = ''; let result: Record<string, Json> | undefined
  try {
    while (true) {
      const chunk = await reader.read(); pending += decoder.decode(chunk.value, {stream: !chunk.done})
      let end: number
      while ((end = pending.indexOf('\n')) >= 0) {
        if(end>1024*1024) throw new Error('设备执行事件超出传输预算。')
        const value = JSON.parse(pending.slice(0, end)) as Record<string, Json>; pending = pending.slice(end + 1)
        if (value.event && typeof value.event === 'object' && !Array.isArray(value.event)) event(value.event)
        else result = value
      }
      if (pending.length > 1024 * 1024) throw new Error('设备执行事件超出传输预算。')
      if (chunk.done) break
    }
    if (!result || pending.trim()) throw new Error('执行传输未交付完整终态，不能报告成功。')
    return result
  } finally { await reader.cancel().catch(() => undefined); reader.releaseLock() }
}

export type AttachmentConsumer<T> = (body: AttachmentBody, signal?: AbortSignal) => Promise<T>

export async function attachmentCallback<T>(path: string, payload: Record<string, Json>,
  consume: AttachmentConsumer<T>, signal?: AbortSignal): Promise<T> {
  const response = await callbackResponse(path, payload, signal)
  if (!response.ok) throw callbackError(response, await response.json().catch(() => undefined))
  if (response.headers.get('content-type') !== 'application/octet-stream' || !response.body) {
    await response.body?.cancel()
    throw new Error('附件回调缺少二进制响应。')
  }
  const body = new AttachmentBody(response.body.getReader())
  try {
    return await consume(body, signal)
  } finally {
    await body.close()
  }
}

/** CallbackScope（回调生命周期）：卸载取消全部回调，只等待正式业务收尾。 */
export class CallbackScope {
  private readonly controller = new AbortController()
  private readonly pending = new Set<Promise<unknown>>()
  readonly signal = this.controller.signal

  stream(path: string, payload: Record<string, Json>, event: (value: Record<string, Json>) => void): Promise<Record<string, Json>> {
    return this.track(streamCallback(path, payload, event, this.signal))
  }

  send(path: string, payload: Record<string, Json>, caller?: AbortSignal, observation = false): Promise<Record<string, Json>> {
    const request = callback(path, payload, caller ? AbortSignal.any([this.signal, caller]) : this.signal)
    // 展示旁路由自身所有者取消/回收，不进入正式业务的 dispose 等待集合。
    return observation ? request : this.track(request)
  }

  receiveAttachment<T>(path: string, payload: Record<string, Json>, consume: AttachmentConsumer<T>,
    caller?: AbortSignal): Promise<T> {
    return this.track(attachmentCallback(path, payload, consume,
      caller ? AbortSignal.any([this.signal, caller]) : this.signal))
  }

  private track<T>(request: Promise<T>): Promise<T> {
    this.pending.add(request)
    void request.then(() => this.pending.delete(request), () => this.pending.delete(request))
    return request
  }

  async dispose(): Promise<void> {
    this.controller.abort()
    await Promise.allSettled([...this.pending])
  }
}
