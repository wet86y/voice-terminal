/** Research agent discovery（研究代理发现）：复用 DSH 原生目录、身份及层级投影。 */
import { resolveChildDepth, SUBAGENT_DESCRIPTOR_VERSION } from '@deepseek-ai/dsh-subagent'
import type { Agent, AgentOptions } from '@deepseek-ai/dsh-agent'
import type { Context } from '../shared/services.js'

export const RESEARCH_AGENT_PROVIDER = 'voice-terminal-presearch'

/** 固定研究角色由模块恢复；原生界面提供对话、轨迹和用量阅读，不另建通用输入入口。 */
export function publishResearchAgent(projections: Context['sessionProjections'], parent: Agent, child: Agent, label: string): void {
  const session = child.session
  if (session.header.parentSession !== parent.id) throw new Error('研究代理的持久父会话与展示层级不一致。')
  const identity = projections.snapshot(session, ['subagent']).values.subagent
  if (!identity) session.append('subagent/descriptor', {
    version: SUBAGENT_DESCRIPTOR_VERSION, mode: 'one-shot', provider: RESEARCH_AGENT_PROVIDER, label,
  })
  // 采用 one-shot 对应的原生只读展示；执行与冷恢复仍由研究模块持有。
  // 继续、升级及重试仍由研究工具恢复同一会话，不能让界面绕过角色和任务权限。
  const catalog = projections.snapshot(parent.session, ['subagentCatalog']).values.subagentCatalog
  if (!catalog) throw new Error('DSH 原生子代理目录投影尚未提供。')
  if (!catalog.some(entry => entry.id === child.id)) parent.session.append('subagent/catalog', {
    version: 1, childId: child.id, childCreatedAt: session.header.createdAt, mode: 'one-shot', label,
  })
}

/** 创建与恢复均从真实父代理计算深度，补齐旧研究会话缺失的运行时深度。 */
export function researchAgentOptions(parent: Agent, options: AgentOptions): AgentOptions & { subagentDepth: number } {
  return { ...options, subagentDepth: resolveChildDepth(parent, undefined) }
}
