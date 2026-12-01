/** 实际回执按编号匹配；失败与退出不能遗留长超时拖住测试进程。 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { LayoutBrowserClient, closeLayoutResources } from '../scripts/layout-browser-client.mjs'

test('布局调用匹配乱序回执、正式错误及通知，断开时结束待回执调用', async () => {
  const socket = new EventTarget(), sent = [], notifications = []
  socket.send = value => sent.push(JSON.parse(value))
  const client = new LayoutBrowserClient(socket, value => notifications.push(value))
  const first = client.call('Runtime.evaluate', { expression: '1' })
  const second = client.call('Page.enable')
  const rejected = assert.rejects(second, /synthetic rejection/u)
  const receive = data => socket.dispatchEvent(new MessageEvent('message', { data: JSON.stringify(data) }))
  receive({ method: 'Runtime.exceptionThrown', params: { exceptionDetails: { text: 'fixture' } } })
  receive({ id: sent[1].id, error: { message: 'synthetic rejection' } })
  receive({ id: sent[0].id, result: { value: 1 } })
  assert.deepEqual(await first, { value: 1 })
  await rejected
  assert.equal(notifications.length, 1)
  assert.deepEqual(sent[0], { id: 1, method: 'Runtime.evaluate', params: { expression: '1' } })
  const disconnected = assert.rejects(client.call('Browser.close'), /连接已关闭/u)
  socket.dispatchEvent(new Event('close'))
  await disconnected
  await assert.rejects(client.call('Page.captureScreenshot'), /连接已关闭/u)
})

test('发送同步失败与正常浏览器退出都不遗留15秒或5秒计时器', () => {
  const module = new URL('../scripts/layout-browser-client.mjs', import.meta.url).href
  // 子进程无其他活动资源；残留任何长计时器都会超过独立执行上限。
  const result = spawnSync(process.execPath, ['--input-type=module', '-e', `
    import assert from 'node:assert/strict';
    import { EventEmitter } from 'node:events';
    import { LayoutBrowserClient, waitForBrowserExit } from ${JSON.stringify(module)};
    const socket = new EventTarget();
    socket.send = () => { throw Error('synthetic send failure') };
    await assert.rejects(new LayoutBrowserClient(socket).call('Page.enable'), /synthetic send failure/);
    const browser = new EventEmitter(); browser.exitCode = null; browser.signalCode = null;
    const waiting = waitForBrowserExit(browser);
    browser.exitCode = 0; browser.emit('exit', 0);
    await waiting;
    assert.equal(browser.listenerCount('exit'), 0);
    const pending = new EventEmitter(); pending.exitCode = null; pending.signalCode = null;
    let kills = 0; pending.kill = () => { kills++; return true };
    await assert.rejects(waitForBrowserExit(pending, 5), /未退出/);
    assert.equal(kills, 1);
    assert.equal(pending.listenerCount('exit'), 0);
  `], { encoding: 'utf8', windowsHide: true, timeout: 2000 })
  assert.ifError(result.error)
  assert.equal(result.status, 0, result.stdout + result.stderr)
})

test('渲染资源收尾失败仍关闭HTTP监听和其他本轮资源，并保留首个异常', async () => {
  const closed = [], first = new Error('synthetic Vite failure')
  await assert.rejects(closeLayoutResources({
    call: async () => { closed.push('Browser.close'); throw new Error('CDP already closed') },
    socket: { close() { closed.push('socket') } },
    vite: {
      async waitForRequestsIdle() { closed.push('idle'); throw first },
      async close() { closed.push('vite'); throw new Error('secondary close failure') },
    },
    server: {
      closeAllConnections() { closed.push('connections') },
      close(done) { closed.push('server'); done() },
    },
    browser: { exitCode: 0, signalCode: null },
  }), error => error === first)
  assert.deepEqual(closed, ['Browser.close', 'socket', 'idle', 'vite', 'connections', 'server'])
})
