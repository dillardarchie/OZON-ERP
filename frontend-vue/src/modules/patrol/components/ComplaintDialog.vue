<script setup lang="ts">
import { computed } from 'vue'
import { X } from 'lucide-vue-next'
import type { PatrolOffer } from '../types'
import { buildComplaintCopyText, buildComplaintPreviewLines, copyText } from '../utils'
import { toast } from '@/shared/toast'

const props = withDefaults(
  defineProps<{
    visible: boolean
    sku?: string | number | null
    offers?: Array<Pick<PatrolOffer, 'sku'>>
    proofUrl?: string | null
  }>(),
  { sku: '', offers: () => [], proofUrl: '' },
)

const emit = defineEmits<{
  (e: 'update:visible', value: boolean): void
}>()

const lines = computed(() => buildComplaintPreviewLines(props.sku, props.offers, props.proofUrl))

function close() {
  emit('update:visible', false)
}

async function copyComplaint() {
  const text = buildComplaintCopyText(props.sku, props.offers, props.proofUrl)
  const ok = await copyText(text)
  if (ok) toast('复制成功', 'success')
  else toast('复制失败，请手动复制', 'error')
}
</script>

<template>
  <div v-if="visible" class="pt-modal-mask" style="z-index: 2300" @click.self="close">
    <div class="pt-modal pt-complaint" style="width: 800px" role="dialog" aria-modal="true">
      <div class="pt-modal__header">
        <div class="pt-modal__title">投诉文案</div>
        <button type="button" class="pt-modal__close" aria-label="关闭" @click="close">
          <X :size="18" />
        </button>
      </div>
      <div class="pt-complaint__body">
        <div class="pt-complaint__text">
          <p v-for="(line, idx) in lines" :key="idx" class="pt-complaint__line">{{ line }}</p>
        </div>
      </div>
      <div class="pt-modal__footer">
        <button type="button" class="pt-btn pt-btn--primary" @click="copyComplaint">复制</button>
      </div>
    </div>
  </div>
</template>
