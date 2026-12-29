<script setup lang="ts">
/**
 * 全站唯一「任务监控」悬浮框（挂在 App.vue，所有路由页面可见）：
 * - 沿用原巡查跟卖页任务监控的视觉与交互（标题栏/刷新/收起/拖动/4 计数卡/
 *   任务卡/进度条/复制 ID/导出文件下载/删除确认/分页/6 小时提示）。
 * - 以统一任务卡模型聚合来源：跟卖监控任务（SYNC / EXPORT_COSELLING）与
 *   采集箱持久化 AI 任务（catalog_enrichment_jobs）；采集箱任务支持逐商品
 *   摘要展开、重试（canRetry/canRetrySkipped 语义）与前往采集箱，不提供
 *   apply（应用仍在采集箱审核弹窗），也不显示删除。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import * as vueRouter from 'vue-router'
import {
  ChevronDown,
  Clock,
  Download,
  GripVertical,
  ListTodo,
  Loader2,
  Minus,
  RefreshCw,
  Trash2,
} from 'lucide-vue-next'
import { http } from '@/shared/api/http'
import { toast } from '@/shared/toast'
import ConfirmDialog from '@/modules/patrol/components/ConfirmDialog.vue'
import {
  copyText,
  extractErrorText,
  formatDurationMs,
  formatFileSize,
  formatTaskClock,
} from '@/modules/patrol/utils'
import '@/modules/patrol/patrol.css'
import {
  emptyTaskCounts,
  fetchTaskSourceOutcomes,
  formatTaskScore,
  mergeSnapshots,
  subscribeTaskMonitorRefresh,
  type TaskMonitorCounts,
  type TaskSourceSnapshot,
  type UnifiedTask,
} from './taskSources'

const PAGE_SIZE = 5
const POLL_INTERVAL_MS = 5000

type RouterLike = { push: (path: string) => unknown }
function resolveRouter(): RouterLike | null {
  try {
    if (typeof (vueRouter as { useRouter?: unknown }).useRouter === 'function') {
      return (vueRouter.useRouter as () => RouterLike)()
    }
  } catch {
    /* 无 router 上下文（如独立挂载组件）时静默降级 */
  }
  return null
}

const router = resolveRouter()

const expanded = ref(false)
const loading = ref(false)
const refreshing = ref(false)
const snapshots = ref<Record<string, TaskSourceSnapshot>>({})
const pageNum = ref(1)
const statusFilter = ref<number | null>(null)
const expandedItems = ref<Record<string, boolean>>({})
const retryingKey = ref('')

const pos = reactive({ right: 10, top: 10 })
const confirmVisible = ref(false)
const pendingDeleteTask = ref<UnifiedTask | null>(null)

let loadSeq = 0
let pollTimer: ReturnType<typeof setInterval> | null = null
let unsubscribeRefresh: (() => void) | null = null

const merged = computed(() => mergeSnapshots(snapshots.value))
const allTasks = computed(() => merged.value.tasks)
const counts = computed<TaskMonitorCounts>(() => merged.value.counts || emptyTaskCounts())

const filteredTasks = computed(() => {
  const filter = statusFilter.value
  if (filter === null) return allTasks.value
  if (filter === 0) return allTasks.value.filter((task) => task.tone === 'running')
  if (filter === 1) return allTasks.value.filter((task) => task.status === 'success')
  return allTasks.value.filter((task) => task.tone === 'failed')
})

const total = computed(() => filteredTasks.value.length)
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / PAGE_SIZE)))
const pagedTasks = computed(() => {
  const start = (pageNum.value - 1) * PAGE_SIZE
  return filteredTasks.value.slice(start, start + PAGE_SIZE)
})

const hasRunning = computed(
  () => Number(counts.value.running) > 0 || allTasks.value.some((task) => task.tone === 'running'),
)

const statCards = computed(() => [
  { key: 'all', label: '全部任务', value: counts.value.all, status: null as number | null },
  { key: 'running', label: '执行中', value: counts.value.running, status: 0 as number | null },
  { key: 'done', label: '执行完成', value: counts.value.done, status: 1 as number | null },
  { key: 'failed', label: '失败', value: counts.value.failed, status: 3 as number | null },
])

watch(totalPages, (pages) => {
  if (pageNum.value > pages) pageNum.value = pages
  if (pageNum.value < 1) pageNum.value = 1
})

