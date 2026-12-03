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
    manual: new Map(),
    async *manualSummary(options) {
      const target = this.manual.get(options.sessionId)
      assert.ok(JSON.stringify(options.messages).includes(target.tail), '最后一条原文进入本会话的全量摘要')
      target.entered.resolve()
      await target.release
      yield { type: 'block-start', index: 0, blockType: 'text' }
      yield { type: 'block-end', index: 0, block: { type: 'text', text: '本次全量摘要已覆盖末尾。' } }
      yield { type: 'finish', reason: { kind: 'stop' } }
    },
    async verifyManual(root, monitor, card, compact) {
      const release = Promise.withResolvers()
      const count = agent => agent.session.snapshotEvents().filter(event => event.type === 'compaction/summary').length
      const agents = [root, monitor]
      await Promise.all(agents.map(agent => agent.whenIdle()))
      const before = [...agents, card].map(count)
      for (const agent of agents) {
        const tail = '手动压缩末条-' + agent.id
        agent.session.append('user/message', { id: randomUUID(), role: 'user', source: { kind: 'user' },
          content: [{ type: 'text', text: tail + 'S'.repeat(12_000) }] }, { surfaceOp: 'append' })
        this.manual.set(agent.id, { tail, entered: Promise.withResolvers(), release: release.promise })
      }
      let timer
      const done = compact()
      try {
        await Promise.race([Promise.all([...this.manual.values()].map(target => target.entered.promise)),
          done.then(value => { throw Error('未完成两端摘要就返回 ' + JSON.stringify(value)) }),
          new Promise((_, reject) => { timer = setTimeout(() => reject(Error('根会话和监控未独立启动压缩')), 6000) })])
        assert.deepEqual([...agents, card].map(count), before)
        release.resolve()
        const receipt = await done
        assert.deepEqual(receipt.outcomes, { root: 'published', monitor: 'published' }, JSON.stringify(receipt))
        assert.deepEqual([...agents, card].map(count), [before[0] + 1, before[1] + 1, before[2]])
        for (const agent of agents) {
          const messages = JSON.stringify(agent.session.deriveMessages())
          assert.ok(messages.includes('本次全量摘要已覆盖末尾') && !messages.includes(this.manual.get(agent.id).tail))
        }
      } finally { clearTimeout(timer); release.resolve(); this.manual.clear() }
    },
    async *monitorSummary(options) {
      summaries.monitor++
      if (this.idleMonitor) {
        assert.equal(options.sessionId, this.idleMonitor.id)
        this.idleMonitor.entered.resolve()
        await this.idleMonitor.release.promise
        yield { type: 'block-start', index: 0, blockType: 'text' }
        yield { type: 'block-end', index: 0, block: { type: 'text', text: '静默监控摘要。' } }
        yield { type: 'finish', reason: { kind: 'stop' } }
        return
      }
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
    async verify(monitor, worker, card, research, waitTask, idle) {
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
        seed(monitor, '监控静默前缀' + 'M'.repeat(16_000))
        seed(monitor, '监控静默尾段' + 'N'.repeat(180_000))
        probe.idleMonitor = { id: monitor.id, entered: Promise.withResolvers(), release: Promise.withResolvers() }
        // 宿主的 projectedTokens 含请求之后的节点增量，用实际投影核对两侧样本。
        const monitorPressure = () => {
          const pressure = monitor.ctx.sessionProjections.cachedSnapshot(monitor.session, ['contextPressure'])?.values.contextPressure
          return (pressure?.projectedTokens ?? pressure?.pressureTokens ?? monitor.ctx.tokenMeter.measure(monitor.session).totalTokens)
            / Math.min(monitor.session.requestContext()?.contextWindow ?? pressure?.contextWindow ?? Infinity, 272 * 1024)
        }
        probe.pressure = 80_000
        await round()
        assert.ok(monitorPressure() <= .35, '低于静默阈值的监控实际输入占比 ' + monitorPressure())
        await idle()
        await tick()
        assert.deepEqual(summaries, { monitor: 1, card: 1 })
        probe.pressure = 110_000
        await round()
        assert.ok(monitorPressure() > .35 && monitorPressure() < .8, '只超过静默阈值的监控实际输入占比 ' + monitorPressure())
        await idle()
        clearTimeout(timer)
        await Promise.race([probe.idleMonitor.entered.promise, new Promise((_, reject) => {
          timer = setTimeout(() => reject(Error('监控未按自己的 35% 预算压缩')), 6000)
        })])
        probe.pressure = 100
        await round()
        assert.equal(checkpointCount(monitor), 1)
        probe.idleMonitor.release.resolve()
        await tick()
        await round()
        assert.equal(checkpointCount(monitor), 2)
        assert.equal(checkpointCount(worker), 1)
        assert.deepEqual(summaries, { monitor: 2, card: 1 })
      } finally {
        clearTimeout(timer); release.resolve(); probe.idleMonitor?.release.resolve()
        delete probe.idleMonitor; probe.pressure = undefined
      }
    },
  }
  return probe
}
