<script setup lang="ts">
import { ref } from 'vue'
import { CircleX, ListFilter } from 'lucide-vue-next'
import { normalizeOfferInput } from '../utils'
import BatchSearchDialog from './BatchSearchDialog.vue'

withDefaults(
  defineProps<{
    modelValue: string
    label: string
    placeholder?: string
    tip?: string
  }>(),
  {
    placeholder: '双击批量搜索',
    tip: '单个模糊搜索，多个（逗号/空格/换行）批量精确搜索',
  },
)

const emit = defineEmits<{
  (e: 'update:modelValue', value: string): void
  (e: 'enter'): void
}>()

const dialogVisible = ref(false)

function openDialog() {
  dialogVisible.value = true
}

function onInput(event: Event) {
  const value = normalizeOfferInput((event.target as HTMLInputElement).value)
  emit('update:modelValue', value)
}

function onConfirm(value: string) {
  emit('update:modelValue', value)
  dialogVisible.value = false
}
</script>

<template>
  <div class="pt-batch-input" :title="tip" @dblclick="openDialog">
    <span class="pt-batch-input__label">{{ label }}</span>
    <button
      type="button"
      class="pt-batch-input__icon"
      title="批量搜索"
      aria-label="批量搜索"
      @click.stop="openDialog"
    >
      <ListFilter :size="14" />
    </button>
    <input
      class="pt-batch-input__field"
      type="text"
      :value="modelValue"
      :placeholder="placeholder"
      :aria-label="label"
      @input="onInput"
      @keyup.enter="emit('enter')"
    />
    <button
      v-if="modelValue"
      type="button"
      class="pt-batch-input__clear"
      title="清空"
      aria-label="清空"
      @click.stop="emit('update:modelValue', '')"
    >
      <CircleX :size="14" />
    </button>
    <BatchSearchDialog
      :visible="dialogVisible"
      :model-value="modelValue"
      @update:visible="dialogVisible = $event"
      @confirm="onConfirm"
    />
  </div>
</template>
