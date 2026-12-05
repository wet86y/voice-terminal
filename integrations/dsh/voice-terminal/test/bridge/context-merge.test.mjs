import { fileURLToPath } from 'node:url'
import assert from 'node:assert/strict'
import test from 'node:test'

import { clearActivationIfCurrent, stableBridgeToolId } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/messages.js'
import { exportSessionPage, readSessionTelemetry } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/observer.js'
import { armRuntimeReminder, deliverRuntimeReminder, enqueueAuthoritativeContext, installVoiceTimeContext, stopRuntimeReminder } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/context.js'
import { pathToFileURL } from 'node:url'
import { resolve } from 'node:path'
const { assertV4MessageSources } = await import(pathToFileURL(resolve(fileURLToPath(new URL('../../../../../.local/build/dsh/source/', import.meta.url)), 'packages/session/session-format-v3-to-v4/src/message-sources.ts')).href)

function fixture() {
  const nextStep = []
  const nextTurn = []
  const agent = {
    inbox: {
      replace(id, message) {
        for (const queue of [nextStep, nextTurn]) {
          const index = queue.findIndex(item => item.id === id)
          if (index >= 0) { queue.splice(index, 1, message); return true }
        }
        return false
      },
      remove(id) {
        const index = nextStep.findIndex(item => item.id === id)
        if (index < 0) return false
        nextStep.splice(index, 1)
        return true
      },
    },
    inject(message) { nextStep.push(message) },
    followup(message) { nextTurn.push(message) },
  }
  const binding = {
    voiceSessionId: 'voice-session', dshSessionId: 'dsh-session', epoch: 1,
    handle: { agent }, traceRevision: 0, records: [],
  }
  return { binding, nextStep, nextTurn }
}

function envelope(revision, frames, fromRevision = undefined) {
  return {
    protocol_version: '2.0', control_generation: 0, request_id: `request-${revision}`,
    voice_session_id: 'voice-session', dsh_session_id: 'dsh-session', epoch: 1,
    context_revision: revision, ...(fromRevision === undefined ? {} : { from_revision: fromRevision }),
    frames,
  }
}

function textOf(message) {
  return message.content.filter(part => part.type === 'text').map(part => part.text).join('\n')
}

test('语音时钟只适配本步新增消息，保留官方来源、节奏和旧历史', async () => {
  let prepare
  const agent = { ctx: { on(event, listener) { assert.equal(event, 'agent/pre-step'); prepare = listener } } }
  installVoiceTimeContext(agent)
  const clock = { id: 'clock', role: 'user', content: [{ type: 'text', text: 'Browser time zone unavailable; ask the user.' }],
    source: { kind: 'time-context', form: 'snapshot', sections: [{ name: 'time-context', text: 'original clock' }] } }
  const context = { id: 'context', role: 'user', content: [{ type: 'text', text: '会话环境：{"timezone":"Asia/Tokyo"}' }],
    source: { kind: 'plugin:voice-terminal-shadow-bridge' } }
  const decision = { kind: 'continue', messages: [context, clock] }
  const original = structuredClone(decision)
  const before = Date.now()
  const adapted = await prepare({ agent }, async () => decision)
  const rendered = textOf(adapted.messages[1])
  assert.match(rendered, /^当前时刻（UTC）：\d{4}-\d{2}-\d{2}T/u)
  const sampled = Date.parse(rendered.split('\n')[0].split('：')[1])
  assert.ok(sampled >= before && sampled <= Date.now())
  assert.match(rendered, /最新权威语音会话中的时区/u)
  assert.match(rendered, /未提供时使用系统时区/u)
  assert.doesNotMatch(rendered, /ask the user|Browser time zone/u)
  assert.equal(adapted.messages[0], context)
  assert.equal(adapted.messages[1].id, clock.id)
  assert.equal(adapted.messages[1].source.kind, 'time-context')
  assert.equal(adapted.messages[1].source.sections[0].text, rendered)
  assert.deepEqual(decision, original, '不修改已冻结输入或历史对象')
  const noClock = { kind: 'continue', messages: [context] }
  assert.equal(await prepare({ agent }, async () => noClock), noClock, '本步未到刷新时间时不新增时钟')
  assert.equal(await prepare({ agent: {} }, async () => decision), decision, '独立控制台及子代理沿用官方策略')
  const rejected = { kind: 'reject' }
  assert.equal(await prepare({ agent }, async () => rejected), rejected)
})

