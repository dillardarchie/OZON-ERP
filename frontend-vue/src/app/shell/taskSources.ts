/**
 * 全局任务监控：统一任务卡模型、来源适配器与刷新事件。
 *
 * 本版聚合两类来源：
 * - 跟卖监控任务（patrol_monitor_tasks，经 GET /api/patrol/monitor/tasks）
 * - 采集箱持久化 AI 任务（catalog_enrichment_jobs，经 GET /api/catalog/enrichment/jobs）
 *
 * 后续接入巡查/发布等来源时：在 TASK_SOURCE_REGISTRY 注册来源元信息，并在
 * TASK_SOURCES 增加一个 fetch 适配器，返回相同的 UnifiedTask 形状即可；
 * 悬浮框组件只认统一模型，不按来源写分支。
 */
import { http } from '@/shared/api/http'
import { getMonitorTasks } from '@/modules/patrol/api/patrol'
import type { MonitorOutput, MonitorTask } from '@/modules/patrol/types'
import {
  MONITOR_TASK_TYPE_LABEL,
  MONITOR_TASK_TYPES,
  parseOutputs,
  parseTimeMs,
} from '@/modules/patrol/utils'

/* ----------------------------- 统一模型 ----------------------------- */

export type UnifiedTaskTone = 'running' | 'success' | 'failed' | 'neutral'

export interface UnifiedTaskItem {
  productId: string
  title: string
  status: string
  statusLabel: string
  statusTone: UnifiedTaskTone
  scoreBefore: number | null
  scoreAfter: number | null
  showScore: boolean
  estimatedGain: number
  detail: string
}

export interface UnifiedTaskRetry {
  url: string
  includeSkipped: boolean
  label: string
}

export interface UnifiedTask {
  key: string
  source: string
  sourceLabel: string
  /** 卡片主标题：跟卖任务类型（商品同步/导出被跟数据）或采集箱来源·模式 */
  title: string
  /** 副标题：跟卖任务为店铺名；采集箱任务为商品数量 */
  subtitle: string
  taskId: string
  status: string
  statusLabel: string
  tone: UnifiedTaskTone
  spin: boolean
  startMs: number | null
  endMs: number | null
  createTime: string | number | null
  progress: { done: number; total: number }
  percent: number
  errorLine: string
  outputs: MonitorOutput[]
  deletable: boolean
  deleteUrl: string | null
  retry: UnifiedTaskRetry | null
  collectPath: string | null
  items: UnifiedTaskItem[]
  summaryFailed: number
  summarySkipped: number
  expectedGain: number
}

export interface TaskMonitorCounts {
  all: number
  running: number
  done: number
  failed: number
}

export interface TaskSourceSnapshot {
  tasks: UnifiedTask[]
  counts: TaskMonitorCounts
}

/* ----------------------------- 来源注册表 ----------------------------- */

export interface TaskSourceMeta {
  key: string
  label: string
  supportsDelete: boolean
}

export const TASK_SOURCE_REGISTRY: Record<string, TaskSourceMeta> = {
  patrol: {
    key: 'patrol',
    label: '跟卖监控',
    supportsDelete: true,
  },
  catalog_enrichment: {
    key: 'catalog_enrichment',
    label: '采集箱 AI',
    supportsDelete: false,
  },
}

const FALLBACK_SOURCE: TaskSourceMeta = {
  key: 'unknown',
  label: '后台任务',
  supportsDelete: false,
}

export function resolveTaskSource(source?: string): TaskSourceMeta {
  return TASK_SOURCE_REGISTRY[String(source || '')] || FALLBACK_SOURCE
}

export function emptyTaskCounts(): TaskMonitorCounts {
  return { all: 0, running: 0, done: 0, failed: 0 }
}

/* ----------------------------- 跟卖监控适配器 ----------------------------- */

const PATROL_LIST_PAGE_SIZE = 100

function patrolStatusMeta(status: unknown): {
  status: string
  label: string
  tone: UnifiedTaskTone
  spin: boolean
} {
  const value = Number(status)
  if (value === 0) return { status: 'running', label: '执行中', tone: 'running', spin: true }
  if (value === 1) return { status: 'success', label: '成功', tone: 'success', spin: false }
  if (value === 3) return { status: 'failed', label: '失败', tone: 'failed', spin: false }
  return { status: 'unknown', label: '不可见', tone: 'neutral', spin: false }
}

