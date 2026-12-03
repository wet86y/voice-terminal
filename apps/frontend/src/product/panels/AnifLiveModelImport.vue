<script setup lang="ts">
import { formatBytes } from '../../interface/format-bytes'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { productApi, type AnifLiveImportJob, type AnifLiveImportScan } from '../api'
import { desktopPort, type DesktopPort, type DesktopWorkspacePort, type ResourceJob, type ResourceStatus } from '../desktop-port'
import { nativeDeviceApi } from '../native-device-api'
import type { RemoteManagementOperation } from '../native-device-api'
import { useApplicationHost } from '../application-host'
import { createTtsOperationScope, isTtsOperationAborted } from '../tts-operation'
import ManagedResourceProgress from '../../interface/ManagedResourceProgress.vue'
import type { ManagedResourceJob } from '../../interface/local-components'

const props = withDefaults(defineProps<{ demo?: boolean; open?: boolean; embedded?: boolean }>(), { demo: false })
const emit = defineEmits<{
  'update:open': [value: boolean]
  completed: [value: {
    model_id: string
    revision?: string | null
    task_id: string
    scan_id?: string
    reference_candidates?: AnifLiveImportJob['reference_candidates']
  }]
}>()
const desktop = desktopPort() as DesktopPort & DesktopWorkspacePort
const application = useApplicationHost()
const remoteMode = computed(() => application.snapshot?.value?.remote_mode === true) // remoteMode（是否通过配对服务端管理业务）。
const localOpen = ref(false)
const open = computed({
  get: () => props.open ?? localOpen.value,
  set: (value: boolean) => {
    if (props.open === undefined) localOpen.value = value
    emit('update:open', value)
  },
})
const sourceType = ref<'local' | 'huggingface' | 'modelscope'>(remoteMode.value ? 'huggingface' : 'local')
const sourceValue = ref('')
const recommendedRepository = 'https://huggingface.co/shiqianyan/TangYuGe-GPT-SoVITS-v2ProPlus'
const scanning = ref(false)
const submitting = ref(false)
const frameworkProgress = ref<ManagedResourceJob | null>(null) // frameworkProgress（框架配置进度）：复用组件公共进度条。
const conversionProgress = ref<Record<string, ManagedResourceJob>>({}) // conversionProgress（导入转换的原生阶段进度）。
const scan = ref<AnifLiveImportScan | null>(null)
const scanError = ref('')
const scanMessage = ref('')
const selectedGpt = ref('')
const selectedSovits = ref('')
const selectedAudio = ref('')
const selectedReferences = ref<string[]>([]) // selectedReferences（选中并登记的参考音频）。
const selectedTranscript = ref('')
const modelId = ref('')
const modelName = ref('')
const referenceText = ref('')
const referenceLanguage = ref<'zh' | 'yue' | 'en' | 'ja' | 'ko'>('zh') // referenceLanguage（参考录音语言）。
const jobs = ref<AnifLiveImportJob[]>([])
const referenceDrafts = ref<Record<string, string>>({})
const referenceFiles = ref<Record<string, File | undefined>>({})
const referenceAssets = ref<Record<string, string | undefined>>({})
const transcribingTasks = ref<string[]>([])
const workingTasks = new Set<string>()
let disposed = false

const weightFiles = computed(() => scan.value?.candidates.weights ?? [])
const gptFiles = computed(() => weightFiles.value.filter(file => file.role === 'gpt')) // gptFiles（语义权重候选）。
const sovitsFiles = computed(() => weightFiles.value.filter(file => file.role === 'sovits')) // sovitsFiles（声音权重候选）。
const audioFiles = computed(() => scan.value?.candidates.audio ?? [])
const transcriptFiles = computed(() => {
  const audio = audioFiles.value.find(file => file.file_id === selectedAudio.value)
  const stem = (path: string) => path.replace(/\.[^/.]+$/, '').toLocaleLowerCase()
  return audio ? (scan.value?.candidates.transcripts ?? []).filter(file =>
    !file.path.toLowerCase().endsWith('.list') && stem(file.path) === stem(audio.path)) : []
})
watch(selectedAudio, () => { selectedTranscript.value = ''; referenceText.value = '' })
const canSubmit = computed(() => Boolean(scan.value && (!remoteMode.value || scan.value.source_type !== 'local')
  && selectedGpt.value && selectedSovits.value && selectedGpt.value !== selectedSovits.value
  && modelId.value.trim() && modelName.value.trim() && !submitting.value))
