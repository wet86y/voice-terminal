<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import CaptionLine from './FloatingCaption.vue'
import type { FloatingCaption } from './floating-window'
import FloatingDisplayDocument from './FloatingDisplayDocument.vue'
import ApprovalActions from '../ApprovalActions.vue'
import NoticeMessage from '../NoticeMessage.vue'
import type { ApprovalDecision, ApprovalPrompt } from '../approval'
import {
  APPROVAL_HEIGHT, DISPLAY_BOUNDS, NOTICE_HEIGHT, displayClockStatus, parseFloatingDisplay, setDisplayFocus, startDisplayClock,
  type DisplayClock, type DisplayDocument, type DisplayEvent, type DisplayFrame, type DisplayRequest, type FloatingNotifications,
} from './floating-display'

const props = defineProps<{
  generation: number | null
  caption?: FloatingCaption | null
  request: DisplayRequest | null // request（当前正文与时长）。
  dragging?: boolean
  frame?: DisplayFrame | null // frame（固定画布内的卡片区域）。
  notifications?: FloatingNotifications | null
  resolveImage: (reference: string) => string // resolveImage（解析当前窗口可加载的图片引用）。
  dispatch: (event: DisplayEvent) => Promise<{ visible: number | null; focused: boolean } | null> // dispatch（向宿主报告状态并取得实际回执）。
}>()
const emit = defineEmits<{ approval: [approvalId: string, runSeq: number, decision: ApprovalDecision] }>()
const measure = ref<HTMLElement | null>(null) // measure（按紧凑尺寸排版的测量区域）。
const candidate = shallowRef<DisplayDocument | null>(null)
const current = shallowRef<{ id: number; document: DisplayDocument; font: number } | null>(null)
const caption = shallowRef<FloatingCaption | null>(null)
const focused = ref(false)
const timeBorder = ref<HTMLElement | null>(null)
const card = ref<HTMLElement | null>(null)
const approvalQueue = shallowRef<{ pending: ApprovalPrompt[]; processed: number }>({ pending: [], processed: 0 })
const approval = computed(() => approvalQueue.value.pending[0])
const approvalPosition = computed(() => approvalQueue.value.processed + 1)
const approvalTotal = computed(() => approvalQueue.value.processed + approvalQueue.value.pending.length)
const approvalError = computed(() => {
  const error = props.notifications?.error
  return error && error.approvalId === approval.value?.approvalId && error.runSeq === approval.value.runSeq ? error.text : ''
})
const message = computed(() => props.notifications?.message)
const empty = computed(() => !current.value && !caption.value && !approval.value && !message.value)
let clock: DisplayClock | null = null
let tickTimer: ReturnType<typeof setTimeout> | undefined
let captionTimer: ReturnType<typeof setTimeout> | undefined
let borderAnimation: Animation | undefined
let hoverSequence = Promise.resolve()

function approvalKey(item: ApprovalPrompt) {
  return `${item.runSeq}:${item.approvalId}`
}

// 以收到的第一份待批列表为顺序，未结算的操作不会因后续快照的顺序改变而跳项。
watch([() => props.generation, () => props.notifications?.approvals], ([generation, incoming], [previousGeneration]) => {
  const previous = approvalQueue.value
  if (generation == null || !incoming?.length) {
    approvalQueue.value = { pending: [], processed: 0 }
    return
  }
  if (generation !== previousGeneration || previous.pending[0]?.runSeq !== incoming[0].runSeq) {
    approvalQueue.value = { pending: incoming, processed: 0 }
    return
  }
  const remaining = new Map(incoming.map(item => [approvalKey(item), item]))
  const pending: ApprovalPrompt[] = []
  for (const item of previous.pending) {
    const key = approvalKey(item)
    const updated = remaining.get(key)
    if (updated) pending.push(updated)
    remaining.delete(key)
  }
  const processed = previous.processed + previous.pending.length - pending.length
  approvalQueue.value = { pending: [...pending, ...remaining.values()], processed }
}, { immediate: true })

// 逐字段比较字幕，音量、布局和回执更新不会延长上一行的停留。
watch([
  () => props.generation, () => props.caption?.key, () => props.caption?.role, () => props.caption?.text,
  () => props.caption?.focusStart, () => props.caption?.focusEnd, () => props.caption?.active,
], ([generation], previous) => {
  clearTimeout(captionTimer)
  if (generation == null || generation !== previous[0]) caption.value = null
  if (generation == null) return
  if (props.caption) caption.value = props.caption
  if (caption.value && !props.caption?.active) {
    captionTimer = setTimeout(() => { caption.value = null }, 2500)
  }
}, { immediate: true })

