<script setup lang="ts">
import { computed, ref } from 'vue'
import { ChevronDown, Search, X } from 'lucide-vue-next'
import type { PatrolId } from '../types'

const props = withDefaults(
  defineProps<{
    modelValue: PatrolId | null
    options: Array<{ value: PatrolId; label: string }>
    placeholder?: string
    clearable?: boolean
    disabled?: boolean
    small?: boolean
  }>(),
  { placeholder: '请选择店铺', clearable: true, disabled: false, small: false },
)

const emit = defineEmits<{
  (e: 'update:modelValue', value: PatrolId | null): void
  (e: 'change', value: PatrolId | null): void
}>()

const open = ref(false)
const keyword = ref('')
const inputEl = ref<HTMLInputElement | null>(null)

const selectedLabel = computed(() => {
  if (props.modelValue == null || props.modelValue === '') return ''
  const found = props.options.find((item) => String(item.value) === String(props.modelValue))
  return found ? found.label : ''
})

const filtered = computed(() => {
  const k = keyword.value.trim().toLowerCase()
  if (!k) return props.options
  return props.options.filter((item) => item.label.toLowerCase().includes(k))
})

const hasValue = computed(() => props.modelValue != null && props.modelValue !== '')

function onFocus() {
  if (props.disabled) return
  open.value = true
  keyword.value = ''
}

function onInput(event: Event) {
  keyword.value = (event.target as HTMLInputElement).value
  open.value = true
}

function select(item: { value: PatrolId; label: string }) {
  emit('update:modelValue', item.value)
  emit('change', item.value)
  open.value = false
  keyword.value = ''
  inputEl.value?.blur()
}

function clear(event: Event) {
  event.stopPropagation()
  emit('update:modelValue', null)
  emit('change', null)
  keyword.value = ''
  open.value = false
}

function close() {
  open.value = false
  keyword.value = ''
}

function onKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape') {
    close()
    inputEl.value?.blur()
  } else if (event.key === 'Enter' && open.value && filtered.value.length) {
    event.preventDefault()
    select(filtered.value[0])
  }
}
</script>

<template>
  <div class="pt-shop-select" :class="{ 'is-open': open, 'is-small': small, 'is-disabled': disabled }">
    <div class="pt-shop-select__control" @click="inputEl?.focus()">
      <span class="pt-shop-select__icon">
        <Search :size="14" />
      </span>
      <input
        ref="inputEl"
        class="pt-shop-select__input"
        type="text"
        :value="open ? keyword : selectedLabel"
        :placeholder="placeholder"
        :disabled="disabled"
        autocomplete="off"
        @focus="onFocus"
        @input="onInput"
        @blur="close"
        @keydown="onKeydown"
      />
      <button
        v-if="clearable && hasValue && !disabled"
        type="button"
        class="pt-shop-select__clear"
        title="清空"
        @mousedown.prevent
        @click="clear"
      >
        <X :size="12" />
      </button>
      <span v-else class="pt-shop-select__arrow">
        <ChevronDown :size="14" />
      </span>
    </div>
    <div v-if="open" class="pt-shop-select__dropdown" role="listbox">
      <template v-if="filtered.length">
        <button
          v-for="item in filtered"
          :key="String(item.value)"
          type="button"
          class="pt-shop-select__option"
          :class="{ 'is-selected': String(item.value) === String(modelValue) }"
          role="option"
          @mousedown.prevent="select(item)"
        >
          {{ item.label }}
        </button>
      </template>
      <div v-else class="pt-shop-select__empty">暂无数据</div>
    </div>
  </div>
</template>
