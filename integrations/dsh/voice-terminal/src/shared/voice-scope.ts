/** Voice scope（语音来源作用域）：桥接与唤醒工具共用身份，不建立组件间反向依赖。 */
import type { Agent } from '@deepseek-ai/dsh-agent'

export const VOICE_CONTEXT_TOKENS = 512 * 1024

interface VoiceScopeSource {
  voiceSessionId: string // voiceSessionId（当前语音身份）。
  epoch: number // epoch（当前上下文代次）。
}
const scopes = new WeakMap<Agent, VoiceScopeSource>()

export function registerVoiceScope(agent: Agent, scope: VoiceScopeSource): void {
  scopes.set(agent, scope)
}

/** 工具开始时冻结身份；等待交接锁的迟到事件仍携带原代次。 */
export function voiceScope(agent: Agent): { voice_session_id: string; epoch: number } | undefined {
  const scope = scopes.get(agent)
  return scope ? { voice_session_id: scope.voiceSessionId, epoch: scope.epoch } : undefined
}
