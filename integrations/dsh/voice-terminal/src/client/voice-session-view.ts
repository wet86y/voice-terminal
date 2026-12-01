/** 依据原生聊天快照生成会话内显示规则，不改变宿主事件及控件所有权。 */
import type { ChatSnapshot } from '@deepseek-ai/dsh-client-ui-chat/client'
import type { ConversationSnapshot } from '@deepseek-ai/dsh-client-ui-conversation/client'
import type { SessionBinding } from '@deepseek-ai/dsh-api-session-controller/client'
import type { VoiceSessionBoundary } from '../shared/voice-session-boundary.js'

type ViewBoundary = Pick<VoiceSessionBoundary, 'voice_session_id' | 'epoch' | 'record_start'>

function viewBoundary(value: unknown): ViewBoundary | undefined {
  if (typeof value !== 'object' || value === null) return undefined
  const boundary = value as Partial<ViewBoundary>
  return typeof boundary.voice_session_id === 'string' && Number.isSafeInteger(boundary.epoch)
    && Number.isSafeInteger(boundary.record_start) ? boundary as ViewBoundary : undefined
}

/** 首个基线采用原生投影；根作用域换入时也从仍在推送的原始事件接收边界。 */
export function voiceSessionBoundarySource(binding: SessionBinding) {
  const projection = binding.session.projections.faceOf('voiceSessionBoundary')
  let revision = -1
  let current: ViewBoundary | undefined
  const adopt = (value: unknown) => {
    const next = viewBoundary(value)
    if (next && (!current || next.epoch > current.epoch)) current = next
  }
  const read = () => {
    adopt(projection.getSnapshot())
    const window = binding.eventSource.getSnapshot()
    if (window.revision !== revision) {
      const entries = revision >= 0 && window.change.kind === 'append' ? window.change.entries : window.entries
      for (const { event } of entries) {
        if (event.type !== 'user/message') continue
        const source = event.data.source as { voice_session_boundary?: unknown }
        adopt(source.voice_session_boundary)
      }
      revision = window.revision
    }
    return current
  }
  return { getSnapshot: read, subscribe(listener: () => void): () => void {
    read()
    const changed = () => { const before = current; if (read() !== before) listener() }
    const stopEvents = binding.eventSource.subscribe(changed)
    const stopProjection = projection.subscribe(changed)
    return () => { stopEvents(); stopProjection() }
  } }
}

function quote(value: string): string {
  return '"' + value.replace(/["\\\u0000-\u001f\u007f<>]/gu,
    character => `\\${character.codePointAt(0)!.toString(16)} `) + '"'
}

export function voiceSessionVisibility(sessionId: string, start: number | undefined,
  chat: ChatSnapshot, conversation: ConversationSnapshot, outline: unknown): string {
  if (start === undefined) return ''
  const scope = `[data-conversation-session=${quote(sessionId)}] [data-slot="conversation.view"]`
  const hidden = new Set<string>()
  const old = (key: string) => {
    const node = chat.nodes.get(key)
    return node !== undefined && node.anchorSeq <= start
  }
  for (const key of chat.order) if (old(key)) hidden.add(`[data-chat-node-key=${quote(key)}]`)
  const grouped = conversation.views.grouped('chat')
  for (const entry of grouped?.entries ?? []) {
    if (entry.kind !== 'group') continue
    const members = grouped!.groupSource(entry.key).getSnapshot()?.members ?? []
    if (members.length && members.every(member => old(member.key))) hidden.add(`[data-chat-group-key=${quote(entry.key)}]`)
  }
  const turns = new Map<number, boolean>()
  if (Array.isArray(outline)) for (const item of outline) {
    if (typeof item === 'object' && item !== null && typeof item.turn === 'number' && typeof item.seq === 'number')
      turns.set(item.turn, item.seq < start)
  }
  for (const item of chat.navigation.items()) turns.set(item.turn, old(item.anchorKey))
  for (const [index, [, previous]] of [...turns].sort(([left], [right]) => left - right).entries()) {
    if (previous) hidden.add(`nav button[data-index="${index}"]`)
  }
  // 原生历史边缘不可见后不会触发继续补载；本轮尚未载全时保留分页入口。
  if (chat.order.some(key => (chat.nodes.get(key)?.anchorSeq ?? Infinity) <= start)) hidden.add('[data-chat-history]')
  return [...hidden].map(selector => `${scope} ${selector}`).join(',\n') + (hidden.size ? '{display:none!important}' : '')
}
