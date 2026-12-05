/** 服务端与设备执行共用的作用域及授权分类。 */
export const AUTHORIZATION_CATEGORIES = ['window_control', 'process_control', 'file_write', 'elevated_run'] as const
export type AuthorizationCategory = typeof AUTHORIZATION_CATEGORIES[number]
export const CATEGORY_LABELS: Record<AuthorizationCategory, string> = {
  window_control: '窗口控制', process_control: '进程控制', file_write: '文件写入', elevated_run: '提权运行',
}
export interface ExecutionWorkspace { workspace_id: string; path: string; default: boolean; scope_id: string; temporary_path: string }
export interface ExecutionDevice {
  device_id: string; connected: boolean; connection_generation: number; executor_generation: number
  capabilities: string[]; workspaces: ExecutionWorkspace[]
}
export interface ExecutionTarget extends ExecutionWorkspace {
  cwd: string
  cwd_scope_id?: string
  device_id: string; connected: boolean; connection_generation: number; executor_generation: number
  capabilities: string[]
}
export interface CategoryGrant { device_id: string; category: AuthorizationCategory; window_id: string }
export function authorizationCategory(value: unknown): AuthorizationCategory | undefined {
  return typeof value === 'string' && AUTHORIZATION_CATEGORIES.some(item => item === value)
    ? AUTHORIZATION_CATEGORIES.find(item => item === value) : undefined
}