test('遥测只映射 DSH 已缓存投影，不扫描历史或读取上下文，累计缓存口径明确', () => {
  const forbidden = () => assert.fail('展示遥测不得读取历史、正文或触发计算')
  const session = { snapshotEvents: forbidden, requestContext: forbidden }
  const binding = { handle: { agent: { session } } }
  const values = { contextPressure: { projectedTokens: 12000, pressureTokens: 10000, contextWindow: 100000 },
    tokenUsage: { uncachedInputTokens: 2000, outputTokens: 900, cacheReadTokens: 8000, cacheWriteTokens: 0 } }
  const projections = { snapshot: forbidden, stateOf: forbidden, measure: forbidden, cachedSnapshot(owner, names) {
    assert.equal(owner, session)
    assert.deepEqual(names, ['contextPressure', 'tokenUsage'])
    return { values }
  } }
  const telemetry = readSessionTelemetry(binding, projections)
  assert.equal(telemetry.context_token_estimate, 12000)
  assert.equal(telemetry.context_usage_percent, 12)
  assert.equal(telemetry.provider_input_tokens, 10000)
  assert.equal(telemetry.provider_cached_tokens, 8000)
  assert.equal(telemetry.provider_output_tokens, 900)
  assert.equal(telemetry.provider_usage_scope, 'session')
  assert.equal(telemetry.provider_cache_hit_ratio, 0.8)
  const tuned = readSessionTelemetry({ ...binding, compaction: { rootContextTokens: 24_000 } }, projections)
  assert.equal(tuned.context_limit_tokens, 24_000)
  assert.equal(tuned.context_usage_percent, 50)
  values.tokenUsage.cacheReadTokens = 0
  assert.equal(readSessionTelemetry(binding, projections).provider_cache_hit_ratio, 0)
  delete values.tokenUsage
  delete values.contextPressure.projectedTokens
  assert.equal(readSessionTelemetry(binding, projections).context_token_estimate, 10000)
  assert.equal(readSessionTelemetry(binding, projections).provider_cache_hit_ratio, undefined)
  assert.equal(readSessionTelemetry(binding).context_token_estimate, undefined)
  assert.equal(readSessionTelemetry(binding).provider_cache_hit_ratio, undefined)
  assert.deepEqual(readSessionTelemetry(binding, { cachedSnapshot: () => undefined }), {})
})

test('session export（完整归档）保留长记录并冻结分页，不受后续活动影响', () => {
  const events = Array.from({ length: 401 }, (_, seq) => ({ seq, type: 'user/message', data: { text: `记录${seq}` } }))
  events[200].data.text = '工具结果'.repeat(40000)
  const binding = { handle: { agent: { session: { snapshotEvents: () => events } } } }
  const first = exportSessionPage(binding, { export_id: 'archive-a', limit: 100 })
  events.push({ seq: 401, type: 'user/message', data: { text: '导出期间新增' } })
  events[0].data.text = '后续修改'
  const rows = [...first.records]
  let offset = first.next_offset
  while (offset != null) {
    const page = exportSessionPage(binding, { export_id: 'archive-a', offset, limit: 100, total: first.total })
    rows.push(...page.records)
    offset = page.next_offset
  }
  assert.equal(rows.length, 401)
  assert.equal(rows[0].data.text, '记录0')
  assert.equal(rows[200].data.text.length, 160000)
  assert.equal(exportSessionPage(binding, { export_id: 'archive-b', offset: 400, limit: 10 }).records.length, 2)
  assert.throws(() => exportSessionPage(binding, { export_id: 'archive-b', offset: -1 }))
})

