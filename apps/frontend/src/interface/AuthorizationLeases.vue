<script setup lang="ts">
import { approvalCategories } from './approval'
withDefaults(defineProps<{leases?: Array<{device_id: string; category: string; window_id: string}>; busy?: boolean}>(), {leases: () => []})
const emit = defineEmits<{revoke: [deviceId: string, category: string]}>()
</script>
<template>
  <div class="authorization-leases" role="group" aria-label="本次录音窗口的分类授权" :aria-busy="busy">
    <p>连续授权仅对所列设备和类别有效，停止录音或回到待机后结束。</p>
    <p v-if="!leases.length" role="status">当前没有连续授权。</p>
    <div v-for="lease in leases" :key="`${lease.device_id}:${lease.category}`" class="section-row">
      <span>{{ lease.device_id === 'local' ? '核心主机' : lease.device_id }} · {{ approvalCategories[lease.category] ?? lease.category }}</span>
      <button class="outline-button" type="button" :disabled="busy" :aria-label="`撤销 ${lease.device_id} 的${approvalCategories[lease.category] ?? lease.category}授权`" @click="emit('revoke', lease.device_id, lease.category)">撤销此类授权</button>
    </div>
  </div>
</template>
