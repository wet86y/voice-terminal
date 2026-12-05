// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createSSRApp, h, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'
import AuthorizationLeases from '../interface/AuthorizationLeases.vue'
import ProductApp from './ProductApp.vue'
import UiDemoApp from '../ui-demo/UiDemoApp.vue'
import Workbench from '../interface/Workbench.vue'
import UiDialog from '../interface/UiDialog.vue'
import { settingsSections } from '../interface/settings'
import { productApi, ProductApiError } from './api'
import { useProductAdapter } from './useProductAdapter'
import { useProductControls } from './useProductControls'
import { nativeDeviceApi } from './native-device-api'
import * as desktopBridge from './desktop-port'
import ComputeSettings from './panels/ComputeSettings.vue'
import WorkspaceSettings from './panels/WorkspaceSettings.vue'
import WakeTasksSettings from './panels/WakeTasksSettings.vue'
import SpeakerSettings from './panels/SpeakerSettings.vue'
import PersonaSettings from './panels/PersonaSettings.vue'
import { SPEAKER_CONTROL_DEFAULTS, SPEAKER_FIELDS } from './speaker-policy'
import { provideProductContext } from './product-context'
import { useWorkspaceResources } from './useWorkspaceResources'
import type { WorkbenchModel } from '../interface/workbench'
import type { ApplicationSnapshot } from './application-host'
import type { CustomInstruction, ProductComputeStatus } from './types'
import { DEFAULT_REGISTRY, DEFAULT_SETTINGS } from './normalization'
import { APPLICATION_EXIT_EVENT } from '../runtime/application-motion'
const application = {
  managed: ref(false), snapshot: ref<ApplicationSnapshot | null>(null), businessReady: ref(false), overlay: ref(false),
  corePhase: ref('starting'), runtimeFailure: ref(false),
  error: ref(''), now: ref(0), retryingAll: ref(false), connected: ref(false), inspecting: ref(false),
  start: vi.fn(), stop: vi.fn(), inspect: vi.fn(), refresh: vi.fn(), exit: vi.fn(), retry: vi.fn(),
  retryCapability: vi.fn(), retryFailed: vi.fn(),
}

