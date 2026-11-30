/** Typed, owner-scoped projection readers prepared once during bridge startup. */
import type { ProjectionHandle } from '@deepseek-ai/dsh-session-projection'
import { voiceContextProjection } from './image-history.js'
import { taskDeliveryProjection } from './task-delivery.js'
import { voiceBoundaryProjection } from './session-lifecycle.js'
import type { Context } from '../shared/services.js'

type State<D> = D extends { init: () => infer S } ? S : never
export interface VoiceProjections {
  context: ProjectionHandle<State<typeof voiceContextProjection>>
  deliveries: ProjectionHandle<State<typeof taskDeliveryProjection>>
  boundary: ProjectionHandle<State<typeof voiceBoundaryProjection>>
}
declare module '@deepseek-ai/cordis' {
  interface Context { voiceProjections: VoiceProjections }
}
export async function registerVoiceProjections(ctx: Context): Promise<void> {
  const [context, deliveries, boundary] = await Promise.all([
    ctx.sessionProjections.register(voiceContextProjection),
    ctx.sessionProjections.register(taskDeliveryProjection),
    ctx.sessionProjections.register(voiceBoundaryProjection),
  ])
  ctx.provide('voiceProjections', { context, deliveries, boundary })
}
