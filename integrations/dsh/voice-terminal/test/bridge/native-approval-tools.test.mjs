import assert from 'node:assert/strict'
import test from 'node:test'
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'
import { NativeApprovalTools } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/native-approval-tools.js'

const hostRequire = createRequire(new URL('../../../../../.local/build/dsh/source/packages/boot/plugin-manager/package.json', import.meta.url))
const { approveEscalation } = await import(pathToFileURL(hostRequire.resolve('@deepseek-ai/dsh-sandbox')).href)

function fixture(mode) {
  const listeners = new Map(), tools = new Map(), jobs = [], reasons = [], guards = []
  let executions = 0, sequence = 0, native
  const signal = new AbortController().signal
  const agent = {
    id: 'root', session: { id: 'root' }, model: { current: () => ({ provider: 'test', model: 'test' }) },
    inject() {}, followup() {
      queueMicrotask(() => listeners.get('agent/pre-step')({ agent, signal }, async () => {}))
    },
    ctx: { plugin() {}, effect() {}, tools: {
      get: name => tools.get(name), register: tool => tools.set(tool.name, tool), guard: guard => guards.push(guard),
      async resolve() { return { dispose() {} } },
      async execute({ calls }) {
        const results = []
        for (const call of calls) {
          const value = await tools.get(call.name).execute(JSON.parse(call.arguments), { agent, signal, callId: call.id })
          results.push({ callId: call.id, result: { isError: false, value, content: [{ type: 'text', text: value }] } })
        }
        return { results, additionalContexts: [] }
      },
    } },
  }
  const context = {
    on: (name, listener) => listeners.set(name, listener), agents: { list: () => [agent] },
    get: name => name === 'sandboxPolicy' ? { resolve: () => ({ mode }) }
      : name === 'workingDirectory' ? { get: () => process.cwd() } : undefined,
  }
  const binding = { state: 'active', activationId: 'activation', epoch: 1, dshSessionId: 'root',
    approvalJobs: { submit(_exec, spec) {
      jobs.push(spec)
      return { job_id: 'job-' + jobs.length, approval_id: 'approval', request_id: 'request', status: 'waiting_approval' }
    } },
  }
  tools.set('plugin_manager', {
    name: 'plugin_manager', description: 'Manage plugins.', parameters: {},
    output: { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: value }] },
    async execute(args, exec) {
      // Use the pinned host's actual escalation helper and the management
      // tool's exact reason format, without accessing a real profile.
      await approveEscalation({ requestedMode: 'danger-full-access', effectiveMode: mode,
        subject: 'plugin management operation',
        justification: `plugin_manager ${JSON.stringify(args)}. Profile changes persist across sessions; installed Host code runs outside the workspace sandbox.`,
      }, { agent, callId: exec.callId, toolName: 'plugin_manager', signal,
        approver: { async request(request) {
          reasons.push(request.reason)
          return native.decideNative(agent, request.callId, request.toolName, request.reason) ?? 'unavailable'
        } },
      })
      executions++
      return JSON.stringify({ entries: ['synthetic-plugin'] })
    },
  })
  native = new NativeApprovalTools(context)
  agent.ctx.get = context.get
  agent.ctx.on = context.on
  agent.ctx.workspaceRegistry = {list: () => []}
  // The real agent/created hook runs before the bridge receives its handle.
  native.install(agent, binding)
  binding.handle = { agent }
  return {
    jobs, reasons, guards, agent, binding,
    executions: () => executions,
    call: args => tools.get('plugin_manager').execute(args, { agent, signal, callId: 'call-' + ++sequence }),
  }
}

test('plugin_manager uses one asynchronous grant under restricted permissions, then resumes the original tool', async () => {
  const f = fixture('workspace-write')
  const receipt = await f.call({ action: 'list_plugins' })
  assert.equal(receipt.status, 'waiting_approval')
  assert.equal(f.executions(), 0)
  assert.equal(f.jobs.length, 1)
  const result = await f.jobs[0].execute(new AbortController().signal)
  assert.equal(f.executions(), 1)
  assert.equal(f.reasons.length, 1)
  assert.deepEqual(JSON.parse(result.value).entries, ['synthetic-plugin'])
})

test('plugin_manager with full execution permissions uses the original result without any functional approval', async () => {
  const f = fixture('danger-full-access')
  assert.deepEqual(JSON.parse(await f.call({ action: 'list_plugins' })).entries, ['synthetic-plugin'])
  assert.equal(f.executions(), 1)
  assert.equal(f.jobs.length, 0)
  assert.equal(f.reasons.length, 0)
})

test('Voice activations route questions to Voice, while independent console questions remain available', () => {
  const f = fixture('workspace-write')
  const ask = { agent: f.agent, name: 'ask_user_question' }
  assert.ok(f.guards.some(guard => String(guard(ask) ?? '').includes('request_user_input')))
  f.binding.activationOrigin = 'schedule'
  assert.ok(f.guards.every(guard => !guard(ask)))
  f.binding.activationOrigin = 'voice'
  delete f.binding.activationId
  assert.ok(f.guards.every(guard => !guard(ask)))
})