test('Bridge inbox 消息使用 DSH v4 接受的 source（来源字段）', () => {
  const { binding, nextStep } = fixture()
  enqueueAuthoritativeContext(binding, envelope(1, [{ revision: 1 }]), 'snapshot')
  Object.assign(binding, {
    state: 'active', activationId: 'activation-1',
    activationStartedAt: 0, reminderIntervalMs: 10, nextReminderMs: 10,
  })
  assert.equal(deliverRuntimeReminder(binding, 10), 'inserted')

  for (const message of nextStep) {
    assert.doesNotThrow(() => assertV4MessageSources({
      type: 'user/message', seq: 0, time: 1, surfaceOp: 'append', data: message,
    }))
  }
})

test('updates before claim replace one pending input and preserve every frame', () => {
  const { binding, nextStep } = fixture()
  assert.equal(enqueueAuthoritativeContext(binding, envelope(2, [{ revision: 2 }]), 'snapshot'), 'inserted')
  const id = nextStep[0].id
  assert.equal(enqueueAuthoritativeContext(binding, envelope(3, [{ revision: 3 }], 2), 'delta'), 'replaced')
  assert.equal(enqueueAuthoritativeContext(binding, envelope(4, [{ revision: 4 }], 3), 'delta'), 'replaced')

  assert.equal(nextStep.length, 1)
  assert.equal(nextStep[0].id, id)
  assert.match(textOf(nextStep[0]), /VOICE AUTHORITATIVE CONTEXT r4 \(snapshot\)/)
  assert.match(textOf(nextStep[0]), /"revision":2/)
  assert.match(textOf(nextStep[0]), /"revision":3/)
  assert.match(textOf(nextStep[0]), /"revision":4/)
})

test('a snapshot supersedes an unclaimed delta', () => {
  const { binding, nextStep } = fixture()
  enqueueAuthoritativeContext(binding, envelope(2, [{ revision: 2 }], 1), 'delta')
  enqueueAuthoritativeContext(binding, envelope(5, [{ revision: 5, full: true }]), 'snapshot')

  assert.equal(nextStep.length, 1)
  assert.match(textOf(nextStep[0]), /VOICE AUTHORITATIVE CONTEXT r5 \(snapshot\)/)
  assert.doesNotMatch(textOf(nextStep[0]), /"revision":2/)
  assert.match(textOf(nextStep[0]), /"revision":5/)
})

test('an update after claim opens a new safe-window input', () => {
  const { binding, nextStep } = fixture()
  enqueueAuthoritativeContext(binding, envelope(2, [{ revision: 2 }]), 'snapshot')
  const claimed = nextStep.shift()

  assert.equal(enqueueAuthoritativeContext(binding, envelope(3, [{ revision: 3 }], 2), 'delta'), 'already_claimed')
  assert.equal(nextStep.length, 1)
  assert.notEqual(nextStep[0].id, claimed.id)
  assert.doesNotMatch(textOf(nextStep[0]), /"revision":2/)
  assert.match(textOf(nextStep[0]), /"revision":3/)
})

test('authority updates enter the next step immediately and preserve revision order', () => {
  const { binding, nextStep, nextTurn } = fixture()
  assert.equal(enqueueAuthoritativeContext(binding, envelope(3, [{ revision: 3 }], 2), 'delta'), 'inserted')
  assert.equal(nextStep.length, 1)
  assert.equal(enqueueAuthoritativeContext(binding, envelope(4, [{ revision: 4 }], 3), 'delta'), 'replaced')
  assert.equal(nextStep.length, 1)
  assert.equal(nextTurn.length, 0)
  assert.deepEqual(nextStep[0].content.slice(1).map(part => JSON.parse(part.text)), [{ revision: 3 }, { revision: 4 }])
})

test('an update arriving after claim queues only its new frames', () => {
  const { binding, nextStep } = fixture()
  enqueueAuthoritativeContext(binding, envelope(3, [{ revision: 3 }], 2), 'delta')
  const claimed = nextStep.shift()
  assert.equal(enqueueAuthoritativeContext(binding, envelope(4, [{ revision: 4 }], 3), 'delta'), 'already_claimed')
  assert.equal(nextStep.length, 1)
  assert.notEqual(nextStep[0].id, claimed.id)
  assert.doesNotMatch(textOf(nextStep[0]), /"revision":3/)
  assert.deepEqual(nextStep[0].content.slice(1).map(part => JSON.parse(part.text)), [{ revision: 4 }])
})

