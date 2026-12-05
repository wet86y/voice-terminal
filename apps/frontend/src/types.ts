/** InferenceBackend（主语音推理供应方标识）。 */
export type InferenceBackend = 'deepseek' | 'minimax'
/** InferenceSnapshot（实际使用的模型及请求边界切换进度）。 */
export interface InferenceSnapshot {
  dsh_sync_pending?: boolean // dsh_sync_pending（后台共享凭据待同步）。
  backend: InferenceBackend // backend（已生效后端）。
  model: string // model（已生效模型标识）。
  pending_backend: InferenceBackend | null // pending_backend（等待当前逻辑请求结束的后端）。
  reasoning_effort: string // reasoning_effort（有效思考强度）。
  reasoning_mode_selectable: boolean // reasoning_mode_selectable（能否选择运行模式）。
}
export const TERMINAL_STATES = [
  'STARTING',
  'IDLE',
  'LISTENING',
  'FINALIZING',
  'THINKING',
  'SPEAKING',
  'INTERRUPTING',
  'ERROR',
] as const

export type TerminalState = (typeof TERMINAL_STATES)[number]
export type ConnectionState = 'offline' | 'connecting' | 'connected'

export type DeliveryStatus = 'full' | 'partial' | 'none' | 'unknown' | (string & {})
export type TurnTermination = 'completed' | 'interrupted' | 'failed' | 'stopped' | (string & {})

export interface TurnDelivery {
  /** How much of the generated response reached the local output path. */
  status?: DeliveryStatus
  /** Why the turn ended.  This is separate from ``status``. */
  termination?: TurnTermination
  heard_text?: string
  uncertain_text?: string
  unheard_text?: string
  played_ms?: number | null
  callback_played_ms?: number | null
  output_tail_estimated_ms?: number | null
  speech_onset_ms?: number | null
  interrupt_confirmed_ms?: number | null
  speech_onset_to_confirm_ms?: number | null
  confirm_to_stop_ms?: number | null
  playback_stop_ms?: number | null
  cancel_confirmed_ms?: number | null
  precision?: string
  playback_precision?: string
  reason?: string
}

export type ServiceStatus =
  | 'OFFLINE'
  | 'STARTING'
  | 'READY'
  | 'RUNNING'
  | 'STREAMING'
  | 'ERROR'
  | (string & {})

export interface ServiceStatuses {
  analysis?: ServiceStatus
  web_search?: ServiceStatus
  shadow_agent?: ServiceStatus
  audio: ServiceStatus
  kws: ServiceStatus
  asr: ServiceStatus
  speaker?: ServiceStatus
  llm: ServiceStatus
  tts: ServiceStatus
}

export interface CaptureDiagnostics {
  reason?: string
  expected_start_sample?: number | null
  actual_start_sample?: number | null
  dropped_chunks?: number | null
  asr_queue_depth?: number | null
  last_drop_at?: number | null
  last_error?: string | null
}

export interface PlaybackDiagnostics {
  configured_device?: string | number | null
  resolved_device?: string | number | null
  sample_rate?: number
  channels?: number
  active_key?: string | null
  first_rendered_key?: string | null
  first_rendered_at?: number | null
  callback_status?: string | null
  buffered_ms?: number
}

export interface CurrentTurnSnapshot {
  speaker_session?: Record<string, unknown> // 激活会话声纹诊断，不含原始向量。
  admission_phase?: string // admission_phase（本轮首段积累、暂缓或放行阶段）。
  speaker_summary?: Record<string, unknown> // speaker_summary（声纹语义参考，与原话分开）。

