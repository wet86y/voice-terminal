<script setup lang="ts">
import { computed, ref, reactive, watch, onMounted, onBeforeUnmount } from 'vue';
import { productApi } from '../api';
import type { ProductSnapshot } from '../types';
import { useProductContext } from '../product-context';
const { settings, saving, saveScreenObservation, controlScreenObservation } = useProductContext();
const status = ref<ProductSnapshot['screen_observation']>();
const storage = reactive({ memory_window_seconds: 600, memory_limit_mib: 50, archive_limit_mib: 1024 });
watch(() => settings.screen_observation, value => {
  storage.memory_window_seconds = value?.memory_window_seconds ?? 600;
  storage.memory_limit_mib = value?.memory_limit_mib ?? 50;
  storage.archive_limit_mib = value?.archive_limit_mib ?? 1024;
}, { immediate: true, deep: true });
async function saveStorage() {
  await saveScreenObservation({ enabled: settings.screen_observation?.enabled ?? false, ...storage });
}
const labels: Record<string, string> = { running: '观察中', paused: '已暂停', starting: '正在启动', closed: '周期已结束', stopped: '等待模型开启', idle: '等待模型开启', disabled: '功能已关闭', error: '启动失败' };
const stateLabel = computed(() => settings.screen_observation?.enabled
  ? labels[status.value?.state ?? 'idle'] ?? '等待模型开启' : '功能已关闭');
const backlog = computed(() => Math.max(0, (status.value?.confirmed_sequence ?? 0) - (status.value?.consumed_through ?? 0)));
let timer: ReturnType<typeof setTimeout> | undefined;
let mounted = false;
async function refresh() {
  try {
    const observation = await productApi.controlScreenObservation('status');
    if (mounted) status.value = observation.screen_observation;
  }
  catch { /* 页面恢复连接后再读取，操作错误仍由公共通知区显示。 */ }
  finally { if (mounted) timer = setTimeout(refresh, 2000); }
}
async function toggle(event: Event) {
  const input = event.target as HTMLInputElement;
  try { await saveScreenObservation(input.checked); }
  finally { input.checked = settings.screen_observation?.enabled ?? false; }
}
onMounted(() => { mounted = true; void refresh(); });
onBeforeUnmount(() => { mounted = false; clearTimeout(timer); });
</script>
<template>
  <section class="preference-card" aria-label="持续屏幕观察">
    <header class="preference-heading"><div><h3>持续屏幕观察</h3><p>围绕用户意图和关注点留意当前客户端屏幕</p></div></header>
    <div class="settings-stack">
      <label class="switch-row"><div><strong>允许模型使用持续观察</strong><span>模型可观察绑定的显示器、窗口或其中的选区。仅打开此开关不会采集。关闭功能、回到关键词待机或停听后清除周期图片。</span></div>
        <input type="checkbox" role="switch" :checked="settings.screen_observation?.enabled ?? false" :disabled="saving" @change="toggle" /><i></i>
      </label>
      <p role="status">{{ stateLabel }} · 客户端：{{ status?.device_id === 'local' ? '本机' : status?.device_id ?? '尚未启动' }} · 待消费：{{ backlog }}帧</p>
      <p v-if="status?.monitor_bounds">{{ status.window ? '窗口' : '显示器' }}坐标：{{ status.monitor_bounds.join('，') }}</p>
      <div v-for="point in status?.attention_points ?? []" :key="point.point_key">
        <p>关注 {{ point.point_key }}：{{ point.focus }}</p>
        <p v-if="point.matched_from">参照画面：{{ new Date(point.matched_from).toLocaleString() }}</p>
      </div>
      <p v-if="status?.gaps">采集缺口：{{ status.gaps }}次</p>
      <p v-if="status?.error" role="alert">{{ status.error }}</p>
      <button v-if="status?.state === 'running' || status?.state === 'paused'" type="button" class="secondary-button" :disabled="saving" @click="controlScreenObservation(status.state === 'paused' ? 'resume' : 'pause')">{{ status.state === 'paused' ? '恢复采集' : '暂停采集' }}</button>
      <p v-if="status?.archive">成品内存：{{ (status.archive.memory_bytes / 1048576).toFixed(1) }} MiB · 磁盘：{{ (status.archive.disk_bytes / 1048576).toFixed(1) }} MiB（兆二进制字节）</p>
      <details>
        <summary>拼图与字幕存储</summary>
        <form class="settings-stack" @submit.prevent="saveStorage">
          <label>近期内存驻留时间（秒）<input v-model.number="storage.memory_window_seconds" type="number" min="0" max="86400" required /></label>
          <label>成品内存上限（MiB，兆二进制字节）<input v-model.number="storage.memory_limit_mib" type="number" min="0" :max="Math.min(1024, storage.archive_limit_mib)" required /></label>
          <label>回合总容量上限（MiB，兆二进制字节）<input v-model.number="storage.archive_limit_mib" type="number" min="1" max="65536" required /></label>
          <p>较旧或超出内存上限的拼图与字幕迁往磁盘，停止对话后清理。配置从下一次持续语音回合生效。</p>
          <button type="submit" class="secondary-button" :disabled="saving">保存存储配置</button>
        </form>
      </details>
    </div>
  </section>
</template>