export function adaptPatrolTask(task: MonitorTask): UnifiedTask {
  const meta = patrolStatusMeta(task.status)
  const statusValue = Number(task.status)
  const createMs = parseTimeMs(task.createTime)
  const updateMs = parseTimeMs(task.updateTime)
  const total = Math.max(0, Number(task.totalCount ?? 0) || 0)
  const done = Math.max(0, Number(task.completedCount ?? 0) || 0)
  const percent = total > 0 ? Math.max(0, Math.min(100, Math.floor((done / total) * 100))) : 0
  // 保持既有耗时口径：执行中按 now-create；成功按 update-create；失败不显示耗时。
  const endMs = statusValue === 1 ? updateMs : null
  const taskId = String(task.taskId ?? task.id ?? '')
  const typeLabel = MONITOR_TASK_TYPE_LABEL[String(task.taskType)] ?? String(task.taskType ?? '任务')
  return {
    key: `patrol:${String(task.id)}`,
    source: 'patrol',
    sourceLabel: resolveTaskSource('patrol').label,
    title: typeLabel,
    subtitle: task.shopName || '—',
    taskId,
    status: meta.status,
    statusLabel: meta.label,
    tone: meta.tone,
    spin: meta.spin,
    startMs: createMs,
    endMs,
    createTime: task.createTime ?? null,
    progress: { done, total },
    percent,
    errorLine: statusValue === 3 ? `失败原因：${task.errorMsg || '未知错误'}` : '',
    outputs:
      statusValue === 1
        ? parseOutputs(task.outputs).filter((item) => item && (item.url || item.name))
        : [],
    deletable: true,
    deleteUrl: `/api/patrol/monitor/tasks/${encodeURIComponent(String(task.id))}`,
    retry: null,
    collectPath: null,
    items: [],
    summaryFailed: 0,
    summarySkipped: 0,
    expectedGain: 0,
  }
}

function patrolCountsFromRows(tasks: UnifiedTask[]): TaskMonitorCounts {
  const counts = emptyTaskCounts()
  for (const task of tasks) {
    counts.all += 1
    if (task.tone === 'running') counts.running += 1
    else if (task.tone === 'success') counts.done += 1
    else if (task.tone === 'failed') counts.failed += 1
  }
  return counts
}

async function fetchPatrolSnapshot(): Promise<TaskSourceSnapshot> {
  const response = await getMonitorTasks({
    pageNum: 1,
    pageSize: PATROL_LIST_PAGE_SIZE,
    taskTypes: MONITOR_TASK_TYPES,
  })
  const tasks = response.rows.map(adaptPatrolTask)
  const counts: TaskMonitorCounts = {
    all: Number(response.counts?.all ?? 0) || tasks.length,
    running: Number(response.counts?.running ?? 0) || 0,
    done: Number(response.counts?.done ?? 0) || 0,
    failed: Number(response.counts?.failed ?? 0) || 0,
  }
  // 后端未返回 counts 字段时按行聚合，避免全部显示 0
  const hasCounts =
    Number(response.counts?.all ?? 0) +
      Number(response.counts?.running ?? 0) +
      Number(response.counts?.done ?? 0) +
      Number(response.counts?.failed ?? 0) >
    0
  return { tasks, counts: hasCounts ? counts : patrolCountsFromRows(tasks) }
}

/* ----------------------------- 采集箱 AI 适配器 ----------------------------- */

export interface EnrichmentJobBriefItem {
  productId?: string
  status?: string
  title?: string
  reason?: string
  error?: string
  errorCode?: string
  scoreBefore?: number | null
  scoreAfterEstimate?: number | null
  estimatedGain?: number
  actions?: string[]
}

