// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { h, nextTick } from 'vue'
import { mount } from '@vue/test-utils'
import VoiceOrb from '../interface/VoiceOrb.vue'
import FloatingWindowShell from '../interface/floating/FloatingWindowShell.vue'
import FloatingDisplayWindow from '../interface/floating/FloatingDisplayWindow.vue'
import FloatingCaption from '../interface/floating/FloatingCaption.vue'
import { APPROVAL_HEIGHT, NOTICE_HEIGHT, type FloatingNotifications } from '../interface/floating/floating-display'
import { EMPTY_FLOATING_WINDOW_MODEL, readFloatingCaption, type FloatingWindowModel } from '../interface/floating/floating-window'

const mounted: ReturnType<typeof mount>[] = []
beforeEach(() => vi.useFakeTimers())
afterEach(() => { mounted.splice(0).forEach(wrapper => wrapper.unmount()); vi.clearAllTimers(); vi.useRealTimers(); vi.restoreAllMocks() })
function shell(model: Partial<FloatingWindowModel> = {}) {
  const wrapper = mount(FloatingWindowShell, {
    props: { model: { ...EMPTY_FLOATING_WINDOW_MODEL, canControl: true, ...model } },
    slots: { content: ({ model: value }: { model: FloatingWindowModel }) => h(VoiceOrb, { model: value }) },
  })
  mounted.push(wrapper)
  return wrapper
}
async function fire(element: Element, type: string, init: MouseEventInit & { pointerId?: number } = {}) {
  const event = new MouseEvent(type, { bubbles: true, cancelable: true, ...init })
  if (init.pointerId !== undefined) Object.defineProperty(event, 'pointerId', { value: init.pointerId })
  element.dispatchEvent(event)
  await nextTick()
}

