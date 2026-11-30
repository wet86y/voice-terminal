/** Binding callback（绑定回调）：工具与后台通知共同遵守组件生命周期。 */
import { attachmentCallback, callback, type AttachmentConsumer } from '../shared/callback.js'
import type { Json } from '../shared/protocol.js'
import type { Binding } from './contracts.js'

function withRunOrigin(binding: Binding, payload: Record<string, Json>): Record<string, Json> {
  return binding.activationOrigin === 'schedule' && payload.activation_id === binding.activationId
    ? { ...payload, run_origin: 'schedule' } : payload
}

export function bindingCallback(binding: Binding, path: string, payload: Record<string, Json>, signal?: AbortSignal): Promise<Record<string, Json>> {
  payload = withRunOrigin(binding, payload)
  return binding.callbacks ? binding.callbacks.send(path, payload, signal) : callback(path, payload, signal)
}

/** 展示通知不参与正式业务回调的排空；取消仍绑定原生命周期。 */
export function bindingActivityCallback(binding: Binding, path: string, payload: Record<string, Json>, signal: AbortSignal): Promise<Record<string, Json>> {
  payload = withRunOrigin(binding, payload)
  return binding.callbacks ? binding.callbacks.send(path, payload, signal, true) : callback(path, payload, signal)
}

export function bindingAttachment<T>(binding: Binding, path: string, payload: Record<string, Json>,
  consume: AttachmentConsumer<T>, signal?: AbortSignal): Promise<T> {
  payload = withRunOrigin(binding, payload)
  return binding.callbacks ? binding.callbacks.receiveAttachment(path, payload, consume, signal)
    : attachmentCallback(path, payload, consume, signal)
}
