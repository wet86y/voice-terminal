import type { WorkbenchModel } from './workbench'

export type ApprovalDecision = 'allowed-once' | 'allowed-until-silence' | 'rejected'
export const approvalCategories: Record<string, string> = {window_control: '窗口控制', process_control: '进程控制', file_write: '文件写入', elevated_run: '提权运行'}

export interface ApprovalPrompt {
  approvalId: string
  runSeq: number
  text: string
  category?: string | undefined
  deviceId?: string | undefined
}

export function pendingApprovals(trace: WorkbenchModel['shadow']['trace']): ApprovalPrompt[] {
  return trace.flatMap(item => item.approvalPending && item.approvalId && item.runSeq !== undefined
    ? [{ approvalId: item.approvalId, runSeq: item.runSeq, text: item.text ?? '', category: item.category, deviceId: item.deviceId }]
    : [])
}
