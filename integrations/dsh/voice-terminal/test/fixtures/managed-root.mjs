import assert from 'node:assert/strict'
import { randomUUID } from 'node:crypto'
import { setImmediate as tick } from 'node:timers/promises'

async function reached(promise, label) {
  let timer
  try { return await Promise.race([promise, new Promise((_, reject) => { timer = setTimeout(() => reject(Error(label)), 7000) })]) }
  finally { clearTimeout(timer) }
}

export async function settleTerminalDeliveries(ctx, agent) {
  for (const job of ctx.jobs.list(agent.id)) {
    if (job.kind === 'voice-tool' && job.label === 'return_shadow_result' && job.status === 'running') {
      assert.equal((await ctx.jobs.wait(job.id, 5000, agent.id)).status, 'completed')
    }
  }
}

/** Two independently gated producers exercise the real Loader, job controller and compaction transaction. */
export function managedRootProbe(llm) {
  const id = 'dsh-managed-root-probe'
  const slow = Promise.withResolvers(), independent = Promise.withResolvers()
  const summary = Promise.withResolvers(), summarizing = Promise.withResolvers(), ack = Promise.withResolvers()
  const cancelled = Promise.withResolvers(), failedSummary = Promise.withResolvers()
  const idleStarted = Promise.withResolvers(), releaseIdle = Promise.withResolvers()
  const killStarted = Promise.withResolvers(), releaseKill = Promise.withResolvers(), killDelivered = Promise.withResolvers()
  let phase = 'tools', steps = 0, slowCalls = 0, summaries = 0, lastSummaryInput = ''
  const slowCallId = llm.ToolCallId(randomUUID())
  const killTargetCall = llm.ToolCallId(randomUUID())

  function* call(name, args, index = 0, callId = llm.ToolCallId(randomUUID())) {
    const raw = JSON.stringify(args)
    yield { type: 'block-start', index, blockType: 'tool-call' }
    yield { type: 'tool-call-delta', index, id: callId, name, argumentsDelta: raw }
    yield { type: 'block-end', index, block: { type: 'tool-call', id: callId, name, arguments: raw } }
  }
  function* text(value) {
    yield { type: 'block-start', index: 0, blockType: 'text' }
    yield { type: 'text-delta', index: 0, text: value }
    yield { type: 'block-end', index: 0, block: { type: 'text', text: value } }
  }

  return {
    id,
    async *stream(options) {
      if (options.purpose === 'compaction') {
        summaries++
        if (phase === 'idle-high') { idleStarted.resolve(); await releaseIdle.promise }
        if (phase === 'failure') { failedSummary.resolve(); throw Error('模拟摘要供应方中断') }
        lastSummaryInput = JSON.stringify(options.messages)
        summarizing.resolve()
        await summary.promise
        yield* text('用户约定周五回访，已完成的事项沿原回执记录。')
        yield { type: 'finish', reason: { kind: 'stop' } }
        return
      }
      let tools = true
      if (phase === 'tools' && steps === 0) {
        steps++
        yield* call('voice_slow_probe', {}, 0, slowCallId)
        yield* call('voice_independent_probe', {}, 1)
      } else if (phase === 'tools' && steps++ === 1) {
        yield* call('voice_slow_probe', {}, 0, slowCallId)
      } else if (phase === 'tools') {
        tools = false
        yield* text('等待已有作业。')
      } else if (phase === 'start-kill') {
        phase = 'request-kill'
        yield* call('voice_kill_probe', {}, 0, killTargetCall)
      } else if (phase === 'request-kill') {
        const receipt = options.messages.findLast(message => message.role === 'tool' && message.toolCallId === killTargetCall)
        phase = 'killing'
        yield* call('job_kill', { job_id: JSON.parse(receipt.content[0].text).job_id })
      } else if (phase === 'killing') {
        tools = false
        yield* text('等待取消结算。')
      } else if (phase === 'cancel') {
        phase = 'waiting-cancel'
        yield* call('voice_cancel_probe', {})
      } else if (phase === 'waiting-cancel') {
        tools = false
        yield* text('等待取消的作业。')
      } else {
        yield* call('return_shadow_result', { text: '根会话验收 ' + phase })
      }
      yield { type: 'usage', usage: { inputTokens: phase === 'idle-low' ? 183_500 : phase === 'idle-high' ? 183_501 : ['high', 'failure'].includes(phase) ? 419_430 : 200, outputTokens: 10 } }
      yield { type: 'finish', reason: { kind: tools ? 'tool-calls' : 'stop' } }
    },
    receipt(body) {
      if (body.event?.text === '根会话验收 done') ack.resolve()
      if (body.event?.text === '根会话验收 killed') killDelivered.resolve()
    },
    async verify(ctx, api, prefix, envelope, defineTool) {
      const request = extra => ({ ...envelope(), voice_session_id: 'voice-managed-root-probe', dsh_session_id: id, ...extra })
      assert.equal((await api(prefix + 'session.open', request())).result, 'accepted')
      const agent = ctx.agents.get(id)
      const register = (name, execute) => agent.ctx.tools.register(defineTool({ name, description: name, parameters: {},
        output: { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: value }] }, execute }))
      register('voice_slow_probe', async () => { slowCalls++; await slow.promise; return '原作业的真实结果' })
      register('voice_independent_probe', async () => { independent.resolve(); return '独立操作已执行' })
      register('voice_cancel_probe', (_args, exec) => new Promise((_, reject) => {
        exec.signal.addEventListener('abort', () => { cancelled.resolve(); reject(exec.signal.reason) }, { once: true })
      }))
      register('voice_kill_probe', async (_args, exec) => {
        exec.signal.addEventListener('abort', killStarted.resolve, { once: true })
        await releaseKill.promise
        return '取消后迟到的结果'
      })
      const wake = async () => {
        assert.equal((await api(prefix + 'wake', request({ activation_id: randomUUID(), context_revision: 0 }))).result, 'accepted')
        await agent.whenIdle()
        await settleTerminalDeliveries(ctx, agent)
      }
      const inject = value => agent.inject({ role: 'user', source: { kind: 'user' }, id: llm.MessageId(randomUUID()),
        content: [{ type: 'text', text: value }] })
      const results = () => agent.session.snapshotEvents().filter(event => event.type === 'tool/result')
      try {
        await wake()
        await reached(independent.promise, '慢工具挂起期间没有执行独立工具')
        const pending = results().find(event => event.data.message.content.some(block => block.text?.includes('"status":"running"')))
        assert.ok(pending, '慢调用已交回作业编号，独立操作和当前轮次能够先结束')
        const handle = JSON.parse(pending.data.message.content[0].text)
        assert.equal(ctx.jobs.get(handle.job_id, agent.id).status, 'running')
        assert.equal(slowCalls, 1)
        phase = 'done'
        slow.resolve()
        await reached(ack.promise, '慢工具未恢复到原激活并交付结果')
        await agent.whenIdle()
        assert.equal(ctx.jobs.get(handle.job_id, agent.id).status, 'completed')
        assert.equal(slowCalls, 1)

        phase = 'start-kill'
        await wake()
        await reached(killStarted.promise, '模型请求取消后未通知原工具')
        const target = ctx.jobs.list(agent.id).find(job => job.label === 'voice_kill_probe')
        assert.equal(target.status, 'stopping')
        phase = 'killed'
        releaseKill.resolve()
        await reached(killDelivered.promise, '原工具异步取消后未恢复激活并交付终态').catch(error => {
          const jobs = ctx.jobs.list(agent.id).map(({ label, status, detail }) => ({ label, status, detail }))
          throw new Error(error.message + ' ' + JSON.stringify(jobs), { cause: error })
        })
        await agent.whenIdle()
        await settleTerminalDeliveries(ctx, agent)
        assert.equal(ctx.jobs.get(target.id, agent.id).status, 'killed')

        phase = 'below'
        inject('早期约定周五回访' + '旧资料'.repeat(9000))
        inject('保留尾段原文' + 'T'.repeat(360_000))
        await wake()
        await tick()
        assert.equal(summaries, 0)
        phase = 'high'
        await wake()
        await reached(summarizing.promise, '达到 80% 后未启动后台摘要')
        assert.match(lastSummaryInput, /早期约定周五回访/u)
        assert.doesNotMatch(lastSummaryInput, /保留尾段原文/u)
        phase = 'during'
        inject('摘要生成时收到的新输入')
        await wake()
        assert.equal(agent.session.snapshotEvents().some(event => event.type === 'compaction/summary'), false)
        summary.resolve()
        await tick()
        phase = 'publish'
        await wake()
        assert.equal(summaries, 1)
        const history = agent.session.snapshotEvents()
        assert.equal(history.filter(event => event.type === 'compaction/summary').length, 1)
        assert.ok(history.some(event => event.type === 'user/message' && JSON.stringify(event.data).includes('早期约定周五回访')))
        const view = JSON.stringify(agent.session.deriveMessages())
        assert.match(view, /用户约定周五回访/u)
        assert.match(view, /保留尾段原文/u)
        assert.match(view, /摘要生成时收到的新输入/u)
        assert.doesNotMatch(view, /早期约定周五回访/u)
        phase = 'failure'
        inject('失败时应保留的尾段' + 'F'.repeat(360_000))
        await wake()
        await reached(failedSummary.promise, '未覆盖摘要失败路径')
        phase = 'cancel'
        await wake()
        assert.equal(agent.session.snapshotEvents().filter(event => event.type === 'compaction/summary').length, 1)
        assert.match(JSON.stringify(agent.session.deriveMessages()), /失败时应保留的尾段/u)
        const running = ctx.jobs.list(agent.id).find(job => job.label === 'voice_cancel_probe' && job.status === 'running')
        assert.ok(running)
        await api(prefix + 'session.cancel', request())
        await reached(cancelled.promise, '取消未传给原作业')
        assert.equal((await ctx.jobs.wait(running.id, 5000, agent.id)).status, 'killed')
        const compressed = () => agent.session.snapshotEvents().filter(event => event.type === 'compaction/summary').length
        const baseline = compressed(), attempts = summaries
        phase = 'idle-low'
        await wake()
        const low = await api(prefix + 'session.compact', request({ mode: 'idle' }))
        assert.deepEqual(low.outcomes, { root: 'dispatched', monitor: 'inactive' })
        await tick()
        assert.equal(summaries, attempts)
        phase = 'idle-high'
        await wake()
        await api(prefix + 'session.compact', request({ mode: 'idle' }))
        await reached(idleStarted.promise, '共同静默未按根会话自己的 35% 门槛分发')
        phase = 'during-idle'
        inject('静默摘要生成期间的新输入')
        await wake()
        assert.equal(compressed(), baseline)
        releaseIdle.resolve()
        await tick()
        await wake()
        assert.equal(compressed(), baseline + 1)
        assert.match(JSON.stringify(agent.session.deriveMessages()), /静默摘要生成期间的新输入/u)
      } finally {
        slow.resolve()
        releaseKill.resolve()
        releaseIdle.resolve()
        summary.resolve()
        await api(prefix + 'session.retire', request())
      }
    },
  }
}