watch([() => props.generation, () => Boolean(caption.value)], ([generation, shown]) => {
  if (generation != null) void props.dispatch({ kind: 'caption_presence', generation, shown })
}, { immediate: true })

const captionHeight = 32
const captionWidth = 126
const cardStyle = computed(() => {
  const frame = props.frame
  const bodyTop = caption.value ? captionHeight : 0
  const approvalTop = bodyTop + (current.value ? DISPLAY_BOUNDS.height : 0)
  const noticeTop = approvalTop + (approval.value ? APPROVAL_HEIGHT : 0)
  const width = frame?.width ?? (current.value || approval.value || message.value ? DISPLAY_BOUNDS.width : caption.value ? captionWidth : 1)
  const height = frame?.height ?? Math.max(1, noticeTop + (message.value ? NOTICE_HEIGHT : 0))
  const scale = frame?.scale ?? 1
  const originX = frame?.origin_x ?? 0
  const originY = frame?.origin_y ?? 0
  // 宿主给出缩放后的左上角，CSS 绕球侧轴心缩放；只补偿该轴心引入的位移。
  return {
    '--card-x': ((frame?.x ?? 0) + (scale - 1) * originX) + 'px',
    '--card-y': ((frame?.y ?? 0) + (scale - 1) * originY) + 'px',
    '--origin-x': originX + 'px', '--origin-y': originY + 'px', '--card-scale': scale,
    '--card-width': width + 'px', '--card-height': height + 'px',
    '--approval-height': APPROVAL_HEIGHT + 'px', '--notice-height': NOTICE_HEIGHT + 'px',
    '--body-top': bodyTop + 'px', '--approval-top': approvalTop + 'px', '--notice-top': noticeTop + 'px',
  }
})

function decide(decision: ApprovalDecision) {
  if (!approval.value) return
  emit('approval', approval.value.approvalId, approval.value.runSeq, decision)
}

function disableLeavingSection(element: Element) {
  if (element instanceof HTMLElement) element.inert = true
}

function enableEnteringSection(element: Element) {
  if (element instanceof HTMLElement) element.inert = false
}

function chooseFont(element: HTMLElement, document: DisplayDocument) {
  for (const pixels of [18, 16, 14]) {
    element.style.setProperty('--display-selected-font', pixels + 'px')
    if (element.getBoundingClientRect().height > DISPLAY_BOUNDS.height || element.scrollWidth > DISPLAY_BOUNDS.width) continue
    let lines = 0
    for (const line of element.querySelectorAll('.floating-display-line')) {
      const height = Number.parseFloat(getComputedStyle(line).lineHeight)
      lines += Math.max(1, Math.round(line.getBoundingClientRect().height / height))
    }
    if (lines <= document.lineLimit) return pixels
  }
  throw new Error('在紧凑展示框内排不下，请缩短正文或图注。')
}

async function decodeImage(image: HTMLImageElement, signal: AbortSignal) {
  let timeout: ReturnType<typeof setTimeout> | undefined
  let interrupt: (() => void) | undefined
  try {
    await Promise.race([
      image.decode(),
      new Promise<never>((_, reject) => {
        interrupt = () => reject(new Error('本次图片加载已取消。'))
        signal.addEventListener('abort', interrupt, { once: true })
        timeout = setTimeout(() => reject(new Error('图片加载超时。')), 3000)
      }),
    ])
  } catch {
    throw new Error('图片加载失败，请检查图片地址。')
  } finally {
    clearTimeout(timeout)
    if (interrupt) signal.removeEventListener('abort', interrupt)
  }
}

function clearCardSelection() {
  const selection = window.getSelection()
  if (selection && !selection.isCollapsed && card.value?.contains(selection.anchorNode)) {
    selection.removeAllRanges()
  }
}

watch(() => props.dragging, dragging => { if (dragging) clearCardSelection() })

function leaveCard(event: PointerEvent) {
  if (!event.buttons) clearCardSelection()
  setFocus(false)
}

function clear() {
  clearCardSelection()
  clearTimeout(tickTimer)
  current.value = null
  clock = null
  focused.value = false
  borderAnimation?.cancel()
}

function updateClock() {
  clearTimeout(tickTimer)
  borderAnimation?.cancel()
  if (!clock || !current.value) return
  const timer = clock
  const id = current.value.id
  // 合成层绘制倒计时边框，脚本只在到期时唤醒。
  void nextTick(() => {
    if (clock !== timer || !timeBorder.value) return
    const now = performance.now()
    const remaining = Math.max(0, timer.deadline - now)
    if (timer.focused) return
    const ratio = displayClockStatus(timer, now).ratio
    borderAnimation = timeBorder.value.animate?.([{ opacity: ratio }, { opacity: 0 }],
      { duration: remaining, fill: 'forwards' })
    tickTimer = setTimeout(async () => {
      if (clock !== timer || current.value?.id !== id) return
      await props.dispatch({ kind: 'display_status', id, status: 'expired' })
      if (clock === timer && current.value?.id === id) clear()
    }, remaining)
  })
}

