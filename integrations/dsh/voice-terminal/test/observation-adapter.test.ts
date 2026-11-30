/** 只验证公开适配器入口和请求租约，网络生成入口以合成流代替。 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { DeepSeekAdapter, resolveAdapterOptions } from '@deepseek-ai/dsh-llm-deepseek'
import { VoiceObservationAdapter } from '../src/bridge/observation-adapter.ts'

const dependencies = {
  options: () => resolveAdapterOptions({ models: [{ id: 'deepseek-flash', inputModalities: ['text', 'image'] }] }),
  resolveAuth: async () => ({ headers: { 'x-api-key': 'synthetic-test' } }),
  resolveUserId: () => { throw new Error('测试不得启动真实模型请求') },
  prepareExtensions: async () => ({ fields: {}, accept: async () => {} }),
}

test('直接入口和预备入口都只投影副本，并在结束时释放租约', async t => {
  const direct = DeepSeekAdapter.prototype.stream
  const prepare = DeepSeekAdapter.prototype.prepareCall
  t.after(() => { DeepSeekAdapter.prototype.stream = direct; DeepSeekAdapter.prototype.prepareCall = prepare })
  const seen = []
  DeepSeekAdapter.prototype.stream = async function* (options) { seen.push(options) }
  let released = 0
  const original = Object.freeze({ provider: 'voice-observation', model: 'deepseek-flash',
    messages: Object.freeze([{ role: 'user', content: Object.freeze([{ type: 'text', text: '轻量引用' }]),
      source: Object.freeze({ kind: 'plugin:voice-terminal-shadow-bridge', revision: 1 }) }]),
    tools: Object.freeze([]), toolHistory: Object.freeze([]), sessionId: 'fixture-session' })
  const adapter = new VoiceObservationAdapter(dependencies, async options => ({
    options: { ...options, messages: options.messages.map(message => ({ ...message, content: [...message.content, { type: 'text', text: '本次临时投影' }] })) },
    release: () => { released++ },
  }))
  for await (const _ of adapter.stream(original)) {}
  assert.equal(released, 1)
  assert.equal(seen[0].messages[0].content.length, 2)
  assert.equal(seen[0].tools, original.tools)
  assert.equal(seen[0].messages[0].source, original.messages[0].source)
  assert.equal(original.messages[0].content.length, 1)
  // 预备入口必须使用其捕获的stream，不能依赖动态回调this.stream导致二次投影。
  // 使用明确的合成传输入口，避免任何真实HTTP（超文本传输）调用。
  DeepSeekAdapter.prototype.prepareCall = async function (...args) {
    const call = await prepare.apply(this, args)
    return { ...call, stream: async function* (options) { seen.push(options) } }
  }
  const call = await adapter.prepareCall(original.provider, original.model)
  for await (const _ of call.stream(original)) {}
  assert.equal(released, 2)
  assert.equal(seen[1].messages[0].content.length, 2)
  assert.equal(seen[1].toolHistory, original.toolHistory)
})

test('投影后取消也释放请求材料，不进入传输', async () => {
  const controller = new AbortController()
  let released = 0
  const adapter = new VoiceObservationAdapter(dependencies, async options => {
    controller.abort(new Error('合成取消'))
    return { options: { ...options }, release: () => { released++ } }
  })
  await assert.rejects(async () => {
    for await (const _ of adapter.stream({ provider: 'voice-observation', model: 'deepseek-flash',
      messages: [], tools: [], signal: controller.signal })) {}
  }, /合成取消/)
  assert.equal(released, 1)
})
