import { shallowReadonly, shallowRef, watch } from 'vue'
import { matchesRemoteManagementEnvelope, nativeDeviceApi, type DeviceConfigStatus, type RemoteManagementResponse } from './native-device-api'
import { deviceState } from './device-state'
import { ensureLanVersion } from './lan-version-sync'

export type RemoteClientRuntimeState =
  | { state: 'ready'; core_state: 'ready'; task: Awaited<ReturnType<typeof nativeDeviceApi.remoteTaskChannel>>; media: Awaited<ReturnType<typeof nativeDeviceApi.remoteMediaChannel>> }
  | { state: 'management_only'; core_state: 'starting' | 'unavailable' }
  | { state: 'waiting'; reason: 'local_mode' | 'pairing_required' | 'reconnect_suspended' | 'version_mismatch' }

let startupInFlight: Promise<RemoteClientRuntimeState> | null = null
let supervisorStop: (() => void) | null = null
type TaskState = Awaited<ReturnType<typeof nativeDeviceApi.remoteTaskChannel>>
type MediaState = Awaited<ReturnType<typeof nativeDeviceApi.remoteMediaChannel>>
export interface RemoteConnectionSnapshot {
  local: DeviceConfigStatus
  sshConnected: boolean
  sshState: Awaited<ReturnType<typeof nativeDeviceApi.sshHostStatus>>['state']
  management: RemoteManagementResponse | null
  task: TaskState | null
  media: MediaState | null
  taskGeneration: number | undefined
  voiceWsUrl: string
  error: string | null
  voiceError: string | null
  mediaError: string | null
  revision: number
  sampledAt: number
}
const connectionSnapshot = shallowRef<RemoteConnectionSnapshot | null>(null)
/** 唯一监督快照；消费者读取此值不会发起网络查询。 */
export const remoteConnectionSnapshot = shallowReadonly(connectionSnapshot)
let statusInFlight: Promise<RemoteConnectionSnapshot> | null = null
let statusGeneration = 0
let statusRevision = 0
let forwarderHostId: string | null = null
let forwarderUrl = ''

export async function stopRemoteVoiceForwarder(): Promise<void> {
  if (!forwarderHostId) return
  forwarderHostId = null
  forwarderUrl = ''
  try { await nativeDeviceApi.remoteVoiceForwarder('stop') } catch { /* 原生生命周期继续回收原连接。 */ }
}

async function ensureVoiceForwarder(hostId: string): Promise<string> {
  if (forwarderHostId !== hostId) {
    await stopRemoteVoiceForwarder()
  } else {
    try {
      const status = await nativeDeviceApi.remoteVoiceForwarder('status')
      if (status.state === 'running') { forwarderUrl = status.url; return status.url }
    } catch { /* 沿正式入口确认或恢复原转发。 */ }
  }
  const started = await nativeDeviceApi.remoteVoiceForwarder('start')
  if (started.state !== 'running') throw new Error('远程语音本机转发未能启动。')
  forwarderHostId = hostId
  forwarderUrl = started.url
  return started.url
}

function publishConnection(value: RemoteConnectionSnapshot, generation: number): RemoteConnectionSnapshot {
  if (generation === statusGeneration) connectionSnapshot.value = value
  return value
}

function emptyConnectionSnapshot(local: DeviceConfigStatus): RemoteConnectionSnapshot {
  return {
    local, sshConnected: false, sshState: 'disconnected', management: null, task: null, media: null, taskGeneration: undefined,
    voiceWsUrl: '', error: null, voiceError: null, mediaError: null, revision: ++statusRevision, sampledAt: Date.now() / 1000,
  }
}

function publishWaitingConnection(local: DeviceConfigStatus): void {
  // 模式、配对或暂停的权威配置已经变化；撤销旧查询的发布权，不额外探测远端。
  statusGeneration += 1
  statusInFlight = null
  connectionSnapshot.value = emptyConnectionSnapshot(local)
  void stopRemoteVoiceForwarder()
}