async function loadTasks(silent = false) {
  const mySeq = ++loadSeq
  if (!silent) loading.value = true
  try {
    const outcomes = await fetchTaskSourceOutcomes()
    if (mySeq !== loadSeq) return
    const next = { ...snapshots.value }
    for (const outcome of outcomes) {
      // 单个来源失败时保留其上次快照；所有来源都静默失败也不弹提示
      if (outcome.snapshot) next[outcome.key] = outcome.snapshot
    }
    snapshots.value = next
  } catch {
    /* 监控静默失败，不打扰主流程 */
  } finally {
    if (mySeq === loadSeq && !silent) loading.value = false
  }
}

async function refresh() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    await loadTasks(true)
  } finally {
    refreshing.value = false
  }
}

function toggleExpand() {
  expanded.value = !expanded.value
}

watch(expanded, (value) => {
  if (value) void loadTasks()
  else void loadTasks(true)
})

function pillClass(task: UnifiedTask): string {
  if (task.tone === 'neutral') return 'is-hidden'
  return `is-${task.tone}`
}

function durationText(task: UnifiedTask): string {
  if (task.startMs == null) return ''
  if (task.endMs != null) return formatDurationMs(Math.max(0, task.endMs - task.startMs))
  if (task.tone === 'running') return formatDurationMs(Math.max(0, Date.now() - task.startMs))
  return ''
}

function onStatClick(card: { status: number | null }) {
  if (statusFilter.value === card.status) return
  statusFilter.value = card.status
  pageNum.value = 1
}

function isCardActive(card: { status: number | null }): boolean {
  return statusFilter.value === card.status
}

function changePage(target: number) {
  const p = Math.min(Math.max(1, target), totalPages.value)
  if (p === pageNum.value) return
  pageNum.value = p
}

async function copyTaskId(task: UnifiedTask) {
  const id = String(task.taskId || '').trim()
  if (!id) return
  const ok = await copyText(id)
  if (ok) toast('任务ID已复制', 'success')
  else toast('复制失败，请手动复制', 'error')
}

function askDelete(task: UnifiedTask) {
  if (!task.deleteUrl) return
  pendingDeleteTask.value = task
  confirmVisible.value = true
}

async function confirmDelete() {
  const task = pendingDeleteTask.value
  if (!task?.deleteUrl) return
  try {
    await http.delete(task.deleteUrl)
    confirmVisible.value = false
    pendingDeleteTask.value = null
    toast('任务已删除', 'success')
    await loadTasks(true)
  } catch (e) {
    toast(extractErrorText(e, '删除失败，请稍后重试'), 'error')
  }
}

function toggleItems(key: string) {
  expandedItems.value = { ...expandedItems.value, [key]: !expandedItems.value[key] }
}

async function retryTask(task: UnifiedTask) {
  if (!task.retry || retryingKey.value) return
  retryingKey.value = task.key
  try {
    await http.post(task.retry.url, { includeSkipped: task.retry.includeSkipped })
    await loadTasks(true)
  } catch (e) {
    toast(extractErrorText(e, '重试失败，请稍后重试'), 'error')
  } finally {
    retryingKey.value = ''
  }
}

function goCollect(task: UnifiedTask) {
  if (!task.collectPath || !router) return
  void router.push(task.collectPath)
}

function timeText(task: UnifiedTask): string {
  return formatTaskClock(task.createTime) || '—'
}

function gainText(value: number | null | undefined): string {
  return formatTaskScore(value)
}

/* --------------------------- 拖动 --------------------------- */

let dragState: { startX: number; startY: number; startRight: number; startTop: number } | null = null

function onDragStart(event: MouseEvent) {
  const target = event.target as HTMLElement | null
  if (target && target.closest('button')) return
  dragState = {
    startX: event.clientX,
    startY: event.clientY,
    startRight: pos.right,
    startTop: pos.top,
  }
  document.addEventListener('mousemove', onDragMove)
  document.addEventListener('mouseup', onDragEnd)
}

function onDragMove(event: MouseEvent) {
  if (!dragState) return
  const dx = event.clientX - dragState.startX
  const dy = event.clientY - dragState.startY
  const width = expanded.value ? 450 : 158
  const height = expanded.value ? 570 : 40
  let right = dragState.startRight - dx
  let top = dragState.startTop + dy
  const vw = typeof window !== 'undefined' ? window.innerWidth : 0
  const vh = typeof window !== 'undefined' ? window.innerHeight : 0
  if (vw > width) right = Math.min(Math.max(10, right), vw - width - 10)
  if (vh > height) top = Math.min(Math.max(10, top), vh - height - 10)
  pos.right = Math.round(right)
  pos.top = Math.round(top)
}

