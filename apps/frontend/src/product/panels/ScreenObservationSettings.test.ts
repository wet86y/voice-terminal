// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { reactive, ref } from 'vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import ScreenObservationSettings from './ScreenObservationSettings.vue'

const calls = vi.hoisted(() => ({ save: vi.fn(), control: vi.fn(), status: vi.fn(), native: vi.fn() }))
const settings = reactive({ screen_observation: { enabled: false } })
const saving = ref(false)
vi.mock('../product-context', () => ({ useProductContext: () => ({ settings, saving,
  saveScreenObservation: calls.save, controlScreenObservation: calls.control }) }))
vi.mock('../api', () => ({ productApi: { controlScreenObservation: calls.status } }))
vi.mock('@tauri-apps/api/core', () => ({ invoke: calls.native }))
beforeEach(() => {
  vi.useFakeTimers()
  vi.clearAllMocks()
  settings.screen_observation.enabled = false
  calls.status.mockResolvedValue({ screen_observation: { state: 'stopped' } })
})
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks() })

it('默认关闭且等待运行，只发送设置开关，不从页面直接启动采集', async () => {
  const wrapper = mount(ScreenObservationSettings)
  await flushPromises()
  expect(wrapper.get<HTMLInputElement>('input').element.checked).toBe(false)
  expect(wrapper.text()).toContain('功能已关闭')
  await wrapper.get('input').setValue(true)
  expect(calls.save).toHaveBeenCalledWith(true)
  expect(calls.control).not.toHaveBeenCalled()
  expect(calls.status).toHaveBeenCalledWith('status')
  wrapper.unmount()
  await vi.advanceTimersByTimeAsync(4000)
  expect(calls.status).toHaveBeenCalledTimes(1)
})

it('展示实际客户端、显示器和积压，暂停恢复只使用周期控制', async () => {
  settings.screen_observation.enabled = true
  calls.status.mockResolvedValueOnce({ screen_observation: { state: 'running', device_id: 'local',
    monitor_bounds: [-1920, 0, 0, 1080], confirmed_sequence: 12, consumed_through: 8 } })
  const wrapper = mount(ScreenObservationSettings)
  await flushPromises()
  expect(wrapper.text()).toContain('客户端：本机')
  expect(wrapper.text()).toContain('待消费：4帧')
  expect(wrapper.text()).toContain('-1920，0，0，1080')
  await wrapper.get('button').trigger('click')
  expect(calls.control).toHaveBeenCalledWith('pause')
  calls.status.mockResolvedValueOnce({ screen_observation: { state: 'paused', device_id: 'local' } })
  await vi.advanceTimersByTimeAsync(2000)
  await wrapper.get('button').trigger('click')
  expect(calls.control).toHaveBeenLastCalledWith('resume')
  wrapper.unmount()
})

it('设置允许后保持待命，实际开启只能由模型工具发起', async () => {
  settings.screen_observation.enabled = true
  calls.status.mockResolvedValue({ screen_observation: { state: 'idle', enabled: true, requested: false } })
  const wrapper = mount(ScreenObservationSettings)
  await flushPromises()
  expect(wrapper.text()).toContain('等待模型开启')
  expect(wrapper.text()).toContain('仅打开此开关不会采集')
  expect(wrapper.findAll('button').some(button => /暂停采集|恢复采集/.test(button.text()))).toBe(false)
  expect(calls.control).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('设置页不依赖旧采集程序的下载或准备状态', async () => {
  const wrapper = mount(ScreenObservationSettings)
  await flushPromises()
  expect(calls.native).not.toHaveBeenCalled()
  expect(wrapper.find('progress').exists()).toBe(false)
  await wrapper.get('input').setValue(true)
  expect(calls.save).toHaveBeenCalledWith(true)
  expect(calls.native).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('保存失败后开关显示回到实际设置', async () => {
  calls.save.mockImplementation(async () => {})
  const wrapper = mount(ScreenObservationSettings)
  await flushPromises()
  await wrapper.get('input').setValue(true)
  await flushPromises()
  expect(wrapper.get<HTMLInputElement>('input').element.checked).toBe(false)
  wrapper.unmount()
})

it('保存成品分层参数，不启动观察或修改原始音频策略', async () => {
  const wrapper = mount(ScreenObservationSettings)
  await flushPromises()
  const inputs = wrapper.findAll('input[type="number"]')
  await inputs[0].setValue(300)
  await inputs[1].setValue(32)
  await inputs[2].setValue(2048)
  await wrapper.get('form').trigger('submit')
  expect(calls.save).toHaveBeenCalledWith({ enabled:false, memory_window_seconds:300,
    memory_limit_mib:32, archive_limit_mib:2048 })
  expect(calls.control).not.toHaveBeenCalled()
  wrapper.unmount()
})