export interface EnrichmentJobSummary {
  id: string
  jobId?: string
  source?: string
  status?: string
  mode?: string
  createdAt?: string | null
  updatedAt?: string | null
  startedAt?: string | null
  finishedAt?: string | null
  summary?: {
    total?: number
    pending?: number
    running?: number
    success?: number
    failed?: number
    skipped?: number
    interrupted?: number
  }
  progress?: { done?: number; total?: number; percent?: number }
  expectedGain?: number
  note?: string
  productIds?: string[]
  items?: EnrichmentJobBriefItem[]
  canRetry?: boolean
  canRetrySkipped?: boolean
}

export interface EnrichmentJobListResponse {
  list?: EnrichmentJobSummary[]
  total?: number
  counts?: {
    total?: number
    active?: number
    pending?: number
    running?: number
    completed?: number
    interrupted?: number
    failed?: number
    completedToday?: number
  }
}

const ENRICHMENT_LIST_LIMIT = 50
const ENRICHMENT_MODE_LABEL: Record<string, string> = {
  manual: 'AI 丰富信息',
  score_optimize: '评分缺口优化',
}
const ENRICHMENT_ITEM_STATUS: Record<string, { label: string; tone: UnifiedTaskTone }> = {
  pending: { label: '排队中', tone: 'running' },
  running: { label: '处理中', tone: 'running' },
  success: { label: '已完成', tone: 'success' },
  failed: { label: '失败', tone: 'failed' },
  skipped: { label: '已跳过', tone: 'neutral' },
  interrupted: { label: '已中断', tone: 'failed' },
}

export function formatTaskScore(value: number | null | undefined): string {
  if (value === null || value === undefined) return '—'
  const n = Number(value)
  if (!Number.isFinite(n)) return '—'
  return Number.isInteger(n) ? String(n) : n.toFixed(1)
}

export function enrichmentModeLabel(mode?: string): string {
  return ENRICHMENT_MODE_LABEL[String(mode || 'manual')] || 'AI 任务'
}

export function enrichmentItemStatus(status?: string): { label: string; tone: UnifiedTaskTone } {
  const key = String(status || '')
  return ENRICHMENT_ITEM_STATUS[key] || { label: key || '未知', tone: 'neutral' }
}

export function enrichmentIsPartialFailed(job: EnrichmentJobSummary): boolean {
  return (
    String(job.status || '') === 'completed' &&
    Number(job.summary?.failed ?? 0) > 0
  )
}

function enrichmentStatusMeta(job: EnrichmentJobSummary): {
  status: string
  label: string
  tone: UnifiedTaskTone
  spin: boolean
} {
  const status = String(job.status || '')
  if (status === 'pending') return { status: 'pending', label: '排队中', tone: 'running', spin: true }
  if (status === 'running') return { status: 'running', label: '运行中', tone: 'running', spin: true }
  if (status === 'completed') {
    if (Number(job.summary?.failed ?? 0) > 0) {
      return { status: 'partial_failed', label: '部分失败', tone: 'failed', spin: false }
    }
    return { status: 'success', label: '已完成', tone: 'success', spin: false }
  }
  if (status === 'interrupted') {
    return { status: 'interrupted', label: '已中断', tone: 'failed', spin: false }
  }
  if (status === 'failed') return { status: 'failed', label: '失败', tone: 'failed', spin: false }
  return { status: status || 'unknown', label: '处理中', tone: 'neutral', spin: false }
}

function adaptEnrichmentItem(item: EnrichmentJobBriefItem): UnifiedTaskItem {
  const status = String(item.status || 'pending')
  const meta = enrichmentItemStatus(status)
  const scoreBefore = item.scoreBefore === null || item.scoreBefore === undefined
    ? null
    : Number(item.scoreBefore)
  const scoreAfter = item.scoreAfterEstimate === null || item.scoreAfterEstimate === undefined
    ? scoreBefore
    : Number(item.scoreAfterEstimate)
  const detail = status === 'failed' ? item.error || item.reason || '' : item.reason || ''
  return {
    productId: String(item.productId || ''),
    title: String(item.title || ''),
    status,
    statusLabel: meta.label,
    statusTone: meta.tone,
    scoreBefore: scoreBefore !== null && Number.isFinite(scoreBefore) ? scoreBefore : null,
    scoreAfter: scoreAfter !== null && Number.isFinite(scoreAfter) ? scoreAfter : null,
    showScore: scoreBefore !== null && Number.isFinite(scoreBefore),
    estimatedGain: Number(item.estimatedGain ?? 0) || 0,
    detail: String(detail || ''),
  }
}

