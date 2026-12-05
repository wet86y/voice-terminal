import { SPEAKER_DEFAULTS, SPEAKER_FIELDS, speakerControlsError } from "./speaker-policy"
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useVoiceTerminal } from '../composables/useVoiceTerminal'
import { useApplicationHost } from './application-host'
import type { ConversationEntry, ConversationEntryKind, CurrentTurnSnapshot, ReasoningMode, ShadowProductSnapshot, TurnDelivery } from '../types'
import { productApi, ProductApiError } from './api'
import type {
  CustomInstruction,
  DshRuntimeStatus,
  ProductAssignments,
  ProductComputeStatus,
  ProductLocalModelId,
  ProductHotSwitchModelId,
  ProductModel,
  ProductModelRegistry,
  ProductMutationResult,
  ProductRuntimeState,
  ProductSettingsSnapshot,
  ProductSnapshot,
  WakeTask,
} from './types'
import { validWakeTriggerCount, wakeIntervalParts, wakeIntervalSeconds } from '../interface/wake-task-interval'
import { NOTICE_DISPLAY_MS, NOTICE_FADE_MS } from '../interface/notice'
import { isRecord } from '../record'
import { mergeInstructionDrafts, mergeSettingsDraft, readSettingsSync } from './settings-sync'
import { desktopPort } from './desktop-port'
import { nativeDeviceApi } from './native-device-api'
import { deviceState } from './device-state'
import { modelComponentOwners } from './component-resources'
import { speechMessageKey, userMessageKey } from './conversation-identity'
import { DEFAULT_SETTINGS, DEFAULT_REGISTRY, DEFAULT_DSH, MAX_WAKE_KEYWORDS, defaultCurrent, defaultShadow, normalizeSettings, normalizeRegistry, normalizeRuntimeState, updateSettingsFromResponse } from './normalization'
export { MAX_WAKE_KEYWORDS } from './normalization'

export type ProductSettingsTab = 'tts' | 'wake' | 'persona' | 'silence' | 'speaker' | 'latency' | 'wakes' | 'compute' | 'system' | 'workspace' | 'hotwords' | 'devices'
export type ProductPage = 'home' | 'settings'
export type AssignmentSlot = 'voice' | 'status'

const hotSwitchComputeModelIds = new Set<ProductHotSwitchModelId>(['paraformer', 'emotion', 'campplus'])
/** AudioEnhancementKey（音频增强字段编号）：和持久化设置字段一致。 */
type AudioEnhancementKey = keyof NonNullable<ProductSettingsSnapshot['audio_enhancements']>

export interface ProductUiModel extends ProductModel {
  provider: string
  modelId: string
  path: string
  status: string
  maxContextTokens?: number
  allowedReasoning?: string[]
}

export interface ProviderFormState {
  name: string
  baseUrl: string
  protocol: 'openai_compatible' | 'deepseek' | 'opencode_go' | 'responses' | 'minimax' | 'manual'
  apiKey: string
  customModelId: string
  maxContextTokens: number
  allowedReasoning: string[]
  voiceId: string
}

/** ConversationRow（会话显示条目）：保持服务端顺序，消息身份不包含结算阶段。 */
export interface ConversationRow {
  key: string // key（贯穿显示阶段的气泡身份）。
  role: 'user' | 'assistant' | 'tool' // role（消息发送方）。
  attachments?: import('../types').ImageAttachment[] // attachments（图片附件）。
  kind: ConversationEntryKind // kind（用户、助手或系统播报类型）。
  text: string // text（最新完整正文）。
  at: string // at（服务端记录时间）。
  status: string // status（识别或播报状态）。
  termination: string // termination（结束原因）。
  delivery: TurnDelivery // delivery（实际播报交付结果）。
  speaking: boolean // speaking（是否实际播放中）。
}

/** PendingSpeechRow（未入账的播报显示条目）：队列、播放与结算间隙持续显示同一事务。 */
export interface PendingSpeechRow {
  key: string // key（与正式记录一致的气泡身份）。
  conversationId: string // conversationId（播报所属会话）。
  speechId: string // speechId（独立播报事务标识）。
  turnId: string // turnId（对应用户轮次）。
  text: string // text（该事务的最新正文）。
  state: 'waiting' | 'playing' | 'settling' // state（显示阶段）：播放结束后继续保留，直到正式记录接管。
  status?: string // status（结算结果）：完成、失败或被替换等实际状态。
  speaking: boolean // speaking（是否实际播放中）。
}

/** One wake word, up to five accepted spellings; the server enforces the same cap. */

function messageFromError(error: unknown) {
  if (error instanceof ProductApiError) return error.message
  if (error instanceof Error) return error.message
  return '产品请求失败。'
}


