import { SPEAKER_DEFAULTS } from "./speaker-policy"
import type { ShadowProductSnapshot } from '../types'
import type { CustomInstruction, DshRuntimeStatus, ProductAssignments, ProductLocalModelId, ProductModelRegistry, ProductMutationResult, ProductOnlineTtsModelId, ProductRuntimeState, ProductSettingsSnapshot } from './types'
import { isRecord } from '../record'
import { readSettingsSync } from './settings-sync'

const SHADOW_REASONING_LEVELS = ['off', 'low', 'medium', 'high', 'max']

export const MAX_WAKE_KEYWORDS = 5

function normalizeObservation(value: unknown): NonNullable<ProductSettingsSnapshot['screen_observation']> {
  const row = isRecord(value) ? value : {}
  const number = (key: string, fallback: number) => typeof row[key] === 'number' ? row[key] as number : fallback
  return { enabled: row.enabled === true, memory_window_seconds: number('memory_window_seconds', 600),
    memory_limit_mib: number('memory_limit_mib', 50), archive_limit_mib: number('archive_limit_mib', 1024) }
}

export const DEFAULT_SETTINGS: ProductSettingsSnapshot = {
  schema_version: 20,
  audio_enhancements: { dual_pass: true, emotion: true, acoustic_events: true },
  screen_capture: { enabled: true, crop_width: 960, crop_height: 640, global_max_edge: 1920, app_overrides: [] },
  screen_observation: { enabled: false, memory_window_seconds: 600, memory_limit_mib: 50, archive_limit_mib: 1024 },
  inference: { backend: 'deepseek' },
  tts: { backend: 'minimax', speech_control_enabled: true, local_model: 'minimax-female-shaonv-zh', online_model: 'speech-2.8-hd', online_voice_id: 'female-shaonv', gpu_max_performance: false, aniflive_chunk_optimization: true, aniflive_first_audio_wait_ms: 0 },
  wake: { enabled: false, keyword: 'hei claw', keyword_label: '', keywords: ['hei claw'], sensitivity: 75 },
  silence: { seconds: 30, smart_turn_hard_silence_ms: 1400 },
  quiet_hours: { enabled: false, start: '23:00', end: '07:00' },
  shadow: { experimental_context_gate_enabled: false },
  speaker: { ...SPEAKER_DEFAULTS, mode: 'off', confirm_threshold: 0.6, continuity_threshold: 0.5, continuity_relaxation: 0.1, owner_only_barge_in: false },
  compute: {
    devices: {
      paraformer: 'auto', emotion: 'cpu', voice_vad: 'cpu',
      kws: 'cpu', smart_turn: 'cpu', campplus: 'cpu',
    },
    fallback_devices: {
      paraformer: 'cpu', emotion: 'cpu', voice_vad: 'cpu',
      kws: 'cpu', smart_turn: 'cpu', campplus: 'cpu',
    },
  },
  custom_instructions: [],
  approvals: { voice_confirmation_enabled: false, continuous_enabled: false },
  persona: { personality: '', user: '' },
  warnings: [],
}

export const DEFAULT_REGISTRY: ProductModelRegistry = {
  providers: [], models: [], tts_profiles: [], assignments: {},
}

export const DEFAULT_DSH: DshRuntimeStatus = {
  enabled: false, state: 'disabled', version: null, profile: 'web', ui_origin: null, message: '',
}

export function defaultCurrent() {
  return {
    partial_text: '', final_text: '', assistant_text: '', tts_text: '', tts_status: '',
  }
}

export function defaultShadow(): ShadowProductSnapshot {
  return {
    available: false, active: false, phase: 'unavailable', user_input_required: false,
    focus: '', summary: '', timeline: [], activities: [], context: {}, provider: {},
  }
}

export function normalizeReasoningEffort(value: unknown, fallback = 'off') {
  const normalized = typeof value === 'string' ? value.trim().toLowerCase() : ''
  return normalized === 'none' ? 'off' : SHADOW_REASONING_LEVELS.includes(normalized) ? normalized : fallback
}

