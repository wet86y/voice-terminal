<script setup lang="ts">
defineProps<{ disabled?: boolean }>();
const enabled = defineModel<boolean>();
defineEmits<{ change: [] }>();
</script>

<template>
  <label class="switch-row">
    <div><strong>被动采集</strong><span>允许在语音会话中自动更新当前和点名设备的桌面资料，包括光标所在屏幕、进程和文本剪贴板。关闭后仅在读取对应资料时采集。</span></div>
    <input v-model="enabled" type="checkbox" role="switch" aria-label="被动采集" :disabled="disabled" @change="$emit('change')" /><i></i>
  </label>
</template>