function setFocus(next: boolean) {
  if (!clock || !current.value || clock.focused === next) return
  clock = setDisplayFocus(clock, next, performance.now())
  const id = current.value.id
  focused.value = next
  updateClock()
  // 同一个窗口的连续移入和移出按原顺序调整原生窗口。
  hoverSequence = hoverSequence.then(async () => {
    if (current.value?.id === id) await props.dispatch({ kind: 'hover', id, focused: next })
  })
}

async function prepare(request: DisplayRequest, signal: AbortSignal) {
  try {
    const document = parseFloatingDisplay(request.content, props.resolveImage)
    candidate.value = document
    await nextTick()
    if (signal.aborted || !measure.value) return
    const font = chooseFont(measure.value, document)
    const image = measure.value.querySelector('img')
    if (image) await decodeImage(image, signal)
    if (signal.aborted) return
    const result = await props.dispatch({ kind: 'display_status', id: request.id, status: 'visible' })
    if (signal.aborted || result?.visible !== request.id) return
    const keepFocus = focused.value || result.focused || Boolean(card.value?.matches(':hover'))
    clearCardSelection()
    current.value = { id: request.id, document, font }
    focused.value = keepFocus
    clock = startDisplayClock(performance.now(), request.duration_seconds, keepFocus)
    updateClock()
    if (keepFocus !== result.focused) await props.dispatch({ kind: 'hover', id: request.id, focused: keepFocus })
  } catch (error) {
    if (!signal.aborted) {
      const reason = error instanceof Error ? error.message : '图文排版未通过校验。'
      await props.dispatch({ kind: 'display_status', id: request.id, status: 'rejected', reason })
    }
  } finally {
    if (!signal.aborted) candidate.value = null
  }
}

watch(() => props.request?.id, (_id, _old, onCleanup) => {
  const request = props.request
  if (!request) {
    clear()
    candidate.value = null
    return
  }
  const controller = new AbortController()
  onCleanup(() => controller.abort())
  void prepare(request, controller.signal)
}, { immediate: true })
onBeforeUnmount(() => { clearTimeout(captionTimer); clear() })
</script>

<template>
  <article ref="card" class="floating-display-card" :class="{ empty, dragging }"
    :aria-hidden="empty" :inert="empty" :aria-label="approval || message ? '悬浮卡片' : current ? '图文展示' : '语音字幕'" :style="cardStyle"
    @pointerenter="setFocus(true)" @pointerleave="leaveCard">
    <div class="floating-card-content">
      <Transition name="floating-content">
        <CaptionLine v-if="caption" :caption="caption" />
      </Transition>
      <Transition name="floating-content">
        <div v-if="current" class="floating-display-body" :class="{ 'with-divider': caption }"
          :style="{ '--display-selected-font': current.font + 'px' }">
          <FloatingDisplayDocument :document="current.document" />
        </div>
      </Transition>
      <Transition name="floating-content" @before-leave="disableLeavingSection" @before-enter="enableEnteringSection">
        <section v-if="approval" class="floating-approval" :class="{ 'with-divider': current || caption }" aria-label="待决权限审批">
          <header>
            <strong>需要授权</strong>
            <span class="floating-approval-progress" role="status"
              :aria-label="`当前第 ${approvalPosition} 项审批，共 ${approvalTotal} 项`">{{ approvalPosition }}/{{ approvalTotal }}</span>
          </header>
          <div :key="approvalKey(approval)" class="floating-approval-text" tabindex="0" aria-label="审批操作详情">
            <p>{{ approval.text }}</p>
            <p v-if="approvalError" class="floating-approval-error" role="alert">{{ approvalError }}</p>
          </div>
          <ApprovalActions :busy="!!notifications?.busy" :continuous="!!notifications?.continuous" :category="approval.category" :device-id="approval.deviceId" @decide="decide" />
        </section>
      </Transition>
      <Transition name="floating-content">
        <NoticeMessage v-if="message" class="floating-system-message" :class="{ 'with-divider': current || caption || approval }"
          :text="message.text" :fading="message.fading" />
      </Transition>
    </div>
    <span v-show="current" ref="timeBorder" class="floating-time-border" aria-hidden="true" />
  </article>
  <div v-if="candidate" ref="measure" class="floating-display-measure" aria-hidden="true">
    <FloatingDisplayDocument :document="candidate" />
  </div>
