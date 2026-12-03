import assert from 'node:assert/strict'
import test from 'node:test'
import { installImageCapabilityGuard } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/images.js'
import { installObservationTools } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/observation-tools.js'
import { OBSERVATION_MARKER, OBSERVATION_PROVIDER } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/observation-reference.js'

function fixture(provider, queryResult = { cycle_id: 'cycle-1', assets: [] }) {
  const tools = new Map(), callbacks = []
  const agent = { model: { current: () => ({ provider, model: 'selected-model' }) } }
  const binding = {
    voiceSessionId: 'voice-session', dshSessionId: 'dsh-session', epoch: 1,
    callbacks: { async send(path, payload) {
      callbacks.push({ path, payload })
      return { protocol_version: '2.0', result: 'accepted',
        query_result: typeof queryResult === 'function' ? queryResult(payload.parameters) : queryResult }
    } },
  }
  const ctx = { tools: { register(tool) { tools.set(tool.name, tool) } } }
  installObservationTools(ctx, binding, () => 'activation-1')
  const exec = { agent, callId: 'tool-call', signal: new AbortController().signal }
  return { tools, callbacks, binding, agent, exec }
}

test('MiniMax receives a corrective recall error before callback or image marker, then text-only inference can continue', async () => {
  const f = fixture('minimax-cn')
  const recall = f.tools.get('recall_observation')
  await assert.rejects(recall.execute({ at: '', start: '', end: '', offset: 0, limit: 8 }, f.exec), /切换到 DeepSeek 官方视觉模型/u)
  assert.equal(f.callbacks.length, 0)

  // The tool error is ordinary text and contains no observation reference, so
  // the existing final-route guard lets the next MiniMax text request proceed.
  let guard, continued = 0
  installImageCapabilityGuard({
    on(event, handler) { if (event === 'llm/stream') guard = handler },
    llm: { async resolveModelInfo() { throw new Error('text-only continuation must not resolve image capabilities') } },
  }, f.binding)
  const messages = [{ role: 'tool', content: [{ type: 'text', text: 'Error: 周期图片回顾需要切换视觉模型。' }] }]
  const next = async function* () { continued++; yield { type: 'text-delta', text: '继续处理' } }
  const chunks = []
  for await (const chunk of guard({ provider: 'minimax-cn', model: 'MiniMax-M3.1-Flash', messages,
    signal: f.exec.signal }, next)) chunks.push(chunk)
  assert.equal(continued, 1)
  assert.equal(chunks[0].text, '继续处理')
})

test('DeepSeek observation route returns the cycle reference, while interaction originals remain available on MiniMax', async () => {
  const deepseek = fixture(OBSERVATION_PROVIDER)
  const recall = deepseek.tools.get('recall_observation')
  const value = await recall.execute({ at: '', start: '', end: '', offset: 0, limit: 8 }, deepseek.exec)
  assert.equal(deepseek.callbacks.length, 1)
  assert.equal(deepseek.callbacks[0].payload.query, 'observation')
  const rendered = recall.output.render({}, value)
  assert.equal(rendered.some(block => block.type === 'text' && block.text.startsWith(OBSERVATION_MARKER)), true)

  const minimax = fixture('minimax-cn', { items: [], next_seq: null })
  const readOriginals = minimax.tools.get('read_interaction_originals')
  const result = await readOriginals.execute({ item_id: '', start: '', end: '', start_seq: 1, start_offset: 0, limit: 32 }, minimax.exec)
  assert.equal(minimax.callbacks.length, 1)
  assert.equal(minimax.callbacks[0].payload.query, 'interaction')
  assert.equal(readOriginals.output.render({}, result).some(block => block.type !== 'text'), false)
})


test('交互原文大页可逐字还原，下一页沿用最后一条原文的字符偏移', async () => {
  const items = Array.from({ length: 8 }, (_, i) => {
    const text = '相同的“原话”\n📁'
    const end = Array.from(text).length
    return { sequence: i + 1, item_id: `${i + 1}:0:${end}`, role: i % 2 ? 'user' : 'assistant',
      at: i === 0 ? null : '2026-12-03T12:00:00.123+08:00', start_offset: 0, end_offset: end, text }
  })
  const cursor = { start_seq: 8, start_offset: items[7].end_offset }
  const first = { items, next_cursor: cursor }
  const end = cursor.start_offset + 1
  const last = { items: [{ ...items[7], item_id: `8:${cursor.start_offset}:${end}`,
    start_offset: cursor.start_offset, end_offset: end, text: '。' }], next_cursor: null }
  const f = fixture(OBSERVATION_PROVIDER, params => params.start_offset === 0 ? structuredClone(first) : last)
  const read = f.tools.get('read_interaction_originals')
  const args = { item_id: '', start: '', end: '', start_seq: 1, start_offset: 0, limit: 8 }
  const value = await read.execute(args, f.exec)
  const format = envelope => JSON.parse(read.output.render(args, envelope)[0].text)
  const seen = format(value)
  assert.deepEqual(value.query_result, first)
  const { columns, rows } = seen.query_result.items
  assert.deepEqual(columns, ['sequence', 'item_id', 'role', 'at', 'start_offset', 'end_offset', 'text'])
  const restored = rows.map(cells => Object.fromEntries(columns.map((key, index) => [key, cells[index]])))
  assert.deepEqual({ ...seen, query_result: { ...seen.query_result, items: restored } }, value)
  const more = await read.execute({ ...args, ...seen.query_result.next_cursor }, f.exec)
  assert.deepEqual(f.callbacks.at(-1).payload.parameters, { ...args, ...cursor })
  assert.deepEqual(format(more).query_result, last)
  for (const envelope of [
    { ...value, result: 'failed' },
    { ...value, query_result: { ...first, items: [...items.slice(0, 7), { ...items[7], new_fact: 0 }] } },
  ]) assert.deepEqual(format(envelope), envelope)
})

test('public observation point uses the bound shared callback and keeps metadata textual', async () => {
  const f = fixture(OBSERVATION_PROVIDER, { changed: true, attention_points: [] })
  const tool = f.tools.get('record_observation_point')
  const args = { operation: 'set', point_key: 'checkpoint', at: '2026-12-01T12:00:00.000+08:00', focus: '完成状态' }
  const result = await tool.execute(args, f.exec)
  assert.equal(f.callbacks[0].payload.query, 'observation_point')
  assert.deepEqual(f.callbacks[0].payload.parameters, args)
  assert.equal(f.callbacks[0].payload.voice_session_id, 'voice-session')
  assert.equal(f.callbacks[0].payload.activation_id, 'activation-1')
  assert.equal(tool.output.render({}, result).every(block => block.type === 'text'), true)
})
