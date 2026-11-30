<script setup lang="ts">
import { NOTICE_FADE_MS } from './notice'

defineProps<{ text: string; fading?: boolean }>()
</script>

<template>
  <div class="notice-message" :class="{ 'is-fading': fading }" role="status"
    :style="{ '--notice-fade-duration': `${NOTICE_FADE_MS}ms` }">
    <span aria-hidden="true">✓</span><span>{{ text }}</span><slot />
  </div>
</template>

<style>
.notice-message { transition: opacity var(--notice-fade-duration); }
.notice-message.is-fading { opacity: 0; }
@media (prefers-reduced-motion: reduce) { .notice-message { transition: none; } }
</style>