export function useProductAdapter(options: { webSocketUrl?: string } = {}) {
  const application = useApplicationHost()
  // 远程模式的服务端事件带服务端墙钟；首音延迟只用本机单调时钟，避免跨机时钟差污染显示。
  const voice = useVoiceTerminal({ ...options, latencyTimestamps: () => application.snapshot.value?.remote_mode !== true })
  const page = ref<ProductPage>('home')
  const settingsTab = ref<ProductSettingsTab>('wake')
  const snapshot = ref<ProductSnapshot | null>(null)
  const settings = reactive<ProductSettingsSnapshot>(structuredClone(DEFAULT_SETTINGS))
  const pendingAudioEnhancements = new Set<AudioEnhancementKey>() // pendingAudioEnhancements（切换中而由本地事务暂时持有的开关）。
  let audioEnhancementRevision = 0 // audioEnhancementRevision（设置事务代次，拒绝切换前后到达的旧快照）。
  let savedApprovalSettings = { ...DEFAULT_SETTINGS.approvals } // savedApprovalSettings（最后一次确认已保存的授权设置）。
  let savedShadowGate = DEFAULT_SETTINGS.shadow.experimental_context_gate_enabled // savedShadowGate（服务端确认的门禁状态）。
  let settingsResponseRevision = 0 // settingsResponseRevision（已接纳回执代次）：拦截保存前发出的旧读取。
  let settingsConnectionGeneration = 0 // settingsConnectionGeneration（目标连接代次）：断开换端后丢弃旧响应。
  let activeMutationGeneration: number | null = null // activeMutationGeneration（当前提交所属的目标连接）。
  const retiredSettingsInstances = new Set<string>() // retiredSettingsInstances（已退出的服务端设置实例）。
  const computeStatus = ref<ProductComputeStatus | null>(null)
  let computeStatusRevision = 0 // computeStatusRevision（组件状态代次）：旧进程的采样不能覆盖新状态。
  let computeStatusRequest = 0 // computeStatusRequest（采样请求代次）：并发请求只接纳最新结果。
  const computeSavedDevices = ref(structuredClone(DEFAULT_SETTINGS.compute.devices)) // computeSavedDevices（已持久化设备偏好）。
  const computeOperationStates = new Map<string, string>() // computeOperationStates（设备切换上次状态）：只在后台操作结束时同步设置与模型状态。
  const registry = ref<ProductModelRegistry>(structuredClone(DEFAULT_REGISTRY))
  let registryRevision = 0 // registryRevision（注册表响应代次）：旧快照不能覆盖已经完成的扫描或保存。
  const initialComputeDevices = structuredClone(DEFAULT_SETTINGS.compute.devices)
  const dsh = ref<DshRuntimeStatus>(structuredClone(DEFAULT_DSH))
  const wakeTasks = ref<WakeTask[]>([])
  let adapterDisposed = false // adapterDisposed（适配器已释放）：迟到的注册响应必须清理服务端会话。
  let enrollmentGeneration = 0 // enrollmentGeneration（注册代次）：取消后不接纳旧请求的响应。
  onBeforeUnmount(() => { adapterDisposed = true; void cancelSpeakerEnrollment({ notify: false }) })
  const editingWakeTaskId = ref('')
  const addingWakeTask = ref(false) // addingWakeTask（手动创建表单是否展开）。
  const wakeTaskCreateDraft = reactive({
    ruleKind: 'at' as 'at' | 'daily' | 'weekly' | 'every', // ruleKind（创建排期规则）。
    when: '', // when（本地单次日期时间）。
    time: '', // time（每天或每周的时间）。
    weekdays: '', // weekdays（周一至周日的 1–7 集合）。
    intervalHours: '1', // intervalHours（间隔小时数）。
    intervalMinutes: '0', // intervalMinutes（间隔分钟数）。
    loop: true, // loop（是否持续循环）：新间隔任务默认循环。
    triggerCount: '1', // triggerCount（总触发次数）：包含第一次触发。
    timeZone: '', // timeZone（系统当前时区）。
    text: '', // text（任务说明），没有冻结参考。
  })
  const wakeTaskDraft = reactive({
    /** target（目标）: 唤醒哪一侧 Agent. */
    target: 'voice_llm' as WakeTask['target'],
    /** when（时间）: 项目本地时间. */
    when: '',
    ruleKind: 'at' as NonNullable<WakeTask['rule_kind']>,
    ruleText: '',
    timeZone: 'Asia/Hong_Kong',
    weekdays: '',
    intervalHours: '1', // intervalHours（间隔小时数）。
    intervalMinutes: '0', // intervalMinutes（间隔分钟数）。
    loop: true, // loop（是否持续循环）。
    triggerCount: '1', // triggerCount（总触发次数）：包含第一次触发。
    /** text（任务说明）: 触发时提供给 Agent 的方向. */
    text: '',
  })
  const loading = ref(false)
  const saving = ref(false)
  const lastError = ref('')
  const notice = ref('')
  const noticeVisible = ref(false)
  const systemNoticeId = ref<number | null>(null)
  let noticeSequence = 0
  const seenWakeTasks = new Set<string>()
  watch(voice.wakeTaskCreated, taskId => {
    if (seenWakeTasks.has(taskId)) return
    seenWakeTasks.add(taskId)
    if (seenWakeTasks.size > 64) seenWakeTasks.delete(seenWakeTasks.values().next().value!)
    setNotice('已创建定时任务。', true)
  }, { flush: 'sync' })
  const personaDocument = ref<keyof ProductSettingsSnapshot['persona']>('personality')
  const customInstructions = ref<CustomInstruction[]>([])
  const instructionBusy = ref<string[]>([]) // instructionBusy（正在保存、启停或删除的条目标识）。
  const instructionErrors = ref<Record<string, string>>({}) // instructionErrors（条目独立错误）。
  let instructionRevision = 0 // instructionRevision（指令写入代次，拒绝迟到的旧设置快照）。
  let instructionWrites = 0 // instructionWrites（包含排队中的指令写入数量）。
  const silenceSeconds = ref(30)
  const quietHoursForm = reactive({ enabled: false, start: '23:00', end: '07:00' })
  const modelScanState = ref<'idle' | 'scanning' | 'complete'>('idle')
  const providerStep = ref<'idle' | 'discovering' | 'select-model' | 'custom-id' | 'verified'>('idle')
  const speakerForm = reactive({ ...SPEAKER_DEFAULTS, mode: 'off', confirm_threshold: 0.6, continuity_threshold: 0.5, continuity_relaxation: 0.1, owner_only_barge_in: false })
  const speakerStatus = ref<Record<string, unknown>>({})
  const speakerProfile = ref<Record<string, unknown>>({})
  const speakerTestResult = ref<Record<string, unknown> | null>(null)
  const speakerEnrollment = ref<{
    id: string
    segments: number[]
    /** One distinct sentence per segment, shown so the user does not repeat one line. */
    prompts: string[]
    required: number
    guidance: string
  } | null>(null)
  const discoveredModels = ref<string[]>([])
  const restartState = ref<'idle' | 'restarting' | 'complete' | 'error'>('idle')
  const applyImpact = ref<string[]>([])

  const wakeForm = reactive({ enabled: false, keywords: ['hei claw'] as string[], sensitivity: 75 })
  const personaDocuments = reactive<Record<keyof ProductSettingsSnapshot['persona'], string>>({
    personality: '', user: '',
  })
  const providerForm = reactive<ProviderFormState>({
    name: '', baseUrl: 'https://api.example.com/v1', protocol: 'openai_compatible',
    apiKey: '', customModelId: '', maxContextTokens: 131072,
    allowedReasoning: ['off', 'low'], voiceId: 'female-shaonv',
  })
  // The template can toggle policy chips directly.  Keep the request
  // contract valid even when the user removes the last visible chip.
  watch(
    () => providerForm.allowedReasoning.slice(),
    values => {
      if (!values.length) providerForm.allowedReasoning = ['off']
    },
    { flush: 'sync' },
  )
  const modelAssignments = reactive<Record<AssignmentSlot, string>>({
    voice: '', status: '',
  })

  watch([page, settingsTab], ([currentPage, tab]) => {
    if (settingsRefreshTimer !== undefined) window.clearInterval(settingsRefreshTimer)
    settingsRefreshTimer = undefined
    if (currentPage === 'settings') requestSettingsRefresh()
    if (currentPage === 'settings') settingsRefreshTimer = window.setInterval(() => {
      if (document.visibilityState === 'visible' && voice.connection.value !== 'connected') requestSettingsRefresh()
    }, 5000)
    if (computeStatusTimer !== undefined) window.clearInterval(computeStatusTimer)
    computeStatusTimer = undefined
    if (speakerStatusTimer !== undefined) window.clearInterval(speakerStatusTimer)
    speakerStatusTimer = undefined
    if (currentPage === 'settings' && (tab === 'compute' || tab === 'system')) {
      void refreshComputeStatus()
      computeStatusTimer = window.setInterval(() => void refreshComputeStatus(), 5000)
    }
    if (currentPage === 'settings' && tab === 'speaker') {
      void refreshSpeakerStatus()
      speakerStatusTimer = window.setInterval(() => void refreshSpeakerStatus(), 3000)
    }
  })

  watch(() => application.snapshot.value?.startup_complete, (complete, previous) => {
    if (complete !== true || previous === true) return
    // 完整启动结束后丢弃启动期间的临时健康采样，并立即读取正式状态。
    computeStatusRevision++
    void refreshComputeStatus()
  })

  let snapshotRequest: Promise<void> | null = null
  let snapshotRefreshNeeded = false // snapshotRefreshNeeded（读取期间又收到服务端更新，结束后补读）。
  let dshRevision = 0 // dshRevision（宿主状态修订号）：阻止迟到的启动快照覆盖新状态。
  let speakerStatusRevision = 0 // speakerStatusRevision（声纹状态修订号）：保存后忽略迟到的旧状态。
  let reconnectTimer: number | undefined
  let settingsRefreshTimer: number | undefined // settingsRefreshTimer（实时通道断开时设置页补读）。
  let dshStatusTimer: number | undefined
  let computeStatusTimer: number | undefined
  let speakerStatusTimer: number | undefined
  let wakeTasksTimer: number | undefined // wakeTasksTimer（任务页可见期间的状态刷新定时器）。
  let wakeTasksRequest: Promise<void> | null = null // wakeTasksRequest（任务状态读取）：合并并发刷新。
  let noticeDisplayTimer: ReturnType<typeof setTimeout> | undefined
  let noticeFadeTimer: ReturnType<typeof setTimeout> | undefined
  let mutationQueue: Promise<unknown> = Promise.resolve()

  function enqueue<T>(operation: () => Promise<T>): Promise<T> {
    const run = async () => {
      activeMutationGeneration = settingsConnectionGeneration
      try { return await operation() }
      finally { activeMutationGeneration = null }
    }
    const next = mutationQueue.then(run, run)
    mutationQueue = next.then(() => undefined, () => undefined)
    return next
  }

  function clearNoticeTimers() {
    if (noticeDisplayTimer !== undefined) clearTimeout(noticeDisplayTimer)
    if (noticeFadeTimer !== undefined) clearTimeout(noticeFadeTimer)
    noticeDisplayTimer = undefined
    noticeFadeTimer = undefined
  }

  function setNotice(value: string, system = false) {
    clearNoticeTimers()
    lastError.value = ''
    systemNoticeId.value = system && value ? ++noticeSequence : null
    if (!value) {
      notice.value = ''
      noticeVisible.value = false
      return
    }
    notice.value = value
    noticeVisible.value = true
    noticeDisplayTimer = setTimeout(() => {
      noticeDisplayTimer = undefined
      noticeVisible.value = false
      noticeFadeTimer = setTimeout(() => {
        notice.value = ''
        systemNoticeId.value = null
        noticeFadeTimer = undefined
      }, NOTICE_FADE_MS)
    }, NOTICE_DISPLAY_MS)
  }

  function setError(error: unknown) {
    // 受管构建会主动暂停业务服务；该窗口期由组件任务展示进度，不能循环弹连接错误。
    if (application.recovery?.value?.suspended) return
    clearNoticeTimers()
    lastError.value = messageFromError(error)
    notice.value = ''
    noticeVisible.value = false
    systemNoticeId.value = null
  }

  function applySettingsResult(result: ProductMutationResult) {
    if (activeMutationGeneration !== null && activeMutationGeneration !== settingsConnectionGeneration) return
    const candidate = result.settings_snapshot ?? result.settings
    if (!isRecord(candidate)) return
    const next = JSON.parse(JSON.stringify(settings)) as ProductSettingsSnapshot
    next.compute.devices = { ...computeSavedDevices.value }
    next.shadow.experimental_context_gate_enabled = savedShadowGate
    next.approvals = { ...savedApprovalSettings }
    updateSettingsFromResponse(next, result)
    if (applySettings(next, true)) settingsResponseRevision++
  }

  function applySettings(next: ProductSettingsSnapshot, receipt = false) {
    const sync = readSettingsSync(next.sync), currentSync = settings.sync
    if (sync && (retiredSettingsInstances.has(sync.instance_id)
      || sync.instance_id === currentSync?.instance_id && sync.revision < currentSync.revision)) return false
    if (sync && currentSync && sync.instance_id !== currentSync.instance_id) {
      retiredSettingsInstances.add(currentSync.instance_id)
      if (retiredSettingsInstances.size > 16) retiredSettingsInstances.delete(retiredSettingsInstances.values().next().value!)
    }
    const wake = mergeSettingsDraft(wakeForm, { enabled: settings.wake.enabled, keywords: settings.wake.keywords,
      sensitivity: settings.wake.sensitivity }, { enabled: next.wake.enabled, keywords: next.wake.keywords, sensitivity: next.wake.sensitivity })
    const silence = mergeSettingsDraft(silenceSeconds.value, settings.silence.seconds, next.silence.seconds)
    const quiet = mergeSettingsDraft(quietHoursForm, settings.quiet_hours, next.quiet_hours!)
    const speaker = mergeSettingsDraft(speakerForm, Object.fromEntries(Object.keys(speakerForm)
      .map(key => [key, settings.speaker[key as keyof typeof settings.speaker]])), next.speaker)
    const persona = mergeSettingsDraft(personaDocuments, settings.persona, next.persona)
    const instructions = mergeInstructionDrafts(customInstructions.value, settings.custom_instructions,
      next.custom_instructions, instructionBusy.value)
    const devices = mergeSettingsDraft(settings.compute.devices,
      snapshot.value === null ? initialComputeDevices : computeSavedDevices.value, next.compute.devices)
    const audio = { ...next.audio_enhancements! }
    for (const key of pendingAudioEnhancements) audio[key] = settings.audio_enhancements![key] ?? DEFAULT_SETTINGS.audio_enhancements![key] ?? false
    const shadow = settings.shadow.experimental_context_gate_enabled
    const approvals = { ...settings.approvals }
    updateSettingsFromResponse(settings, { settings: next })
    settings.audio_enhancements = audio
    computeSavedDevices.value = { ...next.compute.devices }
    Object.assign(settings.compute.devices, devices)
    savedShadowGate = next.shadow.experimental_context_gate_enabled
    savedApprovalSettings = { ...next.approvals }
    // 外部快照不覆盖正在提交的开关意图，最终值仍取服务端回执。
    if (saving.value && !receipt) {
      settings.shadow.experimental_context_gate_enabled = shadow
      Object.assign(settings.approvals, approvals)
    }
    Object.assign(wakeForm, wake)
    silenceSeconds.value = silence
    Object.assign(quietHoursForm, quiet)
    Object.assign(speakerForm, speaker)
    Object.assign(personaDocuments, persona)
    customInstructions.value = instructions
    return true
  }

  function requestSettingsRefresh() {
    if (adapterDisposed || !application.businessReady.value) return
    if (snapshotRequest) snapshotRefreshNeeded = true
    else void loadSnapshot(false)
  }

  watch(voice.settingsSync, sync => {
    if (sync && (sync.instance_id !== settings.sync?.instance_id || sync.revision > settings.sync.revision)) requestSettingsRefresh()
  })

  watch([
    () => application.snapshot.value?.remote_mode === true,
    () => application.snapshot.value?.host_id,
    () => application.snapshot.value?.endpoint_revision,
    () => application.snapshot.value?.voice_api_url,
  ], () => {
    settingsConnectionGeneration++
    settings.sync = undefined
    retiredSettingsInstances.clear()
    requestSettingsRefresh()
  }, { flush: 'sync' })

  function applySnapshot(value: ProductSnapshot, requestedRegistryRevision: number, requestedDshRevision: number,
    requestedAudioEnhancementRevision: number, requestedInstructionRevision: number, acceptSettings = true) {
    // 重连快照更新服务端基线，正在编辑的表单仍由根层持有。
    const differs = (draft: unknown, saved: unknown) => JSON.stringify(draft) !== JSON.stringify(saved)
    const assignmentDirty = differs(modelAssignments, {
      voice: registry.value.assignments.voice_llm_model_id || '', status: registry.value.assignments.status_llm_model_id || '',
    })
    snapshot.value = value
    if (isRecord(value.dsh) && requestedDshRevision === dshRevision) {
      const state = ['disabled', 'starting', 'ready', 'unavailable', 'exited'].includes(String(value.dsh.state))
        ? value.dsh.state as DshRuntimeStatus['state'] : 'unavailable'
      applyDshStatus({
        enabled: value.dsh.enabled === true,
        state,
        version: typeof value.dsh.version === 'string' ? value.dsh.version : null,
        profile: 'web',
        ui_origin: typeof value.dsh.ui_origin === 'string' ? value.dsh.ui_origin : null,
        message: typeof value.dsh.message === 'string' ? value.dsh.message : '',
      })
      scheduleDshStatusPoll()
    }
    if (acceptSettings) {
      const nextSettings = normalizeSettings(value.settings)
      if (requestedAudioEnhancementRevision !== audioEnhancementRevision) nextSettings.audio_enhancements = settings.audio_enhancements
      if (requestedInstructionRevision !== instructionRevision || instructionWrites > 0) nextSettings.custom_instructions = settings.custom_instructions
      applySettings(nextSettings)
    }
    if (registryRevision === requestedRegistryRevision) {
      registry.value = normalizeRegistry(value.models)
      if (!assignmentDirty) syncAssignments(registry.value.assignments)
    }
  }

  function applyRegistry(value: unknown) {
    const pending = JSON.stringify(modelAssignments) !== JSON.stringify({ voice: registry.value.assignments.voice_llm_model_id || '', status: registry.value.assignments.status_llm_model_id || '' })
    registry.value = normalizeRegistry(value)
    registryRevision += 1
    if (!pending) syncAssignments(registry.value.assignments)
  }

  function syncAssignments(assignments: ProductAssignments) {
    const values: Record<AssignmentSlot, unknown> = {
      voice: assignments.voice_llm_model_id,
      status: assignments.status_llm_model_id,
    }
    for (const slot of Object.keys(values) as AssignmentSlot[]) {
      modelAssignments[slot] = typeof values[slot] === 'string' ? values[slot] : ''
    }
  }

  async function loadSnapshot(refreshAuxiliary = true) {
    if (!application.businessReady.value) return
    if (snapshotRequest) return snapshotRequest
    if (refreshAuxiliary) loading.value = true
    const requestedRegistryRevision = registryRevision
    const requestedDshRevision = dshRevision
    const requestedAudioEnhancementRevision = audioEnhancementRevision
    const requestedInstructionRevision = instructionRevision
    const requestedResponseRevision = settingsResponseRevision
    const requestedConnectionGeneration = settingsConnectionGeneration
    snapshotRequest = productApi.snapshot().then(async value => {
      if (adapterDisposed || requestedConnectionGeneration !== settingsConnectionGeneration) return
      const versioned = readSettingsSync(value.settings?.sync) !== undefined
      applySnapshot(value, requestedRegistryRevision, requestedDshRevision, requestedAudioEnhancementRevision, requestedInstructionRevision,
        versioned || requestedResponseRevision === settingsResponseRevision)
      if (refreshAuxiliary) await Promise.all([refreshSpeaker(), refreshWakeTasks(), refreshComputeStatus()])
      if (refreshAuxiliary && !adapterDisposed && requestedConnectionGeneration === settingsConnectionGeneration) lastError.value = ''
    }).catch(error => {
      // 端点交接已安排读取当前快照；旧读取失败与旧成功回执一样不再影响新目标。
      if (refreshAuxiliary && !adapterDisposed && requestedConnectionGeneration === settingsConnectionGeneration) setError(error)
    }).finally(() => {
      if (refreshAuxiliary) loading.value = false
      snapshotRequest = null
      if (snapshotRefreshNeeded) { snapshotRefreshNeeded = false; requestSettingsRefresh() }
    })
    return snapshotRequest
  }

  async function refreshComputeStatus(refreshCapabilities = false) {
    if (!application.businessReady.value) return
    const revision = computeStatusRevision
    const request = ++computeStatusRequest
    const connectionGeneration = settingsConnectionGeneration // connectionGeneration（读取时绑定的端点代次）。
    try {
      const value = await productApi.computeStatus(refreshCapabilities)
      if (!adapterDisposed && connectionGeneration === settingsConnectionGeneration && revision === computeStatusRevision && request === computeStatusRequest) computeStatus.value = value
    } catch (error) {
      if (!adapterDisposed && connectionGeneration === settingsConnectionGeneration && revision === computeStatusRevision && request === computeStatusRequest) setError(error)
    }
  }

  watch(() => voice.runtimeOperations.value
    .filter(operation => operation.target.startsWith('compute_device:'))
    .map(operation => ({ ...operation })), operations => {
    for (const operation of operations) {
      const previous = computeOperationStates.get(operation.id)
      computeOperationStates.set(operation.id, operation.state)
      if (previous !== 'running' || operation.state === 'running') continue
      const modelId = operation.target.slice('compute_device:'.length) as ProductHotSwitchModelId
      if (!hotSwitchComputeModelIds.has(modelId)) continue
      void (async () => {
        await loadSnapshot()
        if (operation.state !== 'succeeded') {
          // 失败或取消时，保留旧设备偏好，撤掉这行未提交的目标草稿。
          settings.compute.devices[modelId] = computeSavedDevices.value[modelId]
        }
        await refreshComputeStatus()
      })()
    }
    if (computeOperationStates.size > 256) {
      for (const id of computeOperationStates.keys()) {
        if (operations.some(operation => operation.id === id)) continue
        computeOperationStates.delete(id)
        if (computeOperationStates.size <= 128) break
      }
    }
  }, { deep: true, flush: 'sync' })

  /** saveAudioEnhancement（音频增强开关事务）：即时预览目标值，失败时回滚，并保护它不被旧快照覆盖。 */
  async function saveAudioEnhancement(key: AudioEnhancementKey) {
    if (pendingAudioEnhancements.has(key)) return
    const previous = settings.audio_enhancements?.[key] ?? DEFAULT_SETTINGS.audio_enhancements![key] ?? false
    const requested = !previous
    audioEnhancementRevision += 1
    pendingAudioEnhancements.add(key)
    settings.audio_enhancements = {
      ...DEFAULT_SETTINGS.audio_enhancements!, ...settings.audio_enhancements, [key]: requested,
    }
    try {
      const response = await productApi.saveAudioEnhancements({ [key]: requested })
      if (response.settings_snapshot) applySettingsResult({ settings_snapshot: response.settings_snapshot })
      settings.audio_enhancements = { ...DEFAULT_SETTINGS.audio_enhancements!, ...response.settings }
    } catch (failure) {
      settings.audio_enhancements = {
        ...DEFAULT_SETTINGS.audio_enhancements!, ...settings.audio_enhancements, [key]: previous,
      }
      throw failure
    } finally {
      pendingAudioEnhancements.delete(key)
      audioEnhancementRevision += 1
    }
  }

  async function saveComputeSettings(modelId: string) {
    if (!hotSwitchComputeModelIds.has(modelId as ProductHotSwitchModelId)) return
    const selectedModelId = modelId as ProductHotSwitchModelId
    await enqueue(async () => {
      saving.value = true
      try {
        const submitted = settings.compute.devices[selectedModelId]
        const draftsBefore = { ...settings.compute.devices }
        const result = await productApi.saveCompute({ model_id: selectedModelId, device: submitted })
        if (result.accepted === true) {
          // 后端已将切换登记到运行操作状态卡；这里结束按钮等待，不提前标记设置已保存。
          void refreshComputeStatus()
          return
        }
        const latestDrafts = { ...settings.compute.devices }
        applySettingsResult(result)
        for (const id of Object.keys(draftsBefore) as ProductLocalModelId[]) {
          if (id !== selectedModelId || latestDrafts[id] !== submitted) {
            settings.compute.devices[id] = latestDrafts[id] ?? draftsBefore[id]
          }
        }
        computeSavedDevices.value = { ...computeSavedDevices.value, [selectedModelId]: submitted }
        setNotice(result.message || (result.restart_required
          ? '本地模型运行设备设置已保存，重新启动应用后生效。'
          : '本地模型运行设备已切换并即时生效。'))
        await refreshComputeStatus()
      } catch (error) {
        setError(error)
      } finally {
        saving.value = false
      }
    })
  }

  async function refreshWakeTasks() {
    if (wakeTasksRequest) return wakeTasksRequest
    if (!application.businessReady.value) return
    // 唤醒任务由 DSH（代理执行宿主）提供；缺失资源或正在启动时先等待组件就绪。
    const dsh = application.snapshot.value?.components.find(component => component.id === 'dsh')
    if (!dsh || !['ready', 'external'].includes(dsh.state)) return
    const connectionGeneration = settingsConnectionGeneration
    wakeTasksRequest = (async () => {
      try {
        const result = await productApi.wakeTasks()
        if (!adapterDisposed && connectionGeneration === settingsConnectionGeneration) wakeTasks.value = Array.isArray(result.tasks) ? result.tasks : []
      } catch (error) { if (!adapterDisposed && connectionGeneration === settingsConnectionGeneration) setError(error) }
    })()
    try { await wakeTasksRequest } finally { wakeTasksRequest = null }
  }

  function editWakeTask(task: WakeTask) {
    if (task.status !== 'pending') return
    editingWakeTaskId.value = task.task_id
    addingWakeTask.value = false
    wakeTaskDraft.target = task.target
    if (task.when) {
      const date = new Date(task.when)
      const pad = (value: number) => String(value).padStart(2, '0')
      wakeTaskDraft.when = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
    } else wakeTaskDraft.when = ''
    const interval = wakeIntervalParts(task.repeat)
    wakeTaskDraft.intervalHours = interval.hours
    wakeTaskDraft.intervalMinutes = interval.minutes
    wakeTaskDraft.loop = task.loop ?? true
    wakeTaskDraft.triggerCount = String(task.trigger_count ?? 1)
    wakeTaskDraft.text = task.text
    wakeTaskDraft.ruleKind = task.rule_kind || (task.repeat ? 'every' : 'at')
    const rule = task.rule || {}
    wakeTaskDraft.ruleText = String(rule.expression || rule.time || wakeTaskDraft.when.slice(11, 16) || '09:00')
    wakeTaskDraft.timeZone = String(rule.timeZone || Intl.DateTimeFormat().resolvedOptions().timeZone)
    wakeTaskDraft.weekdays = Array.isArray(rule.weekdays) ? rule.weekdays.join(',') : ''
  }

  async function saveWakeTask() {
    if (!editingWakeTaskId.value) return
    const intervalSeconds = wakeTaskDraft.ruleKind === 'every'
      ? wakeIntervalSeconds(wakeTaskDraft.intervalHours, wakeTaskDraft.intervalMinutes)
      : null
    if (wakeTaskDraft.ruleKind === 'every'
        && (intervalSeconds === null || (!wakeTaskDraft.loop && !validWakeTriggerCount(wakeTaskDraft.triggerCount)))) {
      setError(new Error('间隔须为 1 分钟至 24 小时；有限任务的触发次数须为正整数。'))
      return
    }
    saving.value = true
    try {
      const calendar = ['daily', 'weekly', 'cron'].includes(wakeTaskDraft.ruleKind)
      const change = wakeTaskDraft.ruleKind === 'every'
        ? { every_seconds: intervalSeconds! }
        : wakeTaskDraft.ruleKind === 'daily'
        ? { daily: { time: scheduleTime(wakeTaskDraft.ruleText), time_zone: wakeTaskDraft.timeZone } }
        : wakeTaskDraft.ruleKind === 'weekly'
          ? { weekly: { time: scheduleTime(wakeTaskDraft.ruleText), time_zone: wakeTaskDraft.timeZone,
            weekdays: wakeTaskDraft.weekdays.split(',').map(value => Number(value.trim())) } }
          : { cron: { expression: wakeTaskDraft.ruleText, time_zone: wakeTaskDraft.timeZone } }
      await productApi.updateWakeTask(editingWakeTaskId.value, {
        target: wakeTaskDraft.target, text: wakeTaskDraft.text,
        ...(calendar || wakeTaskDraft.ruleKind === 'every'
          ? { change }
          : { when: wakeTaskDraft.when, repeat: '' }),
        ...(wakeTaskDraft.ruleKind === 'every'
          ? { loop: wakeTaskDraft.loop, ...(!wakeTaskDraft.loop ? { trigger_count: Number(wakeTaskDraft.triggerCount) } : {}) }
          : {}),
      })
      editingWakeTaskId.value = ''
      await refreshWakeTasks()
      setNotice('唤醒任务已更新。')
    } catch (error) { setError(error) }
    finally { saving.value = false }
  }

  // scheduleTime（调度时间）：官方接口要求秒数，界面分钟值补零，已有秒数保留。
  function scheduleTime(value: string) { return /^\d{2}:\d{2}$/.test(value) ? `${value}:00` : value }

  function addWakeTask() {
    if (saving.value || addingWakeTask.value) return
    const date = new Date(Date.now() + 3600000)
    const pad = (value: number) => String(value).padStart(2, '0')
    const when = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
    Object.assign(wakeTaskCreateDraft, { ruleKind: 'at', when, time: when.slice(11), weekdays: '',
      intervalHours: '1', intervalMinutes: '0', loop: true, triggerCount: '1',
      timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone, text: '' })
    editingWakeTaskId.value = ''
    addingWakeTask.value = true
  }

  async function createWakeTask() {
    if (saving.value || !addingWakeTask.value) return
    const draft = { ...wakeTaskCreateDraft }
    const text = draft.text.trim()
    const weekdays = draft.weekdays.split(',').filter(Boolean).map(Number)
    const intervalSeconds = draft.ruleKind === 'every' ? wakeIntervalSeconds(draft.intervalHours, draft.intervalMinutes) : null
    if (!text || text.length > 500
        || (draft.ruleKind === 'weekly' && (!weekdays.length || weekdays.some(day => !Number.isInteger(day) || day < 1 || day > 7)))
        || (['daily', 'weekly'].includes(draft.ruleKind) && !/^\d{2}:\d{2}(?::\d{2})?$/.test(draft.time))
        || (draft.ruleKind === 'every' && (intervalSeconds === null || (!draft.loop && !validWakeTriggerCount(draft.triggerCount))))) {
      setError(new Error('请填写有效的任务说明、触发时间、星期或间隔次数。'))
      return
    }
    const date = new Date(draft.when)
    if (draft.ruleKind === 'at' && (!Number.isFinite(date.getTime()) || date.getTime() <= Date.now())) {
      setError(new Error('单次触发时间必须晚于当前时间。'))
      return
    }
    saving.value = true
    try {
      await productApi.createWakeTask({ text,
        ...(draft.ruleKind === 'at' ? { at: date.toISOString() }
          : draft.ruleKind === 'daily' ? { daily: { time: scheduleTime(draft.time), time_zone: draft.timeZone } }
          : draft.ruleKind === 'weekly' ? { weekly: { time: scheduleTime(draft.time), time_zone: draft.timeZone, weekdays } }
            : { every_seconds: intervalSeconds!, loop: draft.loop,
              ...(!draft.loop ? { trigger_count: Number(draft.triggerCount) } : {}) }),
      })
      addingWakeTask.value = false
      await refreshWakeTasks()
      setNotice('任务已保存到 DSH（代理执行宿主），到期进入当时的后台主线。', true)
    } catch (error) { setError(error) }
    finally { saving.value = false }
  }

  async function removeWakeTask(task: WakeTask) {
    if (saving.value) return
    saving.value = true
    try {
      if (task.status === 'pending') await productApi.cancelWakeTask(task.task_id)
      else {
        const result = await productApi.deleteWakeTask(task.task_id)
        if (result.deleted !== true) throw new Error('归档删除未成功，请刷新后重试。')
      }
      wakeTasks.value = wakeTasks.value.filter(item => item.task_id !== task.task_id)
      if (editingWakeTaskId.value === task.task_id) editingWakeTaskId.value = ''
      await refreshWakeTasks()
      setNotice(task.status === 'pending' ? '唤醒任务已取消，记录保存在归档中。' : '归档任务已删除。')
    } catch (error) { setError(error) }
    finally { saving.value = false }
  }

  watch([page, settingsTab, application.businessReady], ([currentPage, tab, ready]) => {
    if (wakeTasksTimer !== undefined) window.clearInterval(wakeTasksTimer)
    wakeTasksTimer = undefined
    if (currentPage === 'settings' && tab === 'wakes' && ready) {
      void refreshWakeTasks()
      wakeTasksTimer = window.setInterval(() => void refreshWakeTasks(), 3000)
    }
  })

  async function openDshConsole() {
    const desktop = desktopPort()
    if (!desktop.available) {
      setError(new Error('DSH 控制台只能由 Voice Terminal 桌面应用打开。'))
      return
    }
    try {
      if (application.snapshot.value?.remote_mode === true) {
        await nativeDeviceApi.remoteDshConsole('open')
        return
      }
      const result = await productApi.launchDsh()
      const launchUrl = new URL(result.url)
      if (!dsh.value.ui_origin || launchUrl.origin !== dsh.value.ui_origin || launchUrl.pathname !== '/' || !launchUrl.searchParams.has('token')) {
        throw new Error('Voice Server 返回了无效的 DSH 地址。')
      }
      await desktop.openConsole(result.url)
    } catch (error) {
      setError(error)
      void productApi.dshStatus().then(value => { if (!adapterDisposed) applyDshStatus(value) }).catch(() => undefined)
    }
  }

  function applyDshStatus(value: DshRuntimeStatus) {
    dshRevision += 1
    dsh.value = value
  }

  function scheduleDshStatusPoll() {
    if (dshStatusTimer !== undefined) window.clearInterval(dshStatusTimer)
    dshStatusTimer = undefined
    if (dsh.value.state !== 'starting') return
    dshStatusTimer = window.setInterval(() => {
      void productApi.dshStatus().then(value => {
        if (adapterDisposed) return
        const wasStarting = dsh.value.state === 'starting'
        applyDshStatus(value)
        if (value.state !== 'starting') {
          if (dshStatusTimer !== undefined) window.clearInterval(dshStatusTimer)
          dshStatusTimer = undefined
          if (wasStarting && (value.state === 'unavailable' || value.state === 'exited')) {
            setError(new Error(value.message || 'DSH 控制台不可用；Voice Terminal 仍可正常使用。'))
          }
        }
      }).catch(() => undefined)
    }, 1000)
  }

  async function refreshSpeaker() {
    if (!application.businessReady.value) return
    const revision = ++speakerStatusRevision
    const connectionGeneration = settingsConnectionGeneration
    try {
      const [status, profile] = await Promise.all([
        productApi.speakerStatus(), productApi.speakerProfile(),
      ])
      if (adapterDisposed || connectionGeneration !== settingsConnectionGeneration) return
      if (revision === speakerStatusRevision) speakerStatus.value = status
      speakerProfile.value = profile
    } catch (error) {
      // The sidecar is optional; do not make the main product snapshot fail.
      if (!adapterDisposed && connectionGeneration === settingsConnectionGeneration && revision === speakerStatusRevision) speakerStatus.value = { service: 'UNAVAILABLE', last_error: messageFromError(error) }
    }
  }

  async function refreshSpeakerStatus() {
    if (!application.businessReady.value) return
    const revision = ++speakerStatusRevision
    const connectionGeneration = settingsConnectionGeneration
    try {
      const status = await productApi.speakerStatus()
      if (!adapterDisposed && connectionGeneration === settingsConnectionGeneration && revision === speakerStatusRevision) speakerStatus.value = status
    } catch (error) {
      if (!adapterDisposed && connectionGeneration === settingsConnectionGeneration && revision === speakerStatusRevision) speakerStatus.value = { service: 'UNAVAILABLE', last_error: messageFromError(error) }
    }
  }

  async function saveSpeaker() {
    await enqueue(async () => {
      saving.value = true
      try {
        const error = speakerControlsError(speakerForm)
        if (error) throw new Error(error)
        // 只提交可见参数；隐藏值由服务端合并，避免旧页面草稿覆盖内部配置。
        const submitted = { mode: speakerForm.mode, owner_only_barge_in: speakerForm.owner_only_barge_in,
          confirm_threshold: speakerForm.confirm_threshold, intra_turn_relaxation: speakerForm.intra_turn_relaxation,
          continuity_relaxation: speakerForm.continuity_relaxation, session_weight: speakerForm.session_weight }
        const result = await productApi.saveSpeaker(submitted)
        const changed = SPEAKER_FIELDS.some(field => speakerForm[field.key] !== submitted[field.key])
          || speakerForm.mode !== submitted.mode || speakerForm.owner_only_barge_in !== submitted.owner_only_barge_in
        applySettingsResult(result)
        if (!changed) Object.assign(speakerForm, settings.speaker)
        await refreshSpeaker()
        setNotice(result.message || '声纹设置已保存。')
      } catch (error) {
        setError(error)
      } finally {
        saving.value = false
      }
    })
  }

  async function saveSpeakerControls() {
    // 模式与开关直接保存；未保存的阈值草稿继续由底部按钮提交。
    const submitted = { mode: speakerForm.mode, owner_only_barge_in: speakerForm.owner_only_barge_in,
      confirm_threshold: settings.speaker.confirm_threshold }
    await enqueue(async () => {
      saving.value = true
      try {
        const result = await productApi.saveSpeaker(submitted)
        applySettingsResult(result)
        await refreshSpeaker()
        setNotice(result.message || '声纹模式与主人打断设置已立即生效。')
      } catch (error) {
        if (speakerForm.mode === submitted.mode) speakerForm.mode = settings.speaker.mode
        if (speakerForm.owner_only_barge_in === submitted.owner_only_barge_in) speakerForm.owner_only_barge_in = settings.speaker.owner_only_barge_in
        setError(error)
      } finally { saving.value = false }
    })
  }

  async function startSpeakerEnrollment() {
    if (!application.businessReady.value || application.snapshot.value?.startup_complete === false) {
      setError(new Error('语音服务尚未就绪，不能开始声纹录音。'))
      return
    }
    const generation = ++enrollmentGeneration
    try {
      const value = await productApi.startSpeakerEnrollment()
      const id = value.enrollment_id
      if (typeof id !== 'string') throw new Error('后端未返回录音会话。')
      if (adapterDisposed || generation !== enrollmentGeneration) {
        await productApi.cancelSpeakerEnrollment(id).catch(() => {})
        return
      }
      const prompts = Array.isArray(value.prompts)
        ? (value.prompts as Array<Record<string, unknown>>)
            .map(item => String(item?.text || '')).filter(text => text.length > 0)
        : []
      const required = typeof value.required_segments === 'number' && value.required_segments > 0
        ? value.required_segments
        : 3
      speakerEnrollment.value = {
        id,
        segments: [],
        prompts,
        required,
        guidance: String(value.guidance || ''),
      }
      setNotice(`录音会话已开始，请依次朗读 ${required} 段不同的句子（每段 5–10 秒）。`)
    } catch (error) { if (!adapterDisposed && generation === enrollmentGeneration) setError(error) }
  }

  async function cancelSpeakerEnrollment(options: unknown = {}) {
    enrollmentGeneration += 1
    const enrollment = speakerEnrollment.value
    speakerEnrollment.value = null
    if (enrollment) {
      try {
        await productApi.cancelSpeakerEnrollment(enrollment.id)
      } catch {
        // The local UI is already reset.  If the server is offline, its
        // short-lived enrollment session still expires and is never written
        // to disk; do not turn a best-effort cleanup into a blocking error.
      }
    }
    const notify = !isRecord(options) || options.notify !== false
    if (notify) {
      setNotice('已取消本次录音会话；未提交的原始录音不会保留。')
    }
  }

  /**
   * Record one enrollment segment on the server, from the same device and
   * processing chain the live session uses.  Browser capture stays available
   * as a fallback via `addSpeakerEnrollmentSegment`.
   */
  async function captureSpeakerEnrollmentSegment(index: number, label: string, seconds: number, signal?: AbortSignal, captureId?: string) {
    if (application.snapshot.value?.startup_complete === false) return null
    const enrollment = speakerEnrollment.value
    if (!enrollment) return null
    try {
      const result = await productApi.captureSpeakerEnrollmentSegment(enrollment.id, {
        index, label, seconds, ...(captureId ? { capture_id: captureId } : {}),
      }, signal)
      if (adapterDisposed || signal?.aborted || speakerEnrollment.value?.id !== enrollment.id) return null
      if (!enrollment.segments.includes(index)) enrollment.segments.push(index)
      const quality = isRecord(result.quality) ? result.quality : {}
      const speech = Number(quality.speech_ms || 0) / 1000
      setNotice(`第 ${index + 1} 段已录制：有效人声 ${speech.toFixed(1)} 秒。`)
      return true
    } catch (error) {
      if (adapterDisposed || signal?.aborted) return null
      const detail = isRecord(error) ? error : {}
      // No server-side capture device: let the caller fall back to browser
      // recording rather than blocking enrollment entirely.
      if (String(detail.code || '').includes('SPEAKER_CAPTURE_UNAVAILABLE')) return false
      setError(error)
      return null
    }
  }

  async function captureSpeakerTest(seconds: number, signal?: AbortSignal, captureId?: string) {
    if (application.snapshot.value?.startup_complete === false) {
      setError(new Error('组件仍在启动，请稍后再进行声纹测试。'))
      return null
    }
    try {
      const result = await productApi.captureSpeakerTest({ seconds, ...(captureId ? { capture_id: captureId } : {}) }, signal)
      if (adapterDisposed || signal?.aborted) return null
      speakerTestResult.value = result
      setNotice('现场声纹测试已完成。')
      return true
    } catch (error) {
      if (adapterDisposed || signal?.aborted) return null
      const detail = isRecord(error) ? error : {}
      if (String(detail.code || '').includes('SPEAKER_CAPTURE_UNAVAILABLE')) return false
      setError(error)
      return null
    }
  }

  async function addSpeakerEnrollmentSegment(index: number, label: string, pcmBase64: string) {
    const enrollment = speakerEnrollment.value
    if (!enrollment) return
    try {
      await productApi.addSpeakerEnrollmentSegment(enrollment.id, {
        index, label, pcm_base64: pcmBase64,
      })
      if (adapterDisposed || speakerEnrollment.value?.id !== enrollment.id) return
      if (!enrollment.segments.includes(index)) enrollment.segments.push(index)
      setNotice(`第 ${index + 1} 段录音已接收。`)
    } catch (error) { setError(error) }
  }

  async function commitSpeakerEnrollment() {
    if (saving.value) return
    const enrollment = speakerEnrollment.value
    const required = enrollment?.required && enrollment.required > 0 ? enrollment.required : 3
    if (!enrollment || enrollment.segments.length !== required) {
      setError(new Error(`请先完成${required}段录音。`))
      return
    }
    saving.value = true
    try {
      const result = await productApi.commitSpeakerEnrollment(enrollment.id)
      if (adapterDisposed || speakerEnrollment.value?.id !== enrollment.id) return
      speakerEnrollment.value = null
      await refreshSpeaker()
      const detail = isRecord(result.enrollment) ? result.enrollment : {}
      const weakest = Number(detail.min_similarity)
      const suffix = Number.isFinite(weakest) ? `三段最低相似度 ${weakest.toFixed(2)}。` : ''
      setNotice(`声纹资料已更新；原始录音已删除。${suffix}`)
    } catch (error) { if (!adapterDisposed && speakerEnrollment.value?.id === enrollment.id) setError(error) }
    finally { saving.value = false }
  }

  async function deleteSpeakerTemplate(id: string) {
    try {
      const result = await productApi.deleteSpeakerTemplate(id)
      if (typeof result.downgraded_to === 'string') {
        // Profile loss disables filtering while preserving the independent
        // owner-only toggle so the UI can show that it is selected but inert.
        speakerForm.mode = result.downgraded_to
        settings.speaker.mode = result.downgraded_to as typeof settings.speaker.mode
      }
      await refreshSpeaker()
      setNotice(typeof result.downgraded_to === 'string'
        ? '主人声纹资料已删除；依赖声纹的能力当前不可用，主人打断保持选中但不会执行。'
        : '声纹模板已删除。')
    } catch (error) { setError(error) }
  }

  async function setSpeakerTemplateCentroid(id: string, include: boolean) {
    try {
      await productApi.setSpeakerTemplateCentroid(id, include)
      await refreshSpeaker()
      setNotice(include ? '模板已纳入主声纹中心。' : '模板已从主声纹中心移除。')
    } catch (error) { setError(error) }
  }

  async function testSpeakerAudio(pcmBase64: string) {
    const generation = enrollmentGeneration
    try {
      const result = await productApi.testSpeaker({ pcm_base64: pcmBase64 })
      if (adapterDisposed || generation !== enrollmentGeneration) return
      speakerTestResult.value = result
      setNotice('现场声纹测试已完成。')
    } catch (error) { setError(error) }
  }

  async function refreshRegistry() {
    const connectionGeneration = settingsConnectionGeneration
    try {
      const registry = await productApi.registry()
      if (adapterDisposed || connectionGeneration !== settingsConnectionGeneration) return
      applyRegistry(registry)
      lastError.value = ''
    } catch (error) {
      if (!adapterDisposed && connectionGeneration === settingsConnectionGeneration) setError(error)
    }
  }

  const remoteMode = computed(() => application.snapshot.value?.remote_mode === true)
  const connected = computed(() => remoteMode.value
    ? application.snapshot.value?.management_connected === true && application.snapshot.value?.remote_business_ready === true
    : voice.connection.value === 'connected')
  const managementConnected = computed(() => remoteMode.value
    && application.snapshot.value?.management_connected === true) // managementConnected（服务端管理通道连接状态）。
  const voiceConnected = computed(() => voice.connection.value === 'connected') // voiceConnected（实时语音 WebSocket 状态）。
  const voiceReady = computed(() => voiceConnected.value)
  const recordingPhase = computed(() => voice.ownDevice.value?.recording_phase ?? 'idle')
  const sessionListening = computed(() => remoteMode.value ? recordingPhase.value === 'recording' : voice.listening.value)
  const remoteListeningRequested = computed(() => voice.deviceIntent.value?.enable === true
    || recordingPhase.value !== 'idle' || voice.ownDevice.value?.media_ready === true && voice.devices.value?.listening_requested === true)
  const listeningControlReady = computed(() => remoteMode.value
    ? voiceConnected.value && voice.ownDevice.value?.media_ready === true
    : voiceReady.value)
  watch(voice.devices, value => { deviceState.value = value }, { flush: 'sync' })
  watch(voice.deviceIntentError, value => { if (value) setError(new Error(value)) })
  // corePhase（核心能力阶段）：以宿主发布的 core_phase 为准；旧宿主缺少该字段时按 core_available 回落。
  const corePhase = computed(() => application.snapshot.value?.core_phase
    ?? (application.snapshot.value?.core_available ? 'ready' : 'failed'))
  const coreUnavailable = computed(() => application.managed.value && application.businessReady.value
    && corePhase.value === 'failed')
  // coreStarting（核心能力加载中）：界面显示“启动中”并暂时拦截主监听，不进入报错状态。
  const coreStarting = computed(() => application.managed.value && application.businessReady.value
    && corePhase.value === 'starting')
  // 输入与输出独立运行；实际播放可早于输入结束判定完成。打断及错误仍优先呈现。
  const runtimeState = computed<ProductRuntimeState>(() => remoteMode.value
    ? normalizeRuntimeState(voice.state.value, voiceConnected.value)
    : coreUnavailable.value && connected.value ? 'error'
    : coreStarting.value && connected.value && !voice.listening.value ? 'standby'
    : connected.value && voice.listening.value && !['ERROR', 'INTERRUPTING'].includes(voice.state.value)
      && voice.activeSpeech.value?.state === 'playing' ? 'speaking'
      : normalizeRuntimeState(voice.state.value, connected.value))
  const runtimeSource = computed(() => snapshot.value?.runtime)
  const quietStatus = computed(() => connected.value && !remoteMode.value ? voice.quietHours : runtimeSource.value?.quiet_hours)
  const current = computed<Partial<CurrentTurnSnapshot>>(() => remoteMode.value
    ? voiceConnected.value ? voice.current : snapshot.value?.conversation?.current || defaultCurrent()
    : connected.value ? voice.current : snapshot.value?.conversation?.current || defaultCurrent())
  let shownProfileNotice = ''
  watch([page, application.overlay, () => application.snapshot.value?.host_id,
    voice.speakerProfileNotice, lastError], ([activePage, overlay, host, message, error]) => {
    if (message === null) return
    if (!message) { shownProfileNotice = ''; return }
    const key = JSON.stringify([host, message])
    if (activePage === 'home' && !overlay && !error && key !== shownProfileNotice) {
      shownProfileNotice = key
      setNotice(message)
    }
  })
  const conversation = computed(() => remoteMode.value
    ? voiceConnected.value ? voice.recentTurns.value : snapshot.value?.conversation?.recent || []
    : connected.value ? voice.recentTurns.value : snapshot.value?.conversation?.recent || [])

  // The rail renders the server-ordered conversation log directly.  Ordering is
  // the server's ``seq``, so a system-owned line (the KWS wake acknowledgement)
  // keeps the place it really happened in and a reload restores the same view
  // instead of rebuilding the chronology from three unrelated projections.  The
  // offline bootstrap exposes the same projection from the product API.
  const railEntries = computed<ConversationEntry[]>(() => remoteMode.value
    ? voiceConnected.value ? voice.conversationEntries.value : snapshot.value?.conversation?.entries || []
    : connected.value ? voice.conversationEntries.value : snapshot.value?.conversation?.entries || [])

  const recordedMessageKeys = new Set<string>() // recordedMessageKeys（已入账的消息身份）：历史清空或裁剪后不从当前稿、结束缓存恢复旧气泡。
  watch(() => railEntries.value.map(entry => entry.kind === 'user_turn'
    ? userMessageKey(entry.turn_id || `${entry.conversation_id}:${entry.seq}`)
    : speechMessageKey(entry.conversation_id, entry.speech_id || String(entry.seq))), keys => {
    for (const key of keys) recordedMessageKeys.add(key)
    while (recordedMessageKeys.size > 256) recordedMessageKeys.delete(recordedMessageKeys.values().next().value!)
  }, { immediate: true, flush: 'sync' })

  const conversationRows = computed<ConversationRow[]>(() => {
    const playingKeys = new Set(voice.playbackQueue.value
      .filter(item => item.state === 'playing')
      .map(item => `${item.conversation_id}\u0000${item.speech_id}`))
    // empty_input（空输入）、speaker_blocked（声纹拦截）：不创建空产品气泡，保留诊断记录及服务端顺序号。
    return railEntries.value
      .filter(entry => !(entry.kind === 'user_turn'
        && ['empty_input', 'speaker_blocked'].includes(entry.status ?? '') && !entry.text.trim()))
      .map(entry => ({
        key: entry.kind === 'user_turn'
          ? userMessageKey(entry.turn_id || `${entry.conversation_id}:${entry.seq}`)
          : speechMessageKey(entry.conversation_id, entry.speech_id || String(entry.seq)),
        role: entry.kind === 'screen_capture' ? 'tool' as const : entry.kind === 'user_turn' ? 'user' as const : 'assistant' as const,
        attachments: entry.attachments?.map(a => ({ ...a, conversation_id: entry.conversation_id })),
        kind: entry.kind,
        text: entry.text,
        at: entry.at,
        status: entry.status,
        termination: entry.termination,
        delivery: entry.delivery,
        speaking: entry.speech_id ? playingKeys.has(`${entry.conversation_id}\u0000${entry.speech_id}`) : false,
      }))
  })

  // pendingSpeechRows（尚未进入顺序记录的播报）：复用现有输出记录桥接物理播放结束与正式结算的间隙。
  // 播放队列、结束记录与正式记录的 key（渲染标识）一致，切换来源不重建气泡。
  const pendingSpeechRows = computed<PendingSpeechRow[]>(() => {
    const settled = new Set(railEntries.value
      .map(entry => `${entry.conversation_id}\u0000${entry.speech_id}`))
    const rows = new Map<string, PendingSpeechRow>() // rows（按事务身份去重的显示条目）。
    for (const item of voice.speechOutputs.value) {
      if (voice.agentEpisode.value?.conversation_id && item.conversation_id !== voice.agentEpisode.value.conversation_id) continue
      if (!item.text?.trim() || settled.has(`${item.conversation_id}\u0000${item.speech_id}`)) continue
      const key = speechMessageKey(item.conversation_id, item.speech_id)
      if (recordedMessageKeys.has(key)) continue
      rows.set(key, {
        key,
        conversationId: item.conversation_id,
        speechId: item.speech_id,
        turnId: item.turn_id,
        text: item.text,
        state: 'settling',
        status: item.status,
        speaking: false,
      })
    }
    for (const item of voice.playbackQueue.value) {
      if (!item.text?.trim() || settled.has(`${item.conversation_id}\u0000${item.speech_id}`)) continue
      const key = speechMessageKey(item.conversation_id, item.speech_id)
      if (recordedMessageKeys.has(key)) continue
      rows.set(key, {
        key,
        conversationId: item.conversation_id,
        speechId: item.speech_id,
        turnId: item.turn_id,
        text: item.text,
        state: item.state,
        speaking: item.state === 'playing',
      })
    }
    return [...rows.values()]
  })

  const currentTurnId = computed(() => remoteMode.value && !voiceConnected.value
    ? current.value.turn_id ?? null : voice.currentTurnId.value)
  const currentTurnLogged = computed(() => {
    const turnId = currentTurnId.value
    if (!turnId) return false
    return recordedMessageKeys.has(userMessageKey(turnId))
      || railEntries.value.some(entry => entry.kind === 'user_turn' && entry.turn_id === turnId)
  })
  const currentTurnSpeechLogged = computed(() => {
    const turnId = currentTurnId.value
    return Boolean(turnId) && railEntries.value
      .some(entry => entry.turn_id === turnId && entry.kind !== 'user_turn')
  })
  const currentTurnSpeechPending = computed(() => {
    const turnId = currentTurnId.value
    return Boolean(turnId) && pendingSpeechRows.value.some(row => row.turnId === turnId)
  })
  // 远程模式的语音连接同时接收服务端产品事件（runtime.snapshot、shadow.product），
  // 后台轨迹与待决审批必须跟该实时流走；只有实时通道未连接或尚未收到权威投影时，
  // 才回退到打开页面时读取的产品快照，避免把一次性快照当成持续更新的状态。
  const shadow = computed<ShadowProductSnapshot>(() => {
    if (remoteMode.value) {
      const live = voice.shadowProduct.value
      const liveReady = live.backend !== undefined || live.available
        || (live.activities?.length ?? 0) > 0 || (live.timeline?.length ?? 0) > 0
      if (voiceConnected.value && liveReady) return live
      return snapshot.value?.shadow || defaultShadow()
    }
    return connected.value ? voice.shadowProduct.value : snapshot.value?.shadow || defaultShadow()
  })
  const uiModels = computed<ProductUiModel[]>(() => {
    const providers = new Map(registry.value.providers.map(provider => [provider.id, provider]))
    return registry.value.models.map(item => {
      const provider = providers.get(item.provider_id)
      return {
        ...item,
        provider: provider?.name || item.origin || '未知供应商',
        modelId: item.model_id,
        path: item.local_path || '',
        status: item.verification === 'verified' ? 'verified' : item.verification === 'inherited' ? 'inherited' : item.health || item.verification || 'needs_check',
        maxContextTokens: item.max_context_tokens,
        allowedReasoning: item.allowed_reasoning,
      }
    })
  })
  const availableLlmModels = computed(() => uiModels.value.filter(item =>
    item.capability === 'llm' && !item.hidden && ['verified', 'inherited'].includes(item.verification),
  ))
  const availableTtsModels = computed(() => uiModels.value.filter(item =>
    item.capability === 'tts' && !item.hidden && ['verified', 'inherited'].includes(item.verification),
  ))
  const visibleLocalPool = computed(() => uiModels.value.filter(item => item.capability !== 'llm' && item.capability !== 'tts' && !item.hidden))
  const hiddenPool = computed(() => uiModels.value.filter(item => item.hidden))
  const managedApiModelPool = computed(() => uiModels.value.filter(item => item.origin === 'product_managed' && (item.capability === 'llm' || item.capability === 'tts') && !item.hidden))
  const selectedModels = computed(() => ({
    voice: uiModels.value.find(item => item.id === modelAssignments.voice),
    status: uiModels.value.find(item => item.id === modelAssignments.status),
  }))
  const activeModels = computed(() => {
    const committed = registry.value.assignments
    const runtimeLlm = uiModels.value.filter(item => item.origin === 'runtime_config' && item.capability === 'llm')
    const committedOrRuntime = (key: 'voice_llm_model_id' | 'status_llm_model_id', fallbackIndex: number) =>
      uiModels.value.find(item => item.id === committed[key]) || runtimeLlm[fallbackIndex]
    return {
      voice: committedOrRuntime('voice_llm_model_id', 0),
      status: committedOrRuntime('status_llm_model_id', 1),
      tts: registry.value.tts_profiles.find(item => item.id === committed.tts_profile_id)
        || registry.value.tts_profiles.find(item => item.origin === 'runtime_config'),
    }
  })
  const activeTtsModel = computed<ProductUiModel | undefined>(() => {
    const profile = activeModels.value.tts
    return profile ? uiModels.value.find(item => item.id === profile.model_id) : undefined
  })

  const latencyMs = computed(() => {
    if (remoteMode.value) {
      // 远程模式沿用同一套浏览器首音计时：不从服务端 latency 快照映射，也不与服务端同步时钟。
      return voiceConnected.value ? voice.perceptualLatencyMs.value : null
    }
    if (connected.value) {
      // 首音延迟由浏览器本地计时；收到首个真实播放事件后停止计时。
      return voice.perceptualLatencyMs.value
    }
    const values = runtimeSource.value?.latency?.values
    if (!values) return null
    const candidates = [values.speech_end_to_playback_ms, values.agent_request_to_speak_ms, values.turn_total_ms]
    return candidates.find(value => typeof value === 'number' && Number.isFinite(value)) ?? null
  })
  const latencyRunning = computed(() => remoteMode.value
    ? voiceConnected.value && voice.perceptualLatencyRunning.value
    : connected.value && voice.perceptualLatencyRunning.value)

  function setListening(enabled: boolean) {
    return remoteMode.value ? voice.setDeviceListening(enabled)
      : listeningControlReady.value && application.snapshot.value?.startup_complete !== false && voice.setListening(enabled)
  }

  function runtimeAction() {
    if (remoteMode.value) return setListening(!remoteListeningRequested.value)
    if (voice.inputPaused.value) return false
    if (!application.businessReady.value) return false
    if (application.snapshot.value?.startup_complete === false) return false
    if (!connected.value) {
      voice.connect()
      void loadSnapshot()
      return false
    }
    if (coreUnavailable.value) {
      setError(new Error('语音能力尚未就绪，请先完成模型配置或查看本地组件。'))
      return false
    }
    return voice.toggleListening()
  }

  function compactSession() {
    if (!voiceReady.value || application.snapshot.value?.startup_complete === false) return false
    return voice.compactSession()
  }

  function clearSession() {
    if (!voiceReady.value || application.snapshot.value?.startup_complete === false) return false
    return voice.clearSession()
  }

  function setReasoningMode(mode: ReasoningMode) {
    if (!voiceReady.value || application.snapshot.value?.startup_complete === false) return false
    return voice.setReasoningMode(mode)
  }

  function toggleProviderReasoning(value: string) {
    const current = providerForm.allowedReasoning
    if (current.includes(value)) {
      if (current.length === 1) return
      providerForm.allowedReasoning = current.filter(item => item !== value)
      return
    }
    providerForm.allowedReasoning = [...current, value]
  }

  function addWakeKeyword() {
    if (wakeForm.keywords.length >= MAX_WAKE_KEYWORDS) return
    wakeForm.keywords.push('')
  }

  function removeWakeKeyword(index: number) {
    // One phrase is mandatory: the wake word must always exist.
    if (wakeForm.keywords.length <= 1) return
    wakeForm.keywords.splice(index, 1)
  }

  async function saveWake() {
    await enqueue(async () => {
      saving.value = true
      try {
        const keywords = wakeForm.keywords.map(item => item.trim()).filter(Boolean)
        if (!keywords.length) {
          setError('请至少填写 1 个唤醒词。')
          return
        }
        const result = await productApi.saveWake({
          enabled: wakeForm.enabled,
          keywords,
          sensitivity: wakeForm.sensitivity,
        })
        applySettingsResult(result)
        setNotice(result.message || 'KWS（关键词唤醒）设置已保存并立即生效。')
      } catch (error) {
        setError(error)
      } finally {
        saving.value = false
      }
    })
  }

  async function saveSilence() {
    await enqueue(async () => {
      saving.value = true
      try {
        const result = await productApi.saveSilence({ seconds: silenceSeconds.value })
        applySettingsResult(result)
        setNotice(result.message || '静默设置已保存，当前计时窗口立即采用新时长。')
      } catch (error) {
        setError(error)
      } finally {
        saving.value = false
      }
    })
  }

  async function saveQuietHours() {
    await enqueue(async () => {
      saving.value = true
      try {
        const result = await productApi.saveQuietHours({ ...quietHoursForm })
        applySettingsResult(result)
        setNotice(result.message || '被动静默时间已即时生效。')
      } catch (error) {
        setError(error)
      } finally {
        saving.value = false
      }
    })
  }

  async function saveApprovalSettings() {
    const desired = { ...settings.approvals } // desired（当前希望保存的授权确认设置）。
    await enqueue(async () => {
      saving.value = true
      try {
        const result = await productApi.saveApprovals(desired)
        applySettingsResult(result)
        savedApprovalSettings = { ...settings.approvals }
        setNotice(result.message || '授权确认设置已即时生效。')
      } catch (error) {
        Object.assign(settings.approvals, savedApprovalSettings)
        requestSettingsRefresh()
        setError(error)
      } finally {
        saving.value = false
      }
    })
  }

  async function saveShadowGate() {
    const desired = settings.shadow.experimental_context_gate_enabled
    await enqueue(async () => {
      saving.value = true
      try {
        const result = await productApi.saveShadow({ experimental_context_gate_enabled: desired })
        applySettingsResult(result)
        setNotice(result.message || 'Shadow 上下文门禁设置已立即生效。')
      } catch (error) {
        settings.shadow.experimental_context_gate_enabled = savedShadowGate
        requestSettingsRefresh()
        setError(error)
      } finally {
        saving.value = false
      }
    })
  }

  async function savePersona() {
    await enqueue(async () => {
      saving.value = true
      try {
        const result = await productApi.savePersona({ ...personaDocuments })
        applySettingsResult(result)
        setNotice(result.message || '人格与用户资料已保存；新会话开始后生效。')
      } catch (error) {
        setError(error)
      } finally {
        saving.value = false
      }
    })
  }

  async function saveCustomInstructions() {
    await enqueue(async () => {
      saving.value = true
      instructionRevision++; instructionWrites++
      try {
        const draftSnapshot = JSON.stringify(customInstructions.value) // draftSnapshot（提交前草稿，独立于字段规范化）。
        const submitted = customInstructions.value.map(item => ({ ...item,
          keywords: [...new Set((item.keywords ?? []).map(word => word.trim()))],
        }))
        const result = await productApi.saveCustomInstructions({ custom_instructions: submitted })
        const changed = JSON.stringify(customInstructions.value) !== draftSnapshot
        applySettingsResult(result)
        if (!changed) customInstructions.value = settings.custom_instructions.map(item => ({ ...item }))
        setNotice(result.message || '自定义指令已保存，后续模型请求立即使用新内容。')
      } catch (error) {
        setError(error)
      } finally {
        instructionRevision++; instructionWrites--
        saving.value = false
      }
    })
  }

  async function persistInstruction(id: string, operation: 'save' | 'toggle' | 'delete', enabled?: boolean): Promise<boolean> {
    if (instructionBusy.value.includes(id)) return false
    const draft = customInstructions.value.find(item => item.id === id)
    if (!draft) return false
    const draftSnapshot = JSON.stringify(draft) // 保存期间只合并本条目，保留其它条目的草稿。
    const submitted: CustomInstruction = { ...draft, name: (draft.name ?? '').trim(), trigger: draft.trigger.trim(),
      instruction: draft.instruction.trim(), keywords: [...new Set((draft.keywords ?? []).map(word => word.trim()))] }
    const error = !submitted.trigger || !submitted.instruction ? '请填写触发语义和执行目标。'
      : submitted.trigger.length > 200 || submitted.instruction.length > 2000 ? '触发语义最多 200 字，执行目标最多 2000 字。'
      : submitted.name!.length > 80 || submitted.name!.includes('\0') ? '指令名称最多 80 字。'
      : submitted.keywords!.some(word => !/^[\u3400-\u4dbf\u4e00-\u9fff]{2,4}$/u.test(word)) ? '每个触发关键词须为 2～4 个汉字。' : ''
    if (operation === 'save' && error) { instructionErrors.value[id] = error; return false }
    delete instructionErrors.value[id]
    instructionBusy.value = [...instructionBusy.value, id]
    instructionRevision++; instructionWrites++
    try {
      return await enqueue(async () => {
        const previous = settings.custom_instructions.find(item => item.id === id)
        if (operation === 'toggle' && !previous) return false
        if (operation !== 'delete' || previous) {
          // 客户端只表达目标条目和操作；合并及最终判断由服务端执行。
          const result = await productApi.saveCustomInstructions(operation === 'save' ? { operation, id, value: submitted }
            : operation === 'toggle' ? { operation, id, enabled } : { operation, id })
          applySettingsResult(result)
        }
        const current = customInstructions.value.find(item => item.id === id)
        const stored = settings.custom_instructions.find(item => item.id === id)
        if (operation === 'delete') customInstructions.value = customInstructions.value.filter(item => item.id !== id)
        else if (current && stored) {
          if (operation === 'toggle') current.enabled = stored.enabled
          else if (JSON.stringify(current) === draftSnapshot) Object.assign(current, stored, { keywords: [...(stored.keywords ?? [])] })
        }
        setNotice(operation === 'delete' ? '指令已删除。' : operation === 'toggle' ? '指令启用状态已保存。' : '指令已保存，后续模型请求立即使用新内容。')
        return true
      })
    } catch (error) {
      instructionErrors.value[id] = error instanceof Error ? error.message : '指令保存失败，请重试。'
      requestSettingsRefresh()
      return false
    } finally {
      instructionRevision++; instructionWrites--
      instructionBusy.value = instructionBusy.value.filter(key => key !== id)
    }
  }
  const saveInstructionEntry = (id: string) => persistInstruction(id, 'save') // 保存单条指令。
  const toggleInstructionEntry = (id: string, enabled: boolean) => persistInstruction(id, 'toggle', enabled)
  const deleteInstructionEntry = (id: string) => persistInstruction(id, 'delete')

  async function scanModels() {
    await enqueue(async () => {
      modelScanState.value = 'scanning'
      try {
        applyRegistry(await productApi.scanModels())
        modelScanState.value = 'complete'
        setNotice('已完成真实扫描：现有配置和受管模型目录已同步。')
      } catch (error) {
        modelScanState.value = 'idle'
        setError(error)
      }
    })
  }

  function providerPayload(modelId?: string) {
    const isTts = providerForm.protocol === 'minimax'
    const payload: Record<string, unknown> = {
      name: providerForm.name,
      base_url: providerForm.baseUrl,
      protocol: providerForm.protocol,
      capability: isTts ? 'tts' : 'llm',
      api_key: providerForm.apiKey,
      ...(modelId ? { model_id: modelId } : {}),
    }
    if (!isTts) {
      payload.model_policy = {
        max_context_tokens: providerForm.maxContextTokens,
        allowed_reasoning: [...providerForm.allowedReasoning],
      }
    } else {
      payload.voice_id = providerForm.voiceId
      payload.output_format = 'pcm'
      payload.transport = 'websocket_bidi'
      payload.scheduling = 'direct'
      payload.tts_profile = {
        voice_id: providerForm.voiceId,
        output_format: 'pcm',
        transport: 'websocket_bidi',
        scheduling: 'direct',
      }
    }
    return payload
  }

  function requireProviderKey() {
    if (providerForm.apiKey.trim()) return true
    setError(new Error('请输入 API Key；它只会保留到当前一次真实请求结束。'))
    return false
  }

  async function discoverProvider() {
    if (!requireProviderKey()) return
    providerStep.value = 'discovering'
    discoveredModels.value = []
    try {
      const result = await productApi.validateProvider(providerPayload())
      const discovered = Array.isArray(result.discovered_models)
        ? result.discovered_models.filter(item => typeof item === 'string') as string[]
        : []
      discoveredModels.value = discovered
      if (discovered.length) {
        providerStep.value = 'select-model'
        setNotice('已发现模型列表；请再次输入 API Key，再选择一个模型执行最小真实能力测试。')
      } else if (result.requires_custom_model_id) {
        providerStep.value = 'custom-id'
        setNotice('该服务未提供模型列表；请再次输入 API Key，填写模型 ID 后执行最小能力测试。')
      } else if (result.ok === true && Array.isArray(result.models) && result.models.length) {
        providerForm.customModelId = String(result.models[0])
        providerStep.value = 'verified'
      } else {
        providerStep.value = 'idle'
        setError(new Error(typeof result.message === 'string' ? result.message : '供应商发现失败。'))
      }
    } catch (error) {
      providerStep.value = 'idle'
      setError(error)
    } finally {
      // Discovery is one complete credential use.  The next validation step
      // deliberately asks for the key again instead of retaining it in the
      // adapter between requests.
      providerForm.apiKey = ''
    }
  }

  async function verifyCustomModel(modelId = providerForm.customModelId) {
    const selected = modelId.trim()
    if (!selected) {
      providerForm.apiKey = ''
      setError(new Error('请输入模型 ID 后再执行最小能力测试。'))
      return
    }
    if (!requireProviderKey()) return
    providerStep.value = 'discovering'
    try {
      const result = await productApi.validateProvider(providerPayload(selected))
      if (result.ok === true && Array.isArray(result.models) && result.models.includes(selected)) {
        providerForm.customModelId = selected
        providerStep.value = 'verified'
        setNotice('已通过最小真实能力测试，可以加入模型池。')
      } else {
        providerStep.value = 'custom-id'
        setError(new Error(typeof result.message === 'string' ? result.message : '模型最小能力测试未通过。'))
      }
    } catch (error) {
      providerStep.value = 'custom-id'
      setError(error)
    } finally {
      providerForm.apiKey = ''
    }
  }

  async function addVerifiedProvider() {
    const modelId = providerForm.customModelId.trim()
    if (providerStep.value !== 'verified' || !modelId) {
      setError(new Error('请先完成模型发现和最小真实能力测试。'))
      return
    }
    if (!requireProviderKey()) return
    await enqueue(async () => {
      try {
        const result = await productApi.addProvider(providerPayload(modelId))
        applyRegistry(result)
        providerForm.apiKey = ''
        providerForm.customModelId = ''
        providerStep.value = 'idle'
        setNotice('验证成功，模型已加入产品模型池。')
      } catch (error) {
        setError(error)
      } finally {
        // The key is never retained after either outcome.
        providerForm.apiKey = ''
      }
    })
  }

  async function updateModel(model: ProductUiModel, changes: Record<string, unknown>) {
    return await enqueue(async () => {
      try {
        applyRegistry(await productApi.updateModel(model.id, changes))
        setNotice(`${model.provider} · ${model.name} 的模型策略已保存。`)
        return true
      } catch (error) {
        setError(error)
        return false
      }
    })
  }

  async function deleteModel(model: ProductUiModel) {
    return await enqueue(async () => {
      try {
        applyRegistry(await productApi.deleteModel(model.id))
        setNotice(`${model.provider} · ${model.name} 已从模型池删除。`)
        return true
      } catch (error) {
        setError(error)
        return false
      }
    })
  }

  async function hideModel(model: ProductUiModel) {
    await enqueue(async () => {
      try {
        applyRegistry(await productApi.hideModel(model.id))
        setNotice(`${model.provider} · ${model.name} 已隐藏。`)
      } catch (error) {
        setError(error)
      }
    })
  }

  async function restoreModel(model: ProductUiModel) {
    await enqueue(async () => {
      try {
        applyRegistry(await productApi.restoreModel(model.id))
        setNotice(`${model.provider} · ${model.name} 已恢复。`)
      } catch (error) {
        setError(error)
      }
    })
  }

  function assignmentPayload() {
    return {
      voice_llm_model_id: modelAssignments.voice || null,
      status_llm_model_id: modelAssignments.status || null,
    }
  }

  // pendingApply（待确认分配）：确认时提交用户已看过影响说明的同一组模型。
  let pendingApply: ReturnType<typeof assignmentPayload> | null = null
  async function requestModelApply() {
    const proposed = assignmentPayload()
    pendingApply = null
    try {
      const result = await enqueue(() => productApi.applyAssignments(proposed, false))
      pendingApply = proposed
      applyImpact.value = Array.isArray(result.impact) ? result.impact.filter(item => typeof item === 'string') : []
      return result
    } catch (error) {
      setError(error)
      return null
    }
  }

  async function confirmModelApply() {
    const proposed = pendingApply
    if (!proposed) return null
    restartState.value = 'restarting'
    try {
      const result = await enqueue(() => productApi.applyAssignments(proposed, true))
      if (result.applied === true) {
        const submittedStillCurrent = JSON.stringify(assignmentPayload()) === JSON.stringify(proposed)
        const newerDraft = { ...modelAssignments }
        pendingApply = null
        restartState.value = 'complete'
        if (isRecord(result.assignments)) applyRegistry({ ...registry.value, assignments: result.assignments })
        if (!submittedStillCurrent) Object.assign(modelAssignments, newerDraft)
        setNotice(typeof result.message === 'string' ? result.message : '模型服务已重启，新的配置已生效。')
        await loadSnapshot()
      } else {
        restartState.value = 'error'
        setError(new Error(typeof result.message === 'string' ? result.message : '模型服务重启失败，已保留上一份有效配置。'))
      }
      return result
    } catch (error) {
      restartState.value = 'error'
      setError(error)
      return null
    }
  }

  function retry() {
    if (remoteMode.value) {
      if (application.snapshot.value?.voice_ws_url
        && voice.connection.value === 'offline') voice.connect()
      if (application.businessReady.value) void loadSnapshot()
      return
    }
    if (!application.businessReady.value) return
    if (!connected.value) voice.connect()
    void loadSnapshot()
  }

  function connect() {
    if (remoteMode.value) {
      if (application.snapshot.value?.voice_ws_url) voice.connect()
      if (application.businessReady.value) void loadSnapshot()
      return
    }
    if (!application.businessReady.value) return
    voice.connect()
    void loadSnapshot()
  }

  watch(voice.connection, value => {
    if (value === 'connected') void loadSnapshot()
    if (remoteMode.value) {
      if (value === 'offline' && application.snapshot.value?.management_connected) {
        setError(new Error(voice.connectionError.value || '服务端语音实时通道已断开。'))
      }
      return
    }
    if (value === 'offline' && application.businessReady.value) {
      setError(new Error(voice.connectionError.value || 'Voice Server 连接已关闭。'))
    }
  })

  function refreshVisibleSettings() {
    if (document.visibilityState === 'visible') requestSettingsRefresh()
  }

  onMounted(() => {
    document.addEventListener('visibilitychange', refreshVisibleSettings)
    connect()
    reconnectTimer = window.setInterval(() => {
      if (remoteMode.value) {
        if (application.snapshot.value?.voice_ws_url
          && voice.connection.value === 'offline') voice.connect()
        return
      }
      if (!application.businessReady.value) return
      if (voice.connection.value === 'offline') voice.connect()
    }, 3000)
  })

  watch(application.businessReady, (ready, wasReady) => {
    if (ready) {
      // 远程端点由下方单一观察器交接，避免同次快照先连接再关闭重连。
      if (remoteMode.value) void loadSnapshot()
      else connect()
    }
    if (!ready) {
      if (wasReady && !remoteMode.value) voice.disconnect()
      lastError.value = ''
    }
  }, { flush: 'sync' })

  watch([
    () => application.snapshot.value?.remote_mode === true,
    () => application.snapshot.value?.voice_ws_url ?? '',
    () => application.snapshot.value?.endpoint_revision,
    () => application.businessReady.value,
  ], ([remote, url, endpointRevision], [wasRemote, oldUrl, oldEndpointRevision]) => {
    if (remote) {
      if (!url) {
        if (voice.connection.value !== 'offline') voice.disconnect()
        return
      }
      const endpointChanged = wasRemote && (oldUrl !== url || oldEndpointRevision !== endpointRevision)
      if (endpointChanged && voice.connection.value !== 'offline') voice.disconnect()
      if (voice.connection.value === 'offline') voice.connect()
      return
    }
    if (wasRemote && voice.connection.value !== 'offline') voice.disconnect()
    if (application.businessReady.value && voice.connection.value === 'offline') voice.connect()
  }, { flush: 'sync' })

  // endpoint_revision（端点版本）可覆盖“地址未变但宿主重启”的情况；同时监视两个 URL，
  // 让 Voice（语音服务）动态改绑端口时立即关闭旧 WebSocket 并连接新地址。
  watch([
    () => application.snapshot.value?.endpoint_revision,
    () => application.snapshot.value?.voice_api_url,
    () => application.snapshot.value?.voice_ws_url,
  ], (current, previous) => {
    if (!previous.some(value => value !== undefined && value !== '')) return
    if (remoteMode.value) return
    if (!application.businessReady.value) {
      voice.disconnect()
      return
    }
    voice.disconnect()
    voice.connect()
    void loadSnapshot()
  }, { flush: 'sync' })

  watch(() => application.snapshot.value?.components?.find(row => row.id === 'dsh')?.state, state => {
    // 宿主晚于语音接口启动：组件就绪／重试时同步状态，不让初始 unavailable（暂不可用）停留到重载。
    if (!state || !application.businessReady.value) return
    void productApi.dshStatus().then(value => {
      if (adapterDisposed) return
      applyDshStatus(value)
      scheduleDshStatusPoll()
    }).catch(() => undefined)
  })

  watch(() => application.snapshot.value?.components?.filter(row => Object.values(modelComponentOwners).includes(row.id))
    .map(row => ({ id: row.id, state: row.state, retrying: row.retrying, pid: row.pid, created_at: row.created_at })), (current, previous) => {
    const changed = current?.filter(row => {
      const before = previous?.find(item => item.id === row.id)
      return before && (before.state !== row.state || before.retrying !== row.retrying || before.pid !== row.pid || before.created_at !== row.created_at)
    }) ?? []
    if (!changed.length) return
    computeStatusRevision++
    if (computeStatus.value) {
      const models = { ...computeStatus.value.models }
      const invalidated = changed.filter(row => {
        const before = previous!.find(item => item.id === row.id)!
        return row.retrying || before.retrying || ['waiting', 'starting', 'ready', 'external'].includes(row.state)
          || ['waiting', 'starting'].includes(before.state) || before.pid !== row.pid || before.created_at !== row.created_at
      })
      for (const [id, owner] of Object.entries(modelComponentOwners)) {
        if (invalidated.some(row => row.id === owner)) delete models[id as ProductLocalModelId]
      }
      computeStatus.value = { ...computeStatus.value, models }
    }
    if (changed.some(row => !row.retrying && ['ready', 'external', 'disabled', 'failed', 'blocked', 'stopped'].includes(row.state))) void refreshComputeStatus()
  }, { flush: 'sync' })

  onBeforeUnmount(() => {
    document.removeEventListener('visibilitychange', refreshVisibleSettings)
    if (settingsRefreshTimer !== undefined) window.clearInterval(settingsRefreshTimer)
    if (reconnectTimer !== undefined) window.clearInterval(reconnectTimer)
    if (dshStatusTimer !== undefined) window.clearInterval(dshStatusTimer)
    if (computeStatusTimer !== undefined) window.clearInterval(computeStatusTimer)
    if (speakerStatusTimer !== undefined) window.clearInterval(speakerStatusTimer)
    if (wakeTasksTimer !== undefined) window.clearInterval(wakeTasksTimer)
    clearNoticeTimers()
    voice.dispose()
  })

  return {
    voice,
    page,
    settingsTab,
    snapshot,
    settings,
    applySettingsResult,
    computeStatus,
    computeSavedDevices,
    registry,
    dsh,
    wakeTasks,
    addingWakeTask,
    wakeTaskCreateDraft,
    addWakeTask,
    createWakeTask,
    editingWakeTaskId,
    wakeTaskDraft,
    loading,
    saving,
    connected,
    managementConnected,
    voiceConnected,
    voiceReady,
    listeningControlReady,
    sessionListening,
    remoteListeningRequested,
    recordingPhase,
    runtimeState,
    coreUnavailable,
    coreStarting,
    current,
    conversation,
    conversationRows,
    pendingSpeechRows,
    currentTurnId,
    currentTurnLogged,
    currentTurnSpeechLogged,
    currentTurnSpeechPending,
    shadow,
    latencyMs,
    latencyRunning,
    wakeForm,
    maxWakeKeywords: MAX_WAKE_KEYWORDS,
    addWakeKeyword,
    removeWakeKeyword,
    silenceSeconds,
    personaDocument,
    personaDocuments,
    customInstructions,
    instructionBusy,
    instructionErrors,
    saveInstructionEntry,
    toggleInstructionEntry,
    deleteInstructionEntry,
    speakerForm,
    speakerStatus,
    speakerProfile,
    speakerTestResult,
    speakerEnrollment,
    providerForm,
    providerStep,
    discoveredModels,
    modelAssignments,
    uiModels,
    availableLlmModels,
    availableTtsModels,
    visibleLocalPool,
    hiddenPool,
    managedApiModelPool,
    selectedModels,
    activeModels,
    activeTtsModel,
    modelScanState,
    restartState,
    applyImpact,
    lastError,
    notice,
    noticeVisible,
    systemNoticeId,
    loadSnapshot,
    openDshConsole,
    refreshWakeTasks,
    editWakeTask,
    saveWakeTask,
    removeWakeTask,
    refreshRegistry,
    runtimeAction,
    compactSession,
    clearSession,
    setReasoningMode,
    setListening,
    toggleProviderReasoning,
    saveWake,
    saveSilence,
    quietHoursForm,
    quietStatus,
    saveQuietHours,
    saveShadowGate,
    saveApprovalSettings,
    savePersona,
    saveCustomInstructions,
    saveSpeaker,
    saveSpeakerControls,
    refreshComputeStatus,
    saveComputeSettings,
    saveAudioEnhancement,
    refreshSpeaker,
    startSpeakerEnrollment,
    cancelSpeakerEnrollment,
    addSpeakerEnrollmentSegment,
    commitSpeakerEnrollment,
    deleteSpeakerTemplate,
    setSpeakerTemplateCentroid,
    testSpeakerAudio,
    captureSpeakerEnrollmentSegment,
    captureSpeakerTest,
    stopSpeakerCapture: productApi.stopSpeakerCapture,
    scanModels,
    discoverProvider,
    verifyCustomModel,
    addVerifiedProvider,
    updateModel,
    deleteModel,
    hideModel,
    restoreModel,
    requestModelApply,
    confirmModelApply,
    retry,
    setNotice,
    setError,
  }
}
