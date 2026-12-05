import type { ToolRunContext } from '@deepseek-ai/dsh-tools'
import type { ContentBlock } from '@deepseek-ai/dsh-llm'
import { digest, type Json } from './protocol.js'

export interface ApprovalJob {
  category?: import('./execution.js').AuthorizationCategory
  deviceId?: string
  requiresApproval?: boolean
  toolName: string
  operation: Json
  reason: string
  voiceEligible?: boolean
  serialKey?: string
  requestId?: string
  execute(signal: AbortSignal, requestId: string): Promise<Record<string, Json>>
  render?(value: Record<string, Json>): ContentBlock[]
  /** 仅投影宿主完成通知中的 outcome（操作结果）；作业持有原始结构化值。 */
  projectNoticeOutcome?(value: Record<string, Json>): Record<string, unknown> | undefined
}

export type SubmitApprovalJob = (exec: ToolRunContext, job: ApprovalJob) => Record<string, Json> | Promise<Record<string, Json>>

function canonical(value: Json): Json {
  if (Array.isArray(value)) return value.map(canonical)
  if (value === null || typeof value !== 'object') return value
  return Object.fromEntries(Object.keys(value).sort().map(key => [key, canonical(value[key]!)]))
}

export function approvalFingerprint(value: Json): string { return digest(canonical(value)) }