const sourceLabel = computed(() => sourceType.value === 'local' ? '本地文件夹' : sourceType.value === 'huggingface' ? 'Hugging Face（模型托管平台）' : 'ModelScope（魔搭模型托管平台）')

onMounted(() => { void refreshPending() })
const transcriptionScope = createTtsOperationScope() // transcriptionScope（仅属于本页参考草稿的转写任务）。
onBeforeUnmount(() => { disposed = true; transcriptionScope.dispose() })

function updateJob(job: AnifLiveImportJob) {
  const index = jobs.value.findIndex(row => row.task_id === job.task_id)
  if (index < 0) jobs.value.unshift(job)
  else jobs.value.splice(index, 1, job)
  if (job.reference_text_draft && !referenceDrafts.value[job.task_id]) {
    referenceDrafts.value[job.task_id] = job.reference_text_draft
  }
}

/** toManagedResourceJob（把服务端或本机资源快照映射为统一进度卡片）。 */
function toManagedResourceJob(job: ResourceJob, label: string): ManagedResourceJob {
  return {
    id: job.job_id, resourceId: job.resource_id, label, state: job.state, phase: job.phase,
    progressKind: job.progress_kind, completedBytes: job.completed_bytes, totalBytes: job.total_bytes,
    downloadCompletedBytes: job.download_completed_bytes, downloadTotalBytes: job.download_total_bytes,
    verificationCompletedBytes: job.verification_completed_bytes, verificationTotalBytes: job.verification_total_bytes,
    error: job.error ?? undefined, canCancel: job.can_cancel === true,
  }
}

/** remoteResourceRequest（调用固定服务端资源操作，并按原生管理回执返回业务体）。 */
async function remoteResourceRequest<T>(operation: RemoteManagementOperation, argumentsValue: Record<string, unknown> = {}): Promise<T> {
  const response = await nativeDeviceApi.remoteManagementRequest(operation, argumentsValue)
  if (response.status < 200 || response.status >= 300) {
    const message = typeof response.body.message === 'string' ? response.body.message
      : typeof response.body.error === 'string' ? response.body.error : `服务端资源操作失败（${response.status}）。`
    throw new Error(message)
  }
  return response.body as unknown as T
}

/** resourceJobSnapshots（读取当前目标的受管任务；远程模式只读服务端管理通道）。 */
async function resourceJobSnapshots(remote = remoteMode.value): Promise<ResourceJob[]> {
  if (remote) return remoteResourceRequest<ResourceJob[]>('resource.jobs')
  return await desktop.resourceJobSnapshots?.() ?? []
}

/** applyRemoteImportRows（先显示独立 ResourceManager 任务，避免 Python 核心暂不可用时丢进度）。 */
function applyRemoteImportRows(rows: ResourceJob[]) {
  for (const row of rows) {
    const match = /^aniflive-import-([0-9a-f]{32})$/.exec(row.job_id)
    if (!match) continue
    const taskId = match[1]!
    conversionProgress.value[taskId] = toManagedResourceJob(row, '模型转换')
    if (!jobs.value.some(job => job.task_id === taskId)) {
      updateJob({ task_id: taskId, status: 'converting', phase: row.phase,
        progress: row.total_bytes ? Math.min(100, Math.round((row.completed_bytes ?? 0) * 100 / row.total_bytes)) : undefined,
        error: row.error })
    }
    if (['queued', 'running', 'waiting', 'cancelling'].includes(row.state)) void watchTask(taskId, true)
  }
}