export function adaptEnrichmentJob(job: EnrichmentJobSummary): UnifiedTask {
  const meta = enrichmentStatusMeta(job)
  const summary = job.summary || {}
  const items = (job.items || []).map(adaptEnrichmentItem)
  const total = Math.max(
    0,
    Number(
      job.progress?.total ??
        summary.total ??
        job.productIds?.length ??
        items.length ??
        0,
    ) || 0,
  )
  const pending = Number(summary.pending ?? 0) || 0
  const running = Number(summary.running ?? 0) || 0
  const fallbackDone = Math.max(0, total - pending - running)
  const rawDone = job.progress?.done ?? fallbackDone
  const done = Math.max(0, Math.min(total, Number(rawDone) || 0))
  const rawPercent = Number(job.progress?.percent)
  const percent = Number.isFinite(rawPercent) && job.progress?.percent !== undefined
    ? Math.max(0, Math.min(100, rawPercent))
    : total > 0
      ? Math.round((done * 100) / total)
      : 0
  const active = job.status === 'pending' || job.status === 'running'
  const createdMs = parseTimeMs(job.createdAt)
  const finishedMs = parseTimeMs(job.finishedAt) ?? parseTimeMs(job.updatedAt)
  const jobId = String(job.id || job.jobId || '')
  const failedCount = Number(summary.failed ?? 0) || 0
  const skippedCount = Number(summary.skipped ?? 0) || 0
  const interruptedCount = Number(summary.interrupted ?? 0) || 0
  const modeLabel = enrichmentModeLabel(job.mode)
  const canRetry = !active && Boolean(job.canRetry || job.canRetrySkipped)
  const includeSkipped = !job.canRetry && Boolean(job.canRetrySkipped)
  let errorLine = ''
  if (meta.status === 'partial_failed') {
    errorLine = `失败原因：${failedCount} 个商品处理失败，可展开查看`
  } else if (meta.status === 'failed') {
    errorLine = `失败原因：${job.note || '任务执行失败，可重试'}`
  } else if (meta.status === 'interrupted') {
    errorLine = `中断原因：${
      interruptedCount > 0 ? `${interruptedCount} 个商品未完成` : '任务已中断'
    }，可重试继续`
  }
  return {
    key: `catalog_enrichment:${String(job.id)}`,
    source: 'catalog_enrichment',
    sourceLabel: resolveTaskSource('catalog_enrichment').label,
    title: `采集箱 AI · ${modeLabel}`,
    subtitle: `共 ${total} 个商品`,
    taskId: jobId,
    status: meta.status,
    statusLabel: meta.label,
    tone: meta.tone,
    spin: meta.spin,
    startMs: createdMs,
    endMs: active ? null : finishedMs,
    createTime: job.createdAt ?? null,
    progress: { done, total },
    percent,
    errorLine,
    outputs: [],
    deletable: false,
    deleteUrl: null,
    retry: canRetry
      ? {
          url: `/api/catalog/enrichment/jobs/${encodeURIComponent(jobId)}/retry`,
          includeSkipped,
          label: includeSkipped ? '重试跳过项' : '重试',
        }
      : null,
    collectPath: '/collect',
    items,
    summaryFailed: failedCount,
    summarySkipped: skippedCount,
    expectedGain: Number(job.expectedGain ?? 0) || 0,
  }
}

