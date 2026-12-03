import { defineTool } from '@deepseek-ai/dsh-tools'
import type { ContentBlock } from '@deepseek-ai/dsh-llm'
import type { Context } from '../shared/services.js'
import type { Binding } from './contracts.js'
import type { ReadDeviceMaterials } from '../device-control/types.js'
import { row } from '../device-control/computer-view.js'
import type { Json } from '../shared/protocol.js'
import { compactProcessPage } from '../shared/voice-context-rendering.js'

/** The bound root owns one public reader across presearch reloads. Research workers keep their own tool. */
export function installMaterialReader(ctx: Context, binding: Binding, readDevice: ReadDeviceMaterials) {
  const media = new WeakMap<object, ContentBlock[]>()
  const tool = defineTool({ name: 'research_cards',
    description: '调研卡和设备资料。source=device 时用 list 查看设备，read 按 id 和 section 读取，窗口或应用清单返回可观察的短引用。省略来源沿用调研卡操作。',
    parameters: { input: { type: 'string', required: true, description: 'JSON 对象。设备 action=list 或 read；read 使用设备 id 及 section=overview/windows/apps/displays/cursor/processes/clipboard/audio_outputs。audio_outputs 列出可用扬声器、默认角色、当前音量百分比和静音状态。首页 offset 默认为 0，limit 默认取 100 条。续页沿用首次返回的 revision，把 next_offset 作为下一页的 offset。调研卡支持 list/read/create/update/merge/archive 及原 title、summary、body、kind、merge_ids、revision、archived、分页字段。' } },
    output: { schema: { type: 'object', additionalProperties: true }, render: (_args, value: Record<string, Json>) =>
      [{ type: 'text', text: JSON.stringify(compactProcessPage(value) ?? value) }] },
    async execute(args, exec) {
      if (!binding.handle || binding.handle.agent !== exec.agent) throw new Error('资料阅读仅供当前绑定的根代理。')
      const input = row(JSON.parse(args.input))
      if (input.source === 'device') {
        const { value, content } = await readDevice(input, exec)
        if (content) media.set(args, content)
        return value
      }
      if (input.source !== undefined && input.source !== 'research_card') throw new Error('未知资料来源。')
      const research = binding.researchCards
      if (!research) {
        if (input.action === 'list') return { enabled: false, cards: [] }
        throw new Error('独立预搜索模块未开启。')
      }
      if (input.source === undefined) return row(await research.execute(args, exec))
      delete input.source
      return row(await research.execute({ input: JSON.stringify(input) }, exec))
    } })
  ctx.tools.register({ ...tool, projectContent(exec, result) {
    if (!exec.arguments || typeof exec.arguments !== 'object') return undefined
    const content = media.get(exec.arguments)
    media.delete(exec.arguments)
    return content && !result.isError ? [...result.content, ...content] : undefined
  } })
}