describe('悬浮窗动效扩展接口', () => {
  it('复用同一语音动效的五频带归一化与运行状态映射', async () => {
    const wrapper = mount(VoiceOrb, { props: { model: {
      state: 'listening', sessionActive: true, audioLevels: [-1, 0.2, 0.5, 1, 2],
    } } })

    expect(wrapper.get('.orb-stage').classes()).toContain('orb-listening')
    expect(wrapper.findAll('.voice-waveform i').map(bar => bar.attributes('style')))
      .toEqual([
        '--voice-level: 0;', '--voice-level: 0.2;', '--voice-level: 0.5;', '--voice-level: 1;', '--voice-level: 1;',
      ])
    await wrapper.setProps({ model: { state: 'thinking', sessionActive: true, audioLevels: [1, 1, 1, 1, 1] } })
    expect(wrapper.findAll('.voice-waveform i').every(bar => bar.attributes('style')?.includes('--voice-level: 0;'))).toBe(true)
    expect(wrapper.get('.orb-stage').classes()).toContain('orb-thinking')
  })

  it('内容插槽收到类型化模型，短按不触发拖动', async () => {
    const model: FloatingWindowModel = {
      ...EMPTY_FLOATING_WINDOW_MODEL,
      revision: 3, state: 'speaking', sessionActive: true, audioLevels: [0.1, 0.2, 0.3, 0.4, 0.5],
    }
    const wrapper = mount(FloatingWindowShell, {
      props: { model },
      slots: { content: ({ model: slotModel }: { model: FloatingWindowModel }) => h('span', { 'data-state': slotModel.state }) },
    })

    expect(wrapper.get('[data-state="speaking"]').attributes('data-state')).toBe('speaking')
    mounted.push(wrapper)
    await fire(wrapper.get('button').element, 'pointerdown', { button: 0 })
    await fire(wrapper.get('button').element, 'pointerup', { button: 0 })
    await fire(wrapper.get('button').element, 'dblclick', { button: 0 })
    expect(wrapper.emitted('drag')).toBeUndefined()
    expect(wrapper.emitted('returnToWorkbench')).toHaveLength(1)
  })

  it('单击延后确认，双击只回工作台而不切换麦克风', async () => {
    const wrapper = shell()
    await fire(wrapper.get('button').element, 'click', { button: 0, detail: 1 })
    expect(wrapper.emitted('toggleSilence')).toBeUndefined()
    await vi.advanceTimersByTimeAsync(100)
    await fire(wrapper.get('button').element, 'click', { button: 0, detail: 2 })
    await fire(wrapper.get('button').element, 'dblclick', { button: 0, detail: 2 })
    await vi.advanceTimersByTimeAsync(600)
    expect(wrapper.emitted('toggleSilence')).toBeUndefined()
    expect(wrapper.emitted('returnToWorkbench')).toHaveLength(1)
    await fire(wrapper.get('button').element, 'click', { button: 0, detail: 1 })
    await vi.advanceTimersByTimeAsync(500)
    expect(wrapper.emitted('toggleSilence')).toHaveLength(1)
  })

  it('悬浮主体越过移动阈值立即拖动，松手不触发静默', async () => {
    const wrapper = shell()
    await fire(wrapper.get('.voice-orb').element, 'pointerdown', { button: 0, pointerId: 1, clientX: 20, clientY: 20 })
    await fire(wrapper.get('.voice-orb').element, 'pointermove', { pointerId: 1, clientX: 26, clientY: 20 })
    expect(wrapper.emitted('drag')).toBeUndefined()
    await fire(wrapper.get('.voice-orb').element, 'pointermove', { pointerId: 1, clientX: 27, clientY: 20 })
    expect(wrapper.emitted('drag')).toEqual([[{ x: 20, y: 20 }]])
    await fire(wrapper.get('button').element, 'pointerup', { button: 0, pointerId: 1 })
    await fire(wrapper.get('button').element, 'click', { button: 0, detail: 1 })
    await vi.advanceTimersByTimeAsync(600)
    expect(wrapper.emitted('toggleSilence')).toBeUndefined()
  })

  it('接手贴边中的悬浮球时传递屏幕上当前绘制的球心', async () => {
    const wrapper = shell()
    const button = wrapper.get('button').element
    vi.spyOn(button, 'getBoundingClientRect').mockReturnValue(new DOMRect(-42, 4, 150, 141))
    await fire(button, 'pointerdown', { button: 0, pointerId: 1, clientX: 30, clientY: 25 })
    await fire(button, 'pointermove', { pointerId: 1, clientX: 43, clientY: 25 })
    expect(wrapper.emitted('drag')).toEqual([[{ x: 30, y: 25, center: { x: 33, y: 74.5 } }]])
  })

  it('遵守系统慢速双击设置，超过五百毫秒的双击也不先切换静默', async () => {
    const wrapper = shell({ doubleClickMs: 900 })
    await fire(wrapper.get('button').element, 'click', { button: 0, detail: 1 })
    await vi.advanceTimersByTimeAsync(700)
    expect(wrapper.emitted('toggleSilence')).toBeUndefined()
    await fire(wrapper.get('button').element, 'click', { button: 0, detail: 2 })
    await fire(wrapper.get('button').element, 'dblclick', { button: 0, detail: 2 })
    await vi.advanceTimersByTimeAsync(1000)
    expect(wrapper.emitted('toggleSilence')).toBeUndefined()
    expect(wrapper.emitted('returnToWorkbench')).toHaveLength(1)
  })

  it('右键、失焦和卸载不会误触操作，右键默认菜单被阻止', async () => {
    const wrapper = shell()
    await fire(wrapper.get('button').element, 'pointerdown', { button: 2 })
    await fire(wrapper.get('button').element, 'click', { button: 2 })
    await vi.advanceTimersByTimeAsync(600)
    expect(wrapper.emitted('drag')).toBeUndefined()
    expect(wrapper.emitted('toggleSilence')).toBeUndefined()
    const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true })
    expect(wrapper.get('button').element.dispatchEvent(event)).toBe(false)
    await fire(wrapper.get('button').element, 'pointerdown', { button: 0 })
    window.dispatchEvent(new Event('blur'))
    await vi.advanceTimersByTimeAsync(600)
    expect(wrapper.emitted('drag')).toBeUndefined()
    wrapper.unmount()
  })

  it('字幕结束后自动收起，音量快照不延长气泡停留时间', async () => {
    const caption = { key: 'input:a', role: 'user' as const, text: '刚刚识别的文字', focusStart: 4, focusEnd: 7, active: true }
    const dispatch = vi.fn(async () => ({ visible: null, focused: false }))
    const wrapper = mount(FloatingDisplayWindow, { props: { generation: 1, request: null, caption, dispatch, resolveImage: String } })
    mounted.push(wrapper)
    expect(wrapper.find('.floating-caption-user .floating-caption-viewport').exists()).toBe(true)
    expect(dispatch).toHaveBeenCalledWith({ kind: 'caption_presence', generation: 1, shown: true })
    await wrapper.setProps({ caption: { ...caption, active: false } })
    await vi.advanceTimersByTimeAsync(2000)
    await wrapper.setProps({ caption: { ...caption, active: false }, frame: { x: 10, y: 20, scale: 1, width: 126, height: 32, origin_x: 126, origin_y: 16 } })
    await vi.advanceTimersByTimeAsync(501)
    expect(wrapper.find('.floating-caption').exists()).toBe(false)
  })

  it('通知单独撑开卡片，短时提示消失后仍可按顺序逐项审批', async () => {
    const notifications: FloatingNotifications = {
      approvals: [
        { approvalId: 'first', runSeq: 7, text: '第一笔操作' },
        { approvalId: 'second', runSeq: 7, text: '第二笔操作' },
      ], busy: false, continuous: false, error: null,
      message: { id: 1, text: '已创建定时任务。', fading: false },
    }
    const wrapper = mount(FloatingDisplayWindow, { props: {
      generation: 1, request: null, notifications, dispatch: vi.fn(async () => null), resolveImage: String,
    } })
    mounted.push(wrapper)
    const card = wrapper.get<HTMLElement>('article')
    expect(card.element.style.getPropertyValue('--card-height')).toBe(`${APPROVAL_HEIGHT + NOTICE_HEIGHT}px`)
    expect(wrapper.get('.floating-system-message').text()).toContain('已创建定时任务')
    expect(wrapper.get('.floating-approval-progress').text()).toBe('1/2')
    expect(wrapper.find('.floating-approval header button').exists()).toBe(false)
    await wrapper.setProps({ notifications: { ...notifications, approvals: [...notifications.approvals].reverse() } })
    expect(wrapper.get('.floating-approval-text').text()).toBe('第一笔操作')
    expect(wrapper.get('.continuous-approval-button').attributes()).toHaveProperty('disabled')
    await wrapper.setProps({ notifications: { ...notifications, message: null } })
    expect(card.element.style.getPropertyValue('--card-height')).toBe(`${APPROVAL_HEIGHT}px`)
    await wrapper.get('.trace-permission-actions .save-button').trigger('click')
    expect(wrapper.emitted('approval')).toEqual([['first', 7, 'allowed-once']])
    expect(wrapper.get('.floating-approval-progress').text()).toBe('1/2')
    await wrapper.setProps({ notifications: { ...notifications, message: null, approvals: notifications.approvals.slice(1) } })
    expect(wrapper.get('.floating-approval-text').text()).toBe('第二笔操作')
    expect(wrapper.get('.floating-approval-progress').text()).toBe('2/2')
    await wrapper.get('.trace-permission-actions button:last-child').trigger('click')
    expect(wrapper.emitted('approval')).toEqual([['first', 7, 'allowed-once'], ['second', 7, 'rejected']])
    await wrapper.setProps({ notifications: null })
    expect(card.element.style.getPropertyValue('--card-height')).toBe('1px')
    expect(card.classes()).toContain('empty')
    await wrapper.setProps({ notifications: { ...notifications, message: null, approvals: notifications.approvals.slice(0, 1) } })
    expect(wrapper.get('.floating-approval-progress').text()).toBe('1/1')
  })

  it('按宿主同一帧的球侧轴心缩放，临界位置沿用工作区修正', async () => {
    const frame = { x: 16, y: 4, scale: 1, width: 256, height: 192, origin_x: 256, origin_y: 64 }
    const wrapper = mount(FloatingDisplayWindow, { props: {
      generation: 3, request: null, frame, dispatch: vi.fn(async () => null), resolveImage: String,
    } })
    mounted.push(wrapper)
    const card = wrapper.get<HTMLElement>('.floating-display-card')
    await wrapper.setProps({ frame: { ...frame, x: -48, scale: 1.25 }, dragging: true })
    expect(card.element.style.getPropertyValue('--card-x')).toBe('16px')
    expect(card.element.style.getPropertyValue('--card-y')).toBe('20px')
    expect(card.element.style.getPropertyValue('--origin-y')).toBe('64px')
    expect(card.element.style.getPropertyValue('--card-height')).toBe('192px')
    expect(card.classes()).toContain('dragging')
  })

  it('拖动球体或移出卡片后清除卡内旧选区，保留主动选择和其他区域的选区', async () => {
    const wrapper = mount(FloatingDisplayWindow, { attachTo: document.body, props: {
      generation: 1, request: null, caption: { key: 'a', role: 'user', text: '可选择的字幕',
        focusStart: 0, focusEnd: 3, active: true }, dispatch: vi.fn(async () => null), resolveImage: String,
    } })
    mounted.push(wrapper)
    const card = wrapper.get('.floating-display-card')
    const line = wrapper.get('.floating-caption-track').element
    const selection = window.getSelection()!
    selection.selectAllChildren(line)
    await fire(card.element, 'pointerleave', { buttons: 1 })
    expect(selection.toString()).toBe('可选择的字幕')
    await fire(card.element, 'pointerleave', { buttons: 0 })
    expect(selection.isCollapsed).toBe(true)
    selection.selectAllChildren(line)
    await wrapper.setProps({ dragging: true })
    expect(selection.isCollapsed).toBe(true)
    const outside = document.body.appendChild(document.createElement('span'))
    outside.textContent = '卡外'
    try {
      selection.selectAllChildren(outside)
      await fire(card.element, 'pointerleave', { buttons: 0 })
      expect(selection.toString()).toBe('卡外')
    } finally { selection.removeAllRanges(); outside.remove() }
  })

  it('图文替换、拒绝和取消复用字幕卡，内容变更分别计时', async () => {
    const caption = { key: 'a', role: 'assistant' as const, text: '正在播报', focusStart: 0, focusEnd: 2, active: true }
    // jsdom 没有排版引擎，给测量行提供实际浏览器中可读的行高。
    const computedStyle = window.getComputedStyle.bind(window)
    vi.spyOn(window, 'getComputedStyle').mockImplementation(element => {
      if (element.matches('.floating-display-line')) {
        const measured = document.createElement('p').style
        measured.lineHeight = '20px'
        return measured
      }
      return computedStyle(element)
    })
    const dispatch = vi.fn(async () => ({ visible: 3, focused: false }))
    const wrapper = mount(FloatingDisplayWindow, { props: { generation: 1, request: null, caption, dispatch, resolveImage: String } })
    mounted.push(wrapper)
    const card = wrapper.get<HTMLElement>('.floating-display-card').element
    const request = { id: 3, duration_seconds: 5, content: '第一张卡片' }
    await wrapper.setProps({ request })
    await vi.advanceTimersByTimeAsync(2000)
    expect(wrapper.get('.floating-display-body').classes()).toContain('with-divider')
    expect(card.style.getPropertyValue('--card-height')).toBe('192px')
    expect(card.style.getPropertyValue('--body-top')).toBe('32px')
    expect(wrapper.get('.floating-display-document').text()).toBe(request.content)
    await wrapper.setProps({ request: { ...request, id: 4, content: '字'.repeat(501) } })
    await vi.advanceTimersByTimeAsync(0)
    expect(dispatch).toHaveBeenCalledWith(expect.objectContaining({ id: 4, status: 'rejected' }))
    expect(wrapper.get('.floating-display-document').text()).toBe(request.content)
    await wrapper.setProps({ caption: { ...caption, text: '新的播报进度' } })
    await vi.advanceTimersByTimeAsync(3001)
    expect(dispatch).toHaveBeenCalledWith({ kind: 'display_status', id: 3, status: 'expired' })
    expect(wrapper.get('.floating-display-card').element).toBe(card)
    expect(wrapper.find('.floating-display-document').exists()).toBe(false)
    expect(wrapper.get('.floating-caption-track').text()).toBe('新的播报进度')
    await wrapper.setProps({ request })
    await vi.advanceTimersByTimeAsync(1)
    await wrapper.setProps({ request: null })
    expect(wrapper.get('.floating-display-card').element).toBe(card)
    expect(wrapper.find('.floating-display-document').exists()).toBe(false)
    await wrapper.setProps({ generation: null, caption: null })
    expect(wrapper.get('.floating-display-card').classes()).toContain('empty')
  })

  it('单行字幕随当前片段居中，并把原文换行归为等长空白', async () => {
    const wrapper = mount(FloatingCaption, { props: { caption: {
      key: 'speech:a', role: 'assistant', text: '前文\n当前\n后文', focusStart: 3, focusEnd: 5, active: true,
    } } })
    mounted.push(wrapper)
    const viewport = wrapper.get('.floating-caption-viewport').element as HTMLElement
    const focus = wrapper.get('.floating-caption-focus').element as HTMLElement
    Object.defineProperties(viewport, { clientWidth: { value: 80 }, scrollWidth: { value: 500 } })
    Object.defineProperties(focus, { offsetLeft: { value: 200 }, offsetWidth: { value: 24 } })
    const scroll = vi.fn()
    viewport.scrollTo = scroll
    await wrapper.setProps({ caption: { ...wrapper.props('caption'), focusEnd: 6 } })
    await vi.advanceTimersByTimeAsync(0)
    expect(scroll).toHaveBeenLastCalledWith({ left: 172, behavior: 'smooth' })
    expect(wrapper.get('.floating-caption-track').text()).toBe('前文 当前 后文')
    expect(wrapper.find('.floating-caption-assistant').exists()).toBe(true)
  })

  it('展示窗口按有界时间范围推进，并在停滞快照后保持当前词', async () => {
    const now = performance.timeOrigin + performance.now()
    const caption = { key: 'speech:timeline', role: 'assistant' as const, text: '甲😊乙丙丁',
      focusStart: 0, focusEnd: 1, active: true,
      playback: { revision: 1, positionMs: 100, receivedAt: now, advanceMs: 750,
        ranges: [{ start: 0, end: 1, startMs: 0, endMs: 200, precision: 'word' },
          { start: 1, end: 3, startMs: 200, endMs: 400, precision: 'word' },
          { start: 3, end: 4, startMs: 400, endMs: 600, precision: 'word' }] } }
    const wrapper = mount(FloatingCaption, { props: { caption } })
    mounted.push(wrapper)
    await vi.advanceTimersByTimeAsync(350)
    expect(wrapper.get('.floating-caption-focus').text()).toBe('乙')
    await wrapper.setProps({ caption: { ...caption, focusStart: 1, focusEnd: 3,
      playback: { ...caption.playback, receivedAt: performance.timeOrigin + performance.now(), positionMs: 220, advanceMs: 0 } } })
    await vi.advanceTimersByTimeAsync(1000)
    expect(wrapper.get('.floating-caption-focus').text()).toBe('😊')
    await wrapper.setProps({ caption: { ...caption, key: 'speech:replacement', text: '新', focusEnd: 1, playback: undefined } })
    await vi.advanceTimersByTimeAsync(1000)
    expect(wrapper.get('.floating-caption-focus').text()).toBe('新')
  })

  it('截图附件、工具消息、异常下标和空字幕在接收边界被丢弃', () => {
    const valid = { key: 'input:a', role: 'user', text: '你好', focusStart: 0, focusEnd: 2, active: true }
    expect(readFloatingCaption(valid)?.text).toBe('你好')
    for (const invalid of [null, {}, { ...valid, role: 'tool' }, { ...valid, text: null },
      { ...valid, attachments: [{ kind: 'screenshot' }] }, { ...valid, text: ' ' },
      { ...valid, focusEnd: NaN }, { ...valid, focusStart: -1 }, { ...valid, focusEnd: 99 }]) {
      expect(readFloatingCaption(invalid)).toBeNull()
    }
  })
})
