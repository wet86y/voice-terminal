import { isCompactCheckpointSource, toolPairingBalancedAfter, toolPairingBalancedBefore } from '@deepseek-ai/dsh-compaction'
import type { Session, SessionSeq } from '@deepseek-ai/dsh-session'
import type { UserMessage } from '@deepseek-ai/dsh-llm'
import type { NodeRange } from '../shared/compaction.js'
import { record } from '../shared/json-record.js'
import { INPUT_MARKER } from './adapter.js'

/** 仅排列本轮待提交批次；必需运行提醒保留，版本化研究问题位于用户材料末尾。 */
export function orderResearchMessages(messages: UserMessage[]): UserMessage[] {
  const input = messages.findLast(message => message.source.kind === 'plugin:voice-terminal-presearch'
    && message.content.some(block => block.type === 'text' && block.text.startsWith(INPUT_MARKER)))
  if (!input || messages.at(-1) === input) return messages
  return [...messages.filter(message => message !== input), input]
}

function checkpoint(session: Session, seq: SessionSeq): boolean {
  const event = session.eventAt(seq)
  return event?.type === 'user/message' && isCompactCheckpointSource(event.data.source)
}

function hasHostedEvidence(session: Session, seq: SessionSeq): boolean {
  const event = session.eventAt(seq)
  if (event?.type !== 'assistant/message') return false
  const blocks = record(record(event.data.message.source.replayState).response).content_blocks
  return Array.isArray(blocks) && blocks.some(block =>
    ['server_tool_use', 'web_search_tool_result', 'web_fetch_tool_result'].includes(String(record(block).type)))
}

/** A replacement checkpoint can have a newer log seq while still occupying a pre-task surface position. */
export function cardTaskStart(session: Session, after: number): number {
  return session.surface.nodes.findIndex((seq, index) => seq > after
    && !(index === 0 && session.eventAt(seq)?.type === 'system/message') && !checkpoint(session, seq))
}

/** Keep the current versioned research input, and never mix committed history with reversible task steps. */
export function cardCompactionRange(session: Session, after: number | undefined, start: SessionSeq, end: SessionSeq): NodeRange | undefined {
  if (after === undefined) return { start, end }
  const nodes = session.surface.nodes, task = cardTaskStart(session, after)
  if (task < 0) return { start, end }
  const first = nodes.indexOf(start), last = nodes.indexOf(end)
  const balanced = (from: number, to: number): NodeRange | undefined => {
    while (from <= to && !toolPairingBalancedBefore(session, nodes[from]!)) from++
    while (from <= to && !toolPairingBalancedAfter(session, nodes[to]!)) to--
    if (from <= to && (from < to || !checkpoint(session, nodes[from]!))) return { start: nodes[from]!, end: nodes[to]! }
    return undefined
  }
  const prior = balanced(first, Math.min(last, task - 1))
  if (prior) return prior
  // A task may take many tool steps. Its current phase input still controls documents, deadlines and tool availability.
  const input = nodes.findLastIndex((seq, index) => {
    if (index < task) return false
    const event = session.eventAt(seq)
    return event?.type === 'user/message' && event.data.source.kind === 'plugin:voice-terminal-presearch'
      && event.data.content.some(block => block.type === 'text' && block.text.startsWith(INPUT_MARKER))
  })
  if (input < task) return undefined
  let from = Math.max(first, input + 1)
  // Signed hosted exchanges are still needed for provider replay in this phase. Compact closed local steps between them.
  for (let index = from; index <= last; index++) {
    if (!hasHostedEvidence(session, nodes[index]!)) continue
    const beforeEvidence = balanced(from, index - 1)
    if (beforeEvidence) return beforeEvidence
    from = index + 1
  }
  return balanced(from, last)
}