  turn_id?: string | null
  input_runtime?: boolean
  output_generation?: number
  committed?: boolean
  agent_phase?: string
  paraformer_final?: string
  refined_text?: string
  refinement_available?: boolean
  tts_prewarm_started?: boolean
  tts_prewarm_status?: string
  segments?: Array<{ text: string }>
  tools?: Array<{ name?: string; status?: string; reused?: boolean; disabled?: boolean; service_status?: string; error?: string; overlap_ms?: number; wait_ms?: number; selected_at_ms?: number; execution_start_ms?: number | null; finished_at_ms?: number; execution_ms?: number }>
  audio_cues?: Array<{ start_ms: number; end_ms: number; emotion: string; language: string; events: string[] }>
  analysis?: Record<string, { status?: string; error?: string; probability?: number; fallback?: string; model?: string; model_loaded?: boolean }>
  partial_text: string
  final_text: string
  assistant_text: string
  tts_text: string
  tts_status: string
  audio_buffer_ms: number | null
  tts_returned_ms: number | null
  tts_played_ms: number | null
  /** Conservative device output estimate; callback consumption stays above. */
  tts_output_estimated_ms: number | null
  tts_remaining_ms: number | null
  delivery?: TurnDelivery
  audio_processing_status?: string
  audio_processing_error?: string
  capture_diagnostics?: CaptureDiagnostics
  playback_diagnostics?: PlaybackDiagnostics
  tts_transport?: string
  tts_scheduling?: string
  speaker_decision?: {
    turn_id?: string
    generation?: number
    user_id?: string | null
    state?: string
    similarity?: number | null
    threshold_used?: number | null
    speech_ms?: number
    observation_count?: number
    continuity_source?: string | null
    route?: string
    reason?: string
    degraded?: boolean
    anti_spoofing?: string
    admission_phase?: string // 本轮准入阶段。
    speaker_summary?: Record<string, unknown> // 本轮声纹摘要。
  }
}

export interface LatencyValues {
  speaker_wait_ms?: number | null // speaker_wait_ms（从发言开始到身份放行，毫秒）。
  speaker_inference_ms?: number | null // speaker_inference_ms（首段推理耗时，毫秒）。
  first_segment_ms?: number | null
  smart_turn_ms?: number | null
  sensevoice_refine_ms?: number | null
  /** paraformer_refine_ms（离线片段精修耗时，毫秒）。 */
  paraformer_refine_ms?: number | null
  commit_to_final_llm_ms?: number | null
  asr_final_to_commit_ms?: number | null
  refine_duration_ms?: number | null
  refine_to_redecision_ms?: number | null
  agent_request_to_speak_ms?: number | null
  tts_prewarm_requested_ms?: number | null
  tts_prewarm_ready_ms?: number | null
  tts_checkout_ms?: number | null
  tts_cold_start_ms?: number | null
  speech_end_to_first_pcm_ms?: number | null
  first_pcm_to_player_submit_ms?: number | null
  replacement_count?: number | null
  wake_detection_ms: number | null
  asr_first_text_ms: number | null
  speech_end_confirmation_ms: number | null
  llm_first_token_ms: number | null
  llm_request_to_first_tts_text_ms: number | null
  tts_text_to_first_audio_ms: number | null
  first_audio_to_playback_ms: number | null
  input_end_to_playback_ms?: number | null
  speech_end_to_playback_ms: number | null
  turn_total_ms: number | null
}

export interface TurnLatencyValues extends LatencyValues {
  turn_id?: string | null
  input_id?: string | null
  speech_id?: string | null
  asr_final_ms?: number | null
  finalized_ms?: number | null
  speak_requested_ms?: number | null
  tts_first_audio_ms?: number | null
  player_first_pcm_submitted_ms?: number | null
  refinement_ms?: number | null
  prewarm_status?: string | null
  prewarm_used?: boolean
}

export type ConversationEntryKind = 'user_turn' | 'assistant_speech' | 'system_speech' | 'screen_capture'

/**
 * One line of the server-ordered conversation log.
 *
 * The order is the server's ``seq``: the rail renders this projection directly
 * instead of merging ``recent_inputs``, the episode outputs and the playback
 * queue on the client, so a system-owned line (the KWS wake acknowledgement)
 * keeps the place it really happened in.
 */
/** ImageAttachment（图像描述）：编码由当前会话连接按需读取。 */
export interface ImageAttachment {
  attachment_id: string // attachment_id（稳定附件标识）。
  conversation_id: string // conversation_id（所属会话）。
  role: 'global' | 'local' | 'window' // role（全局画面或局部区域）。
  mime_type: 'image/jpeg' | 'image/png' // mime_type（图像媒体类型）。
  width: number // width（成品宽度）。
  height: number // height（成品高度）。
  bytes: number // bytes（解码字节数）。
  sha256: string // sha256（内容摘要）。
  preview_url?: string // preview_url（仅内部演示图片地址）。
}
export interface ConversationEntry {
  attachments?: ImageAttachment[] // attachments（图片描述）。
  seq: number
  kind: ConversationEntryKind
  conversation_id: string
  turn_id: string
  speech_id: string
  text: string
  status: string
  delivery: TurnDelivery
  termination: string
  at: string
}

export interface ConversationSnapshotPayload {
  entries?: ConversationEntry[]
  latest_seq?: number
}