function enrichmentCountsFromList(
  jobs: EnrichmentJobSummary[],
  response?: EnrichmentJobListResponse,
): TaskMonitorCounts {
  const tasks = jobs.map(adaptEnrichmentJob)
  const computed = emptyTaskCounts()
  for (const task of tasks) {
    computed.all += 1
    if (task.tone === 'running') computed.running += 1
    else if (task.tone === 'success') computed.done += 1
    else if (task.tone === 'failed') computed.failed += 1
  }
  const raw = response?.counts
  if (!raw || typeof raw !== 'object') return computed
  const hasApiCounts =
    Number(raw.total ?? 0) +
      Number(raw.active ?? 0) +
      Number(raw.completed ?? 0) +
      Number(raw.failed ?? 0) +
      Number(raw.interrupted ?? 0) >
    0
  if (!hasApiCounts) return computed
  // 列表上限 50 等于后端 MAX_JOBS，取回的列表已覆盖全部任务：按统一口径
  // 直接从任务状态汇总（completed 无失败项计入完成，failed/interrupted/
  // 部分失败计入失败），避免后端 counts.completed 含部分失败导致重复口径。
  const rawAll = Number(raw.total ?? 0) || 0
  if (jobs.length >= rawAll) return computed
  // 列表被截断兜底：用后端汇总，并按列表扣除部分失败任务
  const partialFailed = jobs.filter(enrichmentIsPartialFailed).length
  const all = rawAll || computed.all
  const running = Number(raw.active ?? computed.running) || 0
  const completed = Number(raw.completed ?? 0) || 0
  const failed = (Number(raw.failed ?? 0) || 0) + (Number(raw.interrupted ?? 0) || 0)
  return {
    all,
    running,
    done: Math.max(0, completed - partialFailed),
    failed,
  }
}

async function fetchCatalogSnapshot(): Promise<TaskSourceSnapshot> {
  const response = await http.get<EnrichmentJobListResponse>('/api/catalog/enrichment/jobs', {
    params: { limit: ENRICHMENT_LIST_LIMIT },
  })
  const data = response?.data
  if (!data || !Array.isArray(data.list)) {
    throw new Error('任务列表响应格式无效')
  }
  const jobs = data.list
  return {
    tasks: jobs.map(adaptEnrichmentJob),
    counts: enrichmentCountsFromList(jobs, data),
  }
}

/* ----------------------------- 来源聚合 ----------------------------- */

export interface TaskSourceDefinition {
  key: string
  fetch: () => Promise<TaskSourceSnapshot>
}

export const TASK_SOURCES: TaskSourceDefinition[] = [
  { key: 'patrol', fetch: fetchPatrolSnapshot },
  { key: 'catalog_enrichment', fetch: fetchCatalogSnapshot },
]

export interface TaskSourceOutcome {
  key: string
  snapshot: TaskSourceSnapshot | null
}

/** 并发拉取各来源；单个来源失败返回 null（由调用方保留上次快照），不抛出。 */
export async function fetchTaskSourceOutcomes(): Promise<TaskSourceOutcome[]> {
  const results = await Promise.allSettled(TASK_SOURCES.map((source) => source.fetch()))
  return TASK_SOURCES.map((source, index) => {
    const result = results[index]
    return {
      key: source.key,
      snapshot: result.status === 'fulfilled' ? result.value : null,
    }
  })
}

export function mergeSnapshots(
  snapshots: Record<string, TaskSourceSnapshot>,
): { tasks: UnifiedTask[]; counts: TaskMonitorCounts } {
  const tasks: UnifiedTask[] = []
  const counts = emptyTaskCounts()
  for (const key of Object.keys(snapshots)) {
    const snapshot = snapshots[key]
    tasks.push(...snapshot.tasks)
    counts.all += snapshot.counts.all
    counts.running += snapshot.counts.running
    counts.done += snapshot.counts.done
    counts.failed += snapshot.counts.failed
  }
  tasks.sort((a, b) => {
    const diff = (b.startMs ?? 0) - (a.startMs ?? 0)
    if (diff !== 0) return diff
    return a.key.localeCompare(b.key)
  })
  return { tasks, counts }
}

/* ----------------------------- 全局刷新事件 ----------------------------- */

type RefreshListener = () => void
const refreshListeners = new Set<RefreshListener>()

/** 业务页面（如巡查跟卖导出/同步后）请求全局任务监控立即刷新。 */
export function refreshTaskMonitor(): void {
  for (const listener of Array.from(refreshListeners)) {
    try {
      listener()
    } catch {
      /* 单个监听失败不影响其它监听 */
    }
  }
}

export function subscribeTaskMonitorRefresh(listener: RefreshListener): () => void {
  refreshListeners.add(listener)
  return () => {
    refreshListeners.delete(listener)
  }
}