async function refreshPending() {
  if (props.demo) return
  const remote = remoteMode.value
  let remoteImportRows: ResourceJob[] = []
  let remoteResourceError: unknown
  try {
    if (remote) {
      try {
        remoteImportRows = (await resourceJobSnapshots(remote)).filter(row => /^aniflive-import-[0-9a-f]{32}$/.test(row.job_id))
        applyRemoteImportRows(remoteImportRows)
      } catch (failure) { remoteResourceError = failure }
    }
    // 业务服务可能因显卡构建暂停；原生快照仍可读取并恢复进度。
    if (!remote && application.recovery?.value?.suspended && desktop.resourceJobSnapshots) {
      for (const row of await desktop.resourceJobSnapshots()) {
        if (row.job_id.startsWith('aniflive-import-') && ['queued', 'running', 'waiting', 'cancelling'].includes(row.state)) {
          const taskId = row.job_id.slice('aniflive-import-'.length)
          updateJob({ task_id: taskId, status: 'converting', phase: row.phase })
          void watchTask(taskId, true)
        }
      }
      return
    }
    let response: Awaited<ReturnType<typeof productApi.pendingAnifLiveImports>>
    try { response = await productApi.pendingAnifLiveImports() }
    catch (failure) {
      if (remote) {
        const message = failure instanceof Error ? failure.message : '无法读取待处理的模型导入任务。'
        scanError.value = remoteResourceError instanceof Error
          ? `服务端 Python 任务读取失败：${message}；ResourceManager 快照读取失败：${remoteResourceError.message}`
          : message
        return
      }
      throw failure
    }
    jobs.value = response.jobs
    for (const job of response.jobs) {
      if (job.reference_text_draft) referenceDrafts.value[job.task_id] = job.reference_text_draft
      if (['queued', 'running', 'converting', 'staging', 'ready_to_convert', 'registering_references', 'reference_failed'].includes(job.status)) void watchTask(job.task_id, job.status !== 'staging' && job.status !== 'ready_to_convert')
    }
    applyRemoteImportRows(remoteImportRows)
    scanError.value = remoteResourceError instanceof Error
      ? `已读取 Python 任务，但 ResourceManager 快照暂不可用：${remoteResourceError.message}` : ''
  } catch (failure) {
    scanError.value = failure instanceof Error ? failure.message : '无法读取待处理的模型导入任务。'
  }
}

async function chooseFolder() {
  if (remoteMode.value) {
    scanError.value = '远程模式不能把客户端本地路径发送给服务端，请使用服务端可访问的公开模型仓库来源。'
    return
  }
  scanError.value = ''
  try {
    const folder = await desktop.chooseAnifLiveImportFolder()
    if (folder) sourceValue.value = folder
  } catch (failure) {
    scanError.value = failure instanceof Error ? failure.message : '无法打开文件夹选择器。'
  }
}

function resetScan() {
  scan.value = null
  selectedGpt.value = ''; selectedSovits.value = ''; selectedAudio.value = ''; selectedTranscript.value = ''
  selectedReferences.value = []
  referenceText.value = ''; scanError.value = ''; scanMessage.value = ''
}

watch(remoteMode, remote => {
  if (remote && sourceType.value === 'local') {
    sourceType.value = 'huggingface'
    sourceValue.value = ''
    resetScan()
  }
}, { immediate: true })

async function scanSource() {
  if (props.demo) { scanError.value = '演示界面未连接模型导入接口。'; return }
  if (remoteMode.value && sourceType.value === 'local') {
    scanError.value = '远程模式不能扫描客户端本地文件夹；请选择服务端可访问的公开模型仓库来源。'
    return
  }
  if (!sourceValue.value.trim()) { scanError.value = sourceType.value === 'local' ? '请选择模型文件夹。' : '请输入公开模型仓库页面地址。'; return }
  scanning.value = true; scanError.value = ''; scanMessage.value = ''; resetScan()
  try {
    const result = await productApi.scanAnifLiveImport(sourceType.value, sourceValue.value.trim())
    scan.value = result
    selectedGpt.value = gptFiles.value.length === 1 ? gptFiles.value[0]!.file_id : ''
    selectedSovits.value = sovitsFiles.value.length === 1 ? sovitsFiles.value[0]!.file_id : ''
    selectedAudio.value = ''
    selectedReferences.value = result.candidates.audio.map(item => item.file_id)
    // 转写只使用可唯一配对的资料，不能把列表中的第一份旁注猜成基础录音转写。
    selectedTranscript.value = ''
    const lastPart = result.source.replace(/\\/g, '/').split('/').filter(Boolean).at(-1) || '导入模型'
    modelName.value = lastPart.replace(/[-_]+/g, ' ')
    modelId.value = `import-${crypto.randomUUID().replace(/-/g, '').slice(0, 12)}`
    scanMessage.value = result.revision ? `仓库版本已固定：${result.revision}` : `已发现 ${result.files.length} 个文件。`
  } catch (failure) {
    scanError.value = failure instanceof Error ? failure.message : '模型来源扫描失败。'
  } finally { scanning.value = false }
}

