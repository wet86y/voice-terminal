<script setup lang="ts">
import type { ApprovalDecision } from './approval'

defineProps<{ busy: boolean; continuous: boolean }>()
const emit = defineEmits<{ decide: [decision: ApprovalDecision] }>()
</script>

<template>
  <div class="trace-permission-actions" role="group" aria-label="权限审批" :aria-busy="busy">
    <button class="save-button" type="button" :disabled="busy" @click="emit('decide', 'allowed-once')">{{ busy ? '提交中…' : '同意' }}</button>
    <button class="outline-button continuous-approval-button" type="button" :disabled="busy || !continuous" title="同意本次及后续授权，进入关键词静默或停止录音时结束" @click="emit('decide', 'allowed-until-silence')">连续同意</button>
    <button class="outline-button" type="button" :disabled="busy" @click="emit('decide', 'rejected')">拒绝</button>
  </div>
</template>