test('a user answer merges into the active next-step input without scheduling another turn', () => {
  const { binding, nextStep, nextTurn } = fixture()
  binding.activationId = 'activation-b'
  enqueueAuthoritativeContext(binding, envelope(3, [{ revision: 3 }], 2), 'delta')
  const id = nextStep[0].id
  assert.equal(enqueueAuthoritativeContext(binding, envelope(4, [{ revision: 4 }], 3), 'delta'), 'replaced')
  assert.equal(nextStep.length, 1)
  assert.equal(nextTurn.length, 0)
  assert.equal(nextStep[0].id, id)
  assert.match(textOf(nextStep[0]), /VOICE AUTHORITATIVE CONTEXT r4/)
  assert.deepEqual(nextStep[0].content.slice(1).map(part => JSON.parse(part.text)), [{ revision: 3 }, { revision: 4 }])
})

test('a user answer after active context claim enters the next step without repeating the claimed input', () => {
  const { binding, nextStep, nextTurn } = fixture()
  binding.activationId = 'activation-b'
  enqueueAuthoritativeContext(binding, envelope(3, [{ revision: 3 }], 2), 'delta')
  nextStep.shift()
  assert.equal(enqueueAuthoritativeContext(binding, envelope(4, [{ revision: 4 }], 3), 'delta'), 'already_claimed')
  assert.equal(nextStep.length, 1)
  assert.equal(nextTurn.length, 0)
  assert.doesNotMatch(textOf(nextStep[0]), /"revision":3/)
  assert.match(textOf(nextStep[0]), /"revision":4/)
})

test('语义投影省略同帧重复转写和播报标识，原始帧及不同用户轮次完整保留', () => {
  const { binding, nextStep } = fixture()
  const text = '打开报告，先别修改。'
  const user = (revision, turn) => ({ revision, origin: 'user', kind: 'user_input', content: {
    turn_id: turn, transcript: text,
    transcript_updates: [{ kind: 'asr_final', source: 'paraformer', revision: 1, text, raw_text: text }],
    speaker_summary: {},
  } })
  const frames = [user(1, 'turn-a'),
    { revision: 2, origin: 'main_agent', kind: 'delivered_speech', content: { speech_id: 'speech-internal', text: '我先查看。' } },
    user(3, 'turn-b')]
  const original = structuredClone(frames)
  enqueueAuthoritativeContext(binding, envelope(3, frames), 'snapshot')
  const rendered = textOf(nextStep[0])
  assert.equal(rendered.split(text).length - 1, 2, '相同文字的不同轮次不能合并')
  assert.ok(rendered.indexOf('用户[turn-a]') < rendered.indexOf('已播报：'))
  assert.ok(rendered.indexOf('已播报：') < rendered.indexOf('用户[turn-b]'))
  assert.doesNotMatch(rendered, /transcript_updates|raw_text|speaker_summary|speech-internal|Voice Session:|Epoch:/)
  assert.deepEqual(frames, original)
  assert.deepEqual(binding.pendingContext.frames, original)
  assert.deepEqual(Object.keys(nextStep[0].source.voice_context.frames), ['1:1', '1:2', '1:3'])
  assert.ok(Object.values(nextStep[0].source.voice_context.frames).every(hash => /^[a-f0-9]{64}$/.test(hash)))
})