async function createImport() {
  const remote = remoteMode.value
  if (!scan.value || !canSubmit.value || remote && scan.value.source_type === 'local') return
  submitting.value = true; scanError.value = ''
  try {
    if (!props.demo) {
      const inventory = remote
        ? await remoteResourceRequest<ResourceStatus[]>('resource.inventory')
        : await desktop.resourceInventory()
      const framework = inventory.flatMap(row => [row, ...(row.runtime_components ?? [])]).find(row => row.resource_id === 'tts-aniflive-runtime')
      if (!framework?.can_start) {
        scanMessage.value = '正在配置 AnifLive 推理框架，完成后自动下载并转换所选模型。'
        const activeFrameworkTask = remote
          ? (await resourceJobSnapshots(remote)).find(row => row.resource_id === 'tts-aniflive-runtime'
            && ['queued', 'running', 'waiting', 'cancelling'].includes(row.state))
          : undefined
        const task = activeFrameworkTask
          ? { job_id: activeFrameworkTask.job_id }
          : remote
            ? await remoteResourceRequest<{ job_id: string }>('resource.install.start', { resource_id: 'tts-aniflive-runtime' })
            : await desktop.downloadResource('tts-aniflive-runtime')
        if (!task.job_id) throw new Error('服务端没有返回框架配置任务编号。')
        frameworkProgress.value = activeFrameworkTask ? toManagedResourceJob(activeFrameworkTask, 'AnifLive 推理框架')
          : { id: task.job_id, resourceId: 'tts-aniflive-runtime', label: 'AnifLive 推理框架', state: 'queued', phase: '准备配置推理框架', canCancel: false }
        if (!remote && !desktop.resourceJobSnapshots) throw new Error('当前程序不支持框架配置进度，请更新程序。')
        while (true) {
          const job = (await resourceJobSnapshots(remote)).find(row => row.job_id === task.job_id)
          if (job) frameworkProgress.value = toManagedResourceJob(job, 'AnifLive 推理框架')
          if (job?.state === 'complete' || job?.state === 'completed') break
          if (job && ['failed', 'cancelled', 'canceled'].includes(job.state)) throw new Error(job.error || '框架配置未完成，请在组件页面重试。')
          if (disposed) return
          await wait(1000)
        }
      }
    }
    const useTranscriptFile = !referenceText.value.trim() ? selectedTranscript.value || undefined : undefined
    const task = await productApi.startAnifLiveImport({
      scan_id: scan.value.scan_id, selected_gpt: selectedGpt.value, selected_sovits: selectedSovits.value,
      model_id: modelId.value.trim(), name: modelName.value.trim(),
      ...(selectedAudio.value ? { reference_audio: selectedAudio.value } : {}),
      selected_reference_files: selectedReferences.value,
      ...(useTranscriptFile ? { reference_text_file: useTranscriptFile } : {}),
      reference_text: referenceText.value.trim(), reference_language: referenceLanguage.value,
    })
    updateJob(task)
    scanMessage.value = '已确认导入。正在复制所选文件；网页仓库文件现在才会开始下载。'
    void watchTask(task.task_id, false)
  } catch (failure) {
    scanError.value = failure instanceof Error ? failure.message : '模型包导入任务创建失败。'
  } finally { submitting.value = false }
}

function wait(milliseconds: number) { return new Promise(resolve => window.setTimeout(resolve, milliseconds)) }

async function watchTask(taskId: string, conversionAlreadyStarted: boolean) {
  if (workingTasks.has(taskId) || props.demo) return
  workingTasks.add(taskId)
  const remote = remoteMode.value
  let started = conversionAlreadyStarted
  try {
    while (!disposed) {
      // 转换运行于服务端 ResourceManager 或本机桌面进程；远程页面只读取服务端任务快照。
      let native: ResourceJob | undefined
      if (remote || conversionAlreadyStarted || started) {
        try { native = (await resourceJobSnapshots(remote)).find(row => row.job_id === `aniflive-import-${taskId}`) }
        catch (failure) {
          if (!remote) throw failure
          scanError.value = failure instanceof Error ? failure.message : '读取服务端资源任务进度失败。'
        }
      }
      if (native && ((['queued', 'running', 'waiting', 'cancelling'].includes(native.state) && native.phase !== '正在登记音色参考')
        || !remote && application.recovery?.value?.suspended)) {
        conversionProgress.value[taskId] = toManagedResourceJob(native, '模型转换')
        const previous = jobs.value.find(row => row.task_id === taskId)
        updateJob({ ...previous, task_id: taskId, status: 'converting', phase: native.phase,
          progress: native.total_bytes ? Math.min(100, Math.round((native.completed_bytes ?? 0) * 100 / native.total_bytes)) : undefined,
          error: native.error })
        await wait(1100)
        continue
      }
      if (!remote && application.recovery?.value?.suspended) { await wait(1100); continue }
      delete conversionProgress.value[taskId]
      const job = await productApi.getAnifLiveImport(taskId)
      updateJob(job)
      if (job.status === 'ready_to_convert' && !started) {
        if (remote) {
          started = true
          scanMessage.value = '转换资料已交由服务端后台任务接续处理。'
        } else {
          const nativeTask = await desktop.startAnifLiveImport(taskId)
          started = true
          scanMessage.value = `转换任务 ${nativeTask.job_id} 已交给桌面资源管理器。`
          continue
        }
      }
      if (['queued', 'running', 'converting', 'registering_references'].includes(job.status)) started = true
      if (['complete', 'failed', 'cancelled', 'pending_reference', 'review_reference', 'reference_failed'].includes(job.status)) {
        if (job.status === 'complete') {
          const counts = job.reference_registration
          scanMessage.value = `模型“${job.name || job.model_id || ''}”已登记。${counts ? `参考资料已就绪 ${counts.ready} 项，待完善 ${counts.pending} 项。${counts.warning || ''}` : ''}`
          if (counts?.default_registered !== false) open.value = false
          if (job.model_id) emit('completed', {
            model_id: job.model_id,
            ...(job.revision !== undefined ? { revision: job.revision } : {}),
            task_id: job.task_id,
            ...(job.scan_id ? { scan_id: job.scan_id } : {}),
            ...(job.reference_candidates ? { reference_candidates: job.reference_candidates } : {}),
          })
        }
        return
      }
      await wait(1100)
    }
  } catch (failure) {
    scanError.value = failure instanceof Error ? failure.message : '读取模型导入进度失败。'
  } finally { workingTasks.delete(taskId) }
}