export type ResponseLatencyStage = 'recognition' | 'inference' | 'synthesis' | 'playback'
export interface ResponseLatencySnapshot {
  turn: number
  hold_ms: number | null
  stages: Record<ResponseLatencyStage, {
    count: number
    latest_ms: number | null
    average_ms: number | null
    max_ms: number | null
  }>
}

export interface RuntimeSnapshotPayload {
  speaker_profile_notice?: string
  response_latency?: ResponseLatencySnapshot | null
  product_settings?: { instance_id: string; revision: number; warnings?: string[] } // product_settings（设置依据及警告）：instance_id（存储实例编号）、revision（保存修订）。
  inference?: InferenceSnapshot // inference（当前实际模型及切换状态）。
  runtime_operations?: import('./runtime/runtime-operations').RuntimeOperation[] // 运行操作快照。
  input_paused?: boolean // input_paused（维护操作暂时停听）。
  listening_requested?: boolean // listening_requested（维护结束后的监听意图）。
  session_operation?: SessionOperation | null // session_operation（后端正在执行的会话操作）。
  audio_generation?: number // audio_generation（音频轮代），用于丢弃状态切换前的音量。
  /** quiet_hours（被动静默状态）：passive_quiet（抑制主动语音）、user_interaction（用户交互窗口）、within_quiet_hours（处于配置时段），不含待传达内容。 */
  quiet_hours?: { passive_quiet: boolean; user_interaction: boolean; within_quiet_hours: boolean }
  agent?: AgentEpisodeSnapshot
  recent_inputs?: InputRecord[]
  conversation?: ConversationSnapshotPayload
  state: TerminalState
  listening: boolean
  can_start: boolean
  wake_always_on?: boolean
  input_owner?: 'none' | 'kws' | 'asr'
  reasoning_mode?: ReasoningMode
  services: ServiceStatuses
  current: CurrentTurnSnapshot
  shadow?: ShadowProductSnapshot
  latency?: {
    complete: boolean
    values: Partial<LatencyValues>
  }
}

export interface SessionStatePayload {
  audio_generation?: number // audio_generation（音频轮代）。
  state: TerminalState
  listening: boolean
  can_start: boolean
}

export interface TranscriptPayload {
  text: string
}

export interface AssistantDeltaPayload {
  text_delta: string
}

export interface LlmContextMessage {
  role: string
  content: string
}

export interface ShadowTimelineItem {
  state: 'active' | 'done' | 'error' | string
  label: string
  text: string
  timestamp: string
}

export type ShadowActivityStream = 'lifecycle' | 'thinking' | 'tool' | 'event' | 'output' | 'approval'
export type ShadowActivityPhase = 'started' | 'delta' | 'completed' | 'failed'
/** 影子活动事件类型：progress 仅显示界面，information 是可替换 Voice 信息，其余为终态。 */
export type ShadowActivityEventKind = 'progress' | 'information' | 'input_required' | 'result' | 'no_action' | 'failed'

export interface ShadowActivity {
  /** 运行序号：同一影子激活内单调递增。 */
  run_seq: number
  /** 活动条目标识：用于产品界面更新已存在的活动项。 */
  item_id: string
  /** 活动流类型：生命周期、思考、工具或事件。 */
  stream: ShadowActivityStream
  /** 活动阶段：开始、增量、完成或失败。 */
  phase: ShadowActivityPhase
  /** 活动正文：展示给产品界面的文本。 */
  text?: string
  /** 增量正文：活动文本的新增部分。 */
  delta?: string
  /** 工具名称：仅工具活动使用。 */
  tool_name?: string
  /** 工具状态：工具执行阶段说明。 */
  tool_status?: string
  /** approval_id（本次权限请求标识）：仅待决卡片显示按钮。 */
  approval_id?: string
  category?: string
  device_id?: string
  /** 事件类型：Bridge 2.0 判别联合的产品界面投影。 */
  event_kind?: ShadowActivityEventKind
  /** 发生时间：活动事件的 ISO 8601 时间戳。 */
  timestamp: string
}

