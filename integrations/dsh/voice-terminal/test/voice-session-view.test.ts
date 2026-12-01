import assert from 'node:assert/strict'
import test from 'node:test'
import type { ChatNodeStore, ChatSnapshot } from '@deepseek-ai/dsh-client-ui-chat/client'
import type { ConversationSnapshot } from '@deepseek-ai/dsh-client-ui-conversation/client'
import type { SessionBinding } from '@deepseek-ai/dsh-api-session-controller/client'
import { voiceSessionVisibility, voiceSessionBoundarySource } from '../src/client/voice-session-view.js'

function fixture() {
  const rows = new Map([
    ['old-user', { kind: 'user', anchorSeq: 2 }], ['old-tool', { kind: 'tool', anchorSeq: 8 }],
    ['boundary', { kind: 'voice-terminal-context', anchorSeq: 10 }],
    ['new-user', { kind: 'user', anchorSeq: 12 }], ['new-tool', { kind: 'tool', anchorSeq: 18 }],
  ])
  const nodes = { get: (key: string) => rows.get(key) } as ChatNodeStore
  const chat = { order: [...rows.keys()], nodes, navigation: { items: () => [
    { turn: 1, anchorKey: 'old-user' }, { turn: 2, anchorKey: 'new-user' },
  ] } } as ChatSnapshot
  const grouped = { entries: [{ kind: 'group', key: 'old' }, { kind: 'group', key: 'new' }],
    groupSource: (key: string) => ({ getSnapshot: () => ({ members: [{ key: key + '-tool' }] }) }) }
  const conversation = { views: { grouped: () => grouped } } as ConversationSnapshot
  return { chat, conversation, grouped }
}

test('当前会话的旧消息、工具组和回合导航一起退出显示，原始快照不变', () => {
  const f = fixture()
  const rules = voiceSessionVisibility('voice-session', 10, f.chat, f.conversation, [{ turn: 1, seq: 1 }, { turn: 2, seq: 11 }])
  for (const key of ['old-user', 'old-tool', 'boundary']) assert.ok(rules.includes(`[data-chat-node-key="${key}"]`))
  assert.ok(rules.includes('[data-chat-group-key="old"]'))
  assert.ok(rules.includes('nav button[data-index="0"]'))
  assert.ok(!rules.includes('[data-chat-node-key="new-user"]'))
  assert.ok(!rules.includes('[data-chat-group-key="new"]'))
  assert.equal(f.chat.order.length, 5)
  assert.ok(rules.startsWith('[data-conversation-session="voice-session"] [data-slot="conversation.view"]'))
})

test('历史分页未达到本轮起点时保留入口，刷新和补载后采用同一边界', () => {
  const f = fixture(), tail = { ...f.chat, order: ['new-user', 'new-tool'] }
  assert.ok(!voiceSessionVisibility('v', 10, tail, f.conversation, []).includes('[data-chat-history]'))
  const rules = voiceSessionVisibility('v', 10, f.chat, f.conversation, [])
  assert.ok(rules.includes('[data-chat-history]'))
  assert.equal(voiceSessionVisibility('v', 10, { ...f.chat }, f.conversation, []), rules)
  assert.equal(voiceSessionVisibility('ordinary', undefined, f.chat, f.conversation, []), '')
})

test('跨边界组保留本轮成员，规则仅作用于指定会话并正确转义标识', () => {
  const f = fixture()
  f.grouped.groupSource = () => ({ getSnapshot: () => ({ members: [{ key: 'old-tool' }, { key: 'new-tool' }] }) })
  const rules = voiceSessionVisibility('voice"\\<', 10, f.chat, f.conversation, [])
  assert.ok(!rules.includes('[data-chat-group-key='))
  assert.ok(rules.includes('[data-chat-node-key="old-tool"]'))
  assert.ok(rules.includes('voice\\22 \\5c \\3c '))
  assert.ok(!rules.includes('[data-chat-node-key="new-tool"]'))
})

test('根实例重建时从原始事件接续边界，旧投影和历史补载不会回退当前代次', () => {
  const events = new Set<() => void>(), projections = new Set<() => void>()
  let wire: unknown = null
  let window: unknown = { revision: 0, entries: [], change: { kind: 'replace', entries: [] } }
  const binding = { session: { projections: { faceOf: () => ({ getSnapshot: () => wire,
    subscribe: (listener: () => void) => { projections.add(listener); return () => { projections.delete(listener) } } }) } },
    eventSource: { getSnapshot: () => window,
      subscribe: (listener: () => void) => { events.add(listener); return () => { events.delete(listener) } } } } as SessionBinding
  const source = voiceSessionBoundarySource(binding)
  let changed = 0
  const dispose = source.subscribe(() => { changed++ })
  const boundary = { voice_session_id: 'voice-new', epoch: 2, record_start: 10 }
  const entry = { event: { type: 'user/message', data: { source: { voice_session_boundary: boundary } } } }
  window = { revision: 1, entries: [entry], change: { kind: 'append', entries: [entry] } }
  for (const listener of events) listener()
  assert.equal(source.getSnapshot(), boundary)
  assert.equal(changed, 1)
  wire = { voice_session_id: 'voice-old', epoch: 1, record_start: 0 }
  for (const listener of projections) listener()
  window = { revision: 2, entries: [], change: { kind: 'replace', entries: [] } }
  for (const listener of events) listener()
  assert.equal(source.getSnapshot(), boundary)
  assert.equal(changed, 1)
  dispose()
  assert.equal(events.size, 0); assert.equal(projections.size, 0)
  const reopened = voiceSessionBoundarySource(binding)
  wire = boundary
  assert.equal(reopened.getSnapshot(), boundary, '重新打开时直接读取持久投影基线')
})