/** 手动补查和自动监督共用同一在途查询；UI 不再自己维护管理/任务状态。 */
export function refreshRemoteConnection(prepared?: { local: DeviceConfigStatus; sshConnected: boolean }): Promise<RemoteConnectionSnapshot> {
  if (statusInFlight) return statusInFlight
  const generation = statusGeneration
  const pending = (async () => {
    const local = prepared?.local ?? await nativeDeviceApi.deviceConfigStatus()
    const value = emptyConnectionSnapshot(local)
    const config = local.device_config
    if (local.runtime.mode !== 'remote') {
      await stopRemoteVoiceForwarder()
      return publishConnection(value, generation)
    }
    const hostId = config?.paired_host?.host_id
    try {
      if (hostId) {
        const ssh = prepared ? { connected: prepared.sshConnected, state: prepared.sshConnected ? 'connected' as const : 'disconnected' as const }
          : await nativeDeviceApi.sshHostStatus()
        value.sshConnected = ssh.connected
        value.sshState = ssh.state
      }
      if (value.sshConnected) {
        const manager = await nativeDeviceApi.remoteManagementRequest('management.status', {})
        if (!matchesRemoteManagementEnvelope(manager, hostId, 'management.status')) throw new Error('服务端管理回执的目标主机或连接代次无效，已丢弃该状态。')
        value.management = manager
        if (manager.status !== 200) value.error = typeof manager.body.detail === 'string'
          ? manager.body.detail : `服务端管理状态暂不可用（HTTP ${manager.status}）。`
      }
    } catch (failure) { value.error = failure instanceof Error ? failure.message : '远程连接状态暂不可读。' }
    if (generation !== statusGeneration) return value
    if (value.sshConnected && hostId && !config?.reconnect_suspended_reason) {
      let taskReadFailed = false
      try {
        value.task = await nativeDeviceApi.remoteTaskChannel('status')
        if (generation !== statusGeneration) return value
        if (value.task.state === 'running' && value.task.device_id === local.runtime.device_id) {
          value.taskGeneration = value.task.connection_generation
          value.voiceWsUrl = await ensureVoiceForwarder(hostId)
        }
      } catch (failure) {
        value.voiceError = failure instanceof Error ? failure.message : '远程语音本机转发不可用。'
        taskReadFailed = value.taskGeneration === undefined
      }
      if (value.management?.status === 200 && value.task
          && (value.task.state === 'running' || value.management.body.core_state === 'ready')) {
        try { value.media = await nativeDeviceApi.remoteMediaChannel('status') }
        catch (failure) { value.mediaError = failure instanceof Error ? failure.message : '远程语音通道状态暂不可读。' }
      }
      // 原状态读取失败不等于任务已停止；只在原转发仍真实存活时复用同身份端点。
      const previous = connectionSnapshot.value
      if (taskReadFailed && previous?.local.device_config?.paired_host?.host_id === hostId
          && previous.taskGeneration !== undefined && forwarderHostId === hostId && previous.voiceWsUrl === forwarderUrl) {
        try {
          const forwarder = await nativeDeviceApi.remoteVoiceForwarder('status')
          if (forwarder.state === 'running' && forwarder.url === previous.voiceWsUrl) {
            value.taskGeneration = previous.taskGeneration
            value.voiceWsUrl = forwarder.url
          }
        } catch { /* 不用读取失败推断原转发已结束。 */ }
      }
    } else {
      await stopRemoteVoiceForwarder()
    }
    return publishConnection(value, generation)
  })()
  const tracked = pending.finally(() => { if (statusInFlight === tracked) statusInFlight = null })
  statusInFlight = tracked
  return tracked
}
let versionBlockedHost: string | null = null // versionBlockedHost（已经停止旧业务通道的异版目标）。
// 上次待机申请对应的任务会话和语音租约代次。切换或重连后才重新申请。
let standby: { host: string; connection: number | undefined; executor: number | undefined; interaction: number | undefined } | null = null

