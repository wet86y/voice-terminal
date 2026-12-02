// @vitest-environment jsdom
import { mount } from '@vue/test-utils'
import { expect, it } from 'vitest'
import type { ResponseLatencySnapshot } from '../types'
import ResponseLatencyPanel from './ResponseLatencyPanel.vue'

it('按阶段展示本轮、均值与最大值，暂停后移除样本和提示', async () => {
  const enough = { count: 5, latest_ms: 400, average_ms: 350, max_ms: 550 }
  const collecting = { count: 4, latest_ms: null, average_ms: null, max_ms: null }
  const snapshot: ResponseLatencySnapshot = { turn: 5, hold_ms: null, stages: {
    recognition: enough, inference: collecting, synthesis: collecting, playback: collecting,
  } }
  const wrapper = mount(ResponseLatencyPanel, { props: { snapshot, connected: true, active: true } })
  expect(wrapper.get('.recognition .metric-summary').text()).toContain('550')
  expect(wrapper.get('.inference .latest dd').text()).toBe('—')
  expect(wrapper.findAll('.metric-summary')).toHaveLength(1)
  expect(wrapper.get('.latency-insight').text()).toContain('语音识别耗时比本次会话均值多 50 ms')
  await wrapper.setProps({ snapshot: { ...snapshot, hold_ms: 90, stages: {
    ...snapshot.stages, playback: { count: 5, latest_ms: 160, average_ms: 70, max_ms: 200 },
  } } })
  expect(wrapper.get('.latency-insight').text()).toContain('90 ms 用于等待播放放行')
  await wrapper.setProps({ active: false })
  expect(wrapper.find('.metric-summary').exists()).toBe(false)
  expect(wrapper.find('.latency-insight').exists()).toBe(false)
  expect(wrapper.findAll('.latest dd').every(item => item.text() === '—')).toBe(true)
  wrapper.unmount()
})
