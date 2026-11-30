/** 有界展示旁路：业务不等待发送，退出同步撤销；单个慢通知只占自己的发送槽。 */
import type { Json } from '../shared/protocol.js'
import type { Binding } from './contracts.js'
import { bindingActivityCallback } from './callbacks.js'

const MAX_PENDING = 96 // 对齐现有界面活动窗口；最多约 96 份有界活动正文。
type Notification = { path: string; payload: Record<string, Json> }

export class ActivityOutbox {
  private readonly controller = new AbortController()
  private readonly pending: Notification[] = []
  private running = false
  private resolveIdle: (() => void) | undefined

  constructor(private readonly binding: Binding) {}

  get stopped(): boolean { return this.controller.signal.aborted }

  enqueue(path: string, payload: Record<string, Json>): void {
    if (this.stopped) return
    const tail = this.pending.at(-1)
    const activity = payload.activity as Record<string, Json> | undefined
    const previous = tail?.payload.activity as Record<string, Json> | undefined
    if (tail?.path === path && tail.payload.activation_id === payload.activation_id) {
      if (activity?.phase === 'delta' && previous?.phase === 'delta'
          && activity.item_id === previous.item_id && activity.stream === previous.stream) {
        const joined = String(previous.delta ?? '') + String(activity.delta ?? '')
        if (Array.from(joined).length <= 1800) {
          tail.payload = { ...payload, activity: { ...activity, delta: joined } }
          return
        }
      } else if (!activity && !previous) {
        tail.payload = { ...tail.payload, ...payload }
        return
      }
    }
    if (this.pending.length >= MAX_PENDING) this.pending.shift()
    this.pending.push({ path, payload })
    if (!this.running) {
      this.running = true
      // 只供既有诊断/测试观察收件完成，任何生产业务都不等待此 Promise。
      this.binding.actionQueue = new Promise(resolve => { this.resolveIdle = resolve })
      void this.drain()
    }
  }

  stop(): void {
    this.controller.abort()
    this.pending.length = 0
    this.resolveIdle?.()
  }

  private async drain(): Promise<void> {
    try {
      while (!this.stopped && this.pending.length) {
        const { path, payload } = this.pending.shift()!
        if (this.binding.state !== 'active') continue
        const activation = payload.activation_id
        if (activation && activation !== this.binding.activationId && activation !== this.binding.terminalActivationId) continue
        try {
          await bindingActivityCallback(this.binding, path, payload,
            AbortSignal.any([this.controller.signal, AbortSignal.timeout(10_000)]))
        } catch { /* 展示失败留在旁路，不重试、不阻塞正式结果或取消。 */ }
      }
    } finally {
      this.running = false
      this.resolveIdle?.()
      this.resolveIdle = undefined
    }
  }
}
