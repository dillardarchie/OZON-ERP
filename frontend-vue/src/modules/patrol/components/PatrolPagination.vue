<script setup lang="ts">
import { computed, ref } from 'vue'
import { ChevronLeft, ChevronRight } from 'lucide-vue-next'
import { buildPagerItems } from '../utils'

const props = withDefaults(
  defineProps<{
    total: number
    page: number
    pageSize: number
    pageSizes?: number[]
    showJump?: boolean
  }>(),
  { pageSizes: () => [10, 20, 50, 100, 200, 300, 500], showJump: true },
)

const emit = defineEmits<{
  (e: 'update:page', value: number): void
  (e: 'update:pageSize', value: number): void
  (e: 'change', page: number, pageSize: number): void
}>()

const totalPages = computed(() =>
  Math.max(1, Math.ceil((Number(props.total) || 0) / Math.max(1, Number(props.pageSize) || 10))),
)
const pager = computed(() => buildPagerItems(props.page, totalPages.value))
const jumpValue = ref('')

function go(target: number) {
  const p = Math.min(Math.max(1, Math.floor(target)), totalPages.value)
  if (p === props.page) return
  emit('update:page', p)
  emit('change', p, props.pageSize)
}

function onSizeChange(event: Event) {
  const size = Number((event.target as HTMLSelectElement).value)
  if (!Number.isFinite(size) || size === props.pageSize) return
  emit('update:pageSize', size)
  emit('update:page', 1)
  emit('change', 1, size)
}

function onJump() {
  const raw = jumpValue.value.trim()
  jumpValue.value = ''
  if (!raw) return
  const n = parseInt(raw, 10)
  if (!Number.isFinite(n)) return
  go(n)
}
</script>

<template>
  <div class="pt-pagination">
    <span class="pt-pagination__total">共 {{ total }} 条</span>
    <select class="pt-pagination__size" :value="pageSize" aria-label="每页条数" @change="onSizeChange">
      <option v-for="size in pageSizes" :key="size" :value="size">{{ size }}条/页</option>
    </select>
    <button
      type="button"
      class="pt-pagination__nav"
      :disabled="page <= 1"
      aria-label="上一页"
      @click="go(page - 1)"
    >
      <ChevronLeft :size="14" />
    </button>
    <template v-for="(item, idx) in pager" :key="`${item}-${idx}`">
      <button
        v-if="typeof item === 'number'"
        type="button"
        class="pt-pagination__page"
        :class="{ 'is-active': item === page }"
        @click="go(item)"
      >
        {{ item }}
      </button>
      <span v-else class="pt-pagination__more">...</span>
    </template>
    <button
      type="button"
      class="pt-pagination__nav"
      :disabled="page >= totalPages"
      aria-label="下一页"
      @click="go(page + 1)"
    >
      <ChevronRight :size="14" />
    </button>
    <span v-if="showJump" class="pt-pagination__jump">
      前往
      <input
        v-model="jumpValue"
        class="pt-pagination__jump-input"
        type="text"
        inputmode="numeric"
        aria-label="跳转页码"
        @keyup.enter="onJump"
        @change="onJump"
      />
      页
    </span>
  </div>
</template>