function setReferenceFile(taskId: string, event: Event) {
  const file = (event.target as HTMLInputElement).files?.[0]
  if (file) { referenceFiles.value[taskId] = file; referenceAssets.value[taskId] = undefined }
}

async function transcribeReference(job: AnifLiveImportJob) {
  const file = referenceFiles.value[job.task_id]
  if (transcribingTasks.value.includes(job.task_id)) return
  scanError.value = ''
  transcribingTasks.value.push(job.task_id)
  try {
    if (!referenceAssets.value[job.task_id] && !file) return
    const operation = await transcriptionScope.run(async assertActive => {
      let assetId = referenceAssets.value[job.task_id]
      if (!assetId && file) {
        assetId = (await productApi.uploadTtsAsset('aniflive', file)).asset.asset_id
        assertActive()
        referenceAssets.value[job.task_id] = assetId
      }
      return productApi.startTtsTranscribe('aniflive', assetId!)
    })
    if (operation.state !== 'succeeded' || !operation.result?.text) {
      throw new Error(operation.error || '参考录音转写没有返回文本，请手动填写。')
    }
    referenceDrafts.value[job.task_id] = operation.result.text
  } catch (failure) {
    if (!isTtsOperationAborted(failure)) scanError.value = failure instanceof Error ? failure.message : '参考录音转写失败，请手动填写。'
  } finally {
    transcribingTasks.value = transcribingTasks.value.filter(id => id !== job.task_id)
  }
}

async function importRemoteReference(job: AnifLiveImportJob) {
  if (!remoteMode.value || submitting.value) return
  submitting.value = true; scanError.value = ''
  try {
    const result = await nativeDeviceApi.remoteTtsAssetImport('aniflive', 'asset')
    if ('cancelled' in result) return
    const { asset } = result
    referenceFiles.value[job.task_id] = undefined
    referenceAssets.value[job.task_id] = asset.asset_id
  } catch (failure) {
    scanError.value = failure instanceof Error ? failure.message : '无法从客户端导入参考录音。'
  } finally { submitting.value = false }
}

async function saveReference(job: AnifLiveImportJob) {
  const text = (referenceDrafts.value[job.task_id] || '').trim()
  if (!text) { scanError.value = '请填写参考录音的准确转写。'; return }
  submitting.value = true; scanError.value = ''
  try {
    let assetId = referenceAssets.value[job.task_id]
    const file = referenceFiles.value[job.task_id]
    if (!assetId && file) {
      const imported = await productApi.uploadTtsAsset('aniflive', file)
      assetId = imported.asset.asset_id
      referenceAssets.value[job.task_id] = assetId
    }
    const updated = await productApi.completeAnifLiveImportReference(job.task_id, {
      ...(assetId ? { reference_asset_id: assetId } : {}), reference_text: text, reference_language: referenceLanguage.value,
    })
    updateJob(updated)
    void watchTask(job.task_id, false)
  } catch (failure) {
    scanError.value = failure instanceof Error ? failure.message : '保存参考资料失败。'
  } finally { submitting.value = false }
}