export interface ShadowProductSnapshot {
  authorization_leases?: Array<{device_id: string; category: string; window_id: string}>
  continuous_approval?: boolean // continuous_approval（当前录音窗口的连续授权状态）。
  /** latest_event（最新进展）：保留后台向语音模型投递的完整事件正文，排除观察器摘要。 */
  latest_event?: { text: string; event_kind: ShadowActivity['event_kind']; timestamp: string } | null
  /** backend（后台活动来源）：区分 DSH 实时轨迹与原生代理状态。 */
  backend?: 'dsh'
  /** model_management（模型管理来源）：说明当前模型配置由哪个运行端管理。 */
  model_management?: 'dsh_harness'
  available: boolean
  active: boolean
  phase: string
  user_input_required: boolean
  focus: string
  summary: string
  timeline: ShadowTimelineItem[]
  activities?: ShadowActivity[]
  last_activity_at?: string | null
  context?: {
    used_tokens?: number | null
    limit_tokens?: number | null
    usage_percent?: number | null
  }
  provider?: {
    input_tokens?: number | null
    cached_tokens?: number | null
    cache_hit_ratio?: number | null
    output_tokens?: number | null
    usage_scope?: 'session'
  }
}

export interface LlmContextPayload {
  messages: LlmContextMessage[]
  message_count: number
  context_chars?: number
  context_limit_tokens?: number
  context_token_estimate?: number
  provider_prompt_tokens?: number | null
  provider_input_tokens?: number | null
  provider_cached_tokens?: number | null
  provider_cache_miss_tokens?: number | null
  provider_cache_hit_ratio?: number | null
  context_usage_percent?: number
  conversation_id?: string
  request_id?: string
}

export interface TtsStatusPayload {
  provider: string
  status: string
  waiting_text: string
  audio_buffer_ms: number | null
  audio_returned_ms?: number | null
  audio_played_ms?: number | null
  audio_output_estimated_ms?: number | null
  audio_remaining_ms?: number | null
  pacing_enabled?: boolean
  lead_ms?: number
  trigger?: string | null
}

export interface LatencySnapshotPayload {
  complete: boolean
  values: Partial<LatencyValues>
}

export interface TurnCompletedPayload {
  conversation_id?: string | null
  details?: Record<string, unknown>
  transcript: string
  response: string
  completed_at: string
  latency?: TurnLatencyValues
  status?: TurnTermination
  delivery?: TurnDelivery
}

export interface ServerErrorPayload {
  code: string
  message: string
  recoverable: boolean
}

export type ServerMessageType =
  | 'audio.levels' // audio.levels（来自麦克风或实际播放的音量事件）。
  | 'runtime.snapshot' | 'session.state' | 'metrics.snapshot'
  | 'session.operation' // session.operation（会话操作完成回执）。
  | 'input.started' | 'input.updated' | 'input.finalized' | 'input.completed'
  | 'agent.state' | 'agent.trace' | 'agent.reasoning' | 'context.snapshot' | 'tool.state' | 'speak.preview'
  | 'speech.queued' | 'speech.started' | 'speech.delta' | 'speech.progress' | 'speech.completed'
  | 'conversation.append' | 'conversation.snapshot'
  | 'display.command' // display.command（投递到本机悬浮窗的展示操作）。
  | 'shadow.product' | 'shadow.activity' | 'wake_task.created' | 'error'

/** ReasoningMode（运行模式）：快速不思考，深度直接使用低强度思考。 */
export type ReasoningMode = 'fast' | 'deep'
/** SessionOperation（会话操作）：压缩当前上下文，清除归档并开启全新会话。 */
export type SessionOperation = 'compact' | 'clear'
export type CommandName = 'subscribe' | 'session.start' | 'session.stop' | 'session.compact' | 'session.clear' | 'session.reasoning_mode' | 'conversation.image.read' | 'display.mode' | 'display.receipt'

export interface MessageEnvelope<TType extends string = string, TPayload = unknown> {
  type: TType
  seq: number
  timestamp: string
  conversation_id: string
  turn_id?: string | null
  speech_id?: string | null
  payload: TPayload
}

export type ServerMessage = MessageEnvelope<string, unknown>

export interface CommandMessage {
  type: 'command'
  request_id: string
  command: CommandName
  payload: Record<string, unknown>
}

export interface InputRecord {
  conversation_id?: string | null
  details?: Record<string, unknown>
  turn_id: string
  transcript: string
  response: string
  completed_at: string
  latency: LatencyValues
  status?: TurnTermination
  delivery?: TurnDelivery
}

