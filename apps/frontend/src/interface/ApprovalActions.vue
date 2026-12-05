<script setup lang="ts">
import type { ApprovalDecision } from './approval'
import { approvalCategories } from './approval'

defineProps<{ busy: boolean; continuous: boolean; category?: string | undefined; deviceId?: string | undefined }>()
const emit = defineEmits<{ decide: [decision: ApprovalDecision] }>()
</script>

<template>
  <div class="trace-permission-actions" role="group" aria-label="权限审批" :aria-busy="busy">
    <span v-if="category && deviceId" role="status">{{ approvalCategories[category] ?? category }} · {{ deviceId === 'local' ? '核心主机' : deviceId }}</span>
    <button class="save-button" type="button" :disabled="busy" @click="emit('decide', 'allowed-once')">{{ busy ? '提交中…' : '同意' }}</button>
    <button class="outline-button continuous-approval-button" type="button" :disabled="busy || !continuous || !category || !deviceId" title="同意本次操作，并在本次录音窗口内授权本设备的同类操作；停止录音或回到待机后结束" @click="emit('decide', 'allowed-until-silence')">连续同意此类</button>
    <button class="outline-button" type="button" :disabled="busy" @click="emit('decide', 'rejected')">拒绝</button>
  </div>
</template>
