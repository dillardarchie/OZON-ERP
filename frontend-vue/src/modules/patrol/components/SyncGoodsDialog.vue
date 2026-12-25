<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Info, Lightbulb, Loader2, X } from 'lucide-vue-next'
import { loadProducts } from '../api/patrol'
import type { PatrolId, ShopOption } from '../types'
import { extractErrorText, SYNC_FILTER_OPTIONS } from '../utils'
import { toast } from '@/shared/toast'

const props = withDefaults(
  defineProps<{
    visible: boolean
    shops: ShopOption[]
    defaultShopId?: PatrolId | null
  }>(),
  { defaultShopId: null },
)

const emit = defineEmits<{
  (e: 'update:visible', value: boolean): void
  (e: 'submitted'): void
}>()

const selectedIds = ref<PatrolId[]>([])
const filter = ref('ALL')
const submitting = ref(false)

watch(
  () => props.visible,
  (visible) => {
    if (!visible) return
    selectedIds.value = props.defaultShopId != null && props.defaultShopId !== '' ? [props.defaultShopId] : []
    filter.value = 'ALL'
  },
)

const selectedCount = computed(
  () => props.shops.filter((s) => selectedIds.value.some((id) => String(id) === String(s.id))).length,
)
const allSelected = computed(() => props.shops.length > 0 && selectedCount.value === props.shops.length)
const someSelected = computed(() => selectedCount.value > 0 && !allSelected.value)

function isSelected(id: PatrolId): boolean {
  return selectedIds.value.some((item) => String(item) === String(id))
}

function toggleShop(id: PatrolId, checked: boolean) {
  if (checked) {
    if (!isSelected(id)) selectedIds.value = [...selectedIds.value, id]
  } else {
    selectedIds.value = selectedIds.value.filter((item) => String(item) !== String(id))
  }
}

function toggleAll(checked: boolean) {
  selectedIds.value = checked ? props.shops.map((s) => s.id) : []
}

function close() {
  if (submitting.value) return
  emit('update:visible', false)
}

async function submit() {
  if (submitting.value) return
  const shopIds = props.shops
    .filter((s) => isSelected(s.id))
    .map((s) => s.id)
  if (!shopIds.length) {
    toast('请至少选择一个店铺！', 'warning')
    return
  }
  if (!filter.value) {
    toast('请选择状态！', 'warning')
    return
  }
  submitting.value = true
  try {
    await loadProducts({ shopIds, filter: filter.value })
    toast('同步任务已提交，请在右上角查看任务进度！', 'success')
    emit('submitted')
    emit('update:visible', false)
  } catch (e) {
    toast(extractErrorText(e, '同步任务提交失败'), 'error')
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div v-if="visible" class="pt-modal-mask" style="z-index: 2300" @click.self="close">
    <div class="pt-modal pt-sync-dialog" style="width: 800px" role="dialog" aria-modal="true">
      <div class="pt-modal__header">
        <div class="pt-modal__title">同步所有商品</div>
        <button type="button" class="pt-modal__close" aria-label="关闭" @click="close">
          <X :size="18" />
        </button>
      </div>
      <div class="pt-sync-dialog__body">
        <div class="pt-sync-section">
          <div class="pt-sync-section__label">选择店铺</div>
          <div class="pt-shop-grid__head">
            <label class="pt-checkbox-label">
              <input
                type="checkbox"
                :checked="allSelected"
                :indeterminate.prop="someSelected"
                @change="toggleAll(($event.target as HTMLInputElement).checked)"
              />
              <span>全选</span>
            </label>
            <span class="pt-shop-grid__count">已选择 {{ selectedCount }} 个店铺</span>
            <button
              type="button"
              class="pt-link-btn pt-shop-grid__toggle"
              @click="toggleAll(!allSelected)"
            >
              {{ allSelected ? '取消全选' : '全选' }}
            </button>
          </div>
          <div class="pt-shop-grid">
            <label
              v-for="shop in shops"
              :key="String(shop.id)"
              class="pt-shop-card"
              :class="{ 'is-selected': isSelected(shop.id) }"
            >
              <input
                type="checkbox"
                :checked="isSelected(shop.id)"
                @change="toggleShop(shop.id, ($event.target as HTMLInputElement).checked)"
              />
              <span class="pt-shop-card__text">
                <span class="pt-shop-card__name" :title="shop.keyName">{{ shop.keyName }}</span>
                <span class="pt-shop-card__platform">ozon</span>
              </span>
            </label>
            <div v-if="!shops.length" class="pt-shop-grid__empty">暂无店铺</div>
          </div>
          <div class="pt-sync-tip">
            <Info :size="14" />
            <span>可选择多个店铺同时同步，或点击全选同步所有店铺</span>
          </div>
        </div>

        <div class="pt-sync-section">
          <div class="pt-sync-section__label">根据状态更新商品列表</div>
          <select v-model="filter" class="pt-select pt-sync-dialog__select" aria-label="根据状态更新商品列表">
            <option v-for="opt in SYNC_FILTER_OPTIONS" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>
          <div class="pt-sync-tip">
            <Lightbulb :size="14" />
            <span>选择加载档案,会自动加载自动归档商品</span>
          </div>
        </div>
      </div>
      <div class="pt-modal__footer">
        <button type="button" class="pt-btn pt-btn--default" :disabled="submitting" @click="close">取消</button>
        <button type="button" class="pt-btn pt-btn--primary" :disabled="submitting" @click="submit">
          <Loader2 v-if="submitting" :size="14" class="pt-spin" />
          <span>提交</span>
        </button>
      </div>
    </div>
  </div>
</template>
