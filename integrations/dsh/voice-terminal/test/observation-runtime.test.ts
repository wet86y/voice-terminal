/** 跨进程周期冻结的竞态验证；全部回调与图片读取均为合成材料。 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { VoiceObservationRuntime } from '../src/bridge/observation-runtime.ts'
import { observationReference } from '../src/bridge/observation-reference.ts'
import { installImageCapabilityGuard } from '../src/bridge/images.ts'

function fixture(endBeforePin = false, expectedAssets = ['asset']) {
  const events: string[] = []
  const runtime = Object.create(VoiceObservationRuntime.prototype)
  runtime.budgetOwner = 'a'.repeat(32)
  let active = true
  const ref = { attachmentId: 'synthetic-ref', mediaType: 'image/png', width: 2, height: 2 }
  runtime.attachments = {
    setCycleBudget(_cycle, bytes) { assert.equal(bytes, 64 * 1024 ** 2) },
    async acquire(_cycle, frozen) { assert.equal(frozen, true); events.push('local-pin'); return async () => { events.push('local-release') } },
    findCycleImage() { return undefined },
    async saveCycleImage() { events.push('copy'); return ref },
  }
  runtime.files = { acquire(_cycle, frozen) { assert.equal(frozen, true); events.push('files-pin')
    return async () => { events.push('files-release'); throw new Error('合成回收故障') } } }
  runtime.bindings = new Map([['dsh', { state: 'active', voiceSessionId: 'voice', dshSessionId: 'dsh', epoch: 1,
    callbacks: {
      async send(path, body) {
        if (path.endsWith('.state')) return { cycle_id: active ? 'cycle' : null }
        if (path.endsWith('.pin')) {
          events.push('source-pin'); active = false
          if (endBeforePin) throw new Error('周期已结束')
          assert.deepEqual(body.asset_ids, expectedAssets)
          assert.equal(body.budget_owner, 'a'.repeat(32))
          return { lease_id: 'frozen-source', dsh_budget_bytes: 64 * 1024 ** 2 }
        }
        assert.ok(path.endsWith('.release')); events.push('source-release'); return {}
      },
      async receiveAttachment(_path, body, consume) {
        assert.equal(active, false)
        assert.equal(body.lease_id, 'frozen-source')
        return consume({ async readVerifiedBytes() { return Buffer.from('synthetic') }, async expectEnd() {} })
      },
    } }]])
  runtime.ctx = { sessions: { get(identity) { return identity === 'child' ? { header: { parentSession: 'dsh' } } : undefined } } }
  const original = { provider: 'voice-observation-deepseek', model: 'deepseek-flash', sessionId: 'dsh', tools: [],
    messages: [{ role: 'tool', toolCallId: 'call-preserved', isError: false,
      content: [observationReference({ cycle_id: 'cycle', assets: [{ asset_id: 'asset', bytes: 9,
        sha256: '0'.repeat(64), from: 1, to: 2 }] })] }] }
  return { runtime, events, original }
}

for (const cycleId of [null, undefined]) test(`没有观察周期（${cycleId}）时普通用户和工具文字原样通过`, async () => {
  const { runtime, original, events } = fixture()
  runtime.bindings.get('dsh').callbacks.send = async path => {
    assert.ok(path.endsWith('.state'))
    return { cycle_id: cycleId }
  }
  const messages = [
    { role: 'user', content: [{ type: 'text', text: '读取当前设备状态' }] },
    { role: 'tool', toolCallId: 'ordinary-tool', isError: false,
      content: [{ type: 'text', text: '设备已经连接' }] },
  ]
  const projected = await runtime.project({ ...original, messages })
  assert.deepEqual(projected.options.messages, messages)
  await projected.release()
  assert.deepEqual(events, [])
})

test('原件先冻结，周期结束后完成投影；云端回收故障不阻止其他租约释放', async () => {
  const { runtime, events, original } = fixture()
  const projected = await runtime.project(original)
  assert.deepEqual(events.slice(0, 4), ['source-pin', 'local-pin', 'files-pin', 'copy'])
  assert.equal(projected.options.messages.at(-1).content[1].type, 'image')
  assert.equal(projected.options.messages[0].content.length, 1)
  assert.equal(projected.options.messages[0].toolCallId, 'call-preserved')
  assert.equal(original.messages[0].content.length, 1)
  await projected.release()
  assert.ok(events.includes('source-release') && events.includes('local-release'))
  await projected.release()
  assert.equal(events.filter(event => event === 'source-release').length, 1)
})

test('字幕仅随本轮原图注入，消息快照重试冻结同一版本', async () => {
  const { runtime, original } = fixture()
  const binding = runtime.bindings.get('dsh'), send = binding.callbacks.send
  let text = '第一次冻结的字幕'
  binding.callbacks.send = async (path, body) => {
    if (path.endsWith('.state')) return { cycle_id:'cycle' }
    const result = await send(path,body)
    return path.endsWith('.pin') ? { ...result, subtitles:[{ asset_id:'asset',
      audio_transcripts:[{from:1,to:2,text}],audio_status:{state:'complete'} }] } : result
  }
  const first = await runtime.project(original)
  assert.match(first.options.messages.at(-1).content[0].text,/第一次冻结的字幕/)
  assert.doesNotMatch(first.options.messages[0].content[0].text,/第一次冻结的字幕/)
  await first.release()
  text = '后来识别完成的新字幕'
  const retry = await runtime.project(original)
  assert.match(retry.options.messages.at(-1).content[0].text,/第一次冻结的字幕/)
  assert.doesNotMatch(retry.options.messages.at(-1).content[0].text,/后来识别完成/)
  await retry.release()
  const next = await runtime.project({...original,messages:[...original.messages,
    {role:'user',content:[{type:'text',text:'重新核对原话'}]}]})
  assert.match(next.options.messages.at(-1).content[0].text,/后来识别完成的新字幕/)
  await next.release()
})

test('冻结之前结束的周期只留下文字，不取得新的本地或云端租约', async () => {
  const { runtime, events, original } = fixture(true)
  const projected = await runtime.project(original)
  assert.deepEqual(events, ['source-pin'])
  assert.equal(projected.options.messages[0].content.length, 1)
  assert.equal(projected.options.messages[0].content[0].type, 'text')
  await projected.release()
})

test('官方分支会话沿父会话取得绑定，模型会话标识与工具关联保持原值', async () => {
  const { runtime, events, original } = fixture()
  const projected = await runtime.project({ ...original, sessionId: 'child' })
  assert.equal(projected.options.sessionId, 'child')
  assert.equal(projected.options.messages[0].toolCallId, 'call-preserved')
  assert.equal(projected.options.messages.at(-1).content[1].type, 'image')
  await projected.release()
  assert.ok(events.includes('source-release'))
})

test('超量图片在下载上传前停止，完整原始引用保持不变', async () => {
  const { runtime, events, original } = fixture()
  const content = Array.from({ length: 601 }, (_, index) => observationReference({ cycle_id: 'cycle',
    assets: [{ asset_id: 'asset-' + index, bytes: 9, sha256: '0'.repeat(64), from: 1, to: 2 }] }))
  await assert.rejects(runtime.project({ ...original, messages: [{ ...original.messages[0], content }] }), /容量/)
  assert.equal(content.length, 601)
  assert.deepEqual(events, [])
})

test('历史工具引用保持文字，后续模型回复之后不重新载入旧图', async () => {
  const { runtime, events, original } = fixture()
  const messages = [...original.messages, { role: 'assistant', content: [{ type: 'text', text: '已核对该时刻' }] }]
  const projected = await runtime.project({ ...original, messages })
  assert.equal(projected.options.messages.length, 2)
  assert.ok(projected.options.messages.every(message => message.content.every(part => part.type !== 'image')))
  assert.equal(projected.options.messages[0].toolCallId, 'call-preserved')
  assert.deepEqual(events, [])
  await projected.release()
})

test('最后助手消息之后的所有新图均进入尾部，不只选择最新一张', async () => {
  const { runtime, original } = fixture(false, ['asset-a', 'asset-b'])
  const markers = ['asset-a', 'asset-b'].map(asset_id => observationReference({ cycle_id: 'cycle',
    assets: [{ asset_id, bytes: 9, sha256: '0'.repeat(64), from: 1, to: 2 }] }))
  const projected = await runtime.project({ ...original, messages: [
    { role: 'assistant', content: [{ type: 'text', text: '继续查看后续进展' }] },
    { ...original.messages[0], content: markers },
  ] })
  assert.equal(projected.options.messages.at(-1).content.filter(part => part.type === 'image').length, 2)
  assert.equal(projected.options.messages[1].toolCallId, 'call-preserved')
  assert.equal(original.messages[0].content.length, 1)
  await projected.release()
})

test('当前记录点在没有新观察标记时仍载入一张参照图', async () => {
  const { runtime, original } = fixture()
  const binding = runtime.bindings.get('dsh'), send = binding.callbacks.send
  binding.callbacks.send = async (path, body) => path.endsWith('.state') ? {
    cycle_id: 'cycle', attention_point: { focus: '留意构建结果', reference: {
      asset_id: 'asset', bytes: 9, sha256: '0'.repeat(64), from: 1, to: 2,
    } },
  } : send(path, body)
  const projected = await runtime.project({ ...original, messages: [
    { role: 'user', content: [{ type: 'text', text: '继续关注' }] },
  ] })
  assert.equal(projected.options.messages.at(-1).content[1].type, 'image')
  assert.match(projected.options.messages.at(-1).content[0].text, /留意构建结果/)
  await projected.release()
})

test('多个记录点同时载入，重叠图片只传一次且保留所有关注目标', async () => {
  const { runtime, original } = fixture(false, ['asset-a', 'asset-b'])
  const binding = runtime.bindings.get('dsh'), send = binding.callbacks.send
  const reference = (asset_id: string) => ({ asset_id, bytes: 9, sha256: '0'.repeat(64), from: 1, to: 2 })
  binding.callbacks.send = async (path, body) => path.endsWith('.state') ? {
    cycle_id: 'cycle', attention_points: [
      { point_key: '编译', focus: '留意构建结果', reference: reference('asset-a') },
      { point_key: '下载', focus: '留意下载结果', reference: reference('asset-b') },
      { point_key: '错误提示', focus: '留意异常', reference: reference('asset-a') },
    ],
  } : send(path, body)
  const projected = await runtime.project({ ...original, messages: [
    { role: 'user', content: [{ type: 'text', text: '继续观察多个关注点' }] },
  ] })
  const tail = projected.options.messages.at(-1)
  assert.equal(tail.content.filter(part => part.type === 'image').length, 2)
  assert.match(tail.content[0].text, /留意构建结果/)
  assert.match(tail.content[0].text, /留意下载结果/)
  assert.match(tail.content[0].text, /留意异常/)
  await projected.release()
})

test('不支持的模型路由不能把活周期图片静默当作纯文字，旧周期文字仍可继续', async () => {
  const { runtime, original } = fixture()
  const handlers = new Map()
  installImageCapabilityGuard({ on(name, handler) { handlers.set(name, handler) } } as any, runtime.bindings.get('dsh'))
  const guard = handlers.get('llm/stream')
  const options = { ...original, provider: 'text-only-synthetic' }
  let called = 0
  const next = async function* () { called++ }
  await assert.rejects(async () => { for await (const _ of guard(options, next)) {} }, /官方附件/)
  assert.equal(called, 0)
  const binding = runtime.bindings.get('dsh')
  binding.callbacks.send = async () => ({ cycle_id: null })
  for await (const _ of guard(options, next)) {}
  assert.equal(called, 1)
})
