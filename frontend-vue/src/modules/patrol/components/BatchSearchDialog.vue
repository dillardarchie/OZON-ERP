<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import { X } from 'lucide-vue-next'
import { parseBatchSearch } from '../utils'

const props = withDefaults(
  defineProps<{
    visible: boolean
    modelValue?: string
    title?: string
    placeholder?: string
  }>(),
  {
    modelValue: '',
    title: '批量搜索',
    placeholder: '多个用空格、换行、逗号分隔，支持粘贴Excel单元格',
  },
)

const emit = defineEmits<{
  (e: 'update:visible', value: boolean): void
  (e: 'confirm', value: string): void
}>()

const text = ref('')
const textareaEl = ref<HTMLTextAreaElement | null>(null)

watch(
  () => props.visible,
  (visible) => {
    if (!visible) return
    text.value = parseBatchSearch(props.modelValue).join('\n')
    nextTick(() => textareaEl.value?.focus())
  },
  { immediate: true },
)

function close() {
  emit('update:visible', false)
}

function confirm() {
  emit('confirm', parseBatchSearch(text.value).join(','))
  emit('update:visible', false)
}

function onPaste(event: ClipboardEvent) {
  event.preventDefault()
  const el = textareaEl.value
  if (!el) return
  const clipboard = event.clipboardData?.getData('text') ?? ''
  const start = el.selectionStart ?? el.value.length
  const end = el.selectionEnd ?? start
  const before = el.value.slice(0, start)
  const after = el.value.slice(end)
  let inserted = parseBatchSearch(clipboard).join(',')
  if (!inserted) return
  if (before && !/[\s,;\uFF0C\uFF1B]$/.test(before)) inserted = `,${inserted}`
  if (after && !/^[\s,;\uFF0C\uFF1B]/.test(after)) inserted = `${inserted},`
  text.value = before + inserted + after
  nextTick(() => {
    const pos = before.length + inserted.length
    el.focus()
    el.setSelectionRange(pos, pos)
  })
}
</script>

<template>
  <div v-if="visible" class="pt-modal-mask" style="z-index: 2300" @click.self="close" @dblclick.stop>
    <div class="pt-modal pt-batch-dialog" style="width: 520px" role="dialog" aria-modal="true">
      <div class="pt-modal__header">
        <div class="pt-modal__title">{{ title }}</div>
        <button type="button" class="pt-modal__close" aria-label="关闭" @click="close">
          <X :size="18" />
        </button>
      </div>
      <div class="pt-modal__body">
        <textarea
          ref="textareaEl"
          v-model="text"
          class="pt-textarea pt-batch-dialog__textarea"
          rows="8"
          :placeholder="placeholder"
          @paste="onPaste"
        ></textarea>
      </div>
      <div class="pt-modal__footer">
        <button type="button" class="pt-btn pt-btn--default" @click="close">取消</button>
        <button type="button" class="pt-btn pt-btn--primary" @click="confirm">确定</button>
      </div>
    </div>
  </div>
</template>