async function retryConversion(job: AnifLiveImportJob) {
  const remote = remoteMode.value
  submitting.value = true; scanError.value = ''
  try {
    if (remote) {
      await remoteResourceRequest('resource.job.start', { kind: 'aniflive_import', task_id: job.task_id })
    } else {
      await desktop.startAnifLiveImport(job.task_id)
    }
    void watchTask(job.task_id, true)
  } catch (failure) {
    scanError.value = failure instanceof Error ? failure.message : '无法重试模型转换。'
  } finally { submitting.value = false }
}

function sizeLabel(size?: number | null) {
  return typeof size === 'number' ? formatBytes(size) : '大小未知'
}
</script>

<template>
  <section v-if="open" class="aniflive-import-card">
    <div v-if="!embedded" class="import-heading">
      <div><h3>导入 AnifLive 模型包</h3><p>{{ remoteMode ? '扫描服务器可访问的公开 Hugging Face、ModelScope 仓库。' : '递归扫描本地模型文件夹，或扫描公开 Hugging Face、ModelScope 仓库。' }}</p></div>
      <button class="outline-button" type="button" :disabled="scanning || submitting" @click="open = false">关闭导入</button>
    </div>
    <p class="instruction-hint">仅导入 GPT-SoVITS V2ProPlus（语音模型版本）权重配对；路径和文件名只用于识别候选，最终兼容性由现有安全检查器及转换验证确认。没有参考录音时可先保存为待补参考模型。</p>
    <p v-if="remoteMode" class="instruction-hint">远程模式不能直接访问客户端本地文件夹。请使用 Hugging Face 或 ModelScope 公共仓库；若来源是本地目录，须由服务端可见，本页面暂不提供服务器目录选择。</p>
    <p class="instruction-hint">请从模型作者处下载成对权重、有权使用的参考录音及转写，再选择本地文件夹导入。也可使用下方仓库地址扫描并选择文件。</p>
    <p class="instruction-hint">推荐来源：唐语歌（中文微调） · <span class="model-recommendation-url">{{ recommendedRepository }}</span>
      <button type="button" class="outline-button" :disabled="scanning || submitting" @click="sourceType = 'huggingface'; sourceValue = recommendedRepository; resetScan()">使用推荐仓库</button>
    </p>
    <ManagedResourceProgress v-if="frameworkProgress" :job="frameworkProgress" label="AnifLive 推理框架" />
    <p v-if="scanError" class="instruction-error" role="alert">{{ scanError }}</p>
    <p v-if="scanMessage" class="instruction-hint" role="status">{{ scanMessage }}</p>

    <section v-for="job in jobs" :key="job.task_id" class="import-job">
      <div class="import-job-heading"><strong>{{ job.name || job.model_id || '模型导入任务' }}</strong><span>{{ job.phase }}</span></div>
      <ManagedResourceProgress v-if="['staging', 'queued', 'running', 'converting', 'registering_references'].includes(job.status)" :job="conversionProgress[job.task_id] ?? { id: job.task_id, resourceId: 'tts-aniflive-import', label: job.name || '模型导入', state: 'running', phase: job.phase, percentage: job.progress, canCancel: false }" :label="job.name || '模型导入'" />
      <p v-if="job.error" class="instruction-error">{{ job.error }}</p>
      <div v-if="['pending_reference', 'review_reference'].includes(job.status)" class="reference-repair">
        <label v-if="!remoteMode && !job.reference_audio_staged" class="form-field"><span>参考录音（3–10 秒）</span><input type="file" accept="audio/wav,audio/mpeg,audio/flac,audio/ogg,.wav,.mp3,.flac,.ogg" @change="setReferenceFile(job.task_id, $event)"></label>
        <button v-else-if="remoteMode && !job.reference_audio_staged" class="outline-button" type="button" :disabled="submitting" @click="importRemoteReference(job)">{{ referenceAssets[job.task_id] ? '重新选择服务端参考录音' : '从客户端导入参考录音' }}</button>
        <button v-if="!job.reference_audio_staged && (referenceFiles[job.task_id] || referenceAssets[job.task_id])" class="outline-button" type="button" :disabled="transcribingTasks.includes(job.task_id) || submitting" @click="transcribeReference(job)">{{ transcribingTasks.includes(job.task_id) ? '正在识别转写…' : '按现有音色库流程识别转写' }}</button>
        <label class="form-field"><span>{{ job.status === 'review_reference' ? '核对并校正参考转写' : '参考录音准确转写' }}</span><textarea v-model="referenceDrafts[job.task_id]" maxlength="2000" rows="3" placeholder="请输入录音中实际说出的内容" /></label>
        <label class="form-field"><span>参考语言</span><select v-model="referenceLanguage"><option value="zh">中文（普通话）</option><option value="yue">粤语</option><option value="en">英语</option><option value="ja">日语</option><option value="ko">韩语</option></select></label>
        <button class="outline-button" type="button" :disabled="submitting || (!job.reference_audio_staged && !referenceAssets[job.task_id] && !referenceFiles[job.task_id])" @click="saveReference(job)">保存参考并继续转换</button>
      </div>
      <p v-if="remoteMode && job.status === 'ready_to_convert'" class="instruction-hint" role="status">等待服务端后台任务接续转换。</p>
      <button v-if="job.status === 'ready_to_convert' && !remoteMode" class="outline-button" type="button" :disabled="submitting" @click="retryConversion(job)">开始转换</button>
      <button v-if="['failed', 'cancelled', 'reference_failed'].includes(job.status) && job.stage_ready" class="outline-button" type="button" :disabled="submitting" @click="retryConversion(job)">{{ job.status === 'reference_failed' ? '重试参考登记' : '继续导入' }}</button>
      <p v-if="job.status === 'failed' && !job.stage_ready" class="instruction-hint">本次暂存未完成；请重新扫描来源并创建新的导入任务，来源文件夹不会被修改。</p>
    </section>

    <div class="import-panel">
      <div class="import-source-tabs">
        <button type="button" :disabled="remoteMode || scanning || submitting" :title="remoteMode ? '远程模式不能读取客户端本地文件夹。' : undefined" :class="{ active: sourceType === 'local' }" @click="sourceType = 'local'; sourceValue = ''; resetScan()">本地文件夹</button>
        <button type="button" :disabled="scanning || submitting" :class="{ active: sourceType === 'huggingface' }" @click="sourceType = 'huggingface'; sourceValue = ''; resetScan()">Hugging Face</button>
        <button type="button" :disabled="scanning || submitting" :class="{ active: sourceType === 'modelscope' }" @click="sourceType = 'modelscope'; sourceValue = ''; resetScan()">ModelScope</button>
      </div>
      <div v-if="sourceType === 'local' && !remoteMode" class="source-row">
        <input v-model="sourceValue" type="text" aria-label="本地模型文件夹路径" placeholder="选择本地模型文件夹" readonly>
        <button class="outline-button" type="button" :disabled="scanning || submitting || remoteMode" @click="chooseFolder">选择文件夹</button>
      </div>
      <p v-else-if="sourceType === 'local' && remoteMode" class="instruction-hint" role="status">客户端本地路径不会发送到服务端；请切换到 Hugging Face 或 ModelScope，或先让服务端能够访问该模型来源。</p>
      <label v-else class="form-field"><span>{{ sourceLabel }}公开模型仓库页面</span><input v-model="sourceValue" type="url" :disabled="scanning || submitting" placeholder="https://huggingface.co/用户/仓库 或 https://modelscope.cn/models/用户/仓库"></label>
      <button class="outline-button" type="button" :disabled="scanning || submitting || !sourceValue.trim()" @click="scanSource">{{ scanning ? '正在扫描…' : '扫描文件' }}</button>

      <template v-if="scan">
        <p class="instruction-hint">来源：{{ scan.source }}<template v-if="scan.revision"> · 固定修订：{{ scan.revision }}</template> · 文件 {{ scan.files.length }} 个 · GPT（语义）权重 {{ gptFiles.length }} 个 · SoVITS（声音）权重 {{ sovitsFiles.length }} 个 · 参考音频 {{ audioFiles.length }} 个</p>
        <details class="import-file-list"><summary>查看扫描到的仓库文件（不会把无关文件作为导入条件）</summary><ul><li v-for="file in scan.files" :key="file.file_id"><span>{{ file.path }}</span><small>{{ sizeLabel(file.size) }}</small></li></ul></details>
        <div class="import-grid">
          <label class="form-field"><span>GPT（语义）权重</span><input v-if="gptFiles.length === 1" :value="gptFiles[0]!.path" readonly aria-label="自动识别的语义权重"><select v-else v-model="selectedGpt"><option value="">{{ gptFiles.length ? '发现多份语义权重，请确认版本' : '未识别到语义权重，请缩小扫描目录' }}</option><option v-for="file in gptFiles" :key="file.file_id" :value="file.file_id">{{ file.path }}</option></select></label>
          <label class="form-field"><span>SoVITS（声音）权重</span><input v-if="sovitsFiles.length === 1" :value="sovitsFiles[0]!.path" readonly aria-label="自动识别的声音权重"><select v-else v-model="selectedSovits"><option value="">{{ sovitsFiles.length ? '发现多份声音权重，请确认版本' : '未识别到声音权重，请缩小扫描目录' }}</option><option v-for="file in sovitsFiles" :key="file.file_id" :value="file.file_id">{{ file.path }}</option></select></label>
        </div>
        <div class="import-grid">
          <label class="form-field"><span>模型编号（英文唯一标识）</span><input v-model="modelId" maxlength="50" autocomplete="off"></label>
          <label class="form-field"><span>模型名称</span><input v-model="modelName" maxlength="80"></label>
        </div>
        <label class="form-field"><span>转换验收录音（不作为默认音色登记）</span><select v-model="selectedAudio"><option value="">由已就绪参考自动准备验收条件</option><option v-for="file in audioFiles" :key="file.file_id" :value="file.file_id">{{ file.path }} · {{ sizeLabel(file.size) }}</option></select></label>
        <details class="import-file-list"><summary>选择需要登记的参考录音（已选 {{ selectedReferences.length }} / {{ audioFiles.length }}）</summary><ul><li v-for="file in audioFiles" :key="file.file_id"><label><input v-model="selectedReferences" type="checkbox" :value="file.file_id"> {{ file.path }}</label><small>{{ sizeLabel(file.size) }}</small></li></ul><p class="instruction-hint">每段录音独立登记。作者的明确推荐只在首次登记时选择一次默认参考；未识别到推荐时会提示，之后可在参考音频中设置。</p></details>
        <label class="form-field"><span>与基础录音同名的转写旁注</span><select v-model="selectedTranscript"><option value="">自动读取配对配置或使用下方转写</option><option v-for="file in transcriptFiles" :key="file.file_id" :value="file.file_id">{{ file.path }}</option></select></label>
        <label class="form-field"><span>参考录音准确转写</span><textarea v-model="referenceText" :disabled="!selectedAudio" maxlength="2000" rows="3" :placeholder="selectedAudio ? '可留空，由系统读取与该录音配对的转写' : '自动匹配模式会读取配对转写；手动输入前请选择对应录音'"></textarea></label>
        <label class="form-field"><span>参考语言</span><select v-model="referenceLanguage"><option value="zh">中文（普通话）</option><option value="yue">粤语</option><option value="en">英语</option><option value="ja">日语</option><option value="ko">韩语</option></select></label>
        <p class="instruction-hint">网页扫描只读取公开文件清单。确认导入后才下载你选择的权重和参考资料；本地来源只读，项目缓存中的任务暂存仅在转换、验证及登记成功后清理。</p>
        <button class="save-button" type="button" :disabled="!canSubmit || scanning" @click="createImport">{{ submitting ? '正在准备…' : '确认下载并转换' }}</button>
      </template>
    </div>
  </section>