</template>

<style>
:root, html, body, #app { margin: 0; min-width: 0; min-height: 0; width: 100%; height: 100%; overflow: hidden; background: transparent; }
.floating-display-card, .floating-display-measure { --card-inline: 12px; }
.floating-display-card {
  --card-ease: cubic-bezier(.3333, 1, .6667, 1);
  position: absolute;
  inset: 0 auto auto 0;
  width: var(--card-width);
  height: var(--card-height);
  border-radius: 10px;
  background: var(--panel-soft);
  color: var(--text);
  isolation: isolate;
  translate: var(--card-x) var(--card-y);
  transform-origin: var(--origin-x) var(--origin-y);
  transform: scale(var(--card-scale));
  transition: translate var(--position-duration, var(--duration)) var(--card-ease),
    transform-origin var(--position-duration, var(--duration)) var(--card-ease),
    transform var(--duration) var(--card-ease), width var(--duration) var(--card-ease),
    height var(--duration) var(--card-ease), opacity 140ms;
}
.floating-display-card.dragging { --position-duration: 0ms; user-select: none; }
.floating-display-card.empty { opacity: 0; pointer-events: none; }
.floating-card-content, .floating-display-card::after, .floating-time-border {
  position: absolute;
  inset: 0;
  border-radius: inherit;
}
.floating-card-content { overflow: clip; }
.floating-display-card::after, .floating-time-border {
  border: 1px solid var(--line-strong);
  pointer-events: none;
}
.floating-display-card::after { content: ''; }
.floating-time-border { z-index: 1; border-color: var(--accent); }
.floating-card-content .with-divider::before {
  content: '';
  position: absolute;
  inset: 0 var(--card-inline) auto;
  height: 1px;
  background: var(--line);
  pointer-events: none;
}
.floating-caption {
  position: absolute;
  inset: 0 auto auto 0;
  box-sizing: border-box;
  width: var(--card-width);
  height: 32px;
  padding: 7px var(--card-inline);
  color: var(--muted);
}
.floating-caption-viewport { overflow: hidden; white-space: pre; font-size: var(--font-body); line-height: 18px; scrollbar-width: none; }
.floating-caption-track { position: relative; display: inline-block; white-space: pre; }
.floating-caption-focus { display: inline-block; color: var(--text); }
.floating-caption-user .floating-caption-focus { color: var(--accent); }
.floating-display-body, .floating-display-measure {
  box-sizing: border-box;
  width: 256px;
  padding: 11px var(--card-inline);
  --display-font-size: var(--display-selected-font, var(--font-section));
}
.floating-display-body {
  position: absolute;
  inset: 0 auto auto 0;
  height: 160px;
  display: grid;
  align-content: center;
  translate: 0 var(--body-top);
  transition: translate var(--duration) var(--card-ease), opacity 120ms;
}
.floating-display-measure { position: absolute; inset: 0 auto auto 0; visibility: hidden; pointer-events: none; }
.floating-approval, .floating-system-message {
  position: absolute;
  inset: 0 auto auto 0;
  width: 256px;
  box-sizing: border-box;
  font-size: var(--font-body);
  transition: translate var(--duration) var(--card-ease), opacity var(--notice-fade-duration, 120ms);
}
.floating-approval {
  height: var(--approval-height);
  translate: 0 var(--approval-top);
  display: grid;
  grid-template-rows: auto minmax(0, 1fr) auto;
  gap: 6px;
  padding: 10px var(--card-inline) 9px;
}
.floating-approval header { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.floating-approval header strong { font-size: var(--font-section); }
.floating-approval-progress { color: var(--muted); font-variant-numeric: tabular-nums; }
.floating-approval-text { overflow: auto; overflow-wrap: anywhere; white-space: pre-wrap; }
.floating-approval-text p { margin: 0; }
.floating-approval-text:focus-visible { outline-offset: -2px; }
.floating-approval-error { color: var(--danger); }
.floating-approval .trace-permission-actions { padding-top: 0; }
.floating-approval .trace-permission-actions button { min-height: var(--compact-control-height); }
.floating-system-message {
  height: var(--notice-height);
  translate: 0 var(--notice-top);
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px var(--card-inline);
  overflow-wrap: anywhere;
}
.floating-system-message > span:first-child { color: var(--mint); }
.floating-content-enter-active, .floating-content-leave-active {
  transition: translate var(--duration) var(--card-ease), opacity 120ms;
}
.floating-content-enter-from, .floating-content-leave-to { opacity: 0; }
@media (prefers-reduced-motion: reduce) {
  .floating-display-card, .floating-display-card * { transition: none; }
}
</style>
