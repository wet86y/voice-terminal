/** 在原生会话页挂接显示边界，复用其数据、分组、样式锚点和全部渲染器。 */
import { useEffect, useRef } from 'react'
import type { Context } from '@deepseek-ai/cordis'
import type { InjectFace, PropsRuntime } from '@deepseek-ai/dsh-client-ui-slots'
import type {} from '../shared/voice-session-boundary.js'
import { voiceSessionBoundarySource, voiceSessionVisibility } from './voice-session-view.js'

interface BoundaryInjected {
  hooks: { outline: { getSnapshot(): unknown; subscribe(listener: () => void): () => void }
    voiceBoundary: ReturnType<typeof voiceSessionBoundarySource> }
}
type Props = PropsRuntime<'conversation.session.header.actions'> & InjectFace<BoundaryInjected>

export function VoiceSessionHistoryBoundary({ sessionId, useSession, useVoiceBoundary, useChat, useConversation, useOutline }: Props) {
  const boundary = useVoiceBoundary(value => value)
  const opened = useSession(snapshot => snapshot.openState === 'open')
  const previous = useRef<{ sessionId: string; epoch: number | null } | undefined>(undefined)
  useEffect(() => {
    if (!opened) return
    const before = previous.current
    const epoch = boundary?.epoch ?? null
    previous.current = { sessionId, epoch }
    // 根执行作用域重建会让原生页面保留失效的旧客户端对象。只在本页观察到后继边界时
    // 刷新一次；重新打开时的首个基线直接采用，不循环刷新、不请求主语音等待。
    if (before?.sessionId === sessionId && before.epoch !== epoch) window.location.reload()
  }, [sessionId, boundary, opened])
  const chat = useChat(snapshot => snapshot)
  const conversation = useConversation(snapshot => snapshot)
  const outline = useOutline(value => value)
  const rules = voiceSessionVisibility(sessionId, boundary?.record_start, chat, conversation, outline)
  return rules ? <style data-voice-session-boundary={sessionId}>{rules}</style> : null
}

export function registerVoiceSessionHistoryBoundary(ctx: Context): () => void {
  return ctx.slots.inject('conversation.session.header.actions', () => ctx.slots.register({
    name: 'conversation.session.header.actions', id: 'voice-terminal-history-boundary',
    inject: (sessionId): BoundaryInjected => {
      const binding = ctx.sessions.binding(sessionId)
      if (!binding) throw new Error('Voice Terminal history boundary requires a live Client Session')
      return { hooks: { outline: binding.session.projections.faceOf('turnOutline'), voiceBoundary: voiceSessionBoundarySource(binding) } }
    },
  }, VoiceSessionHistoryBoundary))
}