/** RequestAttribution（请求归属）：用户回复、主动观察与系统检查独立计时。 */
export interface RequestAttribution {
  /** request_attempt_id（派发编号）：区分共用逻辑请求编号的重试。 */
  request_attempt_id?: string | null
  /** provider_attempt_id（实际调用编号）：对应一次供应方接口调用。 */
  provider_attempt_id?: string | null
  /** response_scope（响应归属）：不改变模型输出协议。 */
  response_scope?: 'user' | 'observation' | 'system_check' | 'background' | 'wake' | 'compaction'
  /** user_response（用户回复）：为否时不结算用户首音延迟。 */
  user_response?: boolean
}

export interface AgentTrace extends RequestAttribution {
  trace_seq: number
  kind: string
  conversation_id: string | null
  trace_id?: string | null
  request_id?: string | null
  turn_id?: string | null
  /** state（决策状态）：播报状态变更事件中的 LLM 输出决策。 */
  state?: string
  text?: string
  reason?: string
  name?: string
  status?: string
  speech_id?: string
  [key: string]: unknown
}

export interface SpeechOutputRecord extends RequestAttribution {
  speech_id: string
  conversation_id: string
  trace_id?: string
  turn_id: string
  request_id?: string
  output_generation?: number
  text: string
  status: string
  delivery?: TurnDelivery
  latency?: Partial<LatencyValues>
  turn_latency?: Partial<TurnLatencyValues>
  emotion_requested?: string
  emotion_applied?: string
  emotion_transport?: string
  emotion_status?: string
  kind?: 'formal'
}

export type PlaybackQueueState = 'waiting' | 'playing'

export interface PlaybackQueueItem {
  text_revision?: number // text_revision（当前播报事务的尾巴修订版本）。
  speech_id: string
  conversation_id: string
  request_id?: string
  turn_id: string
  output_generation?: number
  text: string
  state: PlaybackQueueState
  emotion_requested?: string
  emotion_applied?: string
}

export type PlaybackResultStatus = 'finished' | 'failed' | 'interrupted' | 'replaced'

export interface LastPlaybackResult {
  speech_id: string
  conversation_id: string
  turn_id: string
  text: string
  result: PlaybackResultStatus
}

export interface SpeakPreview {
  conversation_id: string
  request_id: string
  turn_id?: string | null
  state?: 'speak'
  text?: string
  text_delta?: string
  committed?: boolean
  status?: 'committed' | 'discarded'
}

export interface AgentEpisodeSnapshot {
  conversation_id: string | null
  trace_id?: string | null
  request_id?: string | null
  context_limited?: boolean
  context_limit_reason?: string | null
  context_chars?: number
  context_limit_tokens?: number
  context_token_estimate?: number
  provider_prompt_tokens?: number | null
  provider_input_tokens?: number | null
  provider_cached_tokens?: number | null
  provider_cache_miss_tokens?: number | null
  provider_cache_hit_ratio?: number | null
  static_context_digest?: string | null
  history_context_digest?: string | null
  schema_digest?: string | null
  context_usage_percent?: number
  agent_busy: boolean
  user_speaking: boolean | null
  current_action?: string | null
  request_count?: number
  max_request_concurrency?: number
  playback_state?: string
  context_compacted?: boolean
  context_compaction?: Record<string, unknown>
  active_speech?: SpeechOutputRecord | null
  recovery_pending?: number
  speech_queue?: SpeechOutputRecord[]
  speak_snapshot?: { queue_status?: 'empty' | 'queued' | 'suspended' | 'speaking' | string; text?: string; text_only_queue?: boolean }
  reasoning?: { text?: string } | null
  trace?: AgentTrace[]
  outputs?: SpeechOutputRecord[]
}

/**
 * Development-only state injection used by the local log replay view.
 * It mirrors the public runtime projection rather than exposing raw prompts
 * or internal provider/tool payloads.
 */
export interface VoiceReplayFixture {
  state: TerminalState
  listening: boolean
  canStart?: boolean
  wakeAlwaysOn?: boolean
  inputOwner?: 'none' | 'kws' | 'asr'
  reasoningMode?: ReasoningMode
  services?: Partial<ServiceStatuses>
  current: Partial<CurrentTurnSnapshot>
  currentLatency?: Partial<LatencyValues>
  currentLatencyComplete?: boolean
  recentInputs: InputRecord[]
  shadow: ShadowProductSnapshot
  agent?: AgentEpisodeSnapshot | null
  agentTrace?: AgentTrace[]
  speechOutputs?: SpeechOutputRecord[]
  playbackQueue?: PlaybackQueueItem[]
  lastPlayback?: LastPlaybackResult | null
  reasoning?: string
}