export function normalizeSettings(value: unknown): ProductSettingsSnapshot {
  if (!isRecord(value)) return structuredClone(DEFAULT_SETTINGS)
  const wake = isRecord(value.wake) ? value.wake : {}
  const silence = isRecord(value.silence) ? value.silence : {}
  const quiet = isRecord(value.quiet_hours) ? value.quiet_hours : {}
  const shadow = isRecord(value.shadow) ? value.shadow : {}
  const approvals = isRecord(value.approvals) ? value.approvals : {}
  const tts = isRecord(value.tts) ? value.tts : {}
  const speaker = isRecord(value.speaker) ? value.speaker : {}
  const compute = isRecord(value.compute) ? value.compute : {}
  const computeDevices = isRecord(compute.devices) ? compute.devices : {}
  const fallbackDevices = isRecord(compute.fallback_devices) ? compute.fallback_devices : {}
  const persona = isRecord(value.persona) ? value.persona : {}
  const customInstructions = Array.isArray(value.custom_instructions)
    ? value.custom_instructions.filter((item): item is CustomInstruction => isRecord(item)
      && typeof item.id === 'string' && typeof item.trigger === 'string'
      && (item.target === 'voice' || item.target === 'shadow')
      && typeof item.instruction === 'string' && typeof item.enabled === 'boolean')
    : []
  const text = (candidate: unknown) => typeof candidate === 'string' ? candidate : ''
  const wakeKeywords = Array.isArray(wake.keywords)
    ? wake.keywords.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
      .slice(0, MAX_WAKE_KEYWORDS)
    : []
  const primaryKeyword = text(wake.keyword) || DEFAULT_SETTINGS.wake.keyword
  const onlineModel = tts.online_model === 'speech-2.8-turbo' || tts.online_model === 'speech-2.8-hd'
    ? tts.online_model as ProductOnlineTtsModelId : DEFAULT_SETTINGS.tts.online_model!
  const onlineVoiceId = text(tts.online_voice_id).trim() || DEFAULT_SETTINGS.tts.online_voice_id!
  return {
    schema_version: typeof value.schema_version === 'number' ? value.schema_version : DEFAULT_SETTINGS.schema_version,
    sync: readSettingsSync(value.sync),
    audio_enhancements: Object.fromEntries(['dual_pass', 'emotion', 'acoustic_events'].map(key =>
      [key, !isRecord(value.audio_enhancements) || value.audio_enhancements[key] !== false])) as ProductSettingsSnapshot['audio_enhancements'],
    quiet_hours: { enabled: quiet.enabled === true, start: text(quiet.start) || '23:00', end: text(quiet.end) || '07:00' },
    inference: { backend: isRecord(value.inference) && value.inference.backend === 'minimax' ? 'minimax' : 'deepseek' },
    tts: { backend: tts.backend === 'aniflive' || tts.backend === 'voxcpm1' ? 'aniflive' : 'minimax', speech_control_enabled: typeof tts.speech_control_enabled === 'boolean' ? tts.speech_control_enabled : true, local_model: typeof tts.local_model === 'string' && !['voxcpm1', 'voxcpm2'].includes(tts.local_model) ? tts.local_model : 'minimax-female-shaonv-zh', online_model: onlineModel, online_voice_id: onlineVoiceId, gpu_max_performance: tts.gpu_max_performance === true, aniflive_chunk_optimization: tts.aniflive_chunk_optimization !== false, aniflive_first_audio_wait_ms: Number.isInteger(tts.aniflive_first_audio_wait_ms) ? Math.max(0, Math.min(200, Number(tts.aniflive_first_audio_wait_ms))) : 0, local_model_revision: typeof tts.local_model_revision === "string" ? tts.local_model_revision : null },
    wake: {
      enabled: wake.enabled === true,
      keyword: primaryKeyword,
      keyword_label: text(wake.keyword_label),
      // An older backend only sends `keyword`; keep the list usable either way.
      keywords: wakeKeywords.length ? wakeKeywords : [primaryKeyword],
      sensitivity: typeof wake.sensitivity === 'number' ? wake.sensitivity : DEFAULT_SETTINGS.wake.sensitivity,
    },
    screen_capture: isRecord(value.screen_capture) ? value.screen_capture as unknown as ProductSettingsSnapshot["screen_capture"] : DEFAULT_SETTINGS.screen_capture,
    screen_observation: normalizeObservation(value.screen_observation),
    silence: {
      seconds: typeof silence.seconds === 'number' ? silence.seconds : 30,
      smart_turn_hard_silence_ms: typeof silence.smart_turn_hard_silence_ms === 'number'
        ? silence.smart_turn_hard_silence_ms : 1400,
    },
    shadow: {
      experimental_context_gate_enabled: shadow.experimental_context_gate_enabled === true,
    },
    custom_instructions: customInstructions.map(item => ({ ...item,
      name: typeof item.name === 'string' ? item.name : '',
      keywords: Array.isArray(item.keywords) ? [...item.keywords] : [],
    })),
    approvals: { voice_confirmation_enabled: approvals.voice_confirmation_enabled === true, continuous_enabled: approvals.continuous_enabled === true },
    speaker: {
      ...Object.fromEntries(Object.entries(SPEAKER_DEFAULTS).map(([key, fallback]) => [key, typeof speaker[key] === "number" && Number.isFinite(speaker[key]) ? speaker[key] : fallback])),
      mode: typeof speaker.mode === 'string' && ['off', 'observe', 'filter'].includes(speaker.mode)
        ? speaker.mode as ProductSettingsSnapshot['speaker']['mode'] : 'off',
      confirm_threshold: typeof speaker.confirm_threshold === 'number' ? speaker.confirm_threshold : 0.6,
      continuity_threshold: typeof speaker.continuity_threshold === 'number' ? speaker.continuity_threshold : 0.5,
      continuity_relaxation: typeof speaker.continuity_relaxation === 'number' ? speaker.continuity_relaxation : Math.max(0, Math.min(0.2, Number(speaker.confirm_threshold ?? 0.6) - Number(speaker.continuity_threshold ?? 0.5))),
      intra_turn_relaxation: typeof speaker.intra_turn_relaxation === 'number' && Number.isFinite(speaker.intra_turn_relaxation) ? speaker.intra_turn_relaxation : Number((typeof speaker.continuity_relaxation === 'number' && Number.isFinite(speaker.continuity_relaxation) ? speaker.continuity_relaxation : Math.max(0, Math.min(0.2, Number(speaker.confirm_threshold ?? 0.6) - Number(speaker.continuity_threshold ?? 0.5)))).toFixed(4)),
      owner_only_barge_in: speaker.owner_only_barge_in === true,
    },
    compute: {
      devices: Object.fromEntries(
        Object.keys(DEFAULT_SETTINGS.compute.devices).map(key => {
          const candidate = computeDevices[key] ?? (key === "campplus" ? computeDevices.wespeaker : undefined)
          const fallback = DEFAULT_SETTINGS.compute.devices[key as ProductLocalModelId]
          return [key, ['auto', 'cpu', 'cuda'].includes(String(candidate)) ? candidate : fallback]
        }),
      ) as ProductSettingsSnapshot['compute']['devices'],
      fallback_devices: Object.fromEntries(
        Object.keys(DEFAULT_SETTINGS.compute.fallback_devices || {}).map(key => [
          key,
          (fallbackDevices[key] ?? (key === 'campplus' ? fallbackDevices.wespeaker : undefined)) === 'cuda' ? 'cuda' : 'cpu',
        ]),
      ) as NonNullable<ProductSettingsSnapshot['compute']['fallback_devices']>,
    },
    persona: {
      personality: text(persona.personality),
      user: text(persona.user),
    },
    warnings: Array.isArray(value.warnings) ? value.warnings.filter(item => typeof item === 'string') : [],
  }
}

