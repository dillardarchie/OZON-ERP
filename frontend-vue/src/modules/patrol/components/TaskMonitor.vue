<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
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
import { deleteMonitorTask, getMonitorRunningCount, getMonitorTasks } from '../api/patrol'
import type { MonitorCounts, MonitorTask } from '../types'
import {
  copyText,
  extractErrorText,
  formatDurationMs,
  formatFileSize,
  formatTaskClock,
  MONITOR_TASK_TYPE_LABEL,
  MONITOR_TASK_TYPES,
  monitorTaskProgress,
  parseOutputs,
  taskDurationMs,
} from '../utils'
import { toast } from '@/shared/toast'
import ConfirmDialog from './ConfirmDialog.vue'

const PAGE_SIZE = 5

const expanded = ref(false)
const loading = ref(false)
const refreshing = ref(false)
const rows = ref<MonitorTask[]>([])
const total = ref(0)
const counts = ref<MonitorCounts>({ all: 0, running: 0, done: 0, failed: 0 })
const pageNum = ref(1)
const statusFilter = ref<number | null>(null)

const pos = reactive({ right: 10, top: 10 })
const confirmVisible = ref(false)
const pendingDeleteId = ref<string | number | null>(null)

let loadSeq = 0
let pollTimer: ReturnType<typeof setInterval> | null = null

const totalPages = computed(() => Math.max(1, Math.ceil((total.value || 0) / PAGE_SIZE)))
const hasRunning = computed(
  () => Number(counts.value.running) > 0 || rows.value.some((task) => Number(task.status) === 0),
)

const statCards = computed(() => [
  { key: 'all', label: '全部任务', value: counts.value.all, status: null as number | null },
  { key: 'running', label: '执行中', value: counts.value.running, status: 0 as number | null },
  { key: 'done', label: '执行完成', value: counts.value.done, status: 1 as number | null },
  { key: 'failed', label: '失败', value: counts.value.failed, status: 3 as number | null },
])

async function loadTasks(silent = false) {
  const mySeq = ++loadSeq
  if (!silent) loading.value = true
  try {
    const res = await getMonitorTasks({
      pageNum: pageNum.value,
      pageSize: PAGE_SIZE,
      taskTypes: MONITOR_TASK_TYPES,
      status: statusFilter.value,
    })
    if (mySeq !== loadSeq) return
    rows.value = res.rows
    total.value = res.total
    counts.value = res.counts
    if (pageNum.value > totalPages.value) {
      pageNum.value = totalPages.value
    }
  } catch {
    /* 监控静默失败，不打扰主流程 */
  } finally {
    if (mySeq === loadSeq && !silent) loading.value = false
  }
}

async function loadRunningCount() {
  try {
    const n = await getMonitorRunningCount(MONITOR_TASK_TYPES)
    counts.value = { ...counts.value, running: n }
  } catch {
    /* ignore */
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
  if (value) loadTasks()
  else loadRunningCount()
})

function typeLabel(task: MonitorTask): string {
  return MONITOR_TASK_TYPE_LABEL[String(task.taskType)] ?? String(task.taskType ?? '任务')
}

function statusLabel(status: unknown): string {
  const s = Number(status)
  if (s === 0) return '执行中'
  if (s === 1) return '成功'
  if (s === 3) return '失败'
  return '不可见'
}

function statusClass(status: unknown): string {
  const s = Number(status)
  if (s === 0) return 'is-running'
  if (s === 1) return 'is-success'
  if (s === 3) return 'is-failed'
  return 'is-hidden'
}

function durationText(task: MonitorTask): string {
  return formatDurationMs(taskDurationMs(task, Date.now()))
}

function progress(task: MonitorTask): number {
  return monitorTaskProgress(task)
}

function outputs(task: MonitorTask) {
  return parseOutputs(task.outputs).filter((item) => item && (item.url || item.name))
}

function onStatClick(card: { status: number | null }) {
  if (statusFilter.value === card.status) return
  statusFilter.value = card.status
  pageNum.value = 1
  loadTasks()
}

function isCardActive(card: { status: number | null }): boolean {
  return statusFilter.value === card.status
}

function changePage(target: number) {
  const p = Math.min(Math.max(1, target), totalPages.value)
  if (p === pageNum.value) return
  pageNum.value = p
  loadTasks()
}

async function copyTaskId(task: MonitorTask) {
  const id = String(task.taskId ?? task.id ?? '').trim()
  if (!id) return
  const ok = await copyText(id)
  if (ok) toast('任务ID已复制', 'success')
  else toast('复制失败，请手动复制', 'error')
}

function askDelete(task: MonitorTask) {
  pendingDeleteId.value = task.id
  confirmVisible.value = true
}

async function confirmDelete() {
  const id = pendingDeleteId.value
  if (id == null) return
  try {
    await deleteMonitorTask(id)
    confirmVisible.value = false
    pendingDeleteId.value = null
    toast('任务已删除', 'success')
    if (rows.value.length === 1 && pageNum.value > 1) pageNum.value -= 1
    await loadTasks()
  } catch (e) {
    toast(extractErrorText(e, '删除失败，请稍后重试'), 'error')
  }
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
  loadTasks()
  pollTimer = setInterval(() => {
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
    if (!expanded.value) return
    if (!hasRunning.value) return
    loadTasks(true)
  }, 5000)
})

onBeforeUnmount(() => {
  if (pollTimer) clearInterval(pollTimer)
  pollTimer = null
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
      <div class="pt-monitor__hint">任务数据仅保留6小时，到期自动清空且无法恢复</div>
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
        <template v-if="rows.length">
          <div v-for="task in rows" :key="String(task.id)" class="pt-monitor-task">
            <div class="pt-monitor-task__top">
              <span class="pt-monitor-task__type">{{ typeLabel(task) }}</span>
              <span class="pt-monitor-task__shop" :title="task.shopName || ''">{{ task.shopName || '—' }}</span>
              <span class="pt-monitor-pill" :class="statusClass(task.status)">
                <Loader2 v-if="Number(task.status) === 0" :size="11" class="pt-spin" />
                {{ statusLabel(task.status) }}
              </span>
              <button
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
              <span>{{ formatTaskClock(task.createTime) || '—' }}</span>
              <span v-if="durationText(task)" class="pt-monitor-task__duration">耗时 {{ durationText(task) }}</span>
            </div>
            <div class="pt-monitor-task__progress-row">
              <div class="pt-monitor-bar">
                <div class="pt-monitor-bar__inner" :style="{ width: `${progress(task)}%` }"></div>
              </div>
              <span class="pt-monitor-task__percent">{{ progress(task) }}%</span>
            </div>
            <div class="pt-monitor-task__progress-meta">
              <button
                type="button"
                class="pt-monitor-task__id"
                title="点击复制任务ID"
                @click="copyTaskId(task)"
              >
                #{{ task.taskId ?? task.id }}
              </button>
              <span>进度：{{ task.completedCount ?? 0 }} / {{ task.totalCount ?? 0 }}</span>
            </div>
            <div v-if="Number(task.status) === 1 && outputs(task).length" class="pt-monitor-task__outputs">
              <a
                v-for="(out, idx) in outputs(task)"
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
            <div v-if="Number(task.status) === 3" class="pt-monitor-task__error">
              失败原因：{{ task.errorMsg || '未知错误' }}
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
      @cancel="pendingDeleteId = null"
      @confirm="confirmDelete"
    />
  </div>
</template>
