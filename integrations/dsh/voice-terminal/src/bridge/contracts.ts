/** Bridge state（桥接状态）：每个 Voice 会话独立持有上下文、激活和幂等水位。 */
import type { AgentHandle } from '@deepseek-ai/dsh-agent'
import type { Volatile } from '@deepseek-ai/cordis'
import type { Json } from '../shared/protocol.js'
import type { CallbackScope } from '../shared/callback.js'
import type { AttachmentStore, ImageAttachmentRef } from '@deepseek-ai/dsh-attachment'
import type { LeadingSignatureFilter } from '../shared/signature-filter.js'
import type { ActivityOutbox } from './activity-outbox.js'
import type { ApprovalJobs, ApprovalOutcome } from './approval-jobs.js'
import type { VoiceToolJobs } from './tool-jobs.js'
import type { SessionCompactionSettings } from '../shared/compaction.js'
export interface Config {
  /** HTTP route prefix（HTTP 路由前缀）. */
  readonly routePrefix: string
  /** Maximum request body size（请求体最大字节数）. */
  readonly maxBodyBytes: number
  /** Selected workspace id（所选工作区标识）. */
  readonly workspaceId: Volatile<string>
  /** Project fallback workspace id（项目备用工作区标识）. */
  readonly defaultWorkspaceId: Volatile<string>
  /** Settings fallback notice（设置回退提示）. */
  readonly fallbackNotice: Volatile<string>
}

export interface StoredRequest {
  digest: string
  response: Json
  /** flushPending（待确认落盘）：副作用已执行，重试只能补确认，不能再次投递。 */
  flushPending?: boolean
}
/** RetiredBinding（退役身份回执）：保留重复解绑确认，不持有执行句柄或完整响应缓存。 */
export interface RetiredBinding {
  voiceSessionId: string // voiceSessionId（语音会话编号）。
  dshSessionId: string // dshSessionId（后台会话编号）。
  epoch: number // epoch（会话代次）。
  requestId: string // requestId（最终退役请求编号）。
  digest: string // digest（退役请求摘要）。
}
export interface ObserverRecord { trace_revision: number; type: string; data: Json }
export interface PendingContext {
  messageId: string
  update: 'snapshot' | 'delta'
  fromRevision: number
  revision: number
  frames: Json[]
  /** 下一回合激活标识；存在时须在合并后保留激活正文。 */
  activationId?: string | undefined
  /** 门禁暂缓的最晚版本；用于在下一回合标明来源。 */
  deferredThrough?: number | undefined
}
export interface PendingReminder { messageId: string }

/**
 * RuntimeActivity（实时活动）：投影当前运行中可展开的思考、工具详情、作业输出及授权请求。
 * stream（活动流）、phase（阶段）与 tool_status（工具状态）共同描述条目生命周期；正文经凭据脱敏。
 */
export type RuntimeActivity =
  | { stream: 'thinking'; phase: 'delta'; /** item_id（思考块标识）。 */ item_id: string; /** delta（思考文本增量）：保留空白，最多 2000 字符。 */ delta: string }
  | { stream: 'thinking'; phase: 'completed'; /** item_id（已结束思考块标识）。 */ item_id: string }
  | { stream: 'tool' | 'output'; phase: 'started' | 'delta' | 'completed' | 'failed'; /** item_id（调用或作业标识）。 */ item_id: string; /** tool_name（工具或作业名称）。 */ tool_name: string; /** tool_status（执行状态）。 */ tool_status: 'running' | 'completed' | 'failed'; /** text（参数、结果或作业详情）。 */ text?: string; /** delta（输出增量）。 */ delta?: string }
  | { stream: 'approval'; phase: 'started' | 'completed' | 'failed'; /** item_id（权限卡片标识）。 */ item_id: string; /** approval_id（待决权限标识）。 */ approval_id: string; /** tool_name（待授权工具）。 */ tool_name: string; /** text（请求内容）。 */ text: string; voice_eligible?: boolean }

