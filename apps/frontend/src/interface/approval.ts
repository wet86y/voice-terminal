import type { WorkbenchModel } from './workbench'

export type ApprovalDecision = 'allowed-once' | 'allowed-until-silence' | 'rejected'

export interface ApprovalPrompt {
  approvalId: string
  runSeq: number
  text: string
}

export function pendingApprovals(trace: WorkbenchModel['shadow']['trace']): ApprovalPrompt[] {
  return trace.flatMap(item => item.approvalPending && item.approvalId && item.runSeq !== undefined
    ? [{ approvalId: item.approvalId, runSeq: item.runSeq, text: item.text ?? '' }]
    : [])
}
