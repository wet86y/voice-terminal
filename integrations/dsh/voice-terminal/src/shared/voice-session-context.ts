/** Voice session context（语音会话公开上下文）：供独立组件订阅，关闭钩子必须等待。 */
import type { Agent } from '@deepseek-ai/dsh-agent'
import type { ToolDefinition } from '@deepseek-ai/dsh-tools'
import type { SessionCompactionSettings } from './compaction.js'
import { redactSensitive } from './protocol.js'
export interface VoiceSessionContext {
  readonly captureResearchFiles?: (paths: string[], exec: import('@deepseek-ai/dsh-tools').ToolRunContext) => Promise<import('./research-materials.js').ResearchMaterial[] | undefined>
  readonly compaction?: SessionCompactionSettings // 根会话实际挂载的预设配置，供私有会话复用。
  readonly registerResearchCards?: (tool: ToolDefinition) => () => void
  readonly root: Agent // root（当前根代理）。
  readonly rootId: string // rootId（持久根会话编号）。
  readonly voiceSessionId: string // voiceSessionId（语音身份）。
  readonly epoch: number // epoch（上下文代次）。
  readonly workspaceId: string // workspaceId（资料所属工作区）。
  readonly cwd: string // cwd（工作区绝对路径）。
}
export type VoiceContextReason = 'reset' | 'replace' | 'retire' | 'unload'
const privateResearchAgents = new WeakSet<Agent>()
/** 标记固定私有研究角色；普通子代理活动与静默交接不接管这条分支。 */
export function markPrivateResearchAgent(agent: Agent): void { privateResearchAgents.add(agent) }
export function isPrivateResearchAgent(agent: Agent): boolean { return privateResearchAgents.has(agent) }
export interface VoiceContextListener {
  opened(context: VoiceSessionContext): Promise<void>
  closing(context: VoiceSessionContext, reason: VoiceContextReason): Promise<void>
}
export class VoiceSessionContexts {
  private readonly roots = new Map<string, VoiceSessionContext>()
  private readonly listeners = new Set<VoiceContextListener>()
  current(): readonly VoiceSessionContext[] { return [...this.roots.values()] }
  async subscribe(listener: VoiceContextListener): Promise<() => void> {
    this.listeners.add(listener)
    try { for (const context of this.current()) await listener.opened(context) }
    catch (error) { this.listeners.delete(listener); throw error }
    return () => this.listeners.delete(listener)
  }
  async open(context: VoiceSessionContext, strict = false): Promise<void> {
    const snapshot = Object.freeze({ ...context })
    this.roots.set(context.rootId, snapshot)
    // 独立组件开启失败不破坏已建立的普通根会话；监听器负责回收自身半开作用域。
    for (const listener of this.listeners) {
      try { await listener.opened(snapshot) }
      catch (error) {
        console.error('[voice-session-context] 扩展组件开启失败：', redactSensitive(String(error)))
        if (strict) throw error
      }
    }
  }
  async close(rootId: string, reason: VoiceContextReason): Promise<void> {
    const context = this.roots.get(rootId)
    if (!context) return
    for (const listener of this.listeners) await listener.closing(context, reason)
    this.roots.delete(rootId)
  }
}
declare module '@deepseek-ai/cordis' { interface Context { voiceSessionContexts: VoiceSessionContexts } }
