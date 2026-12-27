<script setup lang="ts">
import { onBeforeUnmount, onMounted } from 'vue'
import { AlertTriangle, X } from 'lucide-vue-next'

const props = withDefaults(
  defineProps<{
    visible: boolean
    title?: string
    message?: string
    confirmText?: string
    cancelText?: string
    danger?: boolean
    loading?: boolean
    width?: number
    zIndex?: number
  }>(),
  {
    title: '提示',
    message: '',
    confirmText: '确定',
    cancelText: '取消',
    danger: false,
    loading: false,
    width: 420,
    zIndex: 2600,
  },
)

const emit = defineEmits<{
  (e: 'update:visible', value: boolean): void
  (e: 'confirm'): void
  (e: 'cancel'): void
}>()

function cancel() {
  if (props.loading) return
  emit('cancel')
  emit('update:visible', false)
}

function confirm() {
  if (props.loading) return
  emit('confirm')
}

function onKeydown(event: KeyboardEvent) {
  if (!props.visible) return
  if (event.key === 'Escape') {
    event.stopPropagation()
    cancel()
  } else if (event.key === 'Enter') {
    event.preventDefault()
    confirm()
  }
}

onMounted(() => document.addEventListener('keydown', onKeydown))
onBeforeUnmount(() => document.removeEventListener('keydown', onKeydown))
</script>

<template>
  <div
    v-if="visible"
    class="pt-modal-mask pt-confirm-mask"
    :style="{ zIndex }"
    @click.self="cancel"
  >
    <div class="pt-modal pt-confirm" :style="{ width: `${width}px` }" role="dialog" aria-modal="true">
      <div class="pt-modal__header">
        <div class="pt-modal__title pt-confirm__title">
          <AlertTriangle :size="18" class="pt-confirm__icon" />
          <span>{{ title }}</span>
        </div>
        <button type="button" class="pt-modal__close" aria-label="关闭" @click="cancel">
          <X :size="18" />
        </button>
      </div>
      <div class="pt-confirm__body">{{ message }}</div>
      <div class="pt-modal__footer">
        <button type="button" class="pt-btn pt-btn--default" :disabled="loading" @click="cancel">
          {{ cancelText }}
        </button>
        <button
          type="button"
          class="pt-btn"
          :class="danger ? 'pt-btn--danger' : 'pt-btn--primary'"
          :disabled="loading"
          @click="confirm"
        >
          {{ confirmText }}
        </button>
      </div>
    </div>
  </div>
</template>