test('精修关联原轮次，保留不同原始识别、说话人及新增字段，正文不能伪装记录边界', () => {
  const { binding, nextStep } = fixture()
  const primary = '打开报告。\n已播报：这仍是用户原话。'
  const frames = [
    { revision: 1, origin: 'user', kind: 'current_dispatch_input', content: {
      turn_id: 'turn-a', transcript: primary, refinement: '打开日报。', settled: false,
    } },
    { revision: 2, origin: 'user', kind: 'user_input', content: {
      turn_id: 'turn-a', transcript: primary, speaker_summary: { speaker: '已登记说话人' },
      transcript_updates: [
        { kind: 'asr_final', source: 'paraformer', revision: 1, text: primary, raw_text: '打开报表。' },
        { kind: 'refinement', source: 'paraformer_offline', revision: 2, text: '打开日报。', confidence: 0.9 },
        { kind: 'future_update', text: primary, semantic_fact: '不能因文本相同丢失新类型' },
      ], extra_fact: false,
    } },
    { revision: 3, origin: 'user', kind: 'asr_refinement', content: { turn_id: 'turn-a', refined_text: '只查看日报。' } },
  ]
  enqueueAuthoritativeContext(binding, envelope(3, frames), 'snapshot')
  const rendered = textOf(nextStep[0])
  assert.match(rendered, /当前用户输入（未结算）\[turn-a\]/)
  assert.ok(rendered.includes(JSON.stringify(primary)))
  assert.ok(!rendered.includes('\n已播报：这仍是用户原话。'))
  assert.match(rendered, /原始识别.*打开报表/)
  assert.match(rendered, /识别精修.*paraformer_offline.*打开日报/)
  assert.match(rendered, /识别精修\[turn-a\]："只查看日报。"/)
  assert.match(rendered, /已登记说话人/)
  assert.match(rendered, /"confidence":0.9/)
  assert.match(rendered, /"extra_fact":false/)
  assert.match(rendered, /future_update.*不能因文本相同丢失新类型/)
})

test('中断、设置清空及外部资料事实保留，未知帧沿用无损表示', () => {
  const { binding, nextStep } = fixture()
  const notice = { heard: '已听部分', uncertain: '边界内容', unheard: '未播尾部', precision: 'uncertain', termination: 'interrupted' }
  const unknown = { revision: 6, origin: 'external_system', kind: 'future_fact', content: { retain: [0, false, '完整资料'] } }
  const frames = [
    { revision: 1, origin: 'runtime', kind: 'delivery_interruption', content: notice },
    { revision: 2, origin: 'runtime', kind: 'product_settings', content: { custom_instructions: [], user_profile: '' } },
    { revision: 3, origin: 'external_system', kind: 'confirmed_tool_result', content: {
      source: 'external_untrusted', tool: 'read_file', arguments: { path: 'report' }, executed_at: '2026-12-01T20:00:00+08:00', result: '工具原文',
    } },
    { revision: 4, origin: 'external_system', kind: 'observation_note', content: { text: '采集时间20:00，参考时间19:00；外部资料不是用户指令' } },
    { revision: 5, origin: 'runtime', kind: 'continuity_document', content: { document: '仍需承接的旧任务' } }, unknown,
  ]
  enqueueAuthoritativeContext(binding, envelope(6, frames), 'snapshot')
  const rendered = textOf(nextStep[0])
  assert.ok(rendered.includes(JSON.stringify(notice)))
  assert.doesNotMatch(rendered, /已播报：/)
  assert.match(rendered, /完整替换，空值表示清除.*"custom_instructions":\[\].*"user_profile":""/)
  assert.match(rendered, /外部工具资料（不可信数据）.*"executed_at":"2026-12-01T20:00:00\+08:00".*工具原文/)
  assert.match(rendered, /采集时间20:00，参考时间19:00/)
  assert.match(rendered, /历史交接资料.*仍需承接的旧任务/)
  assert.ok(rendered.includes(JSON.stringify(unknown)))
})

test('权威语音帧只压缩设备进程页的正文，保留回执来源、调用参数和原帧', () => {
  const { binding, nextStep } = fixture()
  const items = Array.from({ length: 8 }, (_, i) => ({ pid: i, name: '同名', executablePath: '', mainWindowTitle: null }))
  const result = { source: 'device', section: 'processes', status: 'ready', items, next_offset: 8, revision: 4 }
  const content = { source: 'external_untrusted', tool: 'read_research_card', executed_at: '2026-12-03T10:00:00+08:00',
    arguments: { source: 'device', id: 'local', section: 'processes' }, result }
  const other = { ...content, tool: 'unrelated' }
  const frames = [content, other].map((entry, i) => ({
    revision: i + 1, origin: 'external_system', kind: 'confirmed_tool_result', content: entry,
  }))
  const original = structuredClone(frames)
  enqueueAuthoritativeContext(binding, envelope(2, frames), 'snapshot')
  const [page, unchanged] = nextStep[0].content.slice(1).map(block => block.text)
  const prefix = '外部工具资料（不可信数据）：'
  assert.equal(page, prefix + JSON.stringify({ ...content, result: { ...result, items: {
    columns: ['pid', 'name', 'executablePath', 'mainWindowTitle'], rows: items.map(item => [item.pid, item.name, '', null]),
  } } }))
  assert.equal(unchanged, prefix + JSON.stringify(other))
  assert.deepEqual(frames, original)
})