export interface Binding {
  transferFile?: NonNullable<import('../device-control/types.js').DeviceToolBinding['transferFile']>
  executionAgent?: NonNullable<import('../device-control/types.js').DeviceToolBinding['executionAgent']>
  executionTarget?: NonNullable<import('../device-control/types.js').DeviceToolBinding['executionTarget']>
  resolveExecutionDevice?: NonNullable<import('../device-control/types.js').DeviceToolBinding['resolveExecutionDevice']>
  fileWriteNeedsApproval?: NonNullable<import('../device-control/types.js').DeviceToolBinding['fileWriteNeedsApproval']>
  authorization?: import('./runtime-authorization.js').RuntimeAuthorization
  execution?: import('./execution-context.js').ExecutionContexts
  routedExecution?: import('./device-execution.js').DeviceExecution
  resumeForInput?: () => Promise<void>
  researchCards?: import('@deepseek-ai/dsh-tools').ToolDefinition
  /** contextPort（公开生命周期端口）：独立组件在根执行作用域释放前完成结算。 */
  contextPort?: { opened(strict?: boolean): Promise<void>; closing(reason: import('../shared/voice-session-context.js').VoiceContextReason): Promise<void> }
  /** attachments（官方附件服务）：沿用默认持久存储。 */
  attachments?: AttachmentStore | undefined
  /** imageAttachments（已收纳图片）：语音附件标识到原生引用的映射。 */
  imageAttachments?: Map<string, { hash: string; ref: ImageAttachmentRef }> | undefined
  /** contextFrames（共享消息接收身份）：来源标记随 DSH 历史保存并恢复。 */
  contextFrames?: Map<string, string> | undefined
  /** restoreContextFrames（持久身份恢复）：读取完整日志投影，不依赖当前压缩后的模型表面。 */
  restoreContextFrames?: (() => Map<string, string>) | undefined
  /** contextOperation（上下文提交锁）：附件解析期间同一绑定串行更新。 */
  contextOperation?: Promise<void> | undefined
  /** toolArguments（参数缓存）：仅用于权限卡片显示，不改变工具行为。 */
  toolArguments?: Map<string, string>
  /** pendingApprovals（待决权限）：取消或切换运行时必须结算。 */
  pendingApprovals?: Map<string, { activationId: string; deviceId?: string; category?: import('../shared/execution.js').AuthorizationCategory;
    settle: (outcome: ApprovalOutcome, leaseToken?: number) => boolean }>
  approvalReceipts?: Map<string, { activationId: string; outcome: ApprovalOutcome }>
  approvalJobs?: ApprovalJobs
  toolJobs?: VoiceToolJobs
  compaction?: SessionCompactionSettings
  nativeJobs?: Map<string, () => void>
  voiceApprovalBatches?: boolean
  voiceSessionId: string
  dshSessionId: string
  epoch: number
  controlGeneration?: number // 本控制作用域的撤销水位；旧任务不能在取消后重新入队。
  revision: number
  state: 'active' | 'resetting' | 'retired'
  /** archiveStart（本轮起始水位）：同一 DSH 会话按上下文边界分段导出。 */
  archiveStart?: number | undefined
  activationId?: string | undefined
  /** activationOrigin（激活来源）：区分语音请求与已领取的定时任务。 */
  activationOrigin?: 'voice' | 'schedule' | undefined
  protocolRecoveryAttempted: boolean
  protocolRecoveryPending: boolean
  contextDigest?: string | undefined
  handle: AgentHandle | undefined
  /** reopenHandle（恢复同一持久会话）：上下文重置时释放旧执行作用域及其子任务、作业。 */
  reopenHandle?: (() => Promise<AgentHandle>) | undefined
  /** runtimePrepared（旧执行作用域已结算）：归档前释放子任务和作业，后续重置复用已准备的实例。 */
  runtimePrepared?: boolean | undefined
  /** runtimeReopening（执行作用域恢复未完成）：失败重试不对已经释放的句柄要求落盘。 */
  runtimeReopening?: boolean | undefined
  /** Callback scope（回调生命周期）：组件卸载时取消后台网络任务。 */
  callbacks?: CallbackScope | undefined
  requests: Map<string, StoredRequest>
  records: ObserverRecord[]
  traceRevision: number
  agentState: string
  committedSteps: number
  pendingTools: Map<string, string>
  /** action_seq（动作序号）：当前根 Agent 激活内实时动作的递增序号。 */
  actionSeq: number
  /** actionQueue（旁路诊断收件观察）：正式业务不等待。 */
  actionQueue: Promise<void>
  activityOutbox?: ActivityOutbox | undefined
  /** assistantStreamRevision（实时流修订水位）：在根 Agent 生命周期内递增，拒收旧帧。 */
  assistantStreamRevision: number
  /** currentThinkingItemId（当前思考项）：将同一思考块的增量合并。 */
  currentThinkingItemId?: string | undefined
  /** currentThinkingFilter（当前思考过滤器）：仅属于此根代理思考项，跨分片过滤前置签名块。 */
  currentThinkingFilter?: LeadingSignatureFilter | undefined
  /** currentThinkingVisible（当前思考可见标记）：隐藏签名块时不发送空的完成事件。 */
  currentThinkingVisible?: boolean | undefined
  /** currentThinkingAttemptId（当前推理尝试）：用于结束当前思考项。 */
  currentThinkingAttemptId?: string | undefined
  /** currentThinkingActivationId（当前思考激活）：迟到刷新仍绑定原运行。 */
  currentThinkingActivationId?: string | undefined
  /** pendingThinkingDelta（待发送思考增量）：短暂合并高频流片段。 */
  pendingThinkingDelta: string
  /** thinkingTimer（思考刷新定时器）：合并短时间内连续到达的片段。 */
  thinkingTimer?: ReturnType<typeof setTimeout> | undefined
  /** terminalActivationId（已结束激活标识）：接收终态工具的最终结果。 */
  terminalActivationId?: string | undefined
  /** pendingToolActivations（工具激活映射）：工具结果仍绑定工具开始时的运行。 */
  pendingToolActivations: Map<string, string>
  pendingContext?: PendingContext | undefined
  /** 排队消息标识到上下文版本的映射，用于记录实际领取水位。 */
  queuedMessages?: Map<string, number> | undefined
  /** 已同步但尚未排入模型消息的完整区间。 */
  heldContext?: PendingContext | undefined
  /** 此绑定是否实际运行过侧载门禁。 */
  gateObserved?: boolean | undefined
  /** 已排队引导的最新版本。 */
  queuedRevision?: number | undefined
  /** DSH 已领取的最新版本。 */
  claimedRevision?: number | undefined
  /** 本激活已暂缓的最新版本。 */
  deferredRevision?: number | undefined
  /** Runtime reminder interval（运行提醒间隔），ms: 0 or less = disabled (no periodic advisory; the managed one-time system prompt carries the only time-budget guidance), > 0 = advisory every N ms. */
  reminderIntervalMs: number
  activationStartedAt?: number | undefined
  nextReminderMs: number
  reminderTimer?: ReturnType<typeof setTimeout> | undefined
  pendingReminder?: PendingReminder | undefined
  /** exportSnapshot（完整归档快照）：分页期间保持稳定，不受后续事件影响。 */
  exportSnapshot?: { id: string; records: Json[] } | undefined
}
