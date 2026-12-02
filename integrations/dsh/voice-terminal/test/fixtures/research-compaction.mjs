import assert from 'node:assert/strict'
import { randomUUID } from 'node:crypto'
import { setImmediate as tick } from 'node:timers/promises'

/** Keep the real research sessions, provider routing and DSH node replacement; only model outputs are simulated. */
export function researchCompactionProbe() {
  const monitorStarted = Promise.withResolvers(), cardStarted = Promise.withResolvers(), release = Promise.withResolvers()
  const replies = { monitor: '监控已核对事实和任务状态。', card: '卡片已核对来源 https://example.com。' }
  const summaries = { monitor: 0, card: 0 }
  const probe = {
    // Outside the probe the ordinary fixture uses its own deterministic usage.
    pressure: undefined,
    async *monitorSummary(options) {
      summaries.monitor++
      const history = JSON.stringify(options.messages)
      assert.match(history, /监控独有的旧事实/u)
      assert.doesNotMatch(history, /卡片独有的旧事实|监控保留尾段/u)
      monitorStarted.resolve()
      await release.promise
      yield { type: 'block-start', index: 0, blockType: 'text' }
      yield { type: 'block-end', index: 0, block: { type: 'text', text: replies.monitor } }
      yield { type: 'finish', reason: { kind: 'stop' } }
    },
    async cardSummary(body) {
      summaries.card++
      assert.equal(body.tools, undefined)
      assert.deepEqual(body.tool_choice, { type: 'none' })
      assert.equal(body.model, 'deepseek-flash')
      const history = JSON.stringify(body.messages)
      assert.match(history, /卡片独有的旧事实/u)
      assert.doesNotMatch(history, /监控独有的旧事实|卡片保留尾段|当前任务须保留原文/u)
      cardStarted.resolve()
      await release.promise
      const events = [
        { type: 'message_start', message: { role: 'assistant', model: body.model, usage: { input_tokens: 100, output_tokens: 0 } } },
        { type: 'content_block_start', index: 0, content_block: { type: 'text', text: '' } },
        { type: 'content_block_delta', index: 0, delta: { type: 'text_delta', text: replies.card } },
        { type: 'content_block_stop', index: 0 },
        { type: 'message_delta', delta: { stop_reason: 'end_turn' }, usage: { output_tokens: 12 } }, { type: 'message_stop' },
      ]
      return new Response(events.map(event => 'data: ' + JSON.stringify(event) + '\n\n').join(''), { headers: { 'content-type': 'text/event-stream' } })
    },
    async verify(monitor, worker, card, research, waitTask) {
      const seed = (agent, value) => agent.session.append('user/message', { id: randomUUID(), role: 'user',
        source: { kind: 'user' }, content: [{ type: 'text', text: value }] }, { surfaceOp: 'append' })
      const checkpointCount = agent => agent.session.snapshotEvents().filter(event => event.type === 'compaction/summary').length
      const round = async () => {
        const before = (await research({ action: 'read', id: card })).value
        const next = await research({ action: 'continue', id: card, revision: before.revision, query: '当前任务须保留原文' })
        const completed = await waitTask(next.value.task.id)
        assert.equal(completed.status, 'completed', JSON.stringify(completed))
        await monitor.whenIdle()
      }
      let timer
      try {
        await monitor.whenIdle()
        for (const [agent, role] of [[worker, '卡片'], [monitor, '监控']]) {
          seed(agent, role + '独有的旧事实' + 'A'.repeat(16_000))
          seed(agent, role + '保留尾段' + 'B'.repeat(180_000))
        }
        probe.pressure = 180_000
        await round()
        await tick()
        assert.deepEqual(summaries, { monitor: 0, card: 0 })
        probe.pressure = 222_822
        await round()
        await Promise.race([Promise.all([monitorStarted.promise, cardStarted.promise]),
          new Promise((_, reject) => { timer = setTimeout(() => reject(Error('272K 的 80% 未启动两个后台摘要 ' + JSON.stringify(summaries))), 6000) })])
        assert.equal(checkpointCount(monitor) + checkpointCount(worker), 0)
        probe.pressure = 100
        release.resolve()
        // The worker's streamed HTTP response and the monitor's LLM stream settle independently.
        await tick()
        await round()
        for (const [agent, role, reply] of [[worker, '卡片', replies.card], [monitor, '监控', replies.monitor]]) {
          assert.equal(checkpointCount(agent), 1, role + '只发布本会话的摘要')
          const visible = JSON.stringify(agent.session.deriveMessages())
          assert.ok(visible.includes(reply) && visible.includes(role + '保留尾段'))
          assert.ok(!visible.includes(role + '独有的旧事实'))
          assert.ok(JSON.stringify(agent.session.snapshotEvents()).includes(role + '独有的旧事实'))
        }
        assert.deepEqual(summaries, { monitor: 1, card: 1 })
      } finally { clearTimeout(timer); release.resolve(); probe.pressure = undefined }
    },
  }
  return probe
}
