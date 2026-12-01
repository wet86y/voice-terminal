/** VoiceSessionBoundary（持久语音边界）：宿主与浏览器共用同一投影类型。 */
import type { SessionProjectionSummaryExcluded } from '@deepseek-ai/dsh-session-projection/types'

export interface VoiceSessionBoundary {
  voice_session_id: string
  epoch: number
  previous_voice_session_id: string
  previous_epoch: number
  request_id: string
  request_digest: string
  record_start: number
}

declare module '@deepseek-ai/dsh-session-projection/types' {
  interface SessionProjectionMap {
    voiceSessionBoundary: SessionProjectionSummaryExcluded<Pick<VoiceSessionBoundary,
      'voice_session_id' | 'epoch' | 'record_start'>> | null
  }
  interface SessionProjectionStateMap {
    /** 从完整事件恢复的当前语音轮次；用于模型上下文和聊天显示边界。 */
    voiceSessionBoundary: VoiceSessionBoundary | null
  }
}
