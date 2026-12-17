<script setup lang="ts">
/**
 * 在线商品状态单元格：主状态中文徽章 + 问题小徽章（错误 n / 待修改 n）+ 未更新标记。
 * 悬停 150ms 打开、移出 200ms 关闭；点击/Enter/Space 固定；Esc/点击外部/滚动关闭。
 * 气泡 Teleport 到 body + position:fixed，按视口翻转并 clamp；inline 模式供详情弹窗复用。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { http } from '@/shared/api/http'
import { toast } from '@/shared/toast'
import type { OnlineProductStatusFields } from '../types'
import { isItemStale, issueCounts, statusLabel, statusTone } from '../utils/statusIssues'
import ProductStatusContent from './ProductStatusContent.vue'

type StatusItem = OnlineProductStatusFields & { id: number; status: string }

const props = withDefaults(defineProps<{
  item: StatusItem
  presentation?: 'cell' | 'inline'
}>(), { presentation: 'cell' })

const emit = defineEmits<{
  (e: 'updated', item: StatusItem): void
  (e: 'view-detail', item: StatusItem): void
}>()

const label = computed(() => statusLabel(props.item.status, props.item.statusLabel))
const counts = computed(() => issueCounts(props.item))
const stale = computed(() => isItemStale(props.item))
// 主徽章已是「未更新」时不再叠加第二个同名「未更新」徽章，避免重复状态。
const showStaleBadge = computed(() => stale.value && label.value !== '未更新')
const syncing = ref(false)

const wrapperRef = ref<HTMLElement | null>(null)
const triggerRef = ref<HTMLButtonElement | null>(null)
const popoverRef = ref<HTMLElement | null>(null)
const pinned = ref(false)
const hoverActive = ref(false)
const isOpen = computed(() => props.presentation !== 'inline' && (pinned.value || hoverActive.value))
const popStyle = reactive({ left: '12px', top: '12px' })

let openTimer: ReturnType<typeof setTimeout> | null = null
let closeTimer: ReturnType<typeof setTimeout> | null = null
const HOVER_OPEN_DELAY = 150
const HOVER_CLOSE_DELAY = 200

function clearOpenTimer() {
  if (openTimer != null) { clearTimeout(openTimer); openTimer = null }
}
function clearCloseTimer() {
  if (closeTimer != null) { clearTimeout(closeTimer); closeTimer = null }
}
function clearTimers() {
  clearOpenTimer()
  clearCloseTimer()
}

function updatePosition() {
  const trigger = triggerRef.value
  if (!trigger) return
  const rect = trigger.getBoundingClientRect()
  const vw = window.innerWidth || 1024
  const vh = window.innerHeight || 768
  const width = Math.min(380, Math.max(240, vw - 24))
  const popHeight = Math.min(popoverRef.value?.offsetHeight || 320, 420)
  let left = rect.left
  if (left + width > vw - 12) left = vw - width - 12
  if (left < 12) left = 12
  let top = rect.bottom + 8
  if (top + popHeight > vh - 12) {
    const above = rect.top - 8 - popHeight
    top = above >= 12 ? above : Math.max(12, vh - popHeight - 12)
  }
  popStyle.left = `${Math.round(left)}px`
  popStyle.top = `${Math.round(top)}px`
}

function scheduleClose() {
  clearCloseTimer()
  closeTimer = setTimeout(() => {
    if (!pinned.value) hoverActive.value = false
  }, HOVER_CLOSE_DELAY)
}
function closePopover(restoreFocus = false) {
  clearTimers()
  pinned.value = false
  hoverActive.value = false
  if (restoreFocus) void nextTick(() => triggerRef.value?.focus())
}

function openHover() {
  if (props.presentation === 'inline') return
  clearCloseTimer()
  if (isOpen.value) return
  clearOpenTimer()
  openTimer = setTimeout(() => {
    openTimer = null
    hoverActive.value = true
    void nextTick(updatePosition)
  }, HOVER_OPEN_DELAY)
}
function leaveHover() {
  if (props.presentation === 'inline') return
  clearOpenTimer()
  if (pinned.value) return
  scheduleClose()
}
function enterPopover() {
  clearCloseTimer()
  clearOpenTimer()
  if (!pinned.value) hoverActive.value = true
}
function leavePopover() {
  if (pinned.value) return
  scheduleClose()
}
function onFocus() {
  if (props.presentation === 'inline') return
  clearCloseTimer()
  clearOpenTimer()
  hoverActive.value = true
  void nextTick(updatePosition)
}
function onTriggerBlur(ev: FocusEvent) {
  if (pinned.value) return
  const next = ev.relatedTarget as Node | null
  if (next && popoverRef.value?.contains(next)) return
  scheduleClose()
}
function onPopFocusout(ev: FocusEvent) {
  if (pinned.value) return
  const next = ev.relatedTarget as Node | null
  if (next && (popoverRef.value?.contains(next) || wrapperRef.value?.contains(next))) return
  scheduleClose()
}
function onToggle() {
  if (props.presentation === 'inline') return
  if (pinned.value) {
    closePopover(false)
    return
  }
  clearTimers()
  pinned.value = true
  hoverActive.value = true
  void nextTick(updatePosition)
}

function onDocClick(ev: MouseEvent) {
  if (!isOpen.value) return
  const target = ev.target as Node | null
  if (target && (wrapperRef.value?.contains(target) || popoverRef.value?.contains(target))) return
  closePopover(false)
}
function onDocKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && isOpen.value) {
    ev.preventDefault()
    closePopover(true)
  }
}
function onAnyScroll(ev: Event) {
  if (!isOpen.value) return
  const target = ev.target as Node | null
  if (target && popoverRef.value && target instanceof Node && popoverRef.value.contains(target)) return
  closePopover(false)
}
function onWindowResize() {
  if (isOpen.value) updatePosition()
}

async function syncItem() {
  if (syncing.value) return
  syncing.value = true
  try {
    const res = await http.post(`/api/online-products/${props.item.id}/sync-status`)
    const updated = (res as { data?: StatusItem })?.data ?? (res as unknown as StatusItem)
    emit('updated', updated || props.item)
    toast('商品状态已同步', 'success')
  } catch (e) {
    toast('同步商品状态失败：' + ((e as Error)?.message || '未知错误'), 'error')
  } finally {
    syncing.value = false
  }
}
function onViewDetail() {
  emit('view-detail', props.item)
  closePopover(false)
}

watch(() => props.item.id, () => closePopover(false))

onMounted(() => {
  if (typeof document === 'undefined') return
  document.addEventListener('click', onDocClick, true)
  document.addEventListener('keydown', onDocKeydown)
  document.addEventListener('scroll', onAnyScroll, true)
  window.addEventListener('scroll', onAnyScroll, true)
  window.addEventListener('resize', onWindowResize)
})
onBeforeUnmount(() => {
  clearTimers()
  if (typeof document === 'undefined') return
  document.removeEventListener('click', onDocClick, true)
  document.removeEventListener('keydown', onDocKeydown)
  document.removeEventListener('scroll', onAnyScroll, true)
  window.removeEventListener('scroll', onAnyScroll, true)
  window.removeEventListener('resize', onWindowResize)
})
</script>

<template>
  <div v-if="presentation === 'inline'" class="product-status-cell inline-mode">
    <ProductStatusContent
      :item="item"
      presentation="inline"
      :syncing="syncing"
      @sync="syncItem"
      @view-detail="onViewDetail"
    />
  </div>
  <div v-else ref="wrapperRef" class="product-status-cell">
    <button
      ref="triggerRef"
      type="button"
      class="status-cell-trigger"
      :aria-expanded="isOpen"
      aria-haspopup="dialog"
      :aria-label="`${label} 状态与问题`"
      @mouseenter="openHover"
      @mouseleave="leaveHover"
      @focus="onFocus"
      @blur="onTriggerBlur"
      @click.stop="onToggle"
      @keydown.enter.prevent.stop="onToggle"
      @keydown.space.prevent.stop="onToggle"
      @keydown.esc.stop.prevent="closePopover(true)"
    >
      <span class="ps-badge" :class="`s-${statusTone(item.status)}`">{{ label }}</span>
      <span v-if="counts.error > 0" class="ps-issue-badge error">错误 {{ counts.error }}</span>
      <span v-if="counts.warning > 0" class="ps-issue-badge warning">待修改 {{ counts.warning }}</span>
      <span v-if="showStaleBadge" class="ps-stale-badge">未更新</span>
    </button>
    <Teleport to="body">
      <div
        v-if="isOpen"
        ref="popoverRef"
        class="status-issue-pop"
        role="dialog"
        :aria-label="`${label} 状态与问题`"
        :style="popStyle"
        @mouseenter="enterPopover"
        @mouseleave="leavePopover"
        @focusin="enterPopover"
        @focusout="onPopFocusout"
        @click.stop
      >
        <ProductStatusContent
          :item="item"
          presentation="cell"
          :syncing="syncing"
          @sync="syncItem"
          @view-detail="onViewDetail"
        />
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.product-status-cell{display:inline-flex;align-items:center;max-width:100%}
.status-cell-trigger{display:inline-flex;align-items:center;gap:4px;flex-wrap:wrap;border:0;background:transparent;padding:0;margin:0;cursor:pointer;font:inherit;line-height:1.3;text-align:left}
.status-cell-trigger:focus-visible{outline:2px solid #1766c1;outline-offset:2px;border-radius:4px}
.ps-badge{display:inline-block;border-radius:3px;padding:2px 7px;font-size:12px;border:1px solid transparent;white-space:nowrap}
.ps-badge.s-onsale{background:#f0f9eb;color:#4caf50;border-color:#e1f3d8}
.ps-badge.s-ready{background:#ecf5ff;color:#1a73e8;border-color:#d9ecff}
.ps-badge.s-reviewing{background:#fdf6ec;color:#e6a23c;border-color:#faecd8}
.ps-badge.s-error{background:#fef0f0;color:#e64545;border-color:#fde2e2}
.ps-badge.s-rejected{background:#fef0f0;color:#e64545;border-color:#fde2e2}
.ps-badge.s-offline,.ps-badge.s-archived{background:#f4f4f5;color:#909399;border-color:#ececf0}
.ps-badge.s-not_updated{background:#f7f8fa;color:#8a97a8;border:1px dashed #c5ceda}
.ps-issue-badge{display:inline-flex;align-items:center;gap:3px;border-radius:10px;padding:1px 6px;font-size:11px;border:1px solid transparent;white-space:nowrap}
.ps-issue-badge::before{content:"";width:5px;height:5px;border-radius:50%;display:inline-block}
.ps-issue-badge.error{background:#fef0f0;color:#c73535;border-color:#f6cfcf}
.ps-issue-badge.error::before{background:#e64545}
.ps-issue-badge.warning{background:#fdf6ec;color:#b26a00;border-color:#f0d6ac}
.ps-issue-badge.warning::before{background:#e6a23c}
.ps-stale-badge{display:inline-block;border-radius:3px;padding:1px 5px;font-size:11px;background:#fff7e5;color:#b26a00;border:1px solid #f0d39a;white-space:nowrap}
</style>

<style>
/* Teleport 到 body 的气泡不在 scoped 作用域内，使用全局样式。 */
.status-issue-pop{position:fixed;z-index:3000;width:min(380px,calc(100vw - 24px));max-height:420px;overflow:auto;background:#fff;border:1px solid #e4e8ee;border-radius:8px;box-shadow:0 8px 24px rgba(15,23,42,.18);padding:10px 12px;box-sizing:border-box;color:#26344a}
</style>
