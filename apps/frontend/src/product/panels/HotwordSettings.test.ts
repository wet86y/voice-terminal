// @vitest-environment jsdom
import { mount, flushPromises } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { productApi } from '../api'
import { useHotwordSettings } from '../useHotwordSettings'
import HotwordSettings from './HotwordSettings.vue'
import { exportHotwordText } from '../hotwords'

let controls: ReturnType<typeof useHotwordSettings> // controls（共享页面草稿）。
vi.mock('../product-context', () => ({ useProductContext: () => controls }))

describe('HotwordSettings（热词编辑页）', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    controls = useHotwordSettings(vi.fn())
    vi.spyOn(productApi, 'hotwords').mockResolvedValue({ settings: { enabled: true, stream_enabled: true, threshold: .85,
      entries: [{ word: 'Claude', aliases: ['克劳得'], blacklist: [] }] }, status: 'empty' })
  })

  it('编辑与切换页面保留草稿，保存提交目标词和别名', async () => {
    const save = vi.spyOn(productApi, 'saveHotwords').mockImplementation(async value => ({
      settings: { enabled: true, stream_enabled: true, threshold: .85, ...value }, message: '已保存',
    }))
    const wrapper = mount(HotwordSettings)
    await flushPromises()
    await wrapper.get('[aria-label="目标词 1"]').setValue('Claude Code')
    await wrapper.get('[aria-label="读音或别名 1"]').setValue('克劳得代码；克劳德代码')
    expect(wrapper.text()).toContain('有未保存的修改')
    wrapper.unmount()
    const reopened = mount(HotwordSettings)
    await flushPromises()
    expect((reopened.get('[aria-label="目标词 1"]').element as HTMLInputElement).value).toBe('Claude Code')
    await reopened.get('.hotword-save button').trigger('click')
    await flushPromises()
    expect(save).toHaveBeenCalledWith({ enabled: true, stream_enabled: true, threshold: .85,
      entries: [{ word: 'Claude Code', aliases: ['克劳得代码', '克劳德代码'], blacklist: [] }] })
    expect(reopened.text()).not.toContain('有未保存的修改')
    reopened.unmount()
  })
  it('服务端更新后补读未编辑的热词，未提交的输入不会被后台刷新覆盖', async () => {
    const wrapper = mount(HotwordSettings); await flushPromises()
    const read = vi.mocked(productApi.hotwords)
    read.mockResolvedValue({ settings: { enabled: false, stream_enabled: true, threshold: .8,
      entries: [{ word: '服务端词条', aliases: [], blacklist: [] }] }, status: 'ready' })
    await controls.refreshHotwords(); await flushPromises()
    expect(controls.hotwordForm.enabled).toBe(false)
    expect(controls.hotwordForm.entries[0].word).toBe('服务端词条')
    await wrapper.get('[aria-label="目标词 1"]').setValue('未提交编辑')
    read.mockClear()
    await controls.refreshHotwords()
    expect(read).not.toHaveBeenCalled()
    expect(controls.hotwordForm.entries[0].word).toBe('未提交编辑')
    wrapper.unmount()
  })

  it('JSON 编辑只提交词表，接收其它客户端的开关变更并保留本页门槛草稿', async () => {
    await controls.loadHotwords()
    controls.hotwordForm.threshold = .9
    await controls.loadHotwordJson()
    controls.hotwordJsonText.value = '[{"word":"示例"}]'
    const entries = [{ word: '示例', aliases: [], blacklist: [] }]
    const save = vi.spyOn(productApi, 'saveHotwords').mockResolvedValue({
      settings: { enabled: false, stream_enabled: true, threshold: .85, entries }, message: '已保存',
    })
    vi.mocked(productApi.hotwords).mockClear()
    expect(await controls.saveHotwordJson()).toBe(true)
    expect(save).toHaveBeenCalledWith({ entries })
    expect(productApi.hotwords).not.toHaveBeenCalled()
    expect(controls.hotwordForm).toEqual({ enabled: false, stream_enabled: true, threshold: .9, entries })
    expect(controls.hotwordDirty.value).toBe(true)
  })

  it('导入合并相同目标，解析失败保留现有词表，试测不保存', async () => {
    const wrapper = mount(HotwordSettings)
    await flushPromises()
    const importer = vi.spyOn(productApi, 'importHotwords').mockResolvedValue({ entries: [
      { word: 'Claude', aliases: ['克劳德'], blacklist: ['天气'] },
      { word: '科大讯飞', aliases: [], blacklist: [] },
    ] })
    await controls.importHotwords('导入样本')
    expect(controls.hotwordForm.entries).toHaveLength(1)
    expect(controls.hotwordImportPreview.value).toHaveLength(2)
    controls.applyHotwordImport()
    expect(controls.hotwordForm.entries).toHaveLength(2)
    expect(controls.hotwordForm.entries[0].aliases).toEqual(['克劳得', '克劳德'])
    importer.mockRejectedValue(new Error('第 1 行格式无效'))
    await controls.importHotwords('错误样本')
    expect(controls.hotwordForm.entries).toHaveLength(2)
    expect(wrapper.text()).toContain('第 1 行格式无效')
    const save = vi.spyOn(productApi, 'saveHotwords')
    const preview = vi.spyOn(productApi, 'previewHotwords').mockResolvedValue({ text: 'Claude。', raw_text: '克劳得。',
      matches: [{ original: '克劳得', replacement: 'Claude', score: 1 }], elapsed_ms: 2, status: 'corrected' })
    // testHotwords（试测状态逻辑）：当前页面已改用完整词表编辑弹窗，不再渲染旧试测面板。
    controls.hotwordTestText.value = '克劳得。'
    await controls.testHotwords()
    expect(preview).toHaveBeenCalledWith(controls.hotwordForm, '克劳得。')
    expect(controls.hotwordPreview.value?.text).toBe('Claude。')
    expect(save).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('别名仅触发输入事件后切页，仍保留内容和尾部分隔符', async () => {
    const wrapper = mount(HotwordSettings)
    await flushPromises()
    const input = wrapper.get('[aria-label="读音或别名 1"]')
    ;(input.element as HTMLInputElement).value = '新的读音； '
    await input.trigger('input')
    wrapper.unmount()
    const reopened = mount(HotwordSettings)
    await flushPromises()
    expect((reopened.get('[aria-label="读音或别名 1"]').element as HTMLInputElement).value).toBe('新的读音； ')
    expect(controls.hotwordForm.entries[0].aliases).toEqual(['新的读音'])
    reopened.unmount()
  })

  it('保留词内斜杠和空格，支持标签删除及独立流式开关', async () => {
    const wrapper = mount(HotwordSettings)
    await flushPromises()
    await wrapper.get('[aria-label="读音或别名 1"]').setValue('I/O；open source、中文别名')
    expect(controls.hotwordForm.entries[0].aliases).toEqual(['I/O', 'open source', '中文别名'])
    await wrapper.get('[aria-label="移除别名 I/O"]').trigger('click')
    expect(controls.hotwordForm.entries[0].aliases).toEqual(['open source', '中文别名'])
    const switches = wrapper.findAll('[role="switch"]')
    await switches[1].setValue(false)
    expect(controls.hotwordForm.enabled).toBe(true)
    expect(controls.hotwordForm.stream_enabled).toBe(false)
    wrapper.unmount()
  })

  it('CSV（逗号分隔文件）导出按标准转义逗号、引号及完整短语', () => {
    expect(exportHotwordText([{ word: 'a,"b"', aliases: ['open source', 'I/O'], blacklist: [] }]))
      .toBe('热词,别名,排除词\r\n"a,""b""","open source；I/O",""')
  })
})
