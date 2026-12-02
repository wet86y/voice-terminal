<script setup lang="ts">
import { computed } from 'vue'
import type { ResponseLatencySnapshot, ResponseLatencyStage } from '../types'
import SettingsPageHeader from './SettingsPageHeader.vue'

const props = defineProps<{ snapshot: ResponseLatencySnapshot | null; connected: boolean; active: boolean }>()

const stages: ReadonlyArray<{ key: ResponseLatencyStage; name: string; range: string; icon: string }> = [
  { key: 'recognition', name: '语音识别耗时', range: '开始说话 → 识别出首字',
    icon: 'M9 6a3 3 0 0 1 6 0v6a3 3 0 0 1-6 0z M6 11v1a6 6 0 0 0 12 0v-1 M12 18v3 M9 21h6' },
  { key: 'inference', name: '模型推理耗时', range: '触发回复的识别结果就绪 → 首段可播文字',
    icon: 'M6 4h12a3 3 0 0 1 3 3v7a3 3 0 0 1-3 3h-7l-5 4v-4a3 3 0 0 1-3-3V7a3 3 0 0 1 3-3z M7 9h10 M7 13h6' },
  { key: 'synthesis', name: '语音合成耗时', range: '首段可播文字 → 合成首音就绪',
    icon: 'M3 10v4 M7.5 6v12 M12 3v18 M16.5 7v10 M21 10v4' },
  { key: 'playback', name: '等待播放耗时', range: '合成首音就绪 → 播放器输出首帧',
    icon: 'M3 9h4l5-4v14l-5-4H3z M16 8a6 6 0 0 1 0 8 M19 5a10 10 0 0 1 0 14' },
]
const live = computed(() => props.connected && props.active ? props.snapshot : null)
const rows = computed(() => stages.map(stage => ({ ...stage, sample: live.value?.stages[stage.key] })))
const status = computed(() => {
  if (!props.connected) return '语音服务未连接'
  if (!props.active) return '会话未开始'
  return live.value ? `本次会话 · 第 ${live.value.turn} 轮` : '等待本轮输入'
})
const milliseconds = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 0 })
const insight = computed(() => {
  const hold = live.value?.hold_ms
  if (hold != null && hold >= 1) return `首音就绪后，本轮有 ${milliseconds.format(hold)} ms 用于等待播放放行。`
  let largest = 0
  let name = ''
  for (const { name: stage, sample } of rows.value) {
    if (sample?.latest_ms == null || sample.average_ms == null) continue
    const extra = Math.round(sample.latest_ms - sample.average_ms)
    if (extra > largest) { largest = extra; name = stage }
  }
  return name ? `本轮${name}比本次会话均值多 ${milliseconds.format(largest)} ms。` : ''
})
</script>

<template>
  <section class="response-monitor" aria-labelledby="response-latency-title">
    <SettingsPageHeader section="latency" title-id="response-latency-title">
      <template #actions>
        <span class="monitor-status" :class="{ live: connected && active }" role="status">
          <i aria-hidden="true"></i>{{ status }}
        </span>
      </template>
    </SettingsPageHeader>
    <div class="metric-grid">
      <article v-for="row in rows" :key="row.key" class="latency-stage" :class="row.key"
        :aria-labelledby="`latency-${row.key}`">
        <header>
          <span class="metric-icon" aria-hidden="true">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"
              stroke-linecap="round" stroke-linejoin="round"><path :d="row.icon" /></svg>
          </span>
          <h3 :id="`latency-${row.key}`">{{ row.name }}</h3>
          <span class="sample-count">{{ row.sample?.count ?? 0 }} 个样本</span>
        </header>
        <p class="metric-range">{{ row.range }}</p>
        <dl class="latest">
          <dt>最新一轮</dt>
          <dd>{{ row.sample?.latest_ms != null ? milliseconds.format(row.sample.latest_ms) : '—' }}<small v-if="row.sample?.latest_ms != null">ms</small></dd>
        </dl>
        <dl v-if="row.sample?.average_ms != null && row.sample.max_ms != null" class="metric-summary">
          <div><dt>平均值</dt><dd>{{ milliseconds.format(row.sample.average_ms) }} <small>ms</small></dd></div>
          <div><dt>最大延迟</dt><dd>{{ milliseconds.format(row.sample.max_ms) }} <small>ms</small></dd></div>
        </dl>
      </article>
    </div>
    <p v-if="insight" class="latency-insight" role="status">{{ insight }}</p>
    <p class="sampling-note">每项满 5 个有效样本后显示平均值和最大延迟。停止会话后清空。</p>
  </section>
</template>

<style scoped>
.response-monitor { display: grid; gap: 20px; min-width: 0; container-type: inline-size; }
.monitor-status { display: inline-flex; align-items: center; gap: 7px; padding: 5px 10px; border: 1px solid var(--line-strong);
  border-radius: 999px; color: var(--muted); font-size: var(--font-caption); }
.monitor-status i { width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
.monitor-status.live { color: var(--mint); background: color-mix(in srgb, var(--mint) 6%, transparent); }
.metric-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; align-items: start; }
.latency-stage { --stage-color: var(--accent); min-width: 0; padding: 17px 18px; border: 1px solid var(--line-strong);
  border-radius: 14px; background: linear-gradient(125deg, color-mix(in srgb, var(--stage-color) 5%, var(--panel)) 0%, var(--panel) 75%); }
.latency-stage.synthesis, .latency-stage.playback { --stage-color: var(--mint); }
.latency-stage header { display: flex; align-items: center; gap: 9px; }
.metric-icon { width: 29px; height: 29px; display: grid; place-items: center; flex: none; border-radius: 9px;
  color: var(--stage-color); background: color-mix(in srgb, var(--stage-color) 11%, transparent); }
.metric-icon svg { width: 17px; height: 17px; }
.latency-stage h3 { margin: 0; font-size: var(--font-section); font-weight: 600; }
.sample-count, .metric-range, .latency-stage dt, .sampling-note { color: var(--muted); font-size: var(--font-caption); }
.sample-count { margin-left: auto; white-space: nowrap; font-variant-numeric: tabular-nums; }
.metric-range { margin: 10px 0 16px; line-height: 1.5; }
.latency-stage dl, .latency-stage dd { margin: 0; }
.latest { display: flex; flex-direction: column; align-items: flex-start; gap: 2px; }
.latest dd { font-size: var(--font-metric); line-height: 1.3; font-weight: 600; color: var(--text); letter-spacing: -.035em; }
.latency-stage dd { font-variant-numeric: tabular-nums; }
.latency-stage small { color: var(--muted); font-weight: 400; font-size: var(--font-caption); letter-spacing: 0; }
.latest small { margin-left: 5px; }
.latency-stage .metric-summary { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; border-top: 1px solid var(--line); margin-top: 13px; padding-top: 10px; }
.metric-summary dd { margin-top: 2px; font-size: var(--font-body); font-weight: 560; color: var(--text); }
.latency-insight { padding: 10px 14px; border-left: 2px solid var(--accent); background: var(--panel-soft);
  border-radius: 0 8px 8px 0; margin: 0; font-size: var(--font-body); }
.sampling-note { margin: 0; line-height: 1.6; }
@container (max-width: 500px) { .metric-grid { grid-template-columns: minmax(0, 1fr); } }
</style>