vi.mock('./application-host', () => ({
  applicationStateLabel: (state: string) => state,
  useApplicationHost: () => application,
}))
const mounted: ReturnType<typeof mount>[] = []
function render(component: Parameters<typeof mount>[0], options?: Parameters<typeof mount>[1]) {
  const wrapper = mount(component, options); mounted.push(wrapper); return wrapper
}
async function renderComponentSettings(component: Parameters<typeof mount>[0], options?: Parameters<typeof mount>[1]) {
  const wrapper = render(component, options)
  await flushPromises()
  for (const toggle of wrapper.findAll('.local-category-toggle')) {
    if (toggle.attributes('aria-expanded') !== 'true') await toggle.trigger('click')
  }
  await flushPromises()
  return wrapper
}
async function expandComponent(wrapper: ReturnType<typeof mount>, id: string, category: string) {
  const categoryToggle = wrapper.get(`[data-category="${category}"] .local-category-toggle`)
  if (categoryToggle.attributes('aria-expanded') !== 'true') await categoryToggle.trigger('click')
  const card = wrapper.get(`[data-component="${id}"]`)
  const detailToggle = card.find('.local-component-action')
  if (detailToggle.exists() && detailToggle.attributes('aria-expanded') !== 'true') await detailToggle.trigger('click')
  return card
}
function button(wrapper: ReturnType<typeof mount>, label: string) {
  const result = wrapper.findAll('button').find(item => item.text().includes(label))
  if (!result) throw new Error(`页面缺少操作：${label}`)
  return result
}
async function adapter() {
  let value!: ReturnType<typeof useProductAdapter>
  await renderToString(createSSRApp({ setup() { value = useProductAdapter(); return () => h('div') } }))
  return value
}
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}
function instructionService(entries: CustomInstruction[]) {
  let saved = structuredClone(entries)
  return (body: unknown) => {
    const value = body as { operation: 'save' | 'toggle' | 'delete'; id: string; value?: CustomInstruction; enabled?: boolean }
    if (value.operation === 'delete') saved = saved.filter(item => item.id !== value.id)
    else if (value.operation === 'toggle') saved = saved.map(item => item.id === value.id ? { ...item, enabled: value.enabled! } : item)
    else saved = saved.some(item => item.id === value.id) ? saved.map(item => item.id === value.id ? structuredClone(value.value!) : item) : [...saved, structuredClone(value.value!)]
    return { settings: { custom_instructions: structuredClone(saved) } }
  }
}
function liveAdapter() {
  let value!: ReturnType<typeof useProductAdapter>
  const wrapper = render({ setup() { value = useProductAdapter(); return () => h('div') } })
  return { value, wrapper }
}
function liveControls() {
  let value!: ReturnType<typeof useProductControls>
  const wrapper = render({ setup() { value = useProductControls(); return () => h('div') } })
  return { value, wrapper }
}
function allowBusinessReady(value: { voice: ReturnType<typeof useProductAdapter>['voice'] }) {
  vi.spyOn(productApi, 'snapshot').mockResolvedValue({
    settings: structuredClone(DEFAULT_SETTINGS), models: structuredClone(DEFAULT_REGISTRY),
  } as never)
  vi.spyOn(productApi, 'speakerStatus').mockResolvedValue({})
  vi.spyOn(productApi, 'speakerProfile').mockResolvedValue({})
  vi.spyOn(productApi, 'computeStatus').mockResolvedValue({} as never)
  vi.spyOn(productApi, 'wakeTasks').mockResolvedValue({ tasks: [] } as never)
  // 伪造已连接的测试适配器，避免对本机服务发起 WebSocket（网页套接字）请求。
  value.voice.connection.value = 'connected'
  application.businessReady.value = true
}
beforeEach(() => {
  vi.spyOn(productApi, 'stopSpeakerCapture').mockResolvedValue({ stopped: true })
  vi.spyOn(productApi, 'controlScreenObservation').mockResolvedValue({ screen_observation: { state: 'stopped' } } as never)
  history.replaceState({}, '', '/'); vi.useFakeTimers()
  window.__VOICE_APPLICATION__ = { managed: true, origin: 'http://127.0.0.1:42123',
    voice_api_url: 'http://127.0.0.1:43876', voice_ws_url: 'ws://127.0.0.1:43876/ws' }
  application.managed.value = true; application.snapshot.value = null; application.businessReady.value = false
  application.overlay.value = false; application.inspect.mockClear()
  application.inspecting.value = false
})
afterEach(() => {
  mounted.splice(0).forEach(wrapper => wrapper.unmount())
  Reflect.deleteProperty(window, '__VOICE_APPLICATION__')
  Reflect.deleteProperty(window, '__TAURI_INTERNALS__')
  vi.clearAllTimers(); vi.useRealTimers(); vi.restoreAllMocks()
})
describe('正式界面的真实控件交互', () => {
  it('声纹资料失效在进入主页后提示一次，重新登记后可以提示新的故障', async () => {
    const { value } = liveAdapter()
    const message = '声纹资料不可用，请重新登记录音。'
    application.overlay.value = true
    value.voice.speakerProfileNotice.value = message
    await flushPromises()
    expect(value.notice.value).toBe('')
    application.overlay.value = false
    await flushPromises()
    expect(value.notice.value).toBe(message)
    value.setNotice('')
    value.page.value = 'settings'
    await flushPromises()
    value.page.value = 'home'
    await flushPromises()
    expect(value.notice.value).toBe('')
    value.voice.speakerProfileNotice.value = ''
    await flushPromises()
    value.voice.speakerProfileNotice.value = message
    await flushPromises()
    expect(value.notice.value).toBe(message)
  })
  it('组件设置不再展示旧观察设置或轮询观察状态', async () => {
    vi.spyOn(productApi, 'snapshot').mockResolvedValue({ settings: structuredClone(DEFAULT_SETTINGS), models: structuredClone(DEFAULT_REGISTRY) } as never)
    vi.spyOn(productApi, 'speakerStatus').mockResolvedValue({})
    vi.spyOn(productApi, 'speakerProfile').mockResolvedValue({})
    vi.spyOn(productApi, 'computeStatus').mockResolvedValue({} as never)
    vi.spyOn(productApi, 'wakeTasks').mockResolvedValue({ tasks: [] } as never)
    application.businessReady.value = true
    const wrapper = render(ProductApp)
    await flushPromises()
    await wrapper.get('.compact-settings-button').trigger('click')
    await button(wrapper, '组件设置').trigger('click')
    await flushPromises()
    expect(wrapper.find('section[aria-label="持续屏幕观察"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('拼图与字幕存储')
    expect(productApi.controlScreenObservation).not.toHaveBeenCalled()
  })

  it('进入设置和恢复远程连接时重新读取服务端设置', async () => {
    application.snapshot.value = { remote_mode: true, management_connected: true } as never
    const { value } = liveAdapter(); allowBusinessReady(value); await flushPromises()
    const latest = structuredClone(DEFAULT_SETTINGS); latest.approvals.continuous_enabled = true
    const read = vi.mocked(productApi.snapshot).mockClear().mockResolvedValue({ settings: latest, models: DEFAULT_REGISTRY } as never)
    value.page.value = 'settings'; value.settingsTab.value = 'persona'; await flushPromises()
    expect(read).toHaveBeenCalledOnce()
    expect(value.settings.approvals.continuous_enabled).toBe(true)
    read.mockClear()
    value.voice.connection.value = 'offline'; await flushPromises()
    value.voice.connection.value = 'connected'; await flushPromises()
    expect(read).toHaveBeenCalledOnce()
  })
  it('服务端修订通知到达读取期间时，在旧读取结束后补读最新结果', async () => {
    const { value } = liveAdapter(); allowBusinessReady(value); await flushPromises()
    const old = deferred<Awaited<ReturnType<typeof productApi.snapshot>>>()
    const latest = structuredClone(DEFAULT_SETTINGS)
    latest.sync = { instance_id: 'server', revision: 2 }; latest.approvals.continuous_enabled = true
    const read = vi.mocked(productApi.snapshot).mockClear().mockReturnValueOnce(old.promise)
      .mockResolvedValue({ settings: latest, models: DEFAULT_REGISTRY } as never)
    const reading = value.loadSnapshot()
    value.voice.settingsSync.value = latest.sync; await flushPromises()
    old.resolve({ settings: { ...structuredClone(DEFAULT_SETTINGS), sync: { instance_id: 'server', revision: 1 } }, models: DEFAULT_REGISTRY } as never)
    await reading; await flushPromises()
    expect(read).toHaveBeenCalledTimes(2)
    expect(value.settings.sync).toEqual(latest.sync)
    expect(value.settings.approvals.continuous_enabled).toBe(true)
  })
  it('保存最终回执优先于旧读取及旧回执字段，旧实例快照也不能回写', async () => {
    const value = await adapter(); application.businessReady.value = true
    const old = deferred<Awaited<ReturnType<typeof productApi.snapshot>>>()
    const read = vi.spyOn(productApi, 'snapshot').mockReturnValueOnce(old.promise)
    vi.spyOn(productApi, 'speakerStatus').mockResolvedValue({}); vi.spyOn(productApi, 'speakerProfile').mockResolvedValue({})
    vi.spyOn(productApi, 'computeStatus').mockResolvedValue({} as never); vi.spyOn(productApi, 'wakeTasks').mockResolvedValue({ tasks: [] } as never)
    const reading = value.loadSnapshot()
    const latest = structuredClone(DEFAULT_SETTINGS)
    latest.sync = { instance_id: 'old-server', revision: 3 }; latest.approvals.continuous_enabled = true
    vi.spyOn(productApi, 'saveApprovals').mockResolvedValue({ settings: { approvals: { continuous_enabled: false } }, settings_snapshot: latest })
    value.settings.approvals.continuous_enabled = true; await value.saveApprovalSettings()
    old.resolve({ settings: { ...structuredClone(DEFAULT_SETTINGS), sync: { instance_id: 'old-server', revision: 2 } }, models: DEFAULT_REGISTRY } as never)
    await reading
    expect(value.settings.approvals.continuous_enabled).toBe(true)
    const restarted = structuredClone(latest); restarted.sync = { instance_id: 'new-server', revision: 0 }
    read.mockResolvedValueOnce({ settings: restarted, models: DEFAULT_REGISTRY } as never); await value.loadSnapshot()
    read.mockResolvedValueOnce({ settings: { ...structuredClone(DEFAULT_SETTINGS), sync: { instance_id: 'old-server', revision: 10 } }, models: DEFAULT_REGISTRY } as never)
    await value.loadSnapshot()
    expect(value.settings.sync).toEqual(restarted.sync)
    expect(value.settings.approvals.continuous_enabled).toBe(true)
  })
  it('完整保存回执更新未编辑表单，保留另一条指令的正文草稿并同步开关', async () => {
    const { value } = liveAdapter(); allowBusinessReady(value); await flushPromises()
    const first: CustomInstruction = { id: 'first', name: '第一条', trigger: '静默', instruction: '执行静默', target: 'shadow', enabled: true, keywords: ['静默'] }
    const second = { ...first, id: 'second', name: '第二条' }
    value.settings.custom_instructions = structuredClone([first, second]); value.customInstructions.value = structuredClone([first, second])
    value.customInstructions.value[0].instruction = '保留未提交的编辑'
    const latest = structuredClone(DEFAULT_SETTINGS)
    latest.custom_instructions = [{ ...first, enabled: false }, { ...second, enabled: false }]
    latest.wake.sensitivity = 80; latest.quiet_hours!.start = '22:00'; latest.speaker.confirm_threshold = .7
    latest.persona.user = '服务端新资料'; latest.silence.seconds = 60
    vi.spyOn(productApi, 'saveSilence').mockResolvedValue({ settings_snapshot: latest })
    value.silenceSeconds.value = 60; await value.saveSilence()
    expect(value.wakeForm.sensitivity).toBe(80); expect(value.quietHoursForm.start).toBe('22:00')
    expect(value.speakerForm.confirm_threshold).toBe(.7); expect(value.personaDocuments.user).toBe('服务端新资料')
    expect(value.customInstructions.value[0].instruction).toBe('保留未提交的编辑')
    expect(value.customInstructions.value.map(item => item.enabled)).toEqual([false, false])
    vi.mocked(productApi.snapshot).mockResolvedValue({ settings: latest, models: DEFAULT_REGISTRY } as never)
    await value.loadSnapshot()
    expect(value.wakeForm.sensitivity).toBe(80); expect(value.customInstructions.value[0].instruction).toBe('保留未提交的编辑')
  })
  it('单条请求交由服务端合并，客户端旧列表不会覆盖服务端其它指令', async () => {
    const first: CustomInstruction = { id: 'first', name: '第一条', trigger: '静默', instruction: '执行静默', target: 'shadow', enabled: true, keywords: [] }
    const second = { ...first, id: 'second', name: '第二条' }
    const service = instructionService([first, second])
    const save = vi.spyOn(productApi, 'saveCustomInstructions').mockImplementation(async body => service(body))
    const a = await adapter(), b = await adapter()
    for (const value of [a, b]) { value.settings.custom_instructions = structuredClone([first, second]); value.customInstructions.value = structuredClone([first, second]) }
    a.customInstructions.value[0].name = '服务端接受第一项'; await a.saveInstructionEntry('first')
    b.customInstructions.value[1].name = '服务端接受第二项'; await b.saveInstructionEntry('second')
    expect(save.mock.calls[1][0]).toMatchObject({ operation: 'save', id: 'second' })
    expect(b.settings.custom_instructions.map(item => item.name)).toEqual(['服务端接受第一项', '服务端接受第二项'])
  })

  it('任务页保持打开时刷新到期状态，离开页面与卸载后停止轮询', async () => {
    const { value, wrapper } = liveAdapter()
    allowBusinessReady(value)
    vi.spyOn(productApi, 'dshStatus').mockResolvedValue({ state: 'ready' } as never)
    application.snapshot.value = { components: [{ id: 'dsh', state: 'ready' }] } as never
    await flushPromises()
    const tasks = vi.mocked(productApi.wakeTasks)
    tasks.mockClear()
    tasks.mockResolvedValue({ tasks: [{ task_id: 'timer', status: 'pending', text: '定时检查' }] } as never)
    value.page.value = 'settings'; value.settingsTab.value = 'wakes'
    await flushPromises()
    expect(tasks).toHaveBeenCalledTimes(1)
    expect(value.wakeTasks.value[0]?.status).toBe('pending')
    tasks.mockResolvedValue({ tasks: [{ task_id: 'timer', status: 'archived', text: '定时检查' }] } as never)
    await vi.advanceTimersByTimeAsync(3000); await flushPromises()
    expect(value.wakeTasks.value[0]?.status).toBe('archived')
    value.page.value = 'home'; await flushPromises()
    const afterLeave = tasks.mock.calls.length
    await vi.advanceTimersByTimeAsync(6000)
    expect(tasks).toHaveBeenCalledTimes(afterLeave)
    value.page.value = 'settings'; await flushPromises()
    wrapper.unmount()
    const afterUnmount = tasks.mock.calls.length
    await vi.advanceTimersByTimeAsync(6000)
    expect(tasks).toHaveBeenCalledTimes(afterUnmount)
  })

  it('声纹四个滑块默认收进高级区域，保存只提交四项参数和运行开关', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() { value = useProductControls(); provideProductContext(value); return () => h(SpeakerSettings) } })
    allowBusinessReady(value)
    const save = vi.spyOn(productApi, 'saveSpeaker').mockResolvedValue({ settings: { speaker: DEFAULT_SETTINGS.speaker } } as never)
    await flushPromises()
    const advanced = wrapper.get('.speaker-advanced')
    expect(advanced.element).toHaveProperty('open', false)
    expect(advanced.get('summary').text()).toBe('高级')
    advanced.element.setAttribute('open', '')
    await advanced.trigger('toggle')
    expect(advanced.element).toHaveProperty('open', true)
    const changed: Record<string,number> = {}
    for (const field of SPEAKER_FIELDS) {
      changed[field.key] = SPEAKER_CONTROL_DEFAULTS[field.key] + field.step
      const input = wrapper.get(`input[aria-label="${field.label}"]`)
      expect(input.attributes('min')).toBe(String(field.min))
      expect(input.attributes('max')).toBe(String(field.max))
      await input.setValue(changed[field.key])
    }
    expect(wrapper.findAll('input[type="range"]')).toHaveLength(4)
    expect(wrapper.findAll('input[type="number"]')).toHaveLength(0)
    expect(advanced.findAll('input[type="range"]')).toHaveLength(4)
    expect(advanced.text()).toContain('恢复四项默认值')
    await button(wrapper, '保存声纹参数').trigger('click')
    expect(save).toHaveBeenCalledWith(expect.objectContaining(changed))
    expect(Object.keys(save.mock.calls[0]![0] as object).sort()).toEqual([...Object.keys(changed), 'mode', 'owner_only_barge_in'].sort())
  })
  it('声纹页移除旧 CAM++ 升级提示但保留当前状态和设置', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() { value = useProductControls(); provideProductContext(value); return () => h(SpeakerSettings) } })
    allowBusinessReady(value)
    vi.mocked(productApi.speakerProfile).mockResolvedValue({
      stale: true, stale_reason: 'speaker_model_changed', templates: [],
    } as never)
    await flushPromises()
    expect(wrapper.text()).not.toContain('需要注册CAM++声纹')
    expect(wrapper.find('.info-callout').exists()).toBe(false)
    expect(wrapper.text()).toContain('声纹筛选')
    wrapper.unmount()
  })
  it('声纹设置说明展示首段确认、整轮放行与异声提示', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() { value = useProductControls(); provideProductContext(value); return () => h(SpeakerSettings) } })
    allowBusinessReady(value)
    vi.spyOn(productApi, 'speakerProfile').mockResolvedValue({ available: true, templates: [] })
    vi.spyOn(productApi, 'speakerStatus').mockResolvedValue({ registered: true, service: 'READY', worker_connected: true })
    await flushPromises()
    value.voice.current.admission_phase = 'relaxed'
    value.voice.current.speaker_summary = { admitted: true, foreign_voice_suspected: true }
    await flushPromises()
    expect(wrapper.text()).toContain('本轮主人已确认，持续放行')
    expect(wrapper.text()).toContain('本轮存在疑似外来声纹或识别波动，文字保持完整')
    expect(wrapper.text()).toContain('约1.2秒音频核对')
    expect(wrapper.text()).not.toContain('当前会话环境记录')
    expect(wrapper.text()).not.toContain('全部清空')
    expect(wrapper.text()).not.toContain('初始阶段无条件放行')
  })
  it('声纹阈值只保存页面草稿，越过旧界限后保存按钮仍可用并提交放宽量', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() { value = useProductControls(); provideProductContext(value); return () => h(SpeakerSettings) } })
    allowBusinessReady(value)
    const save = vi.spyOn(productApi, 'saveSpeaker').mockImplementation(async submitted => {
      const speaker = submitted as typeof DEFAULT_SETTINGS.speaker
      return { settings: { speaker: { ...DEFAULT_SETTINGS.speaker, ...speaker,
        continuity_threshold: speaker.confirm_threshold - (speaker.continuity_relaxation ?? .1) } } } as never
    })
    await flushPromises()
    const sliders = wrapper.findAll('.speaker-thresholds input[type="range"]')
    await sliders[0]!.setValue('0.30')
    await sliders[2]!.setValue('0.20')
    await flushPromises()
    expect(save).not.toHaveBeenCalled()
    expect(button(wrapper, '保存声纹参数').attributes('disabled')).toBeUndefined()
    await button(wrapper, '保存声纹参数').trigger('click')
    await flushPromises()
    expect(save).toHaveBeenCalledOnce()
    expect(save.mock.calls[0]![0]).toMatchObject({ confirm_threshold: 0.30, continuity_relaxation: 0.20 })
    expect(save.mock.calls[0]![0]).not.toHaveProperty('continuity_threshold')
    expect(value.settings.speaker.confirm_threshold).toBe(0.30)
    expect(value.speakerForm.continuity_relaxation).toBe(0.20)
  })

  it('轮内与跨轮放宽分别保存，显示的阈值从同一基准派生且不叠减', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() { value = useProductControls(); provideProductContext(value); return () => h(SpeakerSettings) } })
    allowBusinessReady(value)
    const save = vi.spyOn(productApi, 'saveSpeaker').mockImplementation(async submitted => {
      const speaker = submitted as typeof DEFAULT_SETTINGS.speaker
      return { settings: { speaker: { ...DEFAULT_SETTINGS.speaker, ...speaker,
        continuity_threshold: speaker.confirm_threshold - (speaker.continuity_relaxation ?? .1) } } } as never
    })
    await flushPromises()
    const sliders = wrapper.findAll('.speaker-thresholds input[type="range"]')
    await sliders[0]!.setValue('0.70')
    await sliders[2]!.setValue('0.05')
    await wrapper.get('input[aria-label="会话内连续放宽余量"]').setValue('0.15')
    expect(wrapper.text()).toContain('轮内阈值：0.55；跨轮阈值：0.65')
    await button(wrapper, '保存声纹参数').trigger('click')
    await flushPromises()
    expect(save).toHaveBeenCalledWith(expect.objectContaining({ confirm_threshold: .7,
      continuity_relaxation: .05, intra_turn_relaxation: .15 }))
    expect(value.settings.speaker.intra_turn_relaxation).toBe(.15)
    expect(value.settings.speaker.continuity_relaxation).toBe(.05)
    expect(value.speakerForm.continuity_threshold).toBeCloseTo(.65)
  })

  it.each(['会话内连续放宽余量', '会话间连续放宽余量'])('负派生阈值在保存前阻止请求并保留%s草稿', async label => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() { value = useProductControls(); provideProductContext(value); return () => h(SpeakerSettings) } })
    allowBusinessReady(value)
    const save = vi.spyOn(productApi, 'saveSpeaker')
    await flushPromises()
    await wrapper.get('input[aria-label="主人确认阈值"]').setValue('0.10')
    await wrapper.get(`input[aria-label="${label}"]`).setValue('0.20')
    await button(wrapper, '保存声纹参数').trigger('click'); await flushPromises()
    expect(save).not.toHaveBeenCalled()
    expect(value.lastError.value).toContain('小于0')
    expect(value.speakerForm.confirm_threshold).toBe(.1)
    expect(value.settings.speaker.confirm_threshold).toBe(.6)
    expect(wrapper.get('[role="alert"]').text()).toContain(label)
  })

  it('恢复默认只更新四项，隐藏参数与运行开关保持原值', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() { value = useProductControls(); provideProductContext(value); return () => h(SpeakerSettings) } })
    allowBusinessReady(value); await flushPromises()
    Object.assign(value.speakerForm, { mode: 'observe', owner_only_barge_in: true, context_max_ms: 6400,
      pending_ttl_ms: 45000, calibration_similarity: .7, continuity_window_ms: 4000,
      confirm_threshold: .7, intra_turn_relaxation: .3, continuity_relaxation: .2, session_weight: .8 })
    await button(wrapper, '恢复四项默认值').trigger('click')
    expect(value.speakerForm).toMatchObject({ ...SPEAKER_CONTROL_DEFAULTS, mode: 'observe', owner_only_barge_in: true,
      context_max_ms: 6400, pending_ttl_ms: 45000, calibration_similarity: .7, continuity_window_ms: 4000 })
  })

  it('DSH（代理执行宿主）轨迹保留所有当前工具和输出，授权按钮携带原请求与运行序号', async () => {
    const { value } = liveControls()
    value.voice.connection.value = 'connected'
    value.voice.shadowProduct.value.backend = 'dsh'
    value.voice.shadowProduct.value.activities = [
      { run_seq: 3, item_id: 'tool-a', stream: 'tool', phase: 'completed', timestamp: '', tool_name: 'bash', text: 'echo demo' },
      { run_seq: 3, item_id: 'job-a', stream: 'output', phase: 'delta', timestamp: '', tool_name: '命令输出', text: 'demo\n' },
      { run_seq: 3, item_id: 'approval-a', stream: 'approval', phase: 'started', timestamp: '', approval_id: 'request-a', text: '需要执行目录写入', tool_name: 'bash' },
    ]
    const decide = vi.spyOn(productApi, 'decideDshApproval').mockResolvedValue({ result: 'accepted' })
    const wrapper = render(Workbench, { props: { model: value.workbenchModel.value }, attrs: {
      onApproval: (id: string, runSeq: number, decision: 'allowed-once' | 'allowed-until-silence' | 'rejected') => value.decideDshApproval(id, runSeq, decision),
    } })
    expect(value.workbenchModel.value.shadow.trace).toHaveLength(3)
    expect(wrapper.get('.trace-permission-content').text()).toContain('需要执行目录写入')
    await button(wrapper, '同意').trigger('click')
    await flushPromises()
    expect(decide).toHaveBeenCalledWith({ approval_id: 'request-a', run_seq: 3, decision: 'allowed-once' })
    await value.decideDshApproval('old-request', 2, 'rejected')
    expect(decide).toHaveBeenCalledOnce()
  })

  it('连续同意位于中间，只在录音窗口可用，摘要不再进入工作台模型', async () => {
    const { value } = liveControls()
    value.voice.connection.value = 'connected'
    value.voice.shadowProduct.value.backend = 'dsh'
    value.voice.shadowProduct.value.summary = '后台观察器摘要'
    value.voice.shadowProduct.value.activities = [{ run_seq: 2, item_id: 'approval', stream: 'approval', phase: 'started', timestamp: '', approval_id: 'request', category: 'file_write', device_id: 'local', text: '创建目录' }]
    const decide = vi.spyOn(productApi, 'decideDshApproval').mockResolvedValue({ result: 'accepted' })
    const wrapper = render(Workbench, { props: { model: value.workbenchModel.value }, attrs: {
      onApproval: (id: string, seq: number, decision: 'allowed-once' | 'allowed-until-silence' | 'rejected') => value.decideDshApproval(id, seq, decision),
    } })
    expect(wrapper.findAll('.trace-permission-actions button').map(item => item.text())).toEqual(['同意', '连续同意此类', '拒绝'])
    expect(button(wrapper, '连续同意此类').attributes('disabled')).toBeDefined()
    expect(wrapper.find('.shadow-summary-card').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('后台观察器摘要')
    expect(value.workbenchModel.value.shadow).not.toHaveProperty('title')
    expect(wrapper.text()).toContain('文件写入')
    expect(wrapper.text()).toContain('核心主机')
    value.voice.listening.value = true
    await wrapper.setProps({ model: value.workbenchModel.value })
    await button(wrapper, '连续同意此类').trigger('click')
    await flushPromises()
    expect(decide).toHaveBeenCalledWith({ approval_id: 'request', run_seq: 2, decision: 'allowed-until-silence' })
    value.voice.shadowProduct.value.continuous_approval = true
    await wrapper.setProps({ model: value.workbenchModel.value })
    expect(wrapper.get('.shadow-status').text()).toBe('连续授权中')
  })

  it('分类授权逐项撤销原设备和类别，并消费服务端租约投影',async()=>{
    const {value}=liveControls()
    value.voice.connection.value='connected'
    value.voice.shadowProduct.value.backend='dsh'
    value.voice.shadowProduct.value.authorization_leases=[{device_id:'local',category:'window_control',window_id:'w'},
      {device_id:'client',category:'file_write',window_id:'w'}]
    const revoke=vi.spyOn(productApi,'revokeDshAuthorization').mockResolvedValue({result:'accepted'})
    const wrapper=render(AuthorizationLeases,{props:{leases:value.authorizationLeases.value},attrs:{onRevoke:value.revokeDshAuthorization}})
    expect(wrapper.get('[role="group"]').attributes('aria-label')).toContain('分类授权')
    expect(wrapper.findAll('button')).toHaveLength(2)
    await wrapper.findAll('button')[0]!.trigger('click');await flushPromises()
    expect(revoke).toHaveBeenCalledWith({device_id:'local',category:'window_control'})
    value.voice.shadowProduct.value.authorization_leases=[{device_id:'client',category:'file_write',window_id:'w'}]
    await wrapper.setProps({leases:value.authorizationLeases.value})
    expect(wrapper.findAll('button')).toHaveLength(1)
    expect(wrapper.text()).toContain('client');expect(wrapper.text()).toContain('文件写入')
    expect(wrapper.text()).not.toContain('窗口控制')
  })

  it('人格页保留完整后台进展，连续审批可独立切换且保存失败回退', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() { value = useProductControls(); provideProductContext(value); return () => h(PersonaSettings) } })
    expect(wrapper.text()).not.toContain('语音确认')
    expect(wrapper.text()).not.toContain('上下文门禁')
    const continuous = wrapper.findAll('label').find(item => item.text().includes('连续审批'))!.get('input[role="switch"]')
    expect(continuous.attributes('disabled')).toBeUndefined()
    value.voice.connection.value = 'connected'
    const text = '已确认的任务结果。'.repeat(100)
    value.voice.shadowProduct.value.latest_event = { text, event_kind: 'result', timestamp: '' }
    expect(value.workbenchModel.value.shadow.event).toBe(text)
    const saved = { continuous_enabled: true, passive_collection_enabled: false }
    const save = vi.spyOn(productApi, 'saveApprovals').mockResolvedValue({ settings: { approvals: saved } } as never)
    await continuous.setValue(true); await flushPromises()
    expect(save).toHaveBeenCalledWith(saved)
    save.mockRejectedValueOnce(new Error('保存失败'))
    await continuous.setValue(false); await flushPromises()
    expect(value.settings.approvals.continuous_enabled).toBe(true)
    expect((continuous.element as HTMLInputElement).checked).toBe(true)
  })

  it('被动采集可以独立于连续审批保存并撤销', async () => {
    const { value } = liveControls()
    const prefs = { continuous_enabled: false, passive_collection_enabled: true }
    const save = vi.spyOn(productApi, 'saveApprovals').mockResolvedValue({ settings: { approvals: prefs } } as never)
    Object.assign(value.settings.approvals, prefs)
    await value.saveApprovalSettings()
    expect(save).toHaveBeenCalledWith(prefs)
    expect(value.settings.approvals.passive_collection_enabled).toBe(true)
    const disabled = { ...prefs, passive_collection_enabled: false }
    save.mockResolvedValueOnce({ settings: { approvals: disabled } } as never)
    value.settings.approvals.passive_collection_enabled = false
    await value.saveApprovalSettings()
    expect(save).toHaveBeenLastCalledWith(disabled)
  })

  it('主人打断开关直接保存，待机时显示已启用并保留未保存的阈值', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() { value = useProductControls(); provideProductContext(value); return () => h(SpeakerSettings) } })
    allowBusinessReady(value)
    vi.spyOn(productApi, 'speakerProfile').mockResolvedValue({ available: true, templates: [] })
    vi.spyOn(productApi, 'speakerStatus').mockResolvedValue({ registered: true, owner_only_barge_in_selected: true, owner_only_barge_in_ready: true,
      owner_only_barge_in_effective: false, owner_only_barge_in_reason: '已启用，等待播放期间验证回声保护' })
    value.speakerForm.confirm_threshold = 0.85
    const saved = { ...value.settings.speaker, owner_only_barge_in: true }
    const save = vi.spyOn(productApi, 'saveSpeaker').mockResolvedValue({ settings: { speaker: saved } } as never)
    await flushPromises()
    await wrapper.get('input[aria-label="仅主人可打断"]').setValue(true)
    await flushPromises()
    expect(save).toHaveBeenCalledTimes(1)
    expect(save).toHaveBeenCalledWith({ mode: saved.mode, confirm_threshold: saved.confirm_threshold, owner_only_barge_in: true })
    expect(value.settings.speaker.owner_only_barge_in).toBe(true)
    expect(value.speakerForm.confirm_threshold).toBe(0.85)
    expect(wrapper.get('.speaker-barge-status strong').text()).toBe('主人打断已启用')
    expect(wrapper.get('.speaker-barge-status').text()).not.toContain('不可用')
  })

  it('主人打断自动保存失败恢复开关，并显示服务端原因', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() { value = useProductControls(); provideProductContext(value); return () => h(SpeakerSettings) } })
    allowBusinessReady(value)
    vi.spyOn(productApi, 'speakerProfile').mockResolvedValue({ available: true, templates: [] })
    vi.spyOn(productApi, 'saveSpeaker').mockRejectedValue(new Error('声纹工作进程启动失败'))
    await flushPromises()
    await wrapper.get('input[aria-label="仅主人可打断"]').setValue(true)
    await flushPromises()
    expect(value.speakerForm.owner_only_barge_in).toBe(false)
    expect(value.settings.speaker.owner_only_barge_in).toBe(false)
    expect(value.lastError.value).toContain('声纹工作进程启动失败')
    expect(wrapper.get('input[aria-label="仅主人可打断"]').element).toHaveProperty('checked', false)
  })

  it('声纹筛选开关直接保存开启与关闭，服务不可用时仍能关闭，保存失败恢复开关', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() { value = useProductControls(); provideProductContext(value); return () => h(SpeakerSettings) } })
    allowBusinessReady(value)
    const save = vi.spyOn(productApi, 'saveSpeaker').mockImplementation(async submitted => ({
      settings: { speaker: { ...DEFAULT_SETTINGS.speaker, ...submitted as typeof DEFAULT_SETTINGS.speaker } },
    }) as never)
    await flushPromises()
    const toggle = wrapper.get('input[aria-label="声纹筛选"]')
    expect(wrapper.find('select').exists()).toBe(false)
    expect(toggle.attributes('disabled')).toBeDefined()
    value.speakerStatus.value = { service: 'DISABLED', profile: { available: true } }
    await flushPromises()
    expect(toggle.attributes('disabled')).toBeUndefined()
    value.speakerForm.confirm_threshold = .85
    await toggle.setValue(true)
    await flushPromises()
    expect(save).toHaveBeenCalledTimes(1)
    expect(save.mock.calls[0]![0]).toMatchObject({ mode: 'filter', owner_only_barge_in: false, confirm_threshold: .6 })
    expect(value.settings.speaker.mode).toBe('filter')
    expect(value.speakerForm.confirm_threshold).toBe(.85)
    expect(toggle.element).toHaveProperty('checked', true)
    expect(toggle.attributes('disabled')).toBeUndefined()
    await toggle.setValue(false)
    await flushPromises()
    expect(save).toHaveBeenCalledTimes(2)
    expect(save.mock.calls[1]![0]).toMatchObject({ mode: 'off', owner_only_barge_in: false })
    expect(value.settings.speaker.mode).toBe('off')
    expect(toggle.element).toHaveProperty('checked', false)
    value.speakerStatus.value = { service: 'DISABLED', profile: { available: true } }
    save.mockRejectedValueOnce(new Error('声纹工作进程启动失败'))
    await flushPromises()
    await toggle.setValue(true)
    await flushPromises()
    expect(value.speakerForm.mode).toBe('off')
    expect(toggle.element).toHaveProperty('checked', false)
    expect(value.lastError.value).toContain('声纹工作进程启动失败')
  })

  it('保存开关前的迟到声纹状态不能覆盖保存后的就绪结果', async () => {
    const { value } = liveAdapter()
    allowBusinessReady(value)
    await flushPromises()
    const stale = deferred<Record<string, unknown>>()
    vi.mocked(productApi.speakerStatus).mockReturnValueOnce(stale.promise)
      .mockResolvedValue({ owner_only_barge_in_selected: true, owner_only_barge_in_ready: true })
    const oldRefresh = value.refreshSpeaker()
    vi.spyOn(productApi, 'saveSpeaker').mockResolvedValue({ settings: { speaker: { ...DEFAULT_SETTINGS.speaker, owner_only_barge_in: true } } } as never)
    value.speakerForm.owner_only_barge_in = true
    await value.saveSpeakerControls()
    stale.resolve({ owner_only_barge_in_selected: false, owner_only_barge_in_ready: false })
    await oldRefresh
    expect(value.speakerStatus.value.owner_only_barge_in_ready).toBe(true)
    expect(value.settings.speaker.owner_only_barge_in).toBe(true)
  })

  it('加载页只展示当前组件，跳过后用一秒动画进入主页且继续等待完整启动', async () => {
    application.overlay.value = true
    application.snapshot.value = { state: 'starting', startup_complete: false, core_available: false,
      total_components: 9, completed_components: 3,
      components: [{ id: 'asr', name: 'ASR（语音识别）', state: 'starting', phase: '加载语音识别模型' },
        { id: 'dsh', name: 'DSH（代理执行宿主）', state: 'waiting', phase: '等待启动' }] } as ApplicationSnapshot
    application.inspect.mockImplementationOnce(() => { application.inspecting.value = true; application.overlay.value = false })
    const wrapper = render(ProductApp)
    const loading = wrapper.get('.application-startup')
    expect(loading.text()).toContain('应用启动中')
    expect(loading.text()).toContain('正在启动：语音识别')
    expect(loading.find('ul').exists()).toBe(false)
    expect(loading.text()).not.toContain('已耗时')
    await loading.get('button').trigger('click')
    expect(wrapper.get('.application-presentation').attributes('data-motion')).toBe('entering')
    await vi.advanceTimersByTimeAsync(1000)
    expect(wrapper.find('.application-startup').exists()).toBe(false)
    expect(wrapper.get('.workbench').attributes('style') ?? '').not.toContain('display: none')
    expect(wrapper.get('.voice-session-action').attributes('disabled')).toBeDefined()
    expect(wrapper.get('.settings-page').attributes('style')).toContain('display: none')
    await wrapper.get('.compact-settings-button').trigger('click')
    await button(wrapper, '组件设置').trigger('click')
    expect(wrapper.get('.local-components').text()).toContain('组件设置')
    for (const category of ['speech', 'inference']) {
      await wrapper.get(`[data-category="${category}"] .local-category-toggle`).trigger('click')
    }
    expect(wrapper.get('[data-component="paraformer"]').text()).toContain('加载语音识别模型')
    expect(wrapper.get('[data-component="dsh"]').text()).toContain('等待启动')
    expect(application.snapshot.value.startup_complete).toBe(false)
  })

  it('首屏已跳过时进入主页，完整启动后不重复播放入场动画', async () => {
    application.inspecting.value = true
    application.snapshot.value = { state: 'starting', startup_complete: false, components: [] } as unknown as ApplicationSnapshot
    const wrapper = render(ProductApp)
    await vi.advanceTimersByTimeAsync(1000)
    expect(wrapper.get('.workbench').attributes('style') ?? '').not.toContain('display: none')
    expect(wrapper.get('.voice-session-action').attributes('disabled')).toBeDefined()
    application.snapshot.value = { ...application.snapshot.value, state: 'ready', startup_complete: true }
    await flushPromises()
    expect(wrapper.get('.application-presentation').attributes('data-motion')).toBe('shown')
  })

  it('原生退出通知立即显示退出滚动条，旧错误不遮挡退出画面', async () => {
    application.error.value = '上一轮连接错误'
    const wrapper = render(ProductApp)
    await vi.advanceTimersByTimeAsync(1000)
    window.dispatchEvent(new Event(APPLICATION_EXIT_EVENT))
    await flushPromises()
    const screen = wrapper.get('.application-startup')
    expect(screen.classes()).toContain('is-exiting')
    expect(screen.text()).toContain('正在退出应用')
    expect(screen.text()).not.toContain('上一轮连接错误')
    expect(screen.get('.startup-progress').attributes('data-indeterminate')).toBe('true')
    expect(screen.get('.startup-progress').attributes('aria-label')).toBe('应用退出进度')
    expect(screen.get('.startup-progress').attributes('aria-valuenow')).toBeUndefined()
    expect(screen.findAll('button')).toHaveLength(0)
    application.error.value = ''
  })

  it('桌面下载期间后台服务停止不会触发应用退出动画或阻断组件操作', async () => {
    vi.spyOn(desktopBridge, 'desktopPort').mockReturnValue({
      integrityStatus: async () => ({ state: 'idle', current_version: '', installer_ready: false, fields: {} }),
      available: true,
      workspaceInfo: async () => ({ can_manage: true }),
      resourceInventory: async () => [],
      environmentStatus: async () => ({ jobs: [{ job_id: 'dl-streaming', resource_id: 'paraformer-streaming',
        state: 'running', phase: '正在下载模型文件', completed_bytes: 350098353, total_bytes: 889112166, can_cancel: true }] }),
      listen: async () => () => undefined,
    } as unknown as ReturnType<typeof desktopBridge.desktopPort>)
    const wrapper = render(ProductApp)
    await flushPromises()
    await vi.advanceTimersByTimeAsync(1000)
    application.snapshot.value = { state: 'stopping', stopping: true, components: [] } as unknown as ApplicationSnapshot
    application.overlay.value = true
    await flushPromises()
    expect(wrapper.get('.application-presentation').attributes('data-motion')).toBe('shown')
    expect(wrapper.get('.application-presentation').attributes('inert')).toBeUndefined()
    expect(wrapper.find('.application-startup').exists()).toBe(false)
    await wrapper.get('.compact-settings-button').trigger('click')
    expect(wrapper.get('.settings-page').attributes('style') ?? '').not.toContain('display: none')
    window.dispatchEvent(new Event(APPLICATION_EXIT_EVENT))
    await flushPromises()
    expect(wrapper.get('.application-presentation').attributes('data-motion')).toBe('exiting')
  })

  it('正式产品设置中的设备入口打开两模式连接设置', async () => {
    vi.spyOn(desktopBridge, 'desktopPort').mockReturnValue({
      available: true,
      integrityStatus: async () => ({ state: 'idle', current_version: '', installer_ready: false, fields: {} }),
      workspaceInfo: async () => ({ can_manage: true }),
      resourceInventory: async () => [],
      environmentStatus: async () => ({ jobs: [] }),
      listen: async () => () => undefined,
    } as unknown as ReturnType<typeof desktopBridge.desktopPort>)
    const wrapper = render(ProductApp)
    await flushPromises()
    await wrapper.get('.compact-settings-button').trigger('click')
    const devices = wrapper.get('button[aria-label="设备连接"]')
    await devices.trigger('click')
    await flushPromises()

    expect(wrapper.get('.settings-panel-devices').text()).toContain('设备连接')
    expect(wrapper.get('.settings-panel-devices').text()).toContain('本地运行')
    expect(wrapper.get('.settings-panel-devices').text()).toContain('远程配对')
  })

  it('语音与音色中的本地模型导入跳转会展开 AnifLive 组件卡', async () => {
    const wrapper = render(ProductApp)
    await flushPromises()
    await wrapper.get('.compact-settings-button').trigger('click')
    await wrapper.get('button[aria-label="语音与音色"]').trigger('click')
    await flushPromises()
    await wrapper.get('[aria-label="语音播放目标"] button:last-child').trigger('click')
    await flushPromises()

    await wrapper.get('.tts-model-link button').trigger('click')
    await flushPromises()

    const compute = wrapper.getComponent(ComputeSettings)
    const components = wrapper.findComponent({ name: 'LocalComponents' })
    expect(compute.props('expandAnifLiveTts')).toBe(true)
    expect(components.props('expandAnifLiveTts')).toBe(true)
    expect(components.get('[data-category="tts"] .local-category-toggle').attributes('aria-expanded')).toBe('true')
  })

  it('远程产品页在 DSH 就绪时启用原生网页入口', async () => {
    application.businessReady.value = true
    vi.spyOn(productApi, 'snapshot').mockResolvedValue({ settings:structuredClone(DEFAULT_SETTINGS), models:DEFAULT_REGISTRY,
      dsh:{ enabled:true,state:'ready',version:'0.2.1-rc.5',profile:'web',ui_origin:null,message:'' } } as never)
    application.snapshot.value = { remote_mode: true, management_connected: true, startup_complete: true,
      state: 'running', components: [] } as unknown as ApplicationSnapshot
    const wrapper = render(ProductApp)
    await flushPromises()
    const workbench = wrapper.findComponent(Workbench)
    expect(workbench.props('consoleEnabled')).toBe(true)
    expect(workbench.props('consoleLabel')).toBe('代理控制台')
    expect(wrapper.find('.remote-host-banner').exists()).toBe(false)
    expect(workbench.props('remoteMode')).toBe(true)
    expect(workbench.get('.voice-heading .status-pill').text()).toBe('远程配对')
  })

  it('管理通道在线但语音实时套接字断开时禁用语音操作并保留设置草稿', async () => {
    const { value } = liveControls()
    allowBusinessReady(value)
    window.__VOICE_APPLICATION__!.remote_mode = true
    window.__VOICE_APPLICATION__!.management_connected = true
    window.__VOICE_APPLICATION__!.remote_business_ready = true
    application.snapshot.value = { remote_mode: true, management_connected: true, remote_business_ready: true,
      startup_complete: true, core_available: true, core_phase: 'ready', state: 'running', components: [] } as unknown as ApplicationSnapshot
    application.corePhase.value = 'ready'
    application.businessReady.value = true
    value.voice.connection.value = 'offline'
    value.wakeForm.keywords = ['保留的业务设置草稿']

    expect(value.connected.value).toBe(true)
    expect(value.managementConnected.value).toBe(true)
    expect(value.voiceConnected.value).toBe(false)
    expect(value.workbenchModel.value.disabled).toBe(true)
    expect(value.runtimeAction()).toBe(false)
    expect(value.compactSession()).toBe(false)
    expect(value.setReasoningMode('deep')).toBe(false)
    expect(value.wakeForm.keywords).toEqual(['保留的业务设置草稿'])
  })

  it('正式主窗口按悬浮模式代次转交图文、通知和审批', async () => {
    const sent = vi.fn()
    let socket!: { onopen: () => void; onmessage: (value: { data: string }) => void }
    vi.stubGlobal('WebSocket', class {
      readyState = 1
      send = sent
      close() {}
      constructor() { socket = this as unknown as typeof socket }
    })
    try {
      const callbacks = new Map<string, (event: { payload: unknown }) => void>()
      const floatingWindow = vi.fn(async ({ kind }: { kind: string }) =>
        kind === 'mode_status' ? { enabled: false, generation: 0 } : null)
      vi.spyOn(desktopBridge, 'desktopPort').mockReturnValue({
        available: true, floatingWindow,
        listen: vi.fn(async (name: string, callback: (event: { payload: unknown }) => void) => {
          callbacks.set(name, callback)
          return () => callbacks.delete(name)
        }),
      } as never)
      vi.spyOn(productApi, 'snapshot').mockResolvedValue({
        settings: structuredClone(DEFAULT_SETTINGS), models: structuredClone(DEFAULT_REGISTRY),
      } as never)
      vi.spyOn(productApi, 'speakerStatus').mockResolvedValue({})
      vi.spyOn(productApi, 'speakerProfile').mockResolvedValue({})
      vi.spyOn(productApi, 'computeStatus').mockResolvedValue({} as never)
      vi.spyOn(productApi, 'wakeTasks').mockResolvedValue({ tasks: [] } as never)
      application.businessReady.value = true
      const wrapper = render(ProductApp)
      await flushPromises()
      socket.onopen()

      function mode(enabled: boolean, generation: number) {
        callbacks.get('voice-terminal:floating-mode')!({ payload: { enabled, generation } })
      }
      let sequence = 0
      const command = { generation: 1, delivery: 1, content: '# 当前结果', duration_seconds: 12 }
      function show(payload: typeof command) {
        socket.onmessage({ data: JSON.stringify({
          type: 'display.command', seq: ++sequence, timestamp: '2026-11-23',
          conversation_id: 'voice-test', payload,
        }) })
      }
      function submitted() {
        return floatingWindow.mock.calls.filter(([action]) => action.kind === 'submit')
      }
      show(command)
      expect(submitted()).toHaveLength(0)
      mode(true, 1)
      expect(JSON.parse(sent.mock.lastCall![0])).toMatchObject({
        command: 'display.mode', payload: { enabled: true, generation: 1 },
      })
      show(command)
      expect(submitted()).toEqual([[{ kind: 'submit', ...command }]])
      const receipt = { generation: 1, delivery: 1, status: 'visible', reason: null }
      callbacks.get('voice-terminal:floating-display-result')!({ payload: receipt })
      expect(JSON.parse(sent.mock.lastCall![0])).toMatchObject({ command: 'display.receipt', payload: receipt })
      mode(false, 2)
      mode(true, 3)
      show({ ...command, delivery: 2 })
      expect(submitted()).toHaveLength(1)

      function publish(type: string, payload: unknown) {
        socket.onmessage({ data: JSON.stringify({ type, seq: ++sequence, timestamp: '2026-11-26',
          conversation_id: 'voice-test', payload }) })
      }
      function notificationUpdate() {
        return floatingWindow.mock.calls.filter(([action]) => action.kind === 'set_notifications').at(-1)?.[0]
      }
      const approval = { run_seq: 4, item_id: 'item', stream: 'approval', phase: 'started', timestamp: '',
        approval_id: 'pending', text: '需要审批的操作', tool_name: 'write' }
      const shadow = { available: true, active: true, phase: 'working', user_input_required: false,
        focus: '', summary: '', timeline: [], backend: 'dsh' }
      publish('shadow.product', { ...shadow, activities: [approval] })
      publish('wake_task.created', { task_id: 'schedule-new' })
      await flushPromises()
      const firstUpdate = notificationUpdate()
      expect(firstUpdate).toMatchObject({ generation: 3, notifications: {
        approvals: [{ approvalId: 'pending', runSeq: 4, text: approval.text }],
        message: { text: '已创建定时任务。', fading: false },
      } })
      expect(wrapper.get('.save-notice').text()).toContain('已创建定时任务')
      publish('wake_task.created', { task_id: 'schedule-new' })
      await flushPromises()
      expect(notificationUpdate()).toBe(firstUpdate)
      const decide = vi.spyOn(productApi, 'decideDshApproval').mockResolvedValue({ result: 'accepted' })
      const click = callbacks.get('voice-terminal:floating-approval')!
      const choice = { kind: 'decide_approval', generation: 3, approval_id: 'pending', run_seq: 4, decision: 'allowed-once' }
      click({ payload: { ...choice, generation: 1 } })
      expect(decide).not.toHaveBeenCalled()
      click({ payload: choice })
      expect(decide).toHaveBeenCalledWith({ approval_id: 'pending', run_seq: 4, decision: 'allowed-once' })
      publish('shadow.product', { ...shadow, activities: [{ ...approval, phase: 'failed' }] })
      await flushPromises()
      expect(notificationUpdate()).toMatchObject({ notifications: { approvals: [], message: { fading: false } } })
      click({ payload: choice })
      expect(decide).toHaveBeenCalledOnce()
    } finally { vi.unstubAllGlobals() }
  })

  it('远程录制按钮在后台产品与组件状态刷新期间仍能启停', async () => {
    application.snapshot.value = { remote_mode: true, host_id: 'server-a', management_connected: true,
      remote_business_ready: true, voice_ws_url: window.__VOICE_APPLICATION__?.voice_ws_url, core_phase: 'ready',
      startup_complete: true, state: 'running', components: [] } as unknown as ApplicationSnapshot
    const product = deferred<Awaited<ReturnType<typeof productApi.snapshot>>>()
    const compute = deferred<Awaited<ReturnType<typeof productApi.computeStatus>>>()
    vi.spyOn(productApi, 'snapshot').mockReturnValue(product.promise)
    vi.spyOn(productApi, 'speakerStatus').mockResolvedValue({})
    vi.spyOn(productApi, 'speakerProfile').mockResolvedValue({})
    vi.spyOn(productApi, 'computeStatus').mockReturnValue(compute.promise)
    vi.spyOn(productApi, 'wakeTasks').mockResolvedValue({ tasks: [] } as never)
    const sent = vi.fn()
    let socket!: { onopen: () => void; onmessage: (value: { data: string }) => void }
    vi.stubGlobal('WebSocket', class {
      readyState = 1
      send = sent
      close() {}
      constructor() { socket = this as unknown as typeof socket }
    })
    application.businessReady.value = true
    const wrapper = render(ProductApp)
    const action = () => wrapper.get<HTMLButtonElement>('.voice-session-action')
    await flushPromises()

    socket.onopen()
    let sequence = 0
    const receive = (type: string, payload: Record<string, unknown>) => socket.onmessage({
      data: JSON.stringify({ type, seq: ++sequence, timestamp: '2026-11-19', conversation_id: 'voice-test', payload }),
    })
    const device = (revision: number, phase: string, mediaReady = true) => receive('devices.snapshot', {
      core_session_id: 'server-core', self_device_id: 'client-a', revision, listening_requested: false,
      can_start: phase === 'idle', devices: [{ device_id: 'client-a', media_ready: mediaReady, recording_phase: phase }],
    })
    device(1, 'idle')
    await flushPromises()
    expect(productApi.snapshot).toHaveBeenCalledOnce()
    expect(action().element.disabled).toBe(false)
    expect(action().attributes('aria-label')).toBe('开始语音会话')
    await action().trigger('click')
    const start = JSON.parse(sent.mock.lastCall![0])
    expect(start.command).toBe('session.start')
    expect(action().text()).toContain('取消启动录制')
    device(2, 'recording')
    receive('device.intent', { request_id: start.request_id, result: 'accepted' })

    product.resolve({
      settings: structuredClone(DEFAULT_SETTINGS), models: structuredClone(DEFAULT_REGISTRY),
      runtime: { state: 'IDLE', listening: false, can_start: true },
    } as never)
    await flushPromises()
    expect(productApi.computeStatus).toHaveBeenCalled()
    expect(action().element.disabled).toBe(false)
    expect(action().text()).toContain('停止当前会话')
    expect(action().attributes('aria-label')).toBe('停止当前会话')
    await action().trigger('click')
    const stop = JSON.parse(sent.mock.lastCall![0])
    expect(stop.command).toBe('session.stop')
    receive('device.intent', { request_id: stop.request_id, result: 'accepted' })
    device(3, 'idle')
    await flushPromises()
    expect(action().text()).toContain('开始语音会话')
    device(4, 'idle', false)
    await flushPromises()
    expect(action().element.disabled).toBe(true)
    vi.unstubAllGlobals()
    compute.resolve({} as never)
  })

  it('远程模式首音延迟只用本机计时，不映射服务端延迟快照', async () => {
    const sent = vi.fn()
    let socket!: { onopen: () => void; onmessage: (value: { data: string }) => void }
    vi.stubGlobal('WebSocket', class {
      readyState = 1
      send = sent
      close() {}
      constructor() { socket = this as unknown as typeof socket }
    })
    vi.spyOn(productApi, 'snapshot').mockResolvedValue({
      settings: structuredClone(DEFAULT_SETTINGS), models: structuredClone(DEFAULT_REGISTRY),
      runtime: { state: 'IDLE', listening: false },
    } as never)
    vi.spyOn(productApi, 'speakerStatus').mockResolvedValue({})
    vi.spyOn(productApi, 'speakerProfile').mockResolvedValue({})
    vi.spyOn(productApi, 'computeStatus').mockResolvedValue({} as never)
    vi.spyOn(productApi, 'wakeTasks').mockResolvedValue({ tasks: [] } as never)
    const { value } = liveAdapter()
    application.snapshot.value = { remote_mode: true, host_id: 'server-a', management_connected: true,
      remote_business_ready: true, voice_ws_url: 'ws://127.0.0.1:43876/token/ws', core_phase: 'ready',
      startup_complete: true, state: 'running', components: [] } as unknown as ApplicationSnapshot
    application.businessReady.value = true
    await flushPromises()
    socket.onopen()
    let sequence = 0
    const receive = (type: string, payload: Record<string, unknown>, ids: Record<string, string> = {}) =>
      socket.onmessage({ data: JSON.stringify({ type, seq: ++sequence, timestamp: new Date().toISOString(),
        conversation_id: 'voice-test', ...ids, payload }) })

    receive('session.state', { state: 'FINALIZING', listening: true, can_start: false }, { turn_id: 'input_a' })
    expect(value.latencyRunning.value).toBe(true)
    expect(typeof value.latencyMs.value).toBe('number')

    // 服务端诊断快照里的 9999 毫秒不能覆盖本机计时；远程模式完全不读取该值。
    value.snapshot.value = { runtime: { latency: { values: { speech_end_to_playback_ms: 9999 } } } } as never
    receive('speech.started', {
      speech_id: 'speech_a', conversation_id: 'voice-test', turn_id: 'input_a', text: '开始播放', status: 'playing',
    }, { turn_id: 'input_a', speech_id: 'speech_a' })
    expect(value.latencyRunning.value).toBe(false)
    expect(value.latencyMs.value).not.toBe(9999)
    expect(value.latencyMs.value).toBeGreaterThanOrEqual(0)
    expect(value.latencyMs.value).toBeLessThan(5000)
    vi.unstubAllGlobals()
  })

  it('远程模式后台轨迹与授权按钮跟随服务端语音实时快照', async () => {
    const sent = vi.fn()
    let socket!: { onopen: () => void; onmessage: (value: { data: string }) => void }
    vi.stubGlobal('WebSocket', class {
      readyState = 1
      send = sent
      close() {}
      constructor() { socket = this as unknown as typeof socket }
    })
    vi.spyOn(productApi, 'snapshot').mockResolvedValue({
      settings: structuredClone(DEFAULT_SETTINGS), models: structuredClone(DEFAULT_REGISTRY),
      shadow: {
        available: true, backend: 'dsh', activities: [
          { run_seq: 1, item_id: 'stale-tool', stream: 'tool', phase: 'completed', timestamp: '', tool_name: '旧工具' },
        ],
      },
    } as never)
    vi.spyOn(productApi, 'speakerStatus').mockResolvedValue({})
    vi.spyOn(productApi, 'speakerProfile').mockResolvedValue({})
    vi.spyOn(productApi, 'computeStatus').mockResolvedValue({} as never)
    vi.spyOn(productApi, 'wakeTasks').mockResolvedValue({ tasks: [] } as never)
    const { value } = liveControls()
    application.snapshot.value = { remote_mode: true, host_id: 'server-a', management_connected: true,
      remote_business_ready: true, voice_ws_url: 'ws://127.0.0.1:43876/token/ws', core_phase: 'ready',
      startup_complete: true, state: 'running', components: [] } as unknown as ApplicationSnapshot
    application.businessReady.value = true
    await flushPromises()
    socket.onopen()
    let sequence = 0
    socket.onmessage({ data: JSON.stringify({
      type: 'runtime.snapshot', seq: ++sequence, timestamp: new Date().toISOString(),
      conversation_id: 'voice-test',
      payload: {
        shadow: {
          available: true, active: true, phase: 'working', user_input_required: false,
          focus: '', summary: '', timeline: [], backend: 'dsh', activities: [
            { run_seq: 4, item_id: 'live-approval', stream: 'approval', phase: 'started',
              timestamp: '', approval_id: 'request-live', text: '需要执行目录写入', tool_name: 'bash' },
          ],
        },
      },
    }) })
    await flushPromises()
    expect(value.shadow.value.activities?.map(item => item.item_id)).toEqual(['live-approval'])
    const trace = value.workbenchModel.value.shadow.trace
    expect(trace).toHaveLength(1)
    expect(trace[0]).toMatchObject({ approvalId: 'request-live', runSeq: 4, approvalPending: true })
    expect(trace[0].text).toContain('需要执行目录写入')
    const decide = vi.spyOn(productApi, 'decideDshApproval').mockResolvedValue({ result: 'accepted' })
    await value.decideDshApproval('request-live', 4, 'allowed-once')
    expect(decide).toHaveBeenCalledWith({ approval_id: 'request-live', run_seq: 4, decision: 'allowed-once' })
    vi.unstubAllGlobals()
  })

  it('语音接口已连接但代理仍启动时，设置可访问，语音开始、重置和模式切换仍受保护', async () => {
    const { value } = liveControls()
    allowBusinessReady(value)
    application.snapshot.value = { state: 'starting', startup_complete: false, core_available: true,
      components: [{ id: 'voice', name: '语音服务', state: 'ready' }, { id: 'dsh', name: '代理服务', state: 'starting' }] } as ApplicationSnapshot
    const start = vi.spyOn(value.voice, 'toggleListening')
    const reset = vi.spyOn(value.voice, 'compactSession')
    const mode = vi.spyOn(value.voice, 'setReasoningMode')
    const enrollment = vi.spyOn(productApi, 'startSpeakerEnrollment')
    const speakerTest = vi.spyOn(productApi, 'captureSpeakerTest')
    expect(value.workbenchModel.value.disabled).toBe(true)
    expect(value.workbenchModel.value.action).toBe('组件启动中')
    value.runtimeAction(); value.compactSession(); value.setReasoningMode('deep')
    expect(start).not.toHaveBeenCalled(); expect(reset).not.toHaveBeenCalled(); expect(mode).not.toHaveBeenCalled()
    await value.beginSpeakerRecording(0, '第一段'); await value.beginSpeakerTest()
    expect(enrollment).not.toHaveBeenCalled(); expect(speakerTest).not.toHaveBeenCalled()
    value.showApplicationSystem()
    expect(value.activeSettingsTab.value).toBe('compute')
    application.snapshot.value = { ...application.snapshot.value, startup_complete: true, state: 'ready' }
    await flushPromises()
    expect(value.workbenchModel.value.action).toBe('开始语音会话')
  })
  it('运行期组件加载中只显示启动中，不进入报错状态，也不弹出启动画面', async () => {
    const { value } = liveControls()
    allowBusinessReady(value)
    application.snapshot.value = { state: 'starting', startup_complete: true, core_available: false,
      core_phase: 'starting',
      unavailable_capabilities: [{ id: 'tts', label: 'TTS（语音合成）', state: 'STARTING', blocking: true,
        phase: '语音合成路由与播放器', error: '', retry: 'tts' }],
      components: [{ id: 'voice', name: '语音服务', state: 'starting', pid: 12 }] } as unknown as ApplicationSnapshot
    await flushPromises()
    expect(value.workbenchModel.value.action).toBe('组件启动中')
    expect(value.workbenchModel.value.disabled).toBe(true)
    expect(value.runtimeState.value).toBe('standby')
    expect(value.workbenchModel.value.title).toBe('组件启动中')
    expect(value.workbenchModel.value.description).toContain('TTS（语音合成）')
    // 运行期加载中不显示故障横幅（全屏启动画面的判定由 application-host.test.ts 覆盖）。
    const wrapper = render(ProductApp)
    await flushPromises()
    expect(wrapper.find('.application-degraded').exists()).toBe(false)
    // 已就绪后恢复正常入口。
    application.snapshot.value = { ...application.snapshot.value, state: 'ready', core_available: true, core_phase: 'ready' }
    await flushPromises()
    expect(value.workbenchModel.value.action).toBe('开始语音会话')
  })
  it('运行期核心能力失败只显示横幅与查看入口', async () => {
    const { value } = liveControls()
    allowBusinessReady(value)
    application.snapshot.value = { state: 'failed', startup_complete: true, core_available: false,
      core_phase: 'failed',
      unavailable_capabilities: [{ id: 'tts', label: 'TTS（语音合成）', state: 'ERROR', blocking: true,
        phase: '语音合成路由与播放器', error: '模型文件缺失', retry: 'tts' }],
      components: [{ id: 'voice', name: '语音服务', state: 'failed', pid: 12, error: '核心能力未就绪：TTS（语音合成）' }] } as unknown as ApplicationSnapshot
    application.runtimeFailure.value = true
    await flushPromises()
    expect(value.workbenchModel.value.action).toBe('查看本地组件')
    const wrapper = render(ProductApp)
    await flushPromises()
    expect(wrapper.get('.application-degraded').text()).toContain('TTS（语音合成）')
    // 横幅入口把用户带到本地组件页，而不是只给一个无法自愈的重试按钮。
    await wrapper.get('.application-degraded button').trigger('click')
    await flushPromises()
    expect(wrapper.get('.settings-page').attributes('style') ?? '').not.toContain('display: none')
    application.runtimeFailure.value = false
  })
  it('唤醒任务按分类切换，归档与取消记录均可删除且不混入待执行列表', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() { value = useProductControls(); provideProductContext(value); return () => h(WakeTasksSettings) } })
    const tasks = [{ task_id: 'pending-1', status: 'pending', text: '待执行测试', has_reference: false }, { task_id: 'archive-1', status: 'archived', text: '归档测试', has_reference: false }, { task_id: 'cancel-1', status: 'cancelled', text: '取消测试', has_reference: false }]
    value.wakeTasks.value = tasks as never
    await flushPromises()
    expect(wrapper.findAll('.wake-task-list article')).toHaveLength(1)
    await wrapper.get('.wake-task-tabs button:last-child').trigger('click')
    expect(wrapper.findAll('.wake-task-list article')).toHaveLength(2)
    const remove = vi.spyOn(productApi, 'deleteWakeTask').mockResolvedValue({ deleted: true })
    vi.spyOn(productApi, 'wakeTasks').mockResolvedValue({ tasks: tasks.filter(task => task.task_id !== 'archive-1') } as never)
    await wrapper.get('.wake-task-list .danger-action').trigger('click'); await flushPromises()
    expect(remove).toHaveBeenCalledWith('archive-1')
    expect(wrapper.findAll('.wake-task-list article')).toHaveLength(1)
    expect(wrapper.get('.wake-task-list').text()).toContain('取消测试')
  })
  it.each([false, true])('归档删除没有成功回执或请求失败时，保留原记录并显示错误（请求失败：%s）', async failed => {
    const value = await adapter()
    const task = { task_id: 'failed-delete', status: 'archived', text: '保留归档', has_reference: false } as const
    value.wakeTasks.value = [task] as never
    const remove = vi.spyOn(productApi, 'deleteWakeTask')
    if (failed) remove.mockRejectedValue(new Error('插件存储失败'))
    else remove.mockResolvedValue({ deleted: false } as never)
    await value.removeWakeTask(task as never)
    expect(value.wakeTasks.value).toHaveLength(1)
    expect(value.notice.value).not.toContain('已删除')
    expect(value.lastError.value).toContain(failed ? '插件存储失败' : '归档删除未成功')
  })
  it('待执行任务调用取消接口并保留归档记录，不能直接走归档删除', async () => {
    const value = await adapter()
    const task = { task_id: 'cancel-pending', status: 'pending', text: '取消测试', has_reference: false } as const
    value.wakeTasks.value = [task] as never
    const cancel = vi.spyOn(productApi, 'cancelWakeTask').mockResolvedValue({ ...task, status: 'cancelled' } as never)
    const remove = vi.spyOn(productApi, 'deleteWakeTask')
    const list = vi.spyOn(productApi, 'wakeTasks').mockResolvedValue({ tasks: [{ ...task, status: 'cancelled' }] } as never)
    application.snapshot.value = { components: [{ id: 'dsh', name: '代理服务', state: 'ready' }] } as unknown as ApplicationSnapshot
    application.businessReady.value = true
    await value.removeWakeTask(task as never)
    expect(cancel).toHaveBeenCalledWith('cancel-pending')
    expect(remove).not.toHaveBeenCalled()
    expect(list).toHaveBeenCalledOnce()
    expect(value.wakeTasks.value[0]?.status).toBe('cancelled')
    expect(value.notice.value).toContain('保存在归档中')
  })
  it('本地组件不把整卡已用显存当应用占用，并区分设备草稿、待生效配置和实际 CPU（中央处理器）', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = await renderComponentSettings({ setup() { value = useProductControls(); provideProductContext(value); return () => h(ComputeSettings) } })
    value.computeStatus.value = { hardware: { system_memory: { total_bytes: 16 * 1024 ** 3, commit_limit_bytes: null }, gpu: { available: true, total_bytes: 8 * 1024 ** 3, free_bytes: 2 * 1024 ** 3 } }, models: { paraformer: { service: 'READY', device: 'cpu', requested_device: 'cpu', gpu_available: true, runtime: 'PyTorch（推理框架）', resource_status: { pid: 12, rss_bytes: 1024 ** 3, private_commit_bytes: 2 * 1024 ** 3 } } } } as never
    application.snapshot.value = { core_available: true, total_memory_rss_bytes: null, total_memory_private_commit_bytes: null, components: [{ id: 'asr', state: 'ready', pid: 12 }] } as unknown as ApplicationSnapshot
    value.settings.compute.devices.paraformer = 'cuda'
    value.computeSavedDevices.value.paraformer = 'cpu'
    await flushPromises()
    expect(wrapper.find('[data-resource="vram"]').exists()).toBe(false)
    expect(wrapper.find('[data-resource="commit"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('未提供')
    const row = await expandComponent(wrapper, 'paraformer', 'speech')
    expect(row.find('[data-metric="vram"]').exists()).toBe(false)
    expect(row.get('[data-metric="memory"]').text()).toContain('1 GB / 2 GB')
    expect(row.text()).toContain('草稿尚未保存')
    expect(row.text()).not.toContain('已保存配置下次启动生效')
    value.computeSavedDevices.value.paraformer = 'cuda'
    await flushPromises()
    expect(row.text()).not.toContain('草稿尚未保存')
    expect(row.text()).toContain('设备请求与当前运行状态不一致')
    expect(row.get('select').element.value).toBe('cuda')
    expect(row.text()).toContain('CPU（中央处理器）')
  })
  it('正式组件页的离线精修独立安装，通过系统检查后切换为原有开关', async () => {
    let inventory: desktopBridge.ResourceStatus[] = [
      { resource_id: 'paraformer-streaming', label: '流式识别模型', installation_state: 'installed', files_installed: true, runtime_ready: true, can_start: true, required: true },
      { resource_id: 'paraformer-offline', label: '离线精修模型', installation_state: 'installed', files_installed: true, runtime_ready: false, can_start: false, required: false },
    ]
    let resourceEvent: ((event: { payload: desktopBridge.ResourceJob }) => void) | undefined
    const resourcePlan = vi.fn(async (id: string) => ({ resource_id: id, title: '离线精修模型', model_bytes: 100 }))
    const download = vi.fn(async () => ({ job_id: 'offline-download' }))
    const saveEnhancement = vi.fn(async () => {})
    vi.spyOn(desktopBridge, 'desktopPort').mockReturnValue({
      integrityStatus: async () => ({ state: 'idle', current_version: '', installer_ready: false, fields: {} }),
      available: true, resourceInventory: async () => inventory,
      workspaceInfo: async () => ({ root: 'D:/测试', data_dir: 'D:/测试/data', version: '1.0', can_manage: true }),
      environmentStatus: async () => ({ jobs: [] }), resourceInstallPlan: resourcePlan, downloadResource: download,
      listen: async (name: string, handler: typeof resourceEvent) => {
        if (name === desktopBridge.RESOURCE_PROGRESS_EVENT) resourceEvent = handler
        return () => undefined
      },
    } as unknown as ReturnType<typeof desktopBridge.desktopPort>)
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() {
      value = useProductControls(); value.saveAudioEnhancement = saveEnhancement
      provideProductContext(value)
      const resourceController = useWorkspaceResources()
      return () => h(ComputeSettings, { resourceController })
    } })
    value.computeStatus.value = { models: { paraformer: { service: 'READY', device: 'cpu' } } } as never
    application.snapshot.value = { startup_complete: true, components: [{ id: 'asr', state: 'ready', pid: 12 }] } as unknown as ApplicationSnapshot
    await flushPromises()
    const card = await expandComponent(wrapper, 'paraformer', 'speech')
    expect(card.find('[aria-label="双路精修开关"]').exists()).toBe(false)
    expect((card.get('[aria-label="主流式识别快速模式开关"]').element as HTMLInputElement).checked).toBe(false)
    expect(card.get('.local-state').text()).toBe('运行中')
    const area = card.get('[data-enhancement-resource="paraformer-offline"]')
    expect(area.text()).toContain('运行依赖检查')
    await area.get('button[aria-label="离线精修模型：下载"]').trigger('click')
    await flushPromises()
    await wrapper.get('.install-plan-actions .save-button').trigger('click')
    await flushPromises()
    expect(resourcePlan).toHaveBeenCalledWith('paraformer-offline')
    expect(download).toHaveBeenCalledWith('paraformer-offline')
    expect(card.find('[data-enhancement-resource] [data-job="offline-download"]').exists()).toBe(true)
    inventory = inventory.map(item => ({ ...item, runtime_ready: true, can_start: true }))
    resourceEvent?.({ payload: { job_id: 'offline-download', resource_id: 'paraformer-offline', state: 'complete',
      phase: '组件检查通过', created_at: Date.now(), revision: 1, installed_resources: ['paraformer-offline'] } })
    await flushPromises()
    expect(card.find('[data-enhancement-resource]').exists()).toBe(false)
    expect(saveEnhancement).not.toHaveBeenCalled()
    await card.get('[aria-label="双路精修开关"]').setValue(false)
    expect(saveEnhancement).toHaveBeenCalledWith('dual_pass')
  })

  it('组件导入先由本机选择来源，再消费原生短期票据启动任务', async () => {
    const chooseSources = vi.fn(async () => ({ cancelled: false, selection_id: 'is-test-1', count: 1 }))
    const startSources = vi.fn(async () => ({ job_id: 'import-source-test' }))
    const legacyImport = vi.fn(async () => ({ job_id: 'legacy-import' }))
    vi.spyOn(desktopBridge, 'desktopPort').mockReturnValue({
      available: true,
      integrityStatus: async () => ({ state: 'idle', current_version: '', installer_ready: false, fields: {} }),
      workspaceInfo: async () => ({ root: 'D:/测试', data_dir: 'D:/测试/data', version: '1.0', can_manage: true }),
      resourceInventory: async () => [],
      resourceJobSnapshots: async () => [],
      listen: async () => () => undefined,
      chooseImportSources: chooseSources,
      startImportSources: startSources,
      importResource: legacyImport,
    } as unknown as ReturnType<typeof desktopBridge.desktopPort>)
    let resources!: ReturnType<typeof useWorkspaceResources>
    const wrapper = render({ setup() {
      resources = useWorkspaceResources()
      return () => h('div')
    } })
    await flushPromises()
    await resources.importResource('paraformer-offline')
    await flushPromises()
    expect(chooseSources).toHaveBeenCalledWith('paraformer-offline')
    expect(startSources).toHaveBeenCalledWith('is-test-1')
    expect(legacyImport).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('远程组件仍映射服务端，关于页独立读取本机版本并执行本机更新', async () => {
    application.snapshot.value = { remote_mode: true, host_id: 'server-a', management_connected: true } as ApplicationSnapshot
    const inventoryRead = vi.fn(async () => [])
    const workspaceRead = vi.fn(async () => ({ root: 'D:/客户端', data_dir: 'D:/客户端/data', version: '1.0', can_manage: true }))
    const checkLocalUpdate = vi.fn(async () => ({state:'available',current_version:'1.0',target_version:'2.0',fields:{}}))
    const downloadLocalUpdate = vi.fn(async () => ({state:'downloading',current_version:'1.0',fields:{}}))
    const downloadLocalIntegrity = vi.fn(async () => ({state:'downloading',current_version:'1.0',fields:{}}))
    const checkLocalIntegrity = vi.fn(async () => ({state:'checking',current_version:'1.0',fields:{}}))
    const localImport = vi.fn(async () => ({ job_id: 'client-local-import' }))
    const openSource = vi.fn(async () => {})
    vi.spyOn(desktopBridge, 'desktopPort').mockReturnValue({
      available: true,
      resourceInventory: inventoryRead,
      workspaceInfo: workspaceRead,
      integrityStatus: async () => ({state:'idle',current_version:'1.0',fields:{}}),
      checkAppUpdate:checkLocalUpdate, downloadAppUpdate:downloadLocalUpdate,
      downloadIntegrity:downloadLocalIntegrity, checkIntegrity:checkLocalIntegrity,
      importResource: localImport,
      openResourceSource: openSource,
      listen: async () => () => undefined,
    } as unknown as ReturnType<typeof desktopBridge.desktopPort>)
    const invoke = vi.fn(async (command: string, args?: Record<string, unknown>) => {
      if (command === 'device_config_status') return { runtime: { mode: 'remote' },
        device_config: { mode: 'remote', paired_host: { host_id: 'server-a' } }, fields: {} }
      if (command === 'device_ssh_management_request') return {
        request_id: String(args?.request_id ?? ''), target_host_id: 'server-a', session_generation: 1,
        session_kind: 'management',
        operation: (args?.operation as string) ?? '', status: 200, body: [], fields: {},
      }
      if (command === 'device_ssh_import_start') return { cancelled: true, fields: {} }
      return undefined
    })
    window.__TAURI_INTERNALS__ = {
      invoke: invoke as unknown as NonNullable<Window['__TAURI_INTERNALS__']>['invoke'],
    }
    let resources!: ReturnType<typeof useWorkspaceResources>
    const wrapper = render({ setup() {
      resources = useWorkspaceResources()
      return () => h(WorkspaceSettings,{controller:resources})
    } })
    await flushPromises()
    expect(resources.resourcesCanManage.value).toBe(true)
    expect(resources.canManage.value).toBe(true)
    expect(resources.workspace.value?.root).toBe('D:/客户端')
    expect(resources.appUpdate.value.current_version).toBe('1.0')
    expect(resources.workspaceError.value).toBe('')
    expect(wrapper.text()).toContain('当前版本 v1.0')
    expect(wrapper.get<HTMLButtonElement>('.update-action').element.disabled).toBe(false)
    expect(wrapper.get<HTMLButtonElement>('.integrity-action').element.disabled).toBe(false)
    await wrapper.get('.update-action').trigger('click'); await flushPromises()
    await wrapper.get('.update-action').trigger('click'); await flushPromises()
    await resources.downloadIntegrity(); await resources.checkIntegrity()
    expect(checkLocalUpdate).toHaveBeenCalledOnce()
    expect(downloadLocalUpdate).toHaveBeenCalledOnce()
    expect(downloadLocalIntegrity).toHaveBeenCalledOnce()
    expect(checkLocalIntegrity).toHaveBeenCalledOnce()
    await resources.openResourceSource('paraformer-offline')
    expect(openSource).not.toHaveBeenCalled()
    expect(resources.resourceError.value).toContain('远程模式暂不支持从客户端打开服务端组件来源链接')
    await resources.importResource('paraformer-offline')
    await flushPromises()
    expect(inventoryRead).not.toHaveBeenCalled()
    expect(workspaceRead).toHaveBeenCalledTimes(2)
    expect(localImport).not.toHaveBeenCalled()
    expect(invoke).toHaveBeenCalledWith('device_ssh_import_start', { resource_id: 'paraformer-offline' })
    expect(invoke.mock.calls.some(([command, args]) => command === 'device_ssh_management_request'
      && (args as Record<string, unknown>)?.operation === 'resource.inventory')).toBe(true)
    wrapper.unmount()
    Reflect.deleteProperty(window, '__TAURI_INTERNALS__')
  })

  it('远程尚未配对时组件页显示等待，连接恢复后自动读取，不访问客户端资源', async () => {
    window.__VOICE_APPLICATION__!.remote_mode = true
    application.snapshot.value = { remote_mode: true, remote_connection_state: 'unpaired', startup_complete: true,
      management_connected: false, core_phase: 'starting', components: [] } as unknown as ApplicationSnapshot
    const inventory = vi.fn(async () => [])
    const manager = vi.fn(async () => [])
    vi.spyOn(desktopBridge, 'desktopPort').mockReturnValue({ available: true, resourceInventory: inventory,
      listen: async () => () => undefined } as unknown as ReturnType<typeof desktopBridge.desktopPort>)
    const native = await import('./native-device-api')
    vi.spyOn(native.nativeDeviceApi, 'remoteManagementRequest').mockImplementation(async operation => {
      await manager()
      return { status: 200, body: (operation === 'resource.inventory' ? [{ resource_id: 'paraformer-streaming',
        label: 'Paraformer（流式识别）', installation_state: 'missing', required: true, can_start: false }] : []) as never, fields: {}, operation }
    })
    let resources!: ReturnType<typeof useWorkspaceResources>
    const wrapper = render({ setup() {
      const controls = useProductControls(); provideProductContext(controls)
      resources = useWorkspaceResources()
      return () => h(ComputeSettings, { resourceController: resources })
    } })
    await flushPromises()
    expect(wrapper.text()).toContain('等待配对服务端')
    expect(wrapper.findAll('[role="alert"]')).toHaveLength(0)
    expect(resources.resourcesCanManage.value).toBe(false)
    expect(manager).not.toHaveBeenCalled()
    application.snapshot.value = { ...application.snapshot.value!, host_id: 'server-a',
      remote_connection_state: 'connected', management_connected: true }
    await flushPromises()
    expect(resources.resourcesCanManage.value).toBe(true)
    expect(manager).toHaveBeenCalledTimes(2)
    const card = await expandComponent(wrapper, 'paraformer', 'speech')
    await flushPromises()
    expect(card.find('button[aria-label="Paraformer（流式识别）：下载"]').exists()).toBe(false)
    expect(wrapper.find('.resource-download-required').exists()).toBe(false)
    expect(wrapper.find('.resource-batch-import').exists()).toBe(false)
    expect(inventory).not.toHaveBeenCalled()
  })

  it('客户端不展示服务端的部分进程内存、加载增量和资源导入入口；本地模式仍展示', async () => {
    let controls!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() {
      controls = useProductControls(); provideProductContext(controls)
      return () => h(ComputeSettings)
    } })
    application.businessReady.value = true
    controls.computeStatus.value = { models: {
      paraformer: { service: 'READY', runtime: 'PyTorch（推理框架）', device: 'cpu',
        resource_status: { pid: 123, rss_bytes: 1024 ** 3, private_commit_bytes: 2 * 1024 ** 3 } },
      emotion: { service: 'READY', resource_footprint: { rss_bytes: 3000 } },
    } } as never
    application.snapshot.value = { remote_mode: true, management_connected: true, remote_business_ready: true,
      startup_complete: true, components: [], total_memory_rss_bytes: 4 * 1024 ** 3,
    } as unknown as ApplicationSnapshot
    const remote = await expandComponent(wrapper, 'paraformer', 'speech')
    await expandComponent(wrapper, 'emotion', 'extensions')
    await expandComponent(wrapper, 'tts-aniflive', 'tts')
    expect(remote.text()).toContain('PyTorch（推理框架）')
    expect(wrapper.findAll('[data-metric="memory"]')).toHaveLength(0)
    expect(wrapper.find('.local-memory-summary').exists()).toBe(false)
    expect(wrapper.text()).not.toMatch(/常驻内存|提交内存|显存|情绪模型加载增量/)
    expect(wrapper.find('#aniflive-model-import').exists()).toBe(false)

    application.snapshot.value = { startup_complete: true, components: [] } as unknown as ApplicationSnapshot
    await flushPromises()
    expect(remote.get('[data-metric="memory"]').text()).toContain('1 GB / 2 GB')
    expect(wrapper.find('#aniflive-model-import').exists()).toBe(true)
  })

  it('运行中的组件页把随包更新显示为必需更新操作，并复用既有下载计划', async () => {
    const inventoryRead = vi.fn(async () => [{ resource_id: 'paraformer-streaming', label: 'Paraformer（流式识别）',
      installation_state: 'installed' as const, files_installed: true, runtime_ready: true, can_start: true,
      update_available: true, installed_version: '1.0.0', version: '1.1.0' }])
    const resourcePlan = vi.fn(async (id: string) => ({ resource_id: id, title: 'Paraformer（流式识别）', model_bytes: 100 }))
    const download = vi.fn(async (id: string) => ({ job_id: `download-${id}` }))
    vi.spyOn(desktopBridge, 'desktopPort').mockReturnValue({
      integrityStatus: async () => ({ state: 'idle', current_version: '', installer_ready: false, fields: {} }),
      available: true,
      resourceInventory: inventoryRead,
      workspaceInfo: async () => ({ root: 'D:/测试', data_dir: 'D:/测试/data', version: '1.0', can_manage: true }),
      environmentStatus: async () => ({ jobs: [] }),
      resourceInstallPlan: resourcePlan,
      downloadResource: download,
      listen: async () => () => undefined,
    } as unknown as ReturnType<typeof desktopBridge.desktopPort>)
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() {
      value = useProductControls()
      provideProductContext(value)
      const resourceController = useWorkspaceResources()
      return () => h(ComputeSettings, { resourceController })
    } })
    value.computeStatus.value = { models: { paraformer: { service: 'READY', device: 'cpu', requested_device: 'cpu', gpu_available: false } } } as never
    application.snapshot.value = { startup_complete: true, components: [{ id: 'asr', state: 'ready', pid: 12 }] } as unknown as ApplicationSnapshot
    await flushPromises()
    const card = await expandComponent(wrapper, 'paraformer', 'speech')
    await flushPromises()
    expect(card.get('.local-state').text()).toBe('需更新')
    expect(card.get('button[aria-label="Paraformer（流式识别）：更新"]').text()).toBe('更新')
    expect(card.get('button[aria-label="Paraformer（流式识别）：导入"]').text()).toBe('导入')
    expect(card.get('button[aria-label="Paraformer（流式识别）：跳转"]').text()).toBe('跳转')
    expect(card.find('.local-component-action').exists()).toBe(true)
    expect(card.find('[aria-label="双路精修开关"]').exists()).toBe(false)
    expect(card.find('[data-enhancement-resource="paraformer-offline"]').exists()).toBe(true)
    await card.get('button[aria-label="Paraformer（流式识别）：更新"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('#install-plan-title').text()).toContain('准备更新 Paraformer')
    await wrapper.get('.install-plan-actions .save-button').trigger('click')
    await flushPromises()
    expect(resourcePlan).toHaveBeenCalledWith('paraformer-streaming')
    expect(download).toHaveBeenCalledWith('paraformer-streaming')
  })
  it('显存摘要使用去重进程计量，未知指标不显示，缺失后端不能选择显卡，刷新重新检测环境', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = await renderComponentSettings({ setup() { value = useProductControls(); provideProductContext(value); return () => h(ComputeSettings) } })
    value.computeStatus.value = { hardware: { system_memory: {}, gpu: { total_bytes: 8 * 1024 ** 3 } }, models: {
      paraformer: { service: 'READY', device: 'cuda', requested_device: 'cuda', gpu_available: true, runtime: 'PyTorch（推理框架）', resource_status: { gpu_dedicated_bytes: 512 * 1024 ** 2 } },
      campplus: { service: 'READY', device: 'cpu', requested_device: 'cpu', gpu_available: false, gpu_unavailable_reason: '显卡运行库缺失' },
    } } as never
    application.snapshot.value = { total_gpu_dedicated_bytes: 768 * 1024 ** 2, components: [
      { id: 'setup', name: '环境与配置检查', state: 'ready', memory_rss_bytes: null, memory_private_commit_bytes: null },
    ] } as unknown as ApplicationSnapshot
    await flushPromises()
    expect(wrapper.get('[data-resource="vram"]').text()).toBe('显存768 MB/ 8 GB')
    const paraformer = await expandComponent(wrapper, 'paraformer', 'speech')
    expect(paraformer.get('[data-metric="memory"]').text()).toBe('显存512 MB')
    expect(wrapper.find('[data-component="setup"]').exists()).toBe(false)
    const system = wrapper.get('[data-component="voice-system"]')
    expect(system.find('[data-metric="memory"]').exists()).toBe(false)
    await system.get('.local-component-action').trigger('click')
    expect(system.text()).toContain('环境与配置检查已通过')
    const row = await expandComponent(wrapper, 'campplus', 'extensions')
    expect(row.findAll('option').map(option => option.attributes('value'))).toEqual(['auto', 'cpu'])
    expect(row.text()).toContain('显卡运行库缺失')
    value.settings.compute.devices.campplus = 'cuda'
    await flushPromises()
    expect(row.get('option[value="cuda"]').attributes('disabled')).toBeDefined()
    expect(row.get('.save-button').attributes('disabled')).toBeDefined()
    const probe = vi.spyOn(productApi, 'computeStatus').mockResolvedValue({} as never)
    application.businessReady.value = true
    await wrapper.get('.local-refresh').trigger('click'); await flushPromises()
    expect(probe).toHaveBeenCalledWith(true)
  })
  it('系统组件合并，同次进程明细覆盖旧模型采样，共享模型不重复展示内存', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = await renderComponentSettings({ setup() { value = useProductControls(); provideProductContext(value); return () => h(ComputeSettings) } })
    const mb = 1024 ** 2
    value.computeStatus.value = { hardware: { system_memory: {}, gpu: {} }, models: Object.fromEntries(
      ['paraformer', 'emotion', 'voice_vad', 'kws', 'smart_turn', 'campplus'].map(id => [id, {
        service: 'READY', device: 'cpu', requested_device: 'cpu', gpu_available: false,
        resource_status: { rss_bytes: 999 * mb, private_commit_bytes: 9999 * mb },
      }])) } as never
    const processes = [ ['asr', 100], ['analysis', 200], ['voice', 300], ['speaker', 80], ['dsh', 40], ['desktop', 60], ['host', 50], ['voice', 30] ] as const
    application.snapshot.value = {
      total_memory_rss_bytes: 860 * mb, total_memory_private_commit_bytes: 8600 * mb,
      resource_processes: processes.map(([component_id, size], index) => ({ component_id, pid: index + 1, created_at: 10,
        memory_rss_bytes: size * mb, memory_private_commit_bytes: size * 10 * mb, gpu_dedicated_bytes: 0 })),
      components: ['asr', 'analysis', 'voice', 'speaker', 'dsh', 'desktop', 'host', 'web', 'setup'].map(id => ({ id, name: id, state: 'ready', phase: '已就绪' })),
    } as unknown as ApplicationSnapshot
    await flushPromises()
    expect(wrapper.find('.voice-environment').exists()).toBe(false)
    expect(wrapper.findAll('.local-component-card[data-component]')).toHaveLength(14)
    expect(wrapper.find('[data-component="tts-aniflive"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-component="voxcpm"]')).toHaveLength(0)
    expect(wrapper.findAll('[data-component="minimax"]')).toHaveLength(1)
    expect(wrapper.find('[data-component="local-tts"]').exists()).toBe(false)
    expect(wrapper.find('[data-component="hotwords"]').exists()).toBe(true)
    expect(wrapper.find('[data-component="punctuation"]').exists()).toBe(true)
    await expandComponent(wrapper, 'paraformer', 'speech')
    await expandComponent(wrapper, 'emotion', 'extensions')
    await expandComponent(wrapper, 'campplus', 'extensions')
    await expandComponent(wrapper, 'dsh', 'inference')
    await expandComponent(wrapper, 'voice-system', 'voice-server')
    expect(wrapper.findAll('.local-component-card [data-metric="memory"]')).toHaveLength(4)
    expect(wrapper.get('[data-component="paraformer"] [data-metric="memory"]').text()).toContain('100 MB / 1000 MB')
    expect(wrapper.find('[data-component="emotion"] [data-metric="memory"]').exists()).toBe(false)
    expect(wrapper.find('[data-component="analysis-runtime"]').exists()).toBe(false)
    expect(wrapper.get('[data-component="voice-system"] [data-metric="memory"]').text()).toBe('常驻内存／提交内存640 MB / 6.25 GB')
    for (const id of ['voice_vad', 'kws', 'smart_turn']) expect(wrapper.find(`[data-component="${id}"] [data-metric="memory"]`).exists()).toBe(false)
    for (const id of ['voice', 'host', 'desktop', 'web', 'setup']) expect(wrapper.find(`[data-component="${id}"]`).exists()).toBe(false)
    // 模型采样补齐进程身份后，共享开销从语音服务转回模型，页面不再重复计算。
    const emotion = (value.computeStatus.value as ProductComputeStatus).models.emotion!
    emotion.resource_status!.pid = 2
    emotion.resource_status!.created_at = 10
    await flushPromises()
    expect(wrapper.get('[data-component="emotion"] [data-metric="memory"]').text()).toBe('常驻内存／提交内存200 MB / 1.95 GB')
    expect(wrapper.get('[data-component="voice-system"] [data-metric="memory"]').text()).toBe('常驻内存／提交内存440 MB / 4.3 GB')
    application.snapshot.value!.resource_processes![0]!.memory_private_commit_bytes = null
    await flushPromises()
    expect(wrapper.get('[data-component="paraformer"] [data-metric="memory"]').text()).toBe('常驻内存100 MB')
  })
  it.each(['failed', 'blocked', 'stopped'] as const)('所属进程为 %s（不可用）时，旧模型就绪采样不能继续显示运行中', async state => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = await renderComponentSettings({ setup() { value = useProductControls(); provideProductContext(value); return () => h(ComputeSettings) } })
    value.computeStatus.value = { models: { campplus: { service: 'READY', device: 'cpu', requested_device: 'cpu', runtime: 'ONNX Runtime（推理运行时）', gpu_available: false } } } as never
    application.snapshot.value = { core_available: true, components: [{ id: 'speaker', state, retry_allowed: state !== 'stopped', error: '' }] } as unknown as ApplicationSnapshot
    await flushPromises()
    const row = await expandComponent(wrapper, 'campplus', 'extensions')
    expect(row.get('.local-component-identity .local-state').text()).toBe('不可用')
    expect(row.classes()).toContain('failed')
    expect(row.get('.local-error').text()).not.toBe('')
    expect(row.text()).not.toContain('运行中')
    if (state !== 'stopped') {
      const detailRow = await expandComponent(wrapper, 'campplus', 'extensions')
      await detailRow.get('.retry-action').trigger('click')
      expect(application.retry).toHaveBeenCalledWith('speaker')
    }
  })
  it('模型就绪采样与组件故障冲突时显示宿主原因，恢复期间和完成后同步更新文案与按钮', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = await renderComponentSettings({ setup() { value = useProductControls(); provideProductContext(value); return () => h(ComputeSettings) } })
    value.computeStatus.value = { models: { campplus: { service: 'READY', device: 'cpu', requested_device: 'cpu', gpu_available: false } } } as never
    application.snapshot.value = { core_available: true, components: [{ id: 'speaker', state: 'failed', retry_allowed: true, error: '声纹连接已断开' }] } as unknown as ApplicationSnapshot
    await flushPromises()
    const row = await expandComponent(wrapper, 'campplus', 'extensions')
    expect(row.get('.local-error').text()).toBe('声纹连接已断开')
    application.snapshot.value!.components[0]!.state = 'starting'
    await flushPromises()
    expect(row.get('.local-state').text()).toBe('启动中')
    expect(row.get('.local-component-action').attributes('disabled')).toBeUndefined()
    expect(row.find('.retry-action').exists()).toBe(false)
    application.snapshot.value!.components[0]!.state = 'ready'
    await flushPromises()
    expect(row.get('.local-state').text()).toBe('运行中')
    expect(row.classes()).toContain('ready')
    expect(row.find('.retry-action').exists()).toBe(false)
    expect(row.find('.local-error').exists()).toBe(false)
  })
  it('Voice（语音服务）进程仍运行但核心能力未就绪时，VAD（语音活动检测）/KWS（关键词唤醒）按自身状态呈现', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = await renderComponentSettings({ setup() { value = useProductControls(); provideProductContext(value); return () => h(ComputeSettings) } })
    const modelStatuses = {
      voice_vad: { service: 'READY', device: 'cpu', runtime: 'PyTorch（推理框架）' },
      kws: { service: 'READY', device: 'cpu', runtime: 'Sherpa-ONNX（唤醒引擎）' },
    }
    value.computeStatus.value = { models: modelStatuses } as never
    application.snapshot.value = { startup_complete: true, voice_api_ready: true, components: [
      { id: 'voice', name: '语音服务', state: 'failed', pid: 4321, retry_allowed: true,
        error: '核心能力未就绪：LLM（大语言模型）、TTS（语音合成）', external: false },
    ] } as unknown as ApplicationSnapshot
    await flushPromises()

    for (const id of ['voice_vad', 'kws']) {
      const row = wrapper.get(`[data-component="${id}"]`)
      expect(row.classes()).toContain('ready')
      expect(row.get('.local-state').text()).toBe('运行中')
      expect(row.find('.retry-action').exists()).toBe(false)
    }

    value.computeStatus.value = { models: {
      ...modelStatuses,
      kws: { service: 'DISABLED', device: null },
    } } as never
    await flushPromises()
    const kws = await expandComponent(wrapper, 'kws', 'extensions')
    expect(kws.classes()).toContain('disabled')
    expect(kws.get('.local-state').text()).toBe('已停用')
    expect(kws.find('.retry-action').exists()).toBe(false)
  })
  it.each(['RUNNING', 'STREAMING', 'CONNECTED'])('将 %s（正常工作状态）的 KWS（关键词唤醒）呈现为可用', async (service) => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = await renderComponentSettings({ setup() { value = useProductControls(); provideProductContext(value); return () => h(ComputeSettings) } })
    value.computeStatus.value = { models: { kws: { service, device: 'cpu' } } } as never
    application.snapshot.value = { startup_complete: false, components: [
      { id: 'voice', name: '语音服务', state: 'ready', pid: 4321, retry_allowed: false },
    ] } as unknown as ApplicationSnapshot
    await flushPromises()
    const kws = await expandComponent(wrapper, 'kws', 'extensions')
    expect(kws.classes()).toContain('ready')
    expect(kws.get('.local-state').text()).toBe('运行中')
    expect(kws.find('.local-error').exists()).toBe(false)
    expect(kws.find('.retry-action').exists()).toBe(false)
    application.snapshot.value!.startup_complete = true
    await flushPromises()
    expect(kws.classes()).toContain('ready')
    expect(kws.get('.local-state').text()).toBe('运行中')
  })
  it('Voice（语音服务）模型自身错误仍可重试，宿主确认所属进程退出时拒绝沿用 READY（就绪）快照', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = await renderComponentSettings({ setup() { value = useProductControls(); provideProductContext(value); return () => h(ComputeSettings) } })
    value.computeStatus.value = { models: {
      voice_vad: { service: 'READY', device: 'cpu' },
      kws: { service: 'ERROR', load_error: 'KWS（关键词唤醒）模型加载失败' },
    } } as never
    application.snapshot.value = { startup_complete: true, voice_api_ready: true, components: [
      { id: 'voice', name: '语音服务', state: 'failed', pid: 4321, retry_allowed: true,
        error: '核心能力未就绪：LLM（大语言模型）、TTS（语音合成）', external: false },
    ] } as unknown as ApplicationSnapshot
    await flushPromises()

    const kws = await expandComponent(wrapper, 'kws', 'extensions')
    expect(kws.classes()).toContain('failed')
    expect(kws.get('.local-state').text()).toBe('运行异常')
    expect(kws.get('.local-error').text()).toBe('KWS（关键词唤醒）模型加载失败')
    await kws.get('.retry-action').trigger('click')
    expect(application.retry).toHaveBeenCalledWith('voice')

    application.snapshot.value!.components[0]!.state = 'stopped'
    application.snapshot.value!.components[0]!.pid = null
    await flushPromises()
    for (const id of ['voice_vad', 'kws']) {
      const row = await expandComponent(wrapper, id, 'extensions')
      expect(row.classes()).toContain('failed')
      expect(row.get('.local-state').text()).toBe('不可用')
      expect(row.get('.local-error').text()).not.toBe('')
      expect(row.text()).not.toContain('运行中')
    }
  })
  it('外部 Voice（语音服务）组件即使没有 pid（进程编号）也不因缺少 pid 被误判为退出', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = await renderComponentSettings({ setup() { value = useProductControls(); provideProductContext(value); return () => h(ComputeSettings) } })
    value.computeStatus.value = { models: { kws: { service: 'READY', device: 'cpu' } } } as never
    application.snapshot.value = { startup_complete: true, components: [
      { id: 'voice', name: '语音服务', state: 'external', pid: null, external: true },
    ] } as unknown as ApplicationSnapshot
    await flushPromises()
    const kws = wrapper.get('[data-component="kws"]')
    expect(kws.classes()).toContain('ready')
    expect(kws.get('.local-state').text()).toBe('运行中')
  })
  it('模型运行故障单独显示原因，加载回退诊断不覆盖运行异常', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = await renderComponentSettings({ setup() { value = useProductControls(); provideProductContext(value); return () => h(ComputeSettings) } })
    value.computeStatus.value = { models: { campplus: { service: 'ERROR', device: 'cpu', requested_device: 'cpu', gpu_available: false, runtime_error: '声纹推理请求超时（2500 毫秒）', load_error: 'CUDA（图形处理器）加载失败，已回退' } } } as never
    application.snapshot.value = { core_available: true, components: [{ id: 'speaker', state: 'ready' }] } as unknown as ApplicationSnapshot
    await flushPromises()
    const row = await expandComponent(wrapper, 'campplus', 'extensions')
    expect(row.get('.local-state').text()).toBe('运行异常')
    expect(row.get('.local-error').text()).toBe('声纹推理请求超时（2500 毫秒）')
    expect(row.text()).not.toContain('运行中')
    application.snapshot.value!.components[0]!.state = 'failed'
    await flushPromises()
    expect(row.get('.local-state').text()).toBe('不可用')
    expect(row.get('.local-error').text()).toBe('声纹推理请求超时（2500 毫秒）')
  })
  it.each(['waiting', 'starting'])('启动阶段的 %s（加载过程）覆盖临时模型错误，所有组件采用正常加载样式', async state => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = await renderComponentSettings({ setup() { value = useProductControls(); provideProductContext(value); return () => h(ComputeSettings) } })
    value.computeStatus.value = { models: Object.fromEntries(
      ['paraformer', 'emotion', 'voice_vad', 'kws', 'smart_turn', 'campplus'].map((id, index) => [id, {
        service: ['ERROR', 'UNAVAILABLE', 'DISABLED', 'UNKNOWN'][index % 4], load_error: '组件尚未就绪', runtime_error: '旧采样错误',
      }])) } as never
    application.snapshot.value = { state: 'starting', startup_complete: false, components: [
      ...['asr', 'analysis', 'voice', 'speaker', 'dsh'].map(id => ({ id, name: id, state, phase: '正在加载组件', error: '旧错误' })),
      { id: 'host', name: '应用宿主', state: 'ready' },
    ] } as unknown as ApplicationSnapshot
    await flushPromises()
    expect(wrapper.find('.voice-environment').exists()).toBe(false)
    expect(wrapper.findAll('.local-component-card[data-component]')).toHaveLength(14)
    expect(wrapper.find('[data-component="analysis-runtime"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-component="voxcpm"]')).toHaveLength(0)
    expect(wrapper.findAll('[data-component="minimax"]')).toHaveLength(1)
    expect(wrapper.find('[data-component="local-tts"]').exists()).toBe(false)
    expect(wrapper.get('.local-overview .local-state').text()).toBe('组件启动中')
    // 模型启动状态与独立原生环境管理卡片的接口错误分别核对。
    expect(wrapper.find('.local-component-list .local-error').exists()).toBe(false)
    expect(wrapper.find('.retry-action').exists()).toBe(false)
    expect(wrapper.get('[data-component="minimax"] .local-component-action').attributes('disabled')).toBeUndefined()
    expect(wrapper.get('[data-component="minimax"] .local-component-action').text()).toBe('详情')
    expect(wrapper.get('[data-component="tts-aniflive"]').classes()).toContain('disabled')
    for (const row of wrapper.findAll('.local-component-card[data-component]').filter(row => !['voxcpm', 'minimax', 'tts-aniflive'].includes(row.attributes('data-component') ?? ''))) {
      expect(row.classes()).toContain('loading')
      expect(row.get('.local-state').text()).toBe('启动中')
      expect(row.get('.local-component-action').text()).toBe('详情')
      expect(row.get('.local-component-action').attributes('disabled')).toBeUndefined()
      expect(row.get('.local-state').text()).toBe('启动中')
    }
  })
  it.each(['campplus', 'dsh', 'voice-system'])('%s（本地组件）点击重试立即进入加载状态，后台接管后持续加载并保留真正失败结果', async id => {
    const owner = id === 'campplus' ? 'speaker' : id === 'voice-system' ? 'voice' : 'dsh'
    let value!: ReturnType<typeof useProductControls>
    const wrapper = await renderComponentSettings({ setup() { value = useProductControls(); provideProductContext(value); return () => h(ComputeSettings) } })
    value.computeStatus.value = { models: { campplus: { service: 'READY', device: 'cpu' } } } as never
    application.snapshot.value = { startup_complete: true, components: [
      { id: owner, name: owner, state: 'failed', phase: '旧启动失败', retry_allowed: true, error: '旧错误' },
    ] } as unknown as ApplicationSnapshot
    await flushPromises()
    const category = id === 'campplus' ? 'extensions' : id === 'voice-system' ? 'voice-server' : 'inference'
    const row = await expandComponent(wrapper, id, category)
    const requested = deferred<void>()
    application.retry.mockReturnValueOnce(requested.promise)
    await row.get('.retry-action').trigger('click')
    expect(application.retry).toHaveBeenCalledWith(owner)
    expect(row.classes()).toContain('loading')
    expect(row.classes()).not.toContain('failed')
    expect(row.get('.local-state').text()).toBe('启动中')
    expect(row.get('.local-component-phase').text()).toBe('正在重新启动组件')
    expect(row.find('.local-error').exists()).toBe(false)
    expect(row.find('.retry-action').exists()).toBe(false)
    expect(row.get('.local-component-action').attributes('disabled')).toBeUndefined()
    application.snapshot.value!.components[0]!.retrying = true
    application.snapshot.value!.components[0]!.phase = '等待恢复操作'
    requested.resolve(); await flushPromises()
    expect(row.classes()).toContain('loading')
    expect(row.get('.local-state').text()).toBe('启动中')
    expect(row.find('.local-error').exists()).toBe(false)
    application.snapshot.value!.components[0]!.retrying = false
    application.snapshot.value!.components[0]!.error = '本次启动失败'
    await flushPromises()
    expect(row.classes()).toContain('failed')
    expect(row.get('.local-error').text()).toContain('本次启动失败')
    expect(row.get('.retry-action').text()).toBe('重试组件')
  })
  it('所属进程已就绪但完整启动尚未结束时，旧的未就绪采样不能显示错误；启动完成后立即更新状态', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = await renderComponentSettings({ setup() { value = useProductControls(); provideProductContext(value); return () => h(ComputeSettings) } })
    allowBusinessReady(value)
    value.computeStatus.value = { models: {
      paraformer: { service: 'ERROR', load_error: '旧未就绪错误' },
      emotion: { service: 'UNAVAILABLE', load_error: '尚未连接' },
      campplus: { service: 'DISABLED' },
    } } as never
    application.snapshot.value = { startup_complete: false, components: [
      { id: 'asr', state: 'ready', phase: '健康检查通过' },
      { id: 'analysis', state: 'failed', error: '分析模型缺失' },
      { id: 'speaker', state: 'disabled' },
    ] } as unknown as ApplicationSnapshot
    await flushPromises()
    const paraformer = await expandComponent(wrapper, 'paraformer', 'speech')
    const emotion = await expandComponent(wrapper, 'emotion', 'extensions')
    const campplus = await expandComponent(wrapper, 'campplus', 'extensions')
    expect(paraformer.get('.local-state').text()).toBe('启动中')
    expect(paraformer.find('.local-error').exists()).toBe(false)
    expect(emotion.get('.local-error').text()).toBe('分析模型缺失')
    expect(campplus.get('.local-state').text()).toBe('已停用')
    application.snapshot.value!.startup_complete = true
    await flushPromises()
    expect(vi.mocked(productApi.computeStatus)).toHaveBeenCalled()
    expect(paraformer.get('.local-state').text()).toBe('运行中')
    expect(paraformer.find('.local-error').exists()).toBe(false)
  })
  it('完整启动结束立即重新采样，启动前的迟到错误响应不能覆盖新的就绪结果', async () => {
    const { value } = liveControls()
    allowBusinessReady(value)
    application.snapshot.value = { startup_complete: false, components: [{ id: 'asr', state: 'ready', pid: 12 }] } as unknown as ApplicationSnapshot
    await flushPromises()
    const pending = deferred<Awaited<ReturnType<typeof productApi.computeStatus>>>()
    const probe = vi.mocked(productApi.computeStatus)
    probe.mockReturnValueOnce(pending.promise).mockResolvedValue({ models: { paraformer: { service: 'READY', device: 'cpu' } } } as never)
    const stale = value.refreshComputeStatus()
    application.snapshot.value = { ...application.snapshot.value!, startup_complete: true }
    await flushPromises()
    expect(value.computeStatus.value?.models.paraformer?.service).toBe('READY')
    pending.resolve({ models: { paraformer: { service: 'ERROR', load_error: '启动时尚未就绪' } } } as never)
    await stale; await flushPromises()
    expect(value.computeStatus.value?.models.paraformer?.service).toBe('READY')
    const count = probe.mock.calls.length
    application.snapshot.value!.components[0]!.phase = '采样说明更新'
    await flushPromises()
    expect(probe).toHaveBeenCalledTimes(count)
  })
  it('实际播放在输入结束判定期间驱动语音主体，完成、打断和错误仍及时更新', async () => {
    const { value } = liveControls()
    allowBusinessReady(value)
    application.snapshot.value = { core_available: true, components: [] } as unknown as ApplicationSnapshot
    value.voice.listening.value = true
    value.voice.state.value = 'FINALIZING'
    value.voice.playbackQueue.value = [{ speech_id: 'actual-output', conversation_id: 'actual-session', state: 'playing', text: '真实播报' }] as never
    value.voice.audioLevels.value = [0.1, 0.2, 0.3, 0.2, 0.1]
    expect(value.workbenchModel.value.state).toBe('speaking')
    expect(value.workbenchModel.value.audioLevels).toEqual([0.1, 0.2, 0.3, 0.2, 0.1])
    value.voice.state.value = 'INTERRUPTING'
    expect(value.workbenchModel.value.state).toBe('listening')
    value.voice.state.value = 'ERROR'
    expect(value.workbenchModel.value.state).toBe('error')
    value.voice.state.value = 'FINALIZING'
    value.voice.playbackQueue.value = []
    expect(value.workbenchModel.value.state).toBe('listening')
    expect(value.workbenchModel.value.audioLevels).toEqual([0, 0, 0, 0, 0])
  })
  it('用户识别条目不显示播报交付字段，助手消息保留真实已听内容', () => {
    const { value } = liveControls()
    value.voice.connection.value = 'connected'
    value.voice.conversationEntries.value = [
      { seq: 1, kind: 'user_turn', conversation_id: 'actual-session', turn_id: 'turn-1', text: '用户原话', at: '2026-10-06T12:00:00Z', status: 'completed', delivery: { status: 'pending' } },
      { seq: 2, kind: 'assistant_speech', conversation_id: 'actual-session', turn_id: 'turn-1', speech_id: 'speech-1', text: '助手回复', at: '2026-10-06T12:00:01Z', status: 'completed', delivery: { status: 'interrupted', heard_text: '助手' } },
    ] as never
    expect(value.workbenchModel.value.conversation[0]?.delivered).toBe('')
    expect(value.workbenchModel.value.conversation[1]?.delivered).toContain('助手')
  })
  it('三种手动任务只提交说明和排期，失败保留创建草稿', async () => {
    const { value } = liveAdapter()
    allowBusinessReady(value)
    const create = vi.spyOn(productApi, 'createWakeTask').mockResolvedValue({} as never)
    for (const kind of ['at', 'daily', 'weekly'] as const) {
      value.addWakeTask()
      expect(Date.parse(value.wakeTaskCreateDraft.when)).toBeGreaterThan(Date.now())
      value.wakeTaskCreateDraft.ruleKind = kind
      value.wakeTaskCreateDraft.time = '09:15'
      value.wakeTaskCreateDraft.text = ' 手动检查 '
      value.wakeTaskCreateDraft.weekdays = '1,3'
      await value.createWakeTask()
      const submitted = create.mock.calls.at(-1)![0]
      expect(Object.keys(submitted).sort()).toEqual([kind, 'text'].sort())
      expect(submitted.text).toBe('手动检查')
      if (kind === 'daily') expect(submitted.daily?.time).toBe('09:15:00')
      if (kind === 'weekly') expect(submitted.weekly?.time).toBe('09:15:00')
      if (kind === 'weekly') expect(submitted.weekly?.weekdays).toEqual([1, 3])
      expect(value.addingWakeTask.value).toBe(false)
    }
    create.mockRejectedValueOnce(new Error('创建失败'))
    value.addWakeTask(); value.wakeTaskCreateDraft.text = '保留草稿'
    await value.createWakeTask()
    expect(value.addingWakeTask.value).toBe(true)
    expect(value.wakeTaskCreateDraft.text).toBe('保留草稿')
    expect(value.lastError.value).toBe('创建失败')
  })
  it('间隔任务创建和修改传递固定秒数、循环状态及总触发次数', async () => {
    const { value } = liveAdapter()
    allowBusinessReady(value)
    const create = vi.spyOn(productApi, 'createWakeTask').mockResolvedValue({} as never)
    value.addWakeTask()
    Object.assign(value.wakeTaskCreateDraft, {
      ruleKind: 'every', text: '有限检查', intervalHours: '1', intervalMinutes: '15',
      loop: false, triggerCount: '3',
    })
    await value.createWakeTask()
    expect(create).toHaveBeenCalledWith({ text: '有限检查', every_seconds: 4500, loop: false, trigger_count: 3 })

    const update = vi.spyOn(productApi, 'updateWakeTask').mockResolvedValue({} as never)
    value.editWakeTask({ task_id: 'finite-task', target: 'shadow_agent', status: 'pending',
      when: '2026-10-12T18:00:00+08:00', text: '有限检查', repeat: '4500s',
      rule_kind: 'every', loop: false, trigger_count: 3, occurrence: 2 } as never)
    value.wakeTaskDraft.intervalHours = '0'
    value.wakeTaskDraft.intervalMinutes = '30'
    await value.saveWakeTask()
    expect(update).toHaveBeenCalledWith('finite-task', expect.objectContaining({
      change: { every_seconds: 1800 }, loop: false, trigger_count: 3,
    }))
    expect(update.mock.calls[0]?.[1]).not.toHaveProperty('reference')
  })
  it('手动间隔表单在间隔或有限次数无效时禁用保存', async () => {
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() { value = useProductControls(); provideProductContext(value); return () => h(WakeTasksSettings) } })
    allowBusinessReady(value)
    value.addWakeTask()
    expect(value.wakeTaskCreateDraft.intervalHours).toBe('1')
    expect(value.wakeTaskCreateDraft.intervalMinutes).toBe('0')
    expect(value.wakeTaskCreateDraft.loop).toBe(true)
    expect(value.wakeTaskCreateDraft.triggerCount).toBe('1')
    Object.assign(value.wakeTaskCreateDraft, { ruleKind: 'every', text: '检查', loop: false, triggerCount: '0' })
    await flushPromises()
    const save = wrapper.get('.wake-task-create .compact-save')
    expect(save.attributes('disabled')).toBeDefined()
    value.wakeTaskCreateDraft.intervalHours = '24'
    value.wakeTaskCreateDraft.intervalMinutes = '0'
    value.wakeTaskCreateDraft.triggerCount = '1'
    await flushPromises()
    expect(save.attributes('disabled')).toBeUndefined()
  })
  it('三段服务端录音完成后立即允许保存，失败保留片段并可重试，成功显示已注册模板', async () => {
    vi.spyOn(productApi, 'startSpeakerEnrollment').mockResolvedValue({
      enrollment_id: 'complete-session', required_segments: 3,
      prompts: [{ text: '第一句' }, { text: '第二句' }, { text: '第三句' }],
    })
    const capture = vi.spyOn(productApi, 'captureSpeakerEnrollmentSegment')
    const commit = vi.spyOn(productApi, 'commitSpeakerEnrollment')
      .mockRejectedValueOnce(new Error('保存暂时失败'))
      .mockResolvedValue({ enrollment: { min_similarity: 0.8 } })
    let value!: ReturnType<typeof useProductControls>
    const wrapper = render({ setup() { value = useProductControls(); provideProductContext(value); return () => h(SpeakerSettings) } })
    allowBusinessReady(value)
    await flushPromises()
    await button(wrapper, '开始录制').trigger('click')
    expect(wrapper.find('input[aria-label="自定义模板标签"]').exists()).toBe(false)
    const save = button(wrapper, '保存声纹')
    for (let index = 0; index < 3; index += 1) {
      const response = deferred<Record<string, unknown>>()
      capture.mockReturnValueOnce(response.promise)
      const row = wrapper.get(`[data-segment="${index}"]`)
      await row.get('button').trigger('click')
      await flushPromises()
      expect(save.attributes('disabled')).toBeDefined()
      response.resolve({ quality: { speech_ms: 6000 } })
      await flushPromises()
      expect(row.get('.speaker-segment-state').text()).toBe('已完成')
      expect(capture).toHaveBeenLastCalledWith('complete-session', expect.objectContaining({ index, label: `第 ${index + 1} 段` }), expect.any(AbortSignal))
    }
    expect(value.speakerEnrollmentComplete.value).toBe(true)
    expect(save.attributes('disabled')).toBeUndefined()
    await save.trigger('click'); await flushPromises()
    expect(commit).toHaveBeenCalledWith('complete-session')
    expect(value.speakerEnrollment.value?.segments).toEqual([0, 1, 2])
    expect(value.lastError.value).toBe('保存暂时失败')
    expect(save.attributes('disabled')).toBeUndefined()
    const templates = [0, 1, 2].map(index => ({ template_id: `template-${index}`, label: `第 ${index + 1} 段`, include_in_centroid: true }))
    vi.mocked(productApi.speakerProfile).mockResolvedValue({ available: true, templates })
    vi.mocked(productApi.speakerStatus).mockResolvedValue({ registered: true, service: 'READY', worker_connected: true })
    await save.trigger('click'); await flushPromises()
    expect(commit).toHaveBeenCalledTimes(2)
    expect(value.speakerEnrollment.value).toBeNull()
    expect(wrapper.findAll('.speaker-template-row')).toHaveLength(3)
    expect(value.notice.value).toContain('声纹资料已更新')
  })
  it('服务器提前停止只在五秒后提交，收起保留完成进度并拒绝迟到响应', async () => {
    vi.spyOn(productApi, 'startSpeakerEnrollment').mockResolvedValue({ enrollment_id: 'stop-session' })
    const response = deferred<Record<string, unknown>>()
    vi.spyOn(productApi, 'captureSpeakerEnrollmentSegment').mockReturnValue(response.promise)
    const { value } = liveControls()
    allowBusinessReady(value)
    const request = value.beginSpeakerRecording(0, '第一段')
    await flushPromises()
    await value.stopSpeakerRecording()
    expect(productApi.stopSpeakerCapture).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(5000)
    await value.stopSpeakerRecording()
    expect(productApi.stopSpeakerCapture).toHaveBeenCalledWith('stop-session', expect.any(String), false)
    value.speakerEnrollment.value!.segments.push(1)
    value.cancelActiveSpeakerCapture()
    response.resolve({ quality: { speech_ms: 5000 } }); await request
    expect(value.speakerEnrollment.value!.segments).toEqual([1])
    expect(value.speakerRecordingSegment.value).toBeNull()
    expect(value.speakerEnrollmentComplete.value).toBe(false)
  })
  it('将固定间隔任务改为单次时清除间隔，每周任务保存所选星期与原有秒数', async () => {
    const { value } = liveAdapter()
    allowBusinessReady(value)
    const update = vi.spyOn(productApi, 'updateWakeTask').mockResolvedValue({} as never)
    value.editWakeTask({ task_id: 'task-existing', target: 'voice_llm', status: 'pending', when: '2026-10-12T18:00:00+08:00', text: '原有任务', repeat: '1d', rule_kind: 'every' } as never)
    value.wakeTaskDraft.ruleKind = 'at'
    await value.saveWakeTask()
    expect(update).toHaveBeenLastCalledWith('task-existing', expect.objectContaining({ repeat: '' }))
    value.editWakeTask({ task_id: 'task-weekly', target: 'voice_llm', status: 'pending', when: '2026-10-12T18:00:00+08:00', text: '每周检查', repeat: null, rule_kind: 'weekly', rule: { time: '18:00:30', weekdays: [1, 3], timeZone: 'Asia/Hong_Kong' } } as never)
    await value.saveWakeTask()
    expect(update).toHaveBeenLastCalledWith('task-weekly', expect.objectContaining({ change: { weekly: { time: '18:00:30', time_zone: 'Asia/Hong_Kong', weekdays: [1, 3] } } }))
  })

  it('桌面控制台取得登录地址后由原生 open_console（打开控制台）处理', async () => {
    const launch = deferred<{ url: string }>()
    const openConsole = vi.fn().mockResolvedValue(undefined)
    vi.spyOn(desktopBridge, 'desktopPort').mockReturnValue({
      available: true,
      focus: vi.fn(), exportLogs: vi.fn(), openConsole, openMinimaxVoiceLibrary: vi.fn(), exit: vi.fn() })
    const openTab = vi.spyOn(window, 'open').mockReturnValue(null)
    vi.spyOn(productApi, 'launchDsh').mockReturnValue(launch.promise)
    const value = await adapter()
    value.dsh.value = { ...value.dsh.value, state: 'ready', ui_origin: 'http://127.0.0.1:3081' }
    const request = value.openDshConsole()
    expect(openConsole).not.toHaveBeenCalled()
    expect(openTab).not.toHaveBeenCalled()
    const url = 'http://127.0.0.1:3081/?token=launch%2Btoken%2Fvalue%3D'
    launch.resolve({ url }); await request
    expect(openConsole).toHaveBeenCalledOnce()
    expect(openConsole).toHaveBeenCalledWith(url)
    expect(value.lastError.value).toBe('')
  })

  it('原生打开控制台失败时显示错误，入口仍可重试', async () => {
    const openConsole = vi.fn().mockRejectedValueOnce(new Error('无法打开系统默认浏览器。'))
      .mockResolvedValueOnce(undefined)
    vi.spyOn(desktopBridge, 'desktopPort').mockReturnValue({
      available: true,
      focus: vi.fn(), exportLogs: vi.fn(), openConsole, openMinimaxVoiceLibrary: vi.fn(), exit: vi.fn() })
    const openTab = vi.spyOn(window, 'open').mockReturnValue(null)
    vi.spyOn(productApi, 'launchDsh').mockResolvedValue({ url: 'http://127.0.0.1:3081/?token=value' })
    const value = await adapter()
    const ready = { ...value.dsh.value, state: 'ready' as const, ui_origin: 'http://127.0.0.1:3081' }
    vi.spyOn(productApi, 'dshStatus').mockResolvedValue(ready)
    value.dsh.value = ready
    await value.openDshConsole()
    expect(value.lastError.value).toBe('无法打开系统默认浏览器。')
    await value.openDshConsole()
    expect(openConsole).toHaveBeenCalledTimes(2)
    expect(openTab).not.toHaveBeenCalled()
    expect(value.dsh.value.state).toBe('ready')
  })

  it('原生命令桥不可用时不请求控制台地址或打开浏览器窗口', async () => {
    vi.spyOn(desktopBridge, 'desktopPort').mockReturnValue({
      available: false,
      focus: vi.fn(), exportLogs: vi.fn(), openConsole: vi.fn(), openMinimaxVoiceLibrary: vi.fn(), exit: vi.fn() })
    const openTab = vi.spyOn(window, 'open').mockReturnValue(null)
    const launch = vi.spyOn(productApi, 'launchDsh')
    const value = await adapter()
    await value.openDshConsole()
    expect(value.lastError.value).toContain('只能由 Voice Terminal 桌面应用打开')
    expect(launch).not.toHaveBeenCalled()
    expect(openTab).not.toHaveBeenCalled()
  })

  it('远程原生入口失败时显示升级原因并且不回退取得服务端启动令牌', async () => {
    application.snapshot.value = { remote_mode: true, management_connected: true } as ApplicationSnapshot
    vi.spyOn(desktopBridge, 'desktopPort').mockReturnValue({ available: true,
      focus: vi.fn(), exportLogs: vi.fn(), openConsole: vi.fn(), openMinimaxVoiceLibrary: vi.fn(), exit: vi.fn() })
    const launch = vi.spyOn(productApi, 'launchDsh')
    vi.spyOn(nativeDeviceApi, 'remoteDshConsole').mockRejectedValue(new Error('请同步升级服务端和客户端。'))
    const value = await adapter()
    await value.openDshConsole()
    expect(launch).not.toHaveBeenCalled()
    expect(value.lastError.value).toContain('请同步升级服务端和客户端')
  })

  it('远程控制台经正式原生命令打开，并保留服务端凭据在原生和服务端', async () => {
    application.snapshot.value = { remote_mode: true, management_connected: true } as ApplicationSnapshot
    vi.spyOn(desktopBridge, 'desktopPort').mockReturnValue({ available: true,
      focus: vi.fn(), exportLogs: vi.fn(), openConsole: vi.fn(), openMinimaxVoiceLibrary: vi.fn(), exit: vi.fn() })
    const open = vi.spyOn(nativeDeviceApi, 'remoteDshConsole').mockResolvedValue({
      state:'running', opened:true, origin:'http://127.0.0.1:43210', fields:{},
    })
    const launch = vi.spyOn(productApi, 'launchDsh')
    const value = await adapter()
    value.dsh.value = { ...value.dsh.value, state:'ready' }
    await value.openDshConsole()
    expect(open).toHaveBeenCalledWith('open')
    expect(launch).not.toHaveBeenCalled()
    expect(value.lastError.value).toBe('')
  })

  it('宿主晚于页面就绪时更新控制台状态，迟到的启动快照不能覆盖它', async () => {
    application.managed.value = true; application.businessReady.value = true
    const response = deferred<Awaited<ReturnType<typeof productApi.snapshot>>>()
    vi.spyOn(productApi, 'snapshot').mockReturnValue(response.promise)
    vi.spyOn(productApi, 'speakerStatus').mockResolvedValue({})
    vi.spyOn(productApi, 'speakerProfile').mockResolvedValue({})
    vi.spyOn(productApi, 'computeStatus').mockResolvedValue({} as never)
    vi.spyOn(productApi, 'wakeTasks').mockResolvedValue({ tasks: [] } as never)
    const ready = { enabled:true, state:'ready' as const, version:'0.1.7', profile:'web' as const,
      ui_origin:'http://127.0.0.1:3081', message:'宿主已就绪' }
    const status = vi.spyOn(productApi, 'dshStatus').mockResolvedValue(ready)
    const { value } = liveAdapter()
    application.snapshot.value = { components:[{id:'dsh',state:'ready'}] } as ApplicationSnapshot
    await flushPromises()
    expect(status).toHaveBeenCalledOnce()
    expect(value.dsh.value).toEqual(ready)
    response.resolve({ settings:structuredClone(DEFAULT_SETTINGS), models:structuredClone(DEFAULT_REGISTRY),
      dsh:{...ready,state:'unavailable'} } as never)
    await flushPromises()
    expect(value.dsh.value).toEqual(ready)
    application.snapshot.value = { components:[{id:'dsh',state:'retrying'}] } as ApplicationSnapshot
    await flushPromises()
    expect(status).toHaveBeenCalledTimes(2)
  })

  it('迟到的首个快照保留已经编辑的表单与已完成的模型扫描', async () => {
    application.businessReady.value = true
    const response = deferred<Awaited<ReturnType<typeof productApi.snapshot>>>()
    vi.spyOn(productApi, 'snapshot').mockReturnValue(response.promise)
    vi.spyOn(productApi, 'speakerStatus').mockResolvedValue({})
    vi.spyOn(productApi, 'speakerProfile').mockResolvedValue({})
    vi.spyOn(productApi, 'computeStatus').mockResolvedValue({} as never)
    vi.spyOn(productApi, 'wakeTasks').mockResolvedValue({ tasks: [] } as never)
    vi.spyOn(productApi, 'scanModels').mockResolvedValue({ ...structuredClone(DEFAULT_REGISTRY),
      models: [{ id:'scanned-model', capability:'llm', name:'已扫描模型' }] } as never)
    const value = await adapter()
    const request = value.loadSnapshot()
    value.wakeForm.keywords = ['保留这个草稿']; value.silenceSeconds.value = 45
    value.quietHoursForm.start = '22:00'; value.speakerForm.confirm_threshold = 0.8
    value.personaDocuments.user = '新资料'; value.settings.compute.devices.paraformer = 'cpu'
    await value.scanModels(); value.modelAssignments.voice = 'scanned-model'
    response.resolve({ settings:structuredClone(DEFAULT_SETTINGS), models:structuredClone(DEFAULT_REGISTRY) } as never)
    await request
    expect(value.wakeForm.keywords).toEqual(['保留这个草稿']); expect(value.silenceSeconds.value).toBe(45)
    expect(value.quietHoursForm.start).toBe('22:00'); expect(value.speakerForm.confirm_threshold).toBe(0.8)
    expect(value.personaDocuments.user).toBe('新资料'); expect(value.settings.compute.devices.paraformer).toBe('cpu')
    expect(value.registry.value.models.map(row=>row.id)).toEqual(['scanned-model'])
    expect(value.modelAssignments.voice).toBe('scanned-model')
  })
  it('接口可用但核心语音未就绪时，工作台显示诊断并禁止启动语音', async () => {
    application.managed.value = true; application.businessReady.value = true
    application.snapshot.value = { core_available:false, components:[{id:'voice',error:'在线模型未配置'}] } as ApplicationSnapshot
    let value!: ReturnType<typeof useProductControls>
    await renderToString(createSSRApp({setup(){value=useProductControls();return()=>h('div')}}))
    value.voice.connection.value = 'connected'
    const start = vi.spyOn(value.voice, 'toggleListening')
    expect(value.workbenchModel.value.state).toBe('error')
    expect(value.workbenchModel.value.description).toBe('在线模型未配置')
    expect(value.workbenchModel.value.action).toBe('查看本地组件')
    value.runtimeAction()
    expect(value.activeSettingsTab.value).toBe('compute'); expect(start).not.toHaveBeenCalled()
  })
  it('合并后的导航都有页面，切换后保留根层持有的唤醒词草稿', async () => {
    const wrapper = render(ProductApp)
    await button(wrapper, '设置').trigger('click')
    await wrapper.find('.wake-keyword-row input').setValue('你好，新助手')
    for (const item of settingsSections) {
      await button(wrapper, item.label).trigger('click')
      expect(wrapper.find('.settings-panel').text().length).toBeGreaterThan(10)
    }
    await button(wrapper, '唤醒与静默').trigger('click')
    expect((wrapper.find('.wake-keyword-row input').element as HTMLInputElement).value).toBe('你好，新助手')
  })
  it('合并页的三种保存分别使用原有业务接口', async () => {
    const wake = vi.spyOn(productApi, 'saveWake').mockResolvedValue({ message: '已保存' } as never)
    const silence = vi.spyOn(productApi, 'saveSilence').mockResolvedValue({ message: '已保存' } as never)
    const quiet = vi.spyOn(productApi, 'saveQuietHours').mockResolvedValue({ message: '已保存' } as never)
    const wrapper = render(ProductApp)
    await button(wrapper, '设置').trigger('click')
    await wrapper.find('.wake-keyword-row input').setValue('你好助手')
    await button(wrapper, '保存唤醒词设置').trigger('click'); await flushPromises()
    await button(wrapper, '保存最终静默设置').trigger('click'); await flushPromises()
    await button(wrapper, '保存被动静默设置').trigger('click'); await flushPromises()
    expect(wake).toHaveBeenCalledWith(expect.objectContaining({ keywords: ['你好助手'] }))
    expect(silence).toHaveBeenCalledTimes(1); expect(quiet).toHaveBeenCalledTimes(1)
  })
  it('预览后改变草稿，确认仍提交已预览的同一组分配', async () => {
    const apply = vi.spyOn(productApi, 'applyAssignments').mockResolvedValue({ impact: [], applied: true } as never)
    const value = await adapter()
    value.modelAssignments.voice = 'previewed'; await value.requestModelApply()
    value.modelAssignments.voice = 'new-draft'; await value.confirmModelApply()
    expect(apply.mock.calls.map(call => [call[0].voice_llm_model_id, call[1]])).toEqual([['previewed', false], ['previewed', true]])
    expect(value.modelAssignments.voice).toBe('new-draft')
  })
  it('采集不可用允许回退，服务硬错误保留错误', async () => {
    const capture = vi.spyOn(productApi, 'captureSpeakerTest'); const value = await adapter()
    capture.mockRejectedValueOnce(new ProductApiError('设备未配置', 503, { code: 'SPEAKER_CAPTURE_UNAVAILABLE' }))
    expect(await value.captureSpeakerTest(6)).toBe(false)
    capture.mockRejectedValueOnce(new ProductApiError('录音质量不合格', 422, { code: 'SPEAKER_QUALITY_LOW' }))
    expect(await value.captureSpeakerTest(6)).toBe(null); expect(value.lastError.value).toBe('录音质量不合格')
  })
  it('注册请求迟于页面释放返回时，清理服务端会话而不复活界面', async () => {
    const response = deferred<Record<string, unknown>>()
    vi.spyOn(productApi, 'startSpeakerEnrollment').mockReturnValue(response.promise)
    const cancel = vi.spyOn(productApi, 'cancelSpeakerEnrollment').mockResolvedValue({})
    const { value, wrapper } = liveAdapter()
    allowBusinessReady(value)
    const request = value.startSpeakerEnrollment()
    wrapper.unmount()
    response.resolve({ enrollment_id: 'late-session', required_segments: 3 })
    await request
    expect(cancel).toHaveBeenCalledWith('late-session')
    expect(value.speakerEnrollment.value).toBeNull()
    expect(value.notice.value).toBe('')
  })
  it('取消注册立即中止服务端采集与计时，不向浏览器申请麦克风', async () => {
    vi.spyOn(productApi, 'startSpeakerEnrollment').mockResolvedValue({ enrollment_id: 'recording-session' })
    const cancel = vi.spyOn(productApi, 'cancelSpeakerEnrollment').mockResolvedValue({})
    let signal!: AbortSignal
    vi.spyOn(productApi, 'captureSpeakerEnrollmentSegment').mockImplementation((_id, _body, cancellation) => {
      signal = cancellation!
      return new Promise((_resolve, reject) => signal.addEventListener('abort', () => reject(new DOMException('采集取消', 'AbortError')), { once: true }))
    })
    const { value } = liveControls()
    allowBusinessReady(value)
    const request = value.beginSpeakerRecording(0, '第一段')
    await flushPromises()
    expect(value.speakerServerCapture.value).toBe(true)
    await vi.advanceTimersByTimeAsync(1000)
    expect(value.speakerRecordingSeconds.value).toBe(1)
    await value.cancelSpeakerEnrollment({ notify: false }); await request
    expect(signal.aborted).toBe(true)
    expect(cancel).toHaveBeenCalledWith('recording-session')
    expect(value.speakerRecordingSegment.value).toBeNull()
    expect(value.speakerServerCapture.value).toBe(false)
    expect(value.lastError.value).toBe('')
    await vi.advanceTimersByTimeAsync(30000)
    expect(value.speakerRecordingSeconds.value).toBe(0)
    expect(value.lastError.value).toBe('')
  })
  it('组件开始重试时中止服务端录音并保留设置草稿', async () => {
    vi.spyOn(productApi, 'startSpeakerEnrollment').mockResolvedValue({ enrollment_id:'retry-session' })
    const cancel = vi.spyOn(productApi, 'cancelSpeakerEnrollment').mockResolvedValue({})
    let signal!: AbortSignal
    vi.spyOn(productApi, 'captureSpeakerEnrollmentSegment').mockImplementation((_id,_body,cancellation) => {
      signal=cancellation!
      return new Promise((_resolve,reject)=>signal.addEventListener('abort',()=>reject(new DOMException('采集取消','AbortError')),{once:true}))
    })
    const { value }=liveControls()
    allowBusinessReady(value)
    value.wakeForm.keywords=['未保存的草稿']
    const recording=value.beginSpeakerRecording(0,'第一段'); await flushPromises()
    application.managed.value=true
    application.snapshot.value={components:[{id:'speaker',retrying:true,state:'starting'}]} as ApplicationSnapshot
    await recording; await flushPromises()
    expect(signal.aborted).toBe(true); expect(cancel).toHaveBeenCalledWith('retry-session')
    expect(value.speakerEnrollment.value).toBeNull(); expect(value.speakerRecordingSeconds.value).toBe(0)
    expect(value.wakeForm.keywords).toEqual(['未保存的草稿'])
    await vi.advanceTimersByTimeAsync(30000); expect(value.lastError.value).toBe('')
  })
  it('麦克风授权迟于组件重试返回时，立即释放设备而不开始录音', async () => {
    vi.spyOn(productApi, 'startSpeakerEnrollment').mockResolvedValue({ enrollment_id:'pending-microphone' })
    vi.spyOn(productApi, 'captureSpeakerEnrollmentSegment').mockRejectedValue(new ProductApiError('服务端采集不可用',503,{code:'SPEAKER_CAPTURE_UNAVAILABLE'}))
    vi.spyOn(productApi, 'cancelSpeakerEnrollment').mockResolvedValue({})
    const permission=deferred<MediaStream>()
    const previous=Object.getOwnPropertyDescriptor(navigator,'mediaDevices')
    Object.defineProperty(navigator,'mediaDevices',{configurable:true,value:{getUserMedia:vi.fn(()=>permission.promise)}})
    const stop=vi.fn()
    try {
      const { value }=liveControls()
    allowBusinessReady(value)
      const recording=value.beginSpeakerRecording(0,'第一段'); await flushPromises()
      application.managed.value=true
      application.snapshot.value={components:[{id:'voice',retrying:true,state:'starting'}]} as ApplicationSnapshot
      permission.resolve({getTracks:()=>[{stop}]} as unknown as MediaStream)
      await recording
      expect(stop).toHaveBeenCalledTimes(1)
      expect(value.speakerRecordingSegment.value).toBeNull(); expect(value.speakerEnrollment.value).toBeNull()
    } finally {
      if(previous) Object.defineProperty(navigator,'mediaDevices',previous)
      else Reflect.deleteProperty(navigator,'mediaDevices')
    }
  })
  it('异步设置响应保留草稿，计算设备只提交所选模型', async () => {
    const { value } = liveAdapter()
    allowBusinessReady(value)
    const speaker = deferred<Awaited<ReturnType<typeof productApi.saveSpeaker>>>()
    vi.spyOn(productApi, 'saveSpeaker').mockReturnValue(speaker.promise)
    value.speakerForm.confirm_threshold = 0.6
    const speakerSave = value.saveSpeaker(); await flushPromises()
    value.speakerForm.confirm_threshold = 0.8
    speaker.resolve({ settings: { speaker: { confirm_threshold: 0.6 } } } as never)
    await speakerSave
    expect(value.settings.speaker.confirm_threshold).toBe(0.6)
    expect(value.speakerForm.confirm_threshold).toBe(0.8)

    const compute = deferred<Awaited<ReturnType<typeof productApi.saveCompute>>>()
    const saveCompute = vi.spyOn(productApi, 'saveCompute').mockReturnValue(compute.promise)
    value.settings.compute.devices.paraformer = 'cpu'
    value.settings.compute.devices.emotion = 'cuda'
    const computeSave = value.saveComputeSettings('paraformer'); await flushPromises()
    expect(saveCompute).toHaveBeenCalledWith({ model_id: 'paraformer', device: 'cpu' })
    value.settings.compute.devices.paraformer = 'auto'
    compute.resolve({ settings: { compute: { devices: { ...DEFAULT_SETTINGS.compute.devices, paraformer: 'cpu' } } },
      effective_from: 'immediate', restart_required: false, pending: false } as never)
    await computeSave
    expect(value.settings.compute.devices.paraformer).toBe('auto')
    expect(value.settings.compute.devices.emotion).toBe('cuda')
    expect(value.computeSavedDevices.value.paraformer).toBe('cpu')
    expect(value.computeSavedDevices.value.emotion).toBe(DEFAULT_SETTINGS.compute.devices.emotion)

    const instructions = deferred<Awaited<ReturnType<typeof productApi.saveCustomInstructions>>>()
    vi.spyOn(productApi, 'saveCustomInstructions').mockReturnValue(instructions.promise)
    value.customInstructions.value = [{ id: 'instruction-1', trigger: '查资料', keywords: ['静默'], target: 'shadow', instruction: '原指令', enabled: true }]
    const instructionSave = value.saveCustomInstructions(); await flushPromises()
    value.customInstructions.value[0].instruction = '新草稿'
    value.customInstructions.value[0].keywords!.push('退下')
    instructions.resolve({ settings: { custom_instructions: [{ id: 'instruction-1', trigger: '查资料', target: 'shadow', instruction: '原指令', enabled: true }] } } as never)
    await instructionSave
    expect(value.settings.custom_instructions[0].instruction).toBe('原指令')
    expect(value.customInstructions.value[0].instruction).toBe('新草稿')
    expect(value.customInstructions.value[0].keywords).toEqual(['静默', '退下'])
    expect(vi.mocked(productApi.saveCustomInstructions).mock.calls[0][0]).toMatchObject({
      custom_instructions: [{ keywords: ['静默'] }],
    })
  })
  it('关键词选填，非法词阻止保存，多词去重后提交并采用保存回执', async () => {
    const { value } = liveControls()
    const save = vi.spyOn(productApi, 'saveCustomInstructions').mockImplementation(async body => ({ settings: body }) as never)
    value.customInstructions.value = [{ id: 'quiet', trigger: '要求静默', target: 'shadow', instruction: '提前静默', enabled: true, keywords: ['静'] }]
    await value.saveInstructionSettings()
    expect(save).not.toHaveBeenCalled()
    expect(value.instructionFormError.value).toContain('2～4 个汉字')
    value.customInstructions.value[0].keywords = ['静默', '退下', '静默']
    await value.saveInstructionSettings()
    expect(save).toHaveBeenLastCalledWith({ custom_instructions: [{ id: 'quiet', trigger: '要求静默', target: 'shadow', instruction: '提前静默', enabled: true, keywords: ['静默', '退下'] }] })
    expect(value.customInstructions.value[0].keywords).toEqual(['静默', '退下'])
    value.customInstructions.value[0].keywords = []
    await value.saveInstructionSettings()
    expect(value.settings.custom_instructions[0].keywords).toEqual([])
  })
  it('独立保存、启停和删除仅提交目标条目，不提交其它草稿', async () => {
    const { value } = liveAdapter()
    const first = { id: 'first', name: '', trigger: '要求静默', target: 'shadow' as const, instruction: '提前静默', enabled: true, keywords: ['静默'] }
    const second = { ...first, id: 'second', trigger: '要求等待', instruction: '保持等待', keywords: ['等待'] }
    value.settings.custom_instructions = structuredClone([first, second])
    value.customInstructions.value = structuredClone([first, second])
    value.customInstructions.value[0].name = ' 静默模式 '
    value.customInstructions.value[1].trigger = '' // 不合法的其它草稿不阻止本条保存。
    const service = instructionService([first, second])
    const save = vi.spyOn(productApi, 'saveCustomInstructions').mockImplementation(async body => service(body))
    expect(await value.saveInstructionEntry('first')).toBe(true)
    expect(save.mock.calls[0][0]).toEqual({ operation: 'save', id: 'first', value: { ...first, name: '静默模式' } })
    expect(value.customInstructions.value[1].trigger).toBe('')
    value.customInstructions.value[0].instruction = '尚未保存的目标'
    expect(await value.toggleInstructionEntry('first', false)).toBe(true)
    expect(save.mock.calls[1][0]).toEqual({ operation: 'toggle', id: 'first', enabled: false })
    expect(value.customInstructions.value[0].instruction).toBe('尚未保存的目标')
    expect(await value.deleteInstructionEntry('first')).toBe(true)
    expect(save.mock.calls[2][0]).toEqual({ operation: 'delete', id: 'first' })
    expect(value.customInstructions.value.map(item => item.id)).toEqual(['second'])
    expect(value.customInstructions.value[0].trigger).toBe('')
  })
  it('多条保存串行合并最新回执，失败保留草稿并显示条目错误', async () => {
    const { value } = liveAdapter()
    const first = { id: 'first', name: '', trigger: '要求静默', target: 'shadow' as const, instruction: '提前静默', enabled: true, keywords: [] }
    const second = { ...first, id: 'second' }
    value.settings.custom_instructions = structuredClone([first, second])
    value.customInstructions.value = structuredClone([first, second])
    value.customInstructions.value[0].name = '第一条'
    value.customInstructions.value[1].name = '第二条'
    const response = deferred<Awaited<ReturnType<typeof productApi.saveCustomInstructions>>>()
    const service = instructionService([first, second])
    const save = vi.spyOn(productApi, 'saveCustomInstructions').mockReturnValueOnce(response.promise)
      .mockImplementation(async body => service(body))
    const a = value.saveInstructionEntry('first'); const b = value.saveInstructionEntry('second')
    await flushPromises()
    expect(save).toHaveBeenCalledTimes(1)
    response.resolve(service(save.mock.calls[0][0]))
    expect(await a).toBe(true); expect(await b).toBe(true)
    expect(value.settings.custom_instructions.map(item => item.name)).toEqual(['第一条', '第二条'])
    save.mockRejectedValueOnce(new Error('保存失败'))
    expect(await value.toggleInstructionEntry('first', false)).toBe(false)
    expect(value.customInstructions.value[0].enabled).toBe(true)
    expect(value.instructionErrors.value.first).toBe('保存失败')
    expect(value.instructionBusy.value).toEqual([])
  })
  it('迟到的旧读取不能回滚保存回执或污染下一条保存基线', async () => {
    application.businessReady.value = true
    const response = deferred<Awaited<ReturnType<typeof productApi.snapshot>>>()
    vi.spyOn(productApi, 'snapshot').mockReturnValue(response.promise)
    vi.spyOn(productApi, 'speakerStatus').mockResolvedValue({})
    vi.spyOn(productApi, 'speakerProfile').mockResolvedValue({})
    vi.spyOn(productApi, 'computeStatus').mockResolvedValue({} as never)
    vi.spyOn(productApi, 'wakeTasks').mockResolvedValue({ tasks: [] } as never)
    const value = await adapter()
    const first = { id: 'first', name: '', trigger: '要求静默', target: 'shadow' as const, instruction: '提前静默', enabled: true, keywords: [] }
    const second = { ...first, id: 'second' }
    value.settings.custom_instructions = structuredClone([first, second])
    value.customInstructions.value = structuredClone([first, second])
    const reading = value.loadSnapshot()
    const service = instructionService([first, second])
    const save = vi.spyOn(productApi, 'saveCustomInstructions').mockImplementation(async body => service(body))
    value.customInstructions.value[0].name = '新名称'
    expect(await value.saveInstructionEntry('first')).toBe(true)
    response.resolve({ settings: { ...structuredClone(DEFAULT_SETTINGS), custom_instructions: [first, second] }, models: structuredClone(DEFAULT_REGISTRY) } as never)
    await reading
    expect(value.settings.custom_instructions[0].name).toBe('新名称')
    expect(value.customInstructions.value[0].name).toBe('新名称')
    value.customInstructions.value[1].name = '另一条'
    await value.saveInstructionEntry('second')
    expect(save.mock.calls[1][0]).toMatchObject({ operation: 'save', id: 'second', value: { name: '另一条' } })
    expect(value.settings.custom_instructions.map(item => item.name)).toEqual(['新名称', '另一条'])
  })
  it('新建指令展开，保存校验只针对本条，取消新建不发送请求', async () => {
    const { value } = liveControls()
    const save = vi.spyOn(productApi, 'saveCustomInstructions')
    value.addInstructionRow()
    const row = value.customInstructions.value[0]
    expect(value.instructionExpanded[row.id]).toBe(true)
    await value.saveInstructionRow(row.id)
    expect(value.instructionErrors.value[row.id]).toContain('触发语义')
    expect(save).not.toHaveBeenCalled()
    await value.deleteInstructionRow(row.id)
    expect(value.customInstructions.value).toEqual([])
    expect(value.instructionExpanded[row.id]).toBeUndefined()
    expect(save).not.toHaveBeenCalled()
  })
  it('模型确认在实际应用完成前保持可见，失败后可重试', async () => {
    const response = deferred<Awaited<ReturnType<typeof productApi.applyAssignments>>>()
    const apply = vi.spyOn(productApi, 'applyAssignments')
    apply.mockResolvedValueOnce({ requires_confirmation: true, impact: ['重新加载语音模型'] } as never)
    apply.mockReturnValueOnce(response.promise)
    const { value } = liveControls()
    value.modelAssignments.voice = 'new-model'
    await value.openApplyDialog()
    const request = value.confirmApply(); await flushPromises()
    expect(value.showApplyConfirm.value).toBe(true)
    expect(value.restartState.value).toBe('restarting')
    response.resolve({ applied: false } as never); await request
    expect(value.showApplyConfirm.value).toBe(true)
    apply.mockResolvedValueOnce({ applied: true } as never)
    await value.confirmApply()
    expect(value.showApplyConfirm.value).toBe(false)
  })
})
describe('共享呈现与展示隔离', () => {
  it('展示页七项导航可操作，修改样例不发请求', async () => {
    const request = vi.spyOn(globalThis, 'fetch'); const wrapper = render(UiDemoApp)
    await button(wrapper, '设置').trigger('click')
    for (const item of settingsSections) {
      await button(wrapper, item.label).trigger('click')
      expect(wrapper.find('.settings-content').text().length).toBeGreaterThan(10)
    }
    expect(request).not.toHaveBeenCalled()
  })
  it('工作台保留会话顺序与播放变色，隐藏完成标记和重复交付文本', async () => {
    const model: WorkbenchModel = { state:'offline',title:'离线',description:'等待连接',action:'重试',mode:'fast',modeDisabled:true,latency:'—',voiceModel:'语音模型',shadowModel:'协作模型',ttsModel:'合成模型',conversationHint:'等待',conversation:[{key:'server-2',role:'assistant',text:'第二条',status:'已打断',time:'现在',delivered:'已听到前半句'},{key:'server-3',role:'user',text:'第三条',status:'已完成',time:'现在'}],shadow:{status:'待机',context:'—',cache:'—',trace:[]} }
    const wrapper = render(Workbench, {props:{model}})
    expect(wrapper.findAll('.message').map(item=>item.text())).toEqual([expect.stringContaining('第二条'),expect.stringContaining('第三条')])
    expect(wrapper.text()).not.toContain('已听到前半句')
    expect(wrapper.find('.model-summary').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('合成模型'); expect(wrapper.text()).not.toContain('High（高强度）')
    expect(wrapper.findAll('.mode-options button').every(item=>item.attributes('disabled') !== undefined)).toBe(true)
    const consoleButton = wrapper.get('.shadow-panel-footer .console-button')
    expect(consoleButton.attributes('disabled')).toBeDefined()
    await consoleButton.trigger('click'); expect(wrapper.emitted('console')).toBeUndefined()
    await wrapper.setProps({ consoleEnabled: true })
    await consoleButton.trigger('click'); expect(wrapper.emitted('console')).toHaveLength(1)
    await wrapper.get('.conversation-column .workbench-settings-button').trigger('click')
    expect(wrapper.emitted('settings')).toHaveLength(1)
  })
  it('确认对话框在应用期间不允许 Escape（退出键）关闭', async () => {
    const wrapper = render(UiDialog, {props:{open:true,title:'确认',busy:true}})
    document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'})); expect(wrapper.emitted('close')).toBeUndefined()
    await wrapper.setProps({busy:false})
    document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'})); expect(wrapper.emitted('close')).toHaveLength(1)
  })
})