</template>

<style scoped>
.aniflive-import-card,.import-panel { display:grid; gap:14px; }
.aniflive-import-card { padding:18px; border:1px solid var(--line-strong); border-radius:16px; background:var(--panel); }
.import-heading,.import-job-heading,.source-row { display:flex; align-items:center; justify-content:space-between; gap:12px; }
.import-heading h3 { margin:0 0 5px; }
.import-heading p,.import-job-heading span { margin:0; color:var(--text-muted); font-size:.9rem; }
.model-recommendation-url { overflow-wrap: anywhere; user-select: text; }
.import-source-tabs { display:flex; flex-wrap:wrap; gap:8px; }
.import-source-tabs button,.outline-button { min-height:38px; padding:7px 12px; border:1px solid var(--line-strong); border-radius:9px; background:transparent; color:inherit; cursor:pointer; }
.import-source-tabs button.active { border-color:var(--accent); color:var(--accent); }
.source-row input { flex:1; min-width:0; }
.import-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px; }
.import-job { display:grid; gap:10px; padding:13px; border:1px solid var(--line); border-radius:12px; }
.reference-repair { display:grid; gap:11px; }
.import-file-list { max-height:220px; overflow:auto; border:1px solid var(--line); border-radius:10px; padding:10px 12px; }
.import-file-list ul { display:grid; gap:5px; padding-left:20px; }
.import-file-list li { overflow-wrap:anywhere; }
.import-file-list small { margin-left:8px; color:var(--text-muted); }
@media(max-width:650px) { .import-grid { grid-template-columns:minmax(0,1fr); } .import-heading,.source-row { align-items:stretch; flex-direction:column; } }
</style>
