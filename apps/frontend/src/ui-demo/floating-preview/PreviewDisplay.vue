<script setup lang="ts">
import { resolveFloatingImage } from '../../interface/floating/floating-display'
import FloatingDisplayWindow from '../../interface/floating/FloatingDisplayWindow.vue'
import type { ApprovalDecision } from '../../interface/approval'
import samplePicture from '../../assets/app-icon.svg?url'
import { useFloatingPreview } from './preview-port'

const { snapshot, run } = useFloatingPreview('snapshot')

function resolveImage(reference: string) {
  if (reference === 'fixture:icon') return samplePicture
  return resolveFloatingImage(reference)
}

function decide(approvalId: string, runSeq: number, decision: ApprovalDecision) {
  if (!snapshot.value?.active) return
  void run({ kind: 'decide_approval', generation: snapshot.value.generation, approval_id: approvalId, run_seq: runSeq, decision })
}
</script>

<template>
  <FloatingDisplayWindow :request="snapshot?.active ? snapshot.request : null"
    :generation="snapshot?.active ? snapshot.generation : null" :caption="snapshot?.model.caption" :frame="snapshot?.display_frame" :dragging="snapshot?.dragging"
    :notifications="snapshot?.active ? snapshot.notifications : null"
    :resolve-image="resolveImage" :dispatch="run" @approval="decide" />
</template>
