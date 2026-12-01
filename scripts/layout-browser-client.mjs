/** 隔离布局验收的 CDP 回执与退出收尾；沿用原请求编号及超时。 */
import { once } from 'node:events'
import { setTimeout as delay } from 'node:timers/promises'

export class LayoutBrowserClient {
  #sequence = 0
  #pending = new Map()
  #closed = false

  constructor(socket, onNotification) {
    this.socket = socket
    socket.addEventListener('message', event => {
      const message = JSON.parse(String(event.data))
      const item = this.#pending.get(message.id)
      if (item) {
        clearTimeout(item.timer)
        this.#pending.delete(message.id)
        message.error ? item.fail(new Error(message.error.message)) : item.done(message.result)
      } else if (message.method) onNotification?.(message)
    })
    socket.addEventListener('close', () => {
      this.#closed = true
      for (const item of this.#pending.values()) {
        clearTimeout(item.timer)
        item.fail(new Error('隔离渲染连接已关闭，调用未收到回执。'))
      }
      this.#pending.clear()
    })
  }

  call(method, params = {}) {
    if (this.#closed) return Promise.reject(new Error('隔离渲染连接已关闭，调用未发送。'))
    const id = ++this.#sequence
    return new Promise((done, fail) => {
      const timer = setTimeout(() => {
        this.#pending.delete(id)
        fail(new Error(`渲染调用超时：${method}`))
      }, 15000)
      this.#pending.set(id, { done, fail, timer })
      try { this.socket.send(JSON.stringify({ id, method, params })) }
      catch (error) {
        clearTimeout(timer)
        this.#pending.delete(id)
        fail(error)
      }
    })
  }
}

export async function waitForBrowserExit(browser, timeoutMs = 5000) {
  if (browser.exitCode !== null || browser.signalCode !== null) return
  const controller = new AbortController()
  try {
    const result = await Promise.race([
      once(browser, 'exit', { signal: controller.signal }),
      delay(timeoutMs, 'timeout', { signal: controller.signal }),
    ])
    if (result === 'timeout') {
      const requested = browser.kill() // 仅终止本次 spawn 返回的隔离渲染进程。
      throw new Error(`隔离渲染进程在 ${timeoutMs}ms 内未退出；${requested ? '已请求终止本轮进程' : '未能请求终止本轮进程'}。`)
    }
  } finally { controller.abort() }
}

export async function closeLayoutResources({ call, socket, vite, server, browser }) {
  try { await call('Browser.close') } catch {}
  let failure
  // 某一资源收尾失败仍尝试关闭其余本轮资源，保留首个异常。
  for (const close of [
    () => socket?.close(),
    () => vite.waitForRequestsIdle(),
    () => vite.close(),
    () => server.closeAllConnections(),
    () => new Promise(done => server.close(done)),
    () => waitForBrowserExit(browser),
  ]) {
    try { await close() } catch (error) { failure ??= error }
  }
  if (failure) throw failure
}