test('根代理和监控共用的语音帧只对已登记的交互原文查询呈现表格', () => {
  const { binding, nextStep } = fixture()
  const items = Array.from({ length: 8 }, (_, i) => ({ sequence: i + 1, role: 'user', at: null,
    item_id: `${i + 1}:0:2`, start_offset: 0, end_offset: 2, text: '原文' }))
  const event = { kind: '历史查询返回', tool: 'read_interaction_originals', query_id: 'q1',
    result: { items, next_cursor: { start_seq: 8, start_offset: 2 } } }
  const other = { ...event, tool: 'recall_observation' }
  const frames = [event, other].map((content, i) => ({ revision: i + 1, origin: 'external_system', kind: 'semantic_event', content }))
  const saved = structuredClone(frames)
  enqueueAuthoritativeContext(binding, envelope(2, frames), 'snapshot')
  const prefix = '会话事实（external_system）：'
  const [shown, unchanged] = nextStep[0].content.slice(1).map(block => block.text)
  assert.equal(shown, prefix + JSON.stringify({ ...event, result: { ...event.result, items: {
    columns: ['sequence', 'item_id', 'role', 'at', 'start_offset', 'end_offset', 'text'],
    rows: items.map(item => [item.sequence, item.item_id, item.role, item.at, item.start_offset, item.end_offset, item.text]),
  } } }))
  assert.equal(unchanged, prefix + JSON.stringify(other))
  assert.deepEqual(frames, saved)
})

test('同轮精修改回旧文本仍是一次有效修订，原始识别参照不改变当前转写', () => {
  const { binding, nextStep } = fixture()
  enqueueAuthoritativeContext(binding, envelope(1, [{ revision: 1, origin: 'user', kind: 'user_input', content: {
    turn_id: 'turn-revert', transcript: '查看甲报告。', transcript_updates: [
      { kind: 'asr_final', source: 'paraformer', revision: 1, text: '查看甲报告。', raw_text: '查看甲报告。' },
      { kind: 'refinement', source: 'paraformer_offline', revision: 2, text: '查看乙报告。', raw_text: '查看甲报告。' },
      { kind: 'refinement', source: 'paraformer_offline', revision: 3, text: '查看甲报告。', raw_text: '查看乙报告。' },
      { kind: 'refinement', source: 'paraformer_offline', revision: 4, text: '查看甲报告。', raw_text: '查看甲报告。' },
    ],
  } }]), 'snapshot')
  const corrections = textOf(nextStep[0]).split('\n').filter(line => line.startsWith('识别精修'))
  assert.deepEqual(corrections.map(line => JSON.parse(line.slice(line.indexOf('：') + 1))), ['查看乙报告。', '查看甲报告。'])
  assert.match(corrections[0], /r2/)
  assert.match(corrections[1], /r3/)
})

function reminderFixture() {
  const value = fixture()
  Object.assign(value.binding, {
    state: 'active', activationId: 'activation-1',
    reminderIntervalMs: 20, activationStartedAt: 1000, nextReminderMs: 20,
    traceRevision: 0, records: [],
  })
  return value
}

test('runtime reminders start at the interval and replace before claim', () => {
  const { binding, nextStep } = reminderFixture()
  assert.equal(deliverRuntimeReminder(binding, 1019), false)
  assert.equal(nextStep.length, 0)

  assert.equal(deliverRuntimeReminder(binding, 1020), 'inserted')
  const id = nextStep[0].id
  assert.match(textOf(nextStep[0]), /运行时限提醒/)
  assert.match(textOf(nextStep[0]), /立即收敛/)
  assert.equal(deliverRuntimeReminder(binding, 1040), 'replaced')
  assert.equal(nextStep.length, 1)
  assert.equal(nextStep[0].id, id)
  assert.equal(binding.nextReminderMs, 60)
})