function onDragEnd() {
  dragState = null
  document.removeEventListener('mousemove', onDragMove)
  document.removeEventListener('mouseup', onDragEnd)
}

onMounted(() => {
  unsubscribeRefresh = subscribeTaskMonitorRefresh(() => {
    void refresh()
  })
  void loadTasks()
  pollTimer = setInterval(() => {
    if (
      typeof document !== 'undefined' &&
      (document.hidden === true || document.visibilityState === 'hidden')
    ) {
      return
    }
    if (!expanded.value) return
    if (!hasRunning.value) return
    void loadTasks(true)
  }, POLL_INTERVAL_MS)
})

onBeforeUnmount(() => {
  if (pollTimer) clearInterval(pollTimer)
  pollTimer = null
  unsubscribeRefresh?.()
  unsubscribeRefresh = null
  onDragEnd()
})

defineExpose({ refresh })
</script>

<template>
  <div
    class="pt-monitor"
    :class="{ 'is-expanded': expanded, 'is-collapsed': !expanded }"
    :style="{ right: `${pos.right}px`, top: `${pos.top}px` }"
  >
    <div class="pt-monitor__bar" @mousedown="onDragStart" @click="!expanded && toggleExpand()">
      <GripVertical :size="14" class="pt-monitor__grip" />
      <ListTodo :size="15" class="pt-monitor__bar-icon" />
      <span class="pt-monitor__title">任务监控</span>
      <span v-if="counts.running > 0" class="pt-monitor__badge">{{ counts.running }}</span>
      <span class="pt-monitor__spacer"></span>
      <button
        type="button"
        class="pt-monitor__icon-btn"
        title="刷新"
        aria-label="刷新任务监控"
        @click.stop="refresh"
      >
        <RefreshCw :size="14" :class="{ 'pt-spin': refreshing }" />
      </button>
      <button
        v-if="expanded"
        type="button"
        class="pt-monitor__icon-btn"
        title="收起"
        aria-label="收起任务监控"
        @click.stop="toggleExpand"
      >
        <Minus :size="14" />
      </button>
      <button
        v-else
        type="button"
        class="pt-monitor__icon-btn"
        title="展开"
        aria-label="展开任务监控"
        @click.stop="toggleExpand"
      >
        <ChevronDown :size="14" />
      </button>
    </div>

    <div v-if="expanded" class="pt-monitor__body">
      <div class="pt-monitor__hint">
        <div>跟卖监控任务数据仅保留6小时，到期自动清空且无法恢复</div>
        <div class="pt-monitor__hint-sub">
          采集箱 AI 任务持久化保存：最长保留2小时，最多50个任务，单任务最多200个商品
        </div>
      </div>
      <div class="pt-monitor__stats">
        <button
          v-for="card in statCards"
          :key="card.key"
          type="button"
          class="pt-monitor-stat"
          :class="{ 'is-active': isCardActive(card), 'is-failed': card.key === 'failed' }"
          @click="onStatClick(card)"
        >
          <span class="pt-monitor-stat__label">{{ card.label }}</span>
          <span class="pt-monitor-stat__value">{{ card.value }}</span>
        </button>
      </div>

      <div class="pt-monitor__list">
        <template v-if="pagedTasks.length">
          <div
            v-for="task in pagedTasks"
            :key="task.key"
            class="pt-monitor-task"
            :data-source="task.source"
            :data-status="task.status"
          >
            <div class="pt-monitor-task__top">
              <span class="pt-monitor-task__type">{{ task.title }}</span>
              <span class="pt-monitor-task__shop" :title="task.subtitle">{{ task.subtitle || '—' }}</span>
              <span class="pt-monitor-pill" :class="pillClass(task)">
                <Loader2 v-if="task.spin" :size="11" class="pt-spin" />
                {{ task.statusLabel }}
              </span>
              <button
                v-if="task.deleteUrl"
                type="button"
                class="pt-monitor-task__delete"
                title="删除任务"
                aria-label="删除任务"
                @click="askDelete(task)"
              >
                <Trash2 :size="13" />
              </button>
            </div>
            <div class="pt-monitor-task__meta">
              <Clock :size="12" />
              <span>{{ timeText(task) }}</span>
              <span v-if="durationText(task)" class="pt-monitor-task__duration">耗时 {{ durationText(task) }}</span>
              <span v-if="task.expectedGain > 0" class="pt-monitor-task__gain">
                预计 +{{ gainText(task.expectedGain) }} 分
              </span>
              <span v-if="task.summaryFailed > 0" class="pt-monitor-task__fail-count">
                失败 {{ task.summaryFailed }}
              </span>
              <span v-if="task.summarySkipped > 0" class="pt-monitor-task__skip-count">
                跳过 {{ task.summarySkipped }}
              </span>
            </div>
            <div class="pt-monitor-task__progress-row">
              <div class="pt-monitor-bar">
                <div class="pt-monitor-bar__inner" :style="{ width: `${task.percent}%` }"></div>
              </div>
              <span class="pt-monitor-task__percent">{{ task.percent }}%</span>
            </div>
            <div class="pt-monitor-task__progress-meta">
              <button
                type="button"
                class="pt-monitor-task__id"
                title="点击复制任务ID"
                @click="copyTaskId(task)"
              >
                #{{ task.taskId }}
              </button>
              <span>进度：{{ task.progress.done }} / {{ task.progress.total }}</span>
            </div>
            <div v-if="task.outputs.length" class="pt-monitor-task__outputs">
              <a
                v-for="(out, idx) in task.outputs"
                :key="idx"
                class="pt-monitor-output"
                :href="out.url || '#'"
                target="_blank"
                rel="noopener"
              >
                <Download :size="12" />
                <span>{{ out.name || '下载文件' }}</span>
                <span v-if="out.size" class="pt-muted">({{ formatFileSize(out.size) }})</span>
              </a>
            </div>
            <div v-if="task.errorLine" class="pt-monitor-task__error">{{ task.errorLine }}</div>

            <div v-if="task.items.length" class="pt-monitor-task__actions">
              <button
                type="button"
                class="pt-monitor-task__items-toggle"
                :aria-expanded="Boolean(expandedItems[task.key])"
                @click="toggleItems(task.key)"
              >
                {{ expandedItems[task.key] ? '收起商品' : `查看商品（${task.items.length}）` }}
              </button>
            </div>
            <div v-if="task.items.length && expandedItems[task.key]" class="pt-monitor-task__items">
              <div
                v-for="item in task.items"
                :key="item.productId"
                class="pt-monitor-item"
                :data-status="item.status"
              >
                <div class="pt-monitor-item__line">
                  <span class="pt-monitor-item__status" :class="`is-${item.statusTone}`">
                    {{ item.statusLabel }}
                  </span>
                  <span class="pt-monitor-item__title" :title="item.title || item.productId">
                    {{ item.title || item.productId }}
                  </span>
                  <span v-if="item.showScore" class="pt-monitor-item__score">
                    {{ gainText(item.scoreBefore) }}→{{ gainText(item.scoreAfter) }}
                    <em v-if="item.estimatedGain > 0">+{{ gainText(item.estimatedGain) }}</em>
                  </span>
                </div>
                <div class="pt-monitor-item__sub">
                  <span class="pt-monitor-item__id">{{ item.productId }}</span>
                  <span
                    v-if="item.detail"
                    class="pt-monitor-item__detail"
                    :class="{ 'is-error': item.status === 'failed' }"
                  >{{ item.detail }}</span>
                </div>
              </div>
            </div>

            <div v-if="task.retry || task.collectPath" class="pt-monitor-task__actions">
              <button
                v-if="task.retry"
                type="button"
                class="pt-monitor-task__retry"
                :disabled="retryingKey === task.key"
                @click="retryTask(task)"
              >
                {{ retryingKey === task.key ? '重试中…' : task.retry.label }}
              </button>
              <button
                v-if="task.collectPath"
                type="button"
                class="pt-monitor-task__collect"
                @click="goCollect(task)"
              >
                前往采集箱
              </button>
            </div>
          </div>
        </template>
        <div v-else class="pt-monitor__empty">{{ loading ? '加载中...' : '暂无任务' }}</div>
      </div>

      <div class="pt-monitor__pager">
        <button
          type="button"
          class="pt-monitor__page-btn"
          :disabled="pageNum <= 1"
          @click="changePage(pageNum - 1)"
        >
          上一页
        </button>
        <span class="pt-monitor__page-info">{{ pageNum }} / {{ totalPages }}</span>
        <button
          type="button"
          class="pt-monitor__page-btn"
          :disabled="pageNum >= totalPages"
          @click="changePage(pageNum + 1)"
        >
          下一页
        </button>
      </div>
    </div>

    <ConfirmDialog
      :visible="confirmVisible"
      title="提示"
      message="删除后将永久移除该任务记录，确认删除吗?"
      confirm-text="删除任务"
      danger
      @update:visible="confirmVisible = $event"
      @cancel="pendingDeleteTask = null"
      @confirm="confirmDelete"
    />
  </div>
</template>