/** ensureRemoteClientRuntime（准备已配对远端客户端）：单例化连接、任务与语音通道启动。 */
export function ensureRemoteClientRuntime(): Promise<RemoteClientRuntimeState> {
  if (startupInFlight) return startupInFlight
  const generation = statusGeneration
  const current = () => {
    if (generation !== statusGeneration) throw new Error('连接监督已切换，已丢弃旧运行准备结果。')
  }
  const pending = (async () => {
    const status = await nativeDeviceApi.deviceConfigStatus()
    current()
    if (status.runtime.mode !== 'remote' || status.device_config?.mode !== 'remote') {
      publishWaitingConnection(status)
      return { state: 'waiting', reason: 'local_mode' } as const
    }
    const config = status.device_config
    if (!config.paired_host) {
      publishWaitingConnection(status)
      return { state: 'waiting', reason: 'pairing_required' } as const
    }
    if (config.reconnect_suspended_reason) {
      publishWaitingConnection(status)
      return { state: 'waiting', reason: 'reconnect_suspended' } as const
    }

    const host = await nativeDeviceApi.sshHostStatus()
    current()
    if (!host.connected) await nativeDeviceApi.connectSshHost()
    current()

    if (!await ensureLanVersion()) {
      current()
      if (versionBlockedHost !== config.paired_host.host_id) {
        await nativeDeviceApi.remoteMediaChannel('stop')
        await nativeDeviceApi.remoteTaskChannel('stop')
        standby = null
        versionBlockedHost = config.paired_host.host_id
      }
      current()
      publishWaitingConnection(status)
      return { state: 'waiting', reason: 'version_mismatch' } as const
    }
    current()
    versionBlockedHost = null

    // 每轮读取已认证管理状态，让服务端断开通知在任务和语音均运行时也能及时交接。
    const sample = await refreshRemoteConnection({ local: status, sshConnected: true })
    current()
    const manager = sample.management
    if (!manager) throw new Error(sample.error || '服务端原生管理服务尚未就绪。')
    if (manager.status !== 200 || !matchesRemoteManagementEnvelope(manager, config.paired_host.host_id, 'management.status')) {
      throw new Error(typeof manager.body?.detail === 'string' ? manager.body.detail : '服务端原生管理服务尚未就绪。')
    }
    const core = manager.body.core_state
    let task = sample.task
    if (!task) throw new Error(sample.voiceError || '远程服务端任务通道尚未就绪。')
    if (task.state !== 'running') {
      if (core !== 'ready') {
        return { state: 'management_only', core_state: core === 'starting' ? 'starting' : 'unavailable' } as const
      }
      task = await nativeDeviceApi.remoteTaskChannel('start')
      current()
    }
    if (task.state !== 'running' || task.device_id !== config.device_id) {
      throw new Error(task.error || '远程服务端任务通道尚未就绪。')
    }

    let media = sample.media
    if (!media) throw new Error(sample.mediaError || '远程语音通道状态暂不可读。')
    const snapshot = deviceState.value?.self_device_id === config.device_id ? deviceState.value : null
    const scope = {
      host: config.paired_host.host_id, connection: task.connection_generation,
      executor: task.executor_generation, interaction: snapshot?.interaction_generation,
    }
    if (media.state !== 'running') {
      if (standby?.host === scope.host && standby.connection === scope.connection
          && standby.executor === scope.executor && standby.interaction === scope.interaction) {
        media = { state: 'standby', fields: { state: '等待服务端选择本设备' } }
      } else {
        media = await nativeDeviceApi.remoteMediaChannel('start')
        current()
      }
      if (media.state === 'standby') standby = scope
      else if (media.state !== 'running') throw new Error(media.error || '远程服务端语音通道尚未就绪。')
    }
    if (media.state === 'running') standby = null
    // 启动结果由同一所有者发布；旧查询/旧监督生命周期不得覆盖后继快照。
    if (connectionSnapshot.value === sample) {
      const updated = { ...sample, task, media, taskGeneration: task.connection_generation, revision: ++statusRevision }
      if (!updated.voiceWsUrl) {
        try { updated.voiceWsUrl = await ensureVoiceForwarder(config.paired_host.host_id) }
        catch (failure) { updated.voiceError = failure instanceof Error ? failure.message : '远程语音本机转发不可用。' }
      }
      if (connectionSnapshot.value === sample) connectionSnapshot.value = updated
    }
    return { state: 'ready', core_state: 'ready', task, media } as const
  })()
  const tracked = pending.finally(() => { if (startupInFlight === tracked) startupInFlight = null })
  startupInFlight = tracked
  return tracked
}

/** startRemoteClientRuntimeSupervisor（远程客户端后台监督）：连接与通道故障按退避节奏恢复。 */
export function startRemoteClientRuntimeSupervisor(): () => void {
  if (supervisorStop) return supervisorStop
  let stopped = false
  let timer: ReturnType<typeof setTimeout> | null = null
  let failures = 0
  const retryDelays = [1000, 2000, 4000, 8000, 15000]

  const schedule = (delay: number) => {
    if (stopped) return
    if (timer !== null) clearTimeout(timer)
    timer = setTimeout(() => { void run() }, delay)
  }
  const run = async () => {
    if (stopped) return
    try {
      const state = await ensureRemoteClientRuntime()
      if (state.state === 'ready' || state.state === 'management_only') {
        failures = 0
        schedule(state.state === 'ready' ? 2000 : 3000)
      } else {
        schedule(state.reason === 'version_mismatch' ? 3000 : 15000)
      }
    } catch {
      const delay = retryDelays[Math.min(failures, retryDelays.length - 1)]
      failures = Math.min(failures + 1, retryDelays.length - 1)
      schedule(delay)
    }
  }
  const unsubscribe = watch(() => deviceState.value?.pending_device_id, deviceId => {
    if (deviceId && deviceId === deviceState.value?.self_device_id) schedule(0)
  })
  const stop = () => {
    unsubscribe()
    standby = null
    versionBlockedHost = null
    if (stopped) return
    stopped = true
    statusGeneration += 1
    startupInFlight = null
    statusInFlight = null
    connectionSnapshot.value = null
    if (timer !== null) clearTimeout(timer)
    timer = null
    if (supervisorStop === stop) supervisorStop = null
    if (typeof window !== 'undefined') window.removeEventListener('pagehide', stop)
  }
  supervisorStop = stop
  if (typeof window !== 'undefined') window.addEventListener('pagehide', stop, { once: true })
  void run()
  return stop
}