export function normalizeRegistry(value: unknown): ProductModelRegistry {
  if (!isRecord(value)) return structuredClone(DEFAULT_REGISTRY)
  const models = Array.isArray(value.models) ? value.models.filter(isRecord).map(item => ({
    ...item,
    allowed_reasoning: Array.isArray(item.allowed_reasoning)
      ? [...new Set(item.allowed_reasoning.map(level => normalizeReasoningEffort(level)).filter(level => level))]
      : item.allowed_reasoning,
  })) : []
  return {
    credential_vault: isRecord(value.credential_vault)
      ? { available: value.credential_vault.available === true, diagnostic: typeof value.credential_vault.diagnostic === 'string' ? value.credential_vault.diagnostic : null }
      : undefined,
    providers: Array.isArray(value.providers) ? value.providers.filter(isRecord) as ProductModelRegistry['providers'] : [],
    models: models as ProductModelRegistry['models'],
    tts_profiles: Array.isArray(value.tts_profiles) ? value.tts_profiles.filter(isRecord) as ProductModelRegistry['tts_profiles'] : [],
    assignments: isRecord(value.assignments) ? value.assignments as ProductAssignments : {},
  }
}

export function normalizeRuntimeState(value: string | undefined, connected: boolean): ProductRuntimeState {
  if (!connected) return 'offline'
  if (value === 'ERROR') return 'error'
  if (value === 'LISTENING' || value === 'FINALIZING' || value === 'INTERRUPTING') return 'listening'
  if (value === 'THINKING') return 'thinking'
  if (value === 'SPEAKING') return 'speaking'
  return 'standby'
}
export function updateSettingsFromResponse(settings: ProductSettingsSnapshot, result: ProductMutationResult) {
  const candidate: unknown = result.settings_snapshot ?? result.settings
  if (!isRecord(candidate)) return
  const sync = readSettingsSync(candidate.sync)
  if (sync) settings.sync = sync
  if (typeof candidate.schema_version === 'number') settings.schema_version = candidate.schema_version
  if (isRecord(candidate.audio_enhancements)) settings.audio_enhancements = { ...settings.audio_enhancements!, ...candidate.audio_enhancements }
  if (isRecord(candidate.inference)) settings.inference = candidate.inference as ProductSettingsSnapshot['inference']
  if (isRecord(candidate.screen_capture)) settings.screen_capture = candidate.screen_capture as unknown as ProductSettingsSnapshot["screen_capture"]
  if (isRecord(candidate.screen_observation) && typeof candidate.screen_observation.enabled === 'boolean') settings.screen_observation = normalizeObservation({ ...settings.screen_observation, ...candidate.screen_observation })
  if (isRecord(candidate.wake)) Object.assign(settings.wake, candidate.wake)
  if (isRecord(candidate.silence)) Object.assign(settings.silence, candidate.silence)
  if (isRecord(candidate.quiet_hours)) settings.quiet_hours = { ...settings.quiet_hours, ...candidate.quiet_hours } as ProductSettingsSnapshot['quiet_hours']
  if (isRecord(candidate.shadow)) Object.assign(settings.shadow, candidate.shadow)
  if (isRecord(candidate.approvals)) Object.assign(settings.approvals, candidate.approvals)
  if (isRecord(candidate.speaker)) Object.assign(settings.speaker, candidate.speaker)
  if (isRecord(candidate.compute)) {
    if (isRecord(candidate.compute.devices)) Object.assign(settings.compute.devices, candidate.compute.devices)
    if (isRecord(candidate.compute.fallback_devices)) Object.assign(settings.compute.fallback_devices || {}, candidate.compute.fallback_devices)
  }
  if (isRecord(candidate.tts)) Object.assign(settings.tts, candidate.tts)
  if (isRecord(candidate.persona)) Object.assign(settings.persona, candidate.persona)
  if (Array.isArray(candidate.custom_instructions)) {
    settings.custom_instructions = normalizeSettings({ custom_instructions: candidate.custom_instructions }).custom_instructions
  }
  if (Array.isArray(candidate.warnings)) settings.warnings = candidate.warnings.filter((item): item is string => typeof item === 'string')
}
