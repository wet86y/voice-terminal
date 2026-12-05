import type { Context } from '../shared/services.js'
/** Bridge assembly（桥接装配）：组合组件，持有唯一绑定表与释放入口。 */
import { TOKEN } from '../shared/protocol.js'
import { CALLBACK_ORIGIN } from '../shared/environment.js'
import { BRIDGE_NAME } from '../shared/identity.js'
import { initializeVoiceTerminalSettings } from './settings.js'
import { registerSessionEvents, stopRuntimeActivity } from './events.js'
import { createBridgeRoute } from './http.js'
import { stopRuntimeReminder } from './context.js'
import { ownedBinding, registerExtendedActivity } from './runtime-details.js'
import { NativeApprovalTools } from './native-approval-tools.js'
import { registerVoiceProjections } from './projections.js'
import { registerVoiceImageSummaryGuard } from './images.js'
import { VoiceObservationRuntime } from './observation-runtime.js'
import type { Binding, Config, RetiredBinding } from './contracts.js'
import { VoiceSessionContexts } from '../shared/voice-session-context.js'
export type { Config } from './contracts.js'
export const name = BRIDGE_NAME
export const inject = ['webServer', 'agents', 'sessions', 'sessionPersistence', 'sessionProjections', 'agentPresets', 'agentDefaultModel', 'llm', 'attachments', 'sessionTitle', 'settings', 'credentials', 'workspaceRegistry', 'loader', 'approval', 'jobs', 'tools', 'deviceControl', 'subagents']

export async function apply(ctx: Context, config: Config): Promise<void> {
  ctx.provide('voiceSessionContexts', new VoiceSessionContexts())
  if (!TOKEN) throw new Error('VOICE_DSH_BRIDGE_TOKEN is required')
  if (!CALLBACK_ORIGIN.startsWith('http://127.0.0.1:')) throw new Error('VOICE_DSH_CALLBACK_ORIGIN must be loopback HTTP')
  if (!config.routePrefix.startsWith('/') || config.routePrefix.endsWith('/')) throw new Error('invalid routePrefix')
  const bindings = new Map<string, Binding>()
  const nativeTools = new NativeApprovalTools(ctx)
  const retiredBindings = new Map<string, RetiredBinding>() // retiredBindings（仅供旧回执去重的退役身份）。
  ctx.on('agent/pre-step', (payload, next) => {
    const binding = bindings.get(String(payload.agent.id))
    return binding && (binding.state !== 'active' || binding.runtimePrepared)
      ? Promise.resolve({ kind: 'reject' as const }) : next()
  })
  const observationRoot = process.env.VOICE_DSH_OBSERVATION_ROOT
  const observations = observationRoot ? new VoiceObservationRuntime(ctx, bindings, observationRoot) : undefined
  await registerVoiceProjections(ctx)
  registerVoiceImageSummaryGuard(ctx, bindings)
  let startupError: unknown
  const settingsReady = initializeVoiceTerminalSettings(ctx, config).catch((error) => {
    startupError = error
    console.error('[voice-shadow-bridge] plugin settings or default workspace initialization failed', error)
    throw error
  })
  // The same rejected promise is surfaced to each attempted voice open below;
  // observe it here as well so a failed first boot does not become an unhandled rejection.
  void settingsReady.catch(() => undefined)

  registerSessionEvents(ctx, bindings)
  registerExtendedActivity(ctx, bindings, nativeTools)
  const delegated = new Map<string, Binding>()
  ctx.on('subagent/start', info => {
    const agent = ctx.agents.get(info.id)
    const source = agent ?? ctx.agents.get(info.parentSessionId)
    const binding = source && ownedBinding(ctx, bindings, source)
    if (binding?.activationId && binding.handle) {
      const root = binding.handle.agent
      delegated.set(info.runId, binding)
      const active = binding.nativeJobs ??= new Map()
      active.set(info.runId, () => ctx.subagents.interrupt(info.id, { kind: 'ancestor', agent: root }))
    }
    if (agent && binding && binding.handle?.agent !== agent) {
      nativeTools.install(agent, binding)
      const parent = ctx.agents.get(info.parentSessionId)
      if (parent && binding.activationId) binding.execution?.inherit(parent, agent, binding.activationId)
      binding.approvalJobs?.installResultTool(agent.ctx)
    }
  })
  ctx.on('subagent/end', ({ runId }) => {
    delegated.get(runId)?.nativeJobs?.delete(runId)
    delegated.delete(runId)
  })

  const route = createBridgeRoute(ctx, config, bindings, settingsReady, () => startupError, retiredBindings, nativeTools, observations)
  ctx.effect(() => {
    const dispose = ctx.webServer.register(route)
    return async () => {
      dispose()
      const closing = [...bindings.values()]
      for (const binding of closing) {
        binding.state = 'retired'
        stopRuntimeReminder(binding, true)
        stopRuntimeActivity(binding)
      }
      try {
        const contexts = await Promise.allSettled(closing.map(binding => binding.contextPort?.closing('unload')))
        await Promise.all(closing.map(binding => binding.callbacks?.dispose()))
        const failure = contexts.find(outcome => outcome.status === 'rejected')
        if (failure) throw failure.reason
      } finally {
        await observations?.close()
        bindings.clear()
        retiredBindings.clear()
      }
    }
  }, `voice-terminal-shadow-bridge: ${config.routePrefix}`)
}
