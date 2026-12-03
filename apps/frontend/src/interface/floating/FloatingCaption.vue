<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { FloatingCaption } from './floating-window'

const props = defineProps<{ caption: FloatingCaption /* caption（只包含语音文本的单行字幕）。 */ }>()
const viewport = ref<HTMLElement | null>(null) // viewport（单行可见区域）。
const focus = ref<HTMLElement | null>(null) // focus（当前识别或播报片段）。
const reading = ref<{ start: number; end: number } | null>(null)
const singleLine = computed(() => props.caption.text.replace(/[\r\n\t]/g, ' ')) // singleLine（单行正文）：保留字符串下标。
const parts = computed(() => ({
  before: singleLine.value.slice(0, reading.value?.start ?? props.caption.focusStart),
  current: singleLine.value.slice(reading.value?.start ?? props.caption.focusStart, reading.value?.end ?? props.caption.focusEnd),
  after: singleLine.value.slice(reading.value?.end ?? props.caption.focusEnd),
}))
let previousKey = ''
let observer: ResizeObserver | undefined
let animation: number | undefined
let animationGeneration = 0
let previousFrame = 0

function stopAnimation() {
  animationGeneration++
  if (animation !== undefined) cancelAnimationFrame(animation)
  animation = undefined
}

function advancePlayback() {
  stopAnimation()
  const playback = props.caption.playback
  reading.value = null
  if (!playback || !props.caption.active || document.hidden) return
  const generation = animationGeneration
  previousFrame = performance.now()
  const reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
  const frame = async (now: number) => {
    if (generation !== animationGeneration) return
    const elapsed = Math.max(0, performance.timeOrigin + now - playback.receivedAt)
    const position = playback.positionMs + Math.min(elapsed, playback.advanceMs)
    let range = playback.ranges[0]
    for (const candidate of playback.ranges) {
      if (candidate.startMs > position) break
      range = candidate
    }
    if (range) reading.value = { start: range.start, end: range.end }
    await nextTick()
    if (generation !== animationGeneration || !viewport.value || !focus.value) return
    const target = Math.max(0, Math.min(focus.value.offsetLeft + focus.value.offsetWidth / 2
      - viewport.value.clientWidth / 2, viewport.value.scrollWidth - viewport.value.clientWidth))
    const distance = target - viewport.value.scrollLeft
    viewport.value.scrollLeft = reducedMotion || previousKey !== props.caption.key ? target
      : viewport.value.scrollLeft + distance * (1 - Math.exp(-(now - previousFrame) / 80))
    previousFrame = now
    previousKey = props.caption.key
    if (!document.hidden && (elapsed < playback.advanceMs || (!reducedMotion && Math.abs(distance) > .5))) {
      animation = requestAnimationFrame(frame)
    } else animation = undefined
  }
  animation = requestAnimationFrame(frame)
}

function centerFocus() {
  if (props.caption.playback) { advancePlayback(); return }
  stopAnimation()
  reading.value = null
  if (!viewport.value || !focus.value) return
  const target = focus.value.offsetLeft + focus.value.offsetWidth / 2 - viewport.value.clientWidth / 2
  const left = Math.max(0, Math.min(target, viewport.value.scrollWidth - viewport.value.clientWidth))
  const behavior = previousKey === props.caption.key && !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'smooth' : 'instant'
  previousKey = props.caption.key
  if (typeof viewport.value.scrollTo === 'function') viewport.value.scrollTo({ left, behavior })
  else viewport.value.scrollLeft = left
}

watch(() => [props.caption.key, props.caption.text, props.caption.focusStart, props.caption.focusEnd, props.caption.active,
  props.caption.playback?.revision, props.caption.playback?.receivedAt,
  props.caption.playback?.positionMs, props.caption.playback?.advanceMs],
  () => { void nextTick(centerFocus) }, { immediate: true, flush: 'post' })
onMounted(() => {
  document.addEventListener('visibilitychange', centerFocus)
  if (typeof ResizeObserver === 'undefined' || !viewport.value) return
  observer = new ResizeObserver(centerFocus)
  observer.observe(viewport.value)
})
onBeforeUnmount(() => {
  observer?.disconnect()
  stopAnimation()
  document.removeEventListener('visibilitychange', centerFocus)
})
</script>

<template>
  <!-- floating-caption（悬浮字幕）：同一文本区域用于识别和播报。 -->
  <article class="floating-caption" :class="`floating-caption-${caption.role}`"
    :aria-label="caption.role === 'user' ? '你的语音字幕' : '助手的语音字幕'" role="status">
    <div ref="viewport" class="floating-caption-viewport">
      <span class="floating-caption-track"><span>{{ parts.before }}</span><span ref="focus" class="floating-caption-focus">{{ parts.current }}</span><span>{{ parts.after }}</span></span>
    </div>
  </article>
</template>