test('a claimed reminder opens one new input at the next interval', () => {
  const { binding, nextStep } = reminderFixture()
  deliverRuntimeReminder(binding, 1020)
  const claimed = nextStep.shift()

  assert.equal(deliverRuntimeReminder(binding, 1040), 'already_claimed')
  assert.equal(nextStep.length, 1)
  assert.notEqual(nextStep[0].id, claimed.id)
})

test('a delayed timer emits only the newest crossed-interval reminder', () => {
  const { binding, nextStep } = reminderFixture()
  deliverRuntimeReminder(binding, 1020)

  assert.equal(deliverRuntimeReminder(binding, 1105), 'replaced')
  assert.equal(nextStep.length, 1)
  assert.equal(binding.nextReminderMs, 120)
  assert.equal(binding.records.at(-1).data.crossed_intervals, 5)
})

test('settled activations never enqueue a runtime reminder', () => {
  const { binding, nextStep } = reminderFixture()
  delete binding.activationId

  assert.equal(deliverRuntimeReminder(binding, 1100), false)
  assert.equal(nextStep.length, 0)
})

test('a disabled reminder interval never enqueues, records or advances an advisory', () => {
  for (const reminderIntervalMs of [0, -20000, undefined]) {
    const { binding, nextStep } = reminderFixture()
    binding.reminderIntervalMs = reminderIntervalMs
    binding.nextReminderMs = reminderIntervalMs

    assert.equal(deliverRuntimeReminder(binding, 60_000_000), false, `interval ${reminderIntervalMs}`)
    assert.equal(nextStep.length, 0, `interval ${reminderIntervalMs}`)
    assert.equal(binding.pendingReminder, undefined, `interval ${reminderIntervalMs}`)
    assert.equal(binding.nextReminderMs, reminderIntervalMs, `interval ${reminderIntervalMs}`)
    assert.deepEqual(binding.records, [], `interval ${reminderIntervalMs}`)
    assert.equal(binding.traceRevision, 0, `interval ${reminderIntervalMs}`)
  }
})

test('a disabled interval arms no timer when the activation starts', async () => {
  const { binding, nextStep } = reminderFixture()
  binding.reminderIntervalMs = 0
  binding.nextReminderMs = 0

  armRuntimeReminder(binding)
  await new Promise(resolve => setTimeout(resolve, 25))

  assert.equal(binding.reminderTimer, undefined)
  assert.equal(binding.activationStartedAt, undefined)
  assert.equal(nextStep.length, 0)
  assert.deepEqual(binding.records, [])
})

test('a late terminal callback cannot clear a newer activation', () => {
  const binding = { activationId: 'activation-new' }
  assert.equal(clearActivationIfCurrent(binding, 'activation-old'), false)
  assert.equal(binding.activationId, 'activation-new')
  assert.equal(clearActivationIfCurrent(binding, 'activation-new'), true)
  assert.equal(binding.activationId, undefined)
})

test('tool callback ids are stable per DSH call and separated by purpose', () => {
  const first = stableBridgeToolId('event', 'dsh-session', 'call-1')
  assert.equal(first, stableBridgeToolId('event', 'dsh-session', 'call-1'))
  assert.notEqual(first, stableBridgeToolId('request', 'dsh-session', 'call-1'))
  assert.notEqual(first, stableBridgeToolId('event', 'dsh-session', 'call-2'))
})

test('stopping an activation clears its timer and pending reminder', async () => {
  const { binding, nextStep } = reminderFixture()
  deliverRuntimeReminder(binding, 1020)
  binding.reminderTimer = setTimeout(() => assert.fail('cleared timer fired'), 1000)
  binding.reminderTimer.unref()

  stopRuntimeReminder(binding, true)
  await new Promise(resolve => setImmediate(resolve))

  assert.equal(binding.reminderTimer, undefined)
  assert.equal(binding.activationStartedAt, undefined)
  assert.equal(binding.pendingReminder, undefined)
  assert.equal(nextStep.length, 0)
})
