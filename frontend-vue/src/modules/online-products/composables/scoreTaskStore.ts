/**
 * 评分优化任务注册表 + 选择交接（handoff）唯一读写实现。
 *
 * 设计要点：
 * - 不再使用单一 active 键；任务按 `taskId` 键控持久化到 sessionStorage，
 *   每成功创建一个后端批次组就立即落盘（含冻结 items/actions/flags/groupIds/时间/终态摘要）。
 * - handoff 统一字段 `createdAt` / `expiresAt`（30 分钟 TTL），读取只校验不删除，
 *   仅在校验成功并被接收端消费后由调用方显式 `consumeSelectionHandoff()` 清理。
 * - 本文件不发起 HTTP，便于单测与复用。
 */
import { reactive } from 'vue'

import type {
  BatchItemAction,
  BatchOptimizeFlags,
  BatchProgress,
  OptimizeScopeItem,
  OptimizeScopeSnapshot,
} from '../types'
import { num } from '../utils/scoreFormat'
import { isRichDraftPending } from '../utils/richDraft'

/* ── 选择交接 handoff ─────────────────────────────────────────────── */

export const SELECTION_HANDOFF_KEY = 'geekozon.op.selection'
export const SELECTION_HANDOFF_TTL_MS = 30 * 60 * 1000
/** 旧版单活跃任务键：仅用于兼容读取/清理，不再写入。 */
export const LEGACY_ACTIVE_TASK_KEY = 'geekozon.content-optimizer.active'
export const TASK_REGISTRY_KEY = ['geekozon', 'content-optimizer', 'tasks', 'v1'].join('.')

export interface SelectionHandoff {
  ids: number[]
  source: string
  createdAt: number
  expiresAt: number
}

export type HandoffReadStatus = 'ok' | 'empty' | 'expired' | 'corrupt' | 'storage_error'

export interface HandoffReadResult {
  status: HandoffReadStatus
  ids?: number[]
  payload?: SelectionHandoff
  error?: string
}

function safeStorage(): Storage | null {
  try {
    return typeof sessionStorage !== 'undefined' ? sessionStorage : null
  } catch {
    return null
  }
}

function cleanIds(ids: unknown[]): number[] {
  const out: number[] = []
  for (const value of ids ?? []) {
    const n = Number(value)
    if (Number.isInteger(n) && n > 0 && !out.includes(n)) out.push(n)
  }
  return out
}

/** 写入 handoff；唯一格式：{ ids, source, createdAt, expiresAt }。 */
export function writeSelectionHandoff(
  ids: number[],
  source = 'online-products',
  now = Date.now(),
): { ok: boolean; error?: string; payload?: SelectionHandoff } {
  const clean = cleanIds(ids)
  if (!clean.length) return { ok: false, error: '没有可带入的商品' }
  const storage = safeStorage()
  if (!storage) return { ok: false, error: '浏览器本地存储不可用，请减少选择（≤100 件）或检查浏览器设置' }
  const payload: SelectionHandoff = {
    ids: clean,
    source,
    createdAt: now,
    expiresAt: now + SELECTION_HANDOFF_TTL_MS,
  }
  try {
    storage.setItem(SELECTION_HANDOFF_KEY, JSON.stringify(payload))
    return { ok: true, payload }
  } catch (error) {
    return {
      ok: false,
      error: `写入本地存储失败（${(error as Error)?.message || '可能存储已满或处于隐私模式'}），请重新选择`,
    }
  }
}

/**
 * 读取并校验 handoff（不删除）。
 * - 兼容旧版残留 payload 的 `timestamp` 字段，但写入始终使用 `createdAt/expiresAt`。
 * - 过期、损坏、无数据、存储不可用分别返回明确状态供接收端提示重选。
 */
export function readSelectionHandoff(now = Date.now()): HandoffReadResult {
  const storage = safeStorage()
  if (!storage) return { status: 'storage_error', error: '浏览器本地存储不可用，请返回列表重新选择商品' }
  let raw: string | null
  try {
    raw = storage.getItem(SELECTION_HANDOFF_KEY)
  } catch {
    return { status: 'storage_error', error: '读取本地存储失败，请返回列表重新选择商品' }
  }
  if (!raw) return { status: 'empty' }
  let parsed: Record<string, unknown>
  try {
    parsed = JSON.parse(raw) as Record<string, unknown>
  } catch {
    return { status: 'corrupt', error: '带入的选择数据已损坏，请返回列表重新选择商品' }
  }
  if (!parsed || typeof parsed !== 'object') {
    return { status: 'corrupt', error: '带入的选择数据已损坏，请返回列表重新选择商品' }
  }
  const rawIds = Array.isArray(parsed.ids) ? parsed.ids : []
  const ids = cleanIds(rawIds)
  if (!ids.length) {
    return { status: 'corrupt', error: '带入的选择列表为空或格式错误，请返回列表重新选择商品' }
  }
  const createdRaw = parsed.createdAt ?? parsed.timestamp
  const created = typeof createdRaw === 'number' ? createdRaw : Number(createdRaw)
  const expiresRaw = parsed.expiresAt
  const expires = typeof expiresRaw === 'number' ? expiresRaw : Number(expiresRaw)
  if (!Number.isFinite(created) || created <= 0) {
    return { status: 'corrupt', error: '带入的选择数据缺少创建时间，请返回列表重新选择商品' }
  }
  const effectiveExpires = Number.isFinite(expires) && expires > 0 ? expires : created + SELECTION_HANDOFF_TTL_MS
  if (now > effectiveExpires || now - created > SELECTION_HANDOFF_TTL_MS) {
    return { status: 'expired', error: '带入的选择已过期（超过 30 分钟有效期），请返回列表重新选择商品' }
  }
  const payload: SelectionHandoff = {
    ids,
    source: typeof parsed.source === 'string' ? parsed.source : '',
    createdAt: created,
    expiresAt: effectiveExpires,
  }
  return { status: 'ok', ids, payload }
}

/** 仅在校验成功并消费后调用：清理 handoff。 */
export function consumeSelectionHandoff(): boolean {
  const storage = safeStorage()
  if (!storage) return false
  try {
    storage.removeItem(SELECTION_HANDOFF_KEY)
    return true
  } catch {
    return false
  }
}

/** 解析 ?ids=（逗号分隔）；非法/非正数自动剔除并返回 invalidCount 供 toast 提示。 */
export function parseIdsParam(value: unknown): { ids: number[]; invalidCount: number } {
  const text = Array.isArray(value) ? value.join(',') : typeof value === 'string' ? value : ''
  if (!text.trim()) return { ids: [], invalidCount: 0 }
  const ids: number[] = []
  let invalidCount = 0
  for (const part of text.split(',')) {
    const trimmed = part.trim()
    if (!trimmed) continue
    const n = Number(trimmed)
    if (Number.isInteger(n) && n > 0) ids.push(n)
    else invalidCount += 1
  }
  return { ids: [...new Set(ids)], invalidCount }
}

/* ── 范围快照与批量载荷拆分 ─────────────────────────────────────── */

/** 动作 flags：只能逐件下发，不得进入组级 flags。 */
export const ACTION_FLAG_KEYS = [
  'optimizeTitle',
  'optimizeDescription',
  'optimizeAttributes',
  'optimizeRichContent',
  'optimizeImages',
  'completeImageSet',
  'generateVideo',
] as const

/** 共享执行策略：可以放在组级 flags，同时也会并入每件 flags 以保持显式。 */
export const SHARED_FLAG_KEYS = ['skipOptimized', 'retouchTemplateId', 'watermarkTemplateId', 'watermarkEnabled'] as const

export function storeKeyOf(item: Pick<OptimizeScopeItem, 'storeId' | 'store'>): string {
  if (item.storeId !== undefined && item.storeId !== null && String(item.storeId).trim()) {
    return `id:${String(item.storeId)}`
  }
  if (item.store && String(item.store).trim()) return `name:${String(item.store)}`
  return 'unknown'
}

/** 构造冻结的只读范围快照（含多店铺件数汇总）。 */
export function buildScopeSnapshot(
  source: OptimizeScopeSnapshot['source'],
  rawItems: OptimizeScopeItem[],
  options: { retry?: boolean } = {},
): OptimizeScopeSnapshot {
  const seen = new Set<number>()
  const items: OptimizeScopeItem[] = []
  for (const raw of rawItems) {
    const id = Number(raw.id)
    if (!Number.isInteger(id) || id <= 0 || seen.has(id)) continue
    seen.add(id)
    items.push({
      id,
      storeId: raw.storeId,
      store: raw.store,
      offerId: raw.offerId,
      sku: raw.sku,
      title: raw.title,
      image: raw.image,
    })
  }
  const counts = new Map<string, { store: string; count: number }>()
  for (const item of items) {
    const key = storeKeyOf(item)
    const label = item.store?.trim() || (item.storeId != null && String(item.storeId).trim() ? `店铺 ${item.storeId}` : '未知店铺')
    const found = counts.get(key)
    if (found) found.count += 1
    else counts.set(key, { store: label, count: 1 })
  }
  return {
    source,
    ids: items.map((item) => item.id),
    items,
    storeCounts: [...counts.values()],
    ...(options.retry ? { retry: true } : {}),
  }
}

/** 把组级 flags 拆成「仅共享执行策略」；返回对象绝不携带动作键。 */
export function extractSharedFlags(flags: BatchOptimizeFlags): BatchOptimizeFlags {
  const shared: BatchOptimizeFlags = {}
  for (const key of SHARED_FLAG_KEYS) {
    const value = (flags as Record<string, unknown>)[key]
    if (value !== undefined) (shared as Record<string, unknown>)[key] = value
  }
  return shared
}

/** 只保留动作布尔键 + 共享策略，形成逐件 flags。 */
export function buildPerItemFlags(
  actionFlags: BatchOptimizeFlags | undefined,
  sharedFlags: BatchOptimizeFlags,
): BatchOptimizeFlags {
  const out: BatchOptimizeFlags = {}
  const source = actionFlags ?? {}
  for (const key of ACTION_FLAG_KEYS) {
    if ((source as Record<string, unknown>)[key] === true) {
      ;(out as Record<string, unknown>)[key] = true
    }
  }
  for (const key of SHARED_FLAG_KEYS) {
    const value = (source as Record<string, unknown>)[key] ?? (sharedFlags as Record<string, unknown>)[key]
    if (value !== undefined) (out as Record<string, unknown>)[key] = value
  }
  return out
}

export interface NormalizedBatchChunk {
  ids: number[]
  flags: BatchOptimizeFlags
  items: BatchItemAction[]
}

/**
 * 为一批 ids 构造后端载荷：
 * - 组级 `flags` 只含共享执行策略（skipOptimized / 模板等），动作键不会泄漏到同组其它商品；
 * - `items` 始终逐件下发每件自己的动作 flags（旧调用 `{ids, flags}` 等价展开为每件相同动作）。
 */
export function buildBatchChunkPayload(
  payload: { ids: number[]; flags?: BatchOptimizeFlags; items?: BatchItemAction[] },
  chunkIds: number[],
): NormalizedBatchChunk {
  const shared = extractSharedFlags(payload.flags ?? {})
  const itemMap = new Map<number, BatchOptimizeFlags>()
  for (const item of payload.items ?? []) {
    if (item && Number.isFinite(item.id)) itemMap.set(Number(item.id), item.flags ?? {})
  }
  const hasPerItem = itemMap.size > 0
  const items: BatchItemAction[] = chunkIds.map((id) => {
    const actionSource = hasPerItem ? itemMap.get(id) ?? {} : payload.flags ?? {}
    return { id, flags: buildPerItemFlags(actionSource, shared) }
  })
  return { ids: [...chunkIds], flags: shared, items }
}

export function validateResolvedIds(
  expectedIds: number[],
  resolvedIds: number[] | undefined | null,
): { ok: boolean; missing: number[]; extra: number[] } {
  const expected = [...new Set(expectedIds)]
  const actual = new Set((resolvedIds ?? []).map((id) => Number(id)).filter((id) => Number.isFinite(id)))
  if (!Array.isArray(resolvedIds)) {
    return { ok: false, missing: expected, extra: [] }
  }
  const expectedSet = new Set(expected)
  const missing = expected.filter((id) => !actual.has(id))
  const extra = [...actual].filter((id) => !expectedSet.has(id))
  return { ok: missing.length === 0 && extra.length === 0 && actual.size === expected.length, missing, extra }
}

/** 提交建组请求超时/网络不确定：结果未知，绝不能自动重试。 */
export function isAmbiguousBatchError(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error ?? '')
  return /timeout|timed out|ECONNABORTED|ERR_NETWORK|network\s*error|socket hang up|fetch failed|network request failed|网络|超时/i.test(message)
}

/* ── 任务注册表 ─────────────────────────────────────────────────── */

export type OptimizeTaskStatus =
  | 'starting'
  | 'running'
  | 'partial_failed'
  | 'unknown'
  | 'finished'
  | 'pending_confirmation'
  | 'cancelled'
  | 'failed'
  | 'interrupted'

const KNOWN_TASK_STATUSES: OptimizeTaskStatus[] = [
  'starting', 'running', 'partial_failed', 'unknown',
  'finished', 'pending_confirmation', 'cancelled', 'failed', 'interrupted',
]

export interface OptimizeTaskGroup {
  groupId: string
  ids: number[]
  total: number
}

export interface OptimizeTaskSummary {
  total: number
  done: number
  partial: number
  skipped: number
  failed: number
  cancelled: number
  interrupted: number
  pendingSubmission: number
  pendingReview: number
}

export interface OptimizeTask {
  taskId: string
  createdAt: string
  startedAt: number
  lastPolledAt?: number
  status: OptimizeTaskStatus
  source: string
  retry: boolean
  ids: number[]
  items: OptimizeScopeItem[]
  actions: BatchItemAction[]
  flags: BatchOptimizeFlags
  plannedIds: number[]
  groups: OptimizeTaskGroup[]
  total: number
  progress: BatchProgress[]
  terminalSummary?: OptimizeTaskSummary
  error?: string
  /** ??????????????????????????????????? */
  incomplete?: boolean
  unknown?: boolean
  historyIds: number[]
  resultRef?: string
  storageWarning?: string
}

export const taskRegistry = reactive<{ tasks: Record<string, OptimizeTask>; loaded: boolean }>({
  tasks: {},
  loaded: false,
})

export function isActiveTaskStatus(status: OptimizeTaskStatus): boolean {
  return status === 'starting' || status === 'running' || status === 'partial_failed' || status === 'unknown'
}

function sanitizeTask(raw: unknown): OptimizeTask | null {
  if (!raw || typeof raw !== 'object') return null
  const row = raw as Partial<OptimizeTask>
  if (typeof row.taskId !== 'string' || !row.taskId) return null
  const groups = Array.isArray(row.groups)
    ? row.groups.filter((g) => g && typeof g.groupId === 'string').map((g) => ({
      groupId: g.groupId,
      ids: Array.isArray(g.ids) ? g.ids.map((v) => num(v)).filter((v) => v > 0) : [],
      total: num(g.total),
    }))
    : []
  // reload 后保留活跃任务原状态，由 resume 先查后端 group 进度再决定续轮询/落终态；
  // 只有后端明确返回中断后才显示 interrupted。
  const rawStatus = row.status as OptimizeTaskStatus
  const status: OptimizeTaskStatus = rawStatus && KNOWN_TASK_STATUSES.includes(rawStatus)
    ? rawStatus
    : 'finished'
  return {
    taskId: row.taskId,
    createdAt: typeof row.createdAt === 'string' ? row.createdAt : new Date(num(row.startedAt, Date.now())).toISOString(),
    startedAt: num(row.startedAt, Date.now()),
    lastPolledAt: row.lastPolledAt != null ? num(row.lastPolledAt) : undefined,
    status,
    source: typeof row.source === 'string' ? row.source : 'list',
    retry: row.retry === true,
    ids: Array.isArray(row.ids) ? row.ids.map((v) => num(v)).filter((v) => v > 0) : [],
    items: Array.isArray(row.items) ? row.items : [],
    actions: Array.isArray(row.actions) ? row.actions : [],
    flags: (row.flags as BatchOptimizeFlags) ?? {},
    plannedIds: Array.isArray(row.plannedIds) ? row.plannedIds.map((v) => num(v)).filter((v) => v > 0) : [],
    groups,
    total: num(row.total),
    progress: Array.isArray(row.progress) ? row.progress : [],
    terminalSummary: row.terminalSummary,
    error: row.error,
    incomplete: row.incomplete === true,
    unknown: row.unknown === true,
    historyIds: Array.isArray(row.historyIds) ? row.historyIds.map((v) => num(v)).filter((v) => v > 0) : [],
    resultRef: typeof row.resultRef === 'string' ? row.resultRef : undefined,
    storageWarning: row.storageWarning,
  }
}

function serializeTask(task: OptimizeTask): OptimizeTask {
  // 进度明细可从后端按 groupId 重取；落盘只保存任务身份/冻结范围/已建组/终态摘要，避免塞满 sessionStorage。
  return { ...task, progress: [] }
}

export function loadTaskRegistry(force = false): void {
  if (taskRegistry.loaded && !force) return
  taskRegistry.loaded = true
  const storage = safeStorage()
  if (!storage) return
  try {
    const raw = storage.getItem(TASK_REGISTRY_KEY)
    if (!raw) return
    const parsed = JSON.parse(raw) as { tasks?: Record<string, unknown> } | Record<string, unknown>
    const source = (parsed && typeof parsed === 'object' && 'tasks' in parsed && parsed.tasks && typeof parsed.tasks === 'object')
      ? parsed.tasks as Record<string, unknown>
      : (parsed && typeof parsed === 'object' ? parsed as Record<string, unknown> : {})
    const next: Record<string, OptimizeTask> = {}
    for (const [key, value] of Object.entries(source)) {
      const task = sanitizeTask(value)
      if (task) next[task.taskId || key] = task
    }
    taskRegistry.tasks = next
  } catch {
    taskRegistry.tasks = {}
  }
}

function persistTaskRegistry(): boolean {
  const storage = safeStorage()
  if (!storage) return false
  try {
    const tasks = Object.fromEntries(Object.entries(taskRegistry.tasks).map(([id, task]) => [id, serializeTask(task)]))
    storage.setItem(TASK_REGISTRY_KEY, JSON.stringify({ version: 1, tasks }))
    return true
  } catch {
    return false
  }
}

function ensureLoaded(): void {
  if (!taskRegistry.loaded) loadTaskRegistry()
}

export function createOptimizeTask(input: {
  taskId?: string
  source: string
  retry?: boolean
  ids: number[]
  items: OptimizeScopeItem[]
  actions: BatchItemAction[]
  flags: BatchOptimizeFlags
  plannedIds?: number[]
}): OptimizeTask {
  ensureLoaded()
  const startedAt = Date.now()
  const taskId = input.taskId || `task_${startedAt.toString(36)}_${Math.random().toString(36).slice(2, 8)}`
  const task: OptimizeTask = {
    taskId,
    createdAt: new Date(startedAt).toISOString(),
    startedAt,
    status: 'starting',
    source: input.source || 'list',
    retry: input.retry === true,
    ids: [...input.ids],
    items: input.items.map((item) => ({ ...item })),
    actions: input.actions.map((item) => ({ id: item.id, flags: { ...item.flags } })),
    flags: { ...input.flags },
    plannedIds: [...(input.plannedIds ?? input.ids)],
    groups: [],
    total: 0,
    progress: [],
    historyIds: [],
  }
  taskRegistry.tasks[taskId] = task
  persistTaskRegistry()
  return task
}

export function getTask(taskId: string | null | undefined): OptimizeTask | null {
  ensureLoaded()
  if (!taskId) return null
  return taskRegistry.tasks[taskId] ?? null
}

export function updateTask(taskId: string, patch: Partial<OptimizeTask>): OptimizeTask | null {
  ensureLoaded()
  const current = taskRegistry.tasks[taskId]
  if (!current) return null
  const next: OptimizeTask = { ...current, ...patch }
  taskRegistry.tasks[taskId] = next
  const ok = persistTaskRegistry()
  if (!ok) taskRegistry.tasks[taskId] = { ...next, storageWarning: '本地存储写入失败，任务进度仅保留在当前页面' }
  return taskRegistry.tasks[taskId]
}

/** 每成功建一组立即调用：追加 group 并立即落盘。 */
export function appendTaskGroup(taskId: string, group: OptimizeTaskGroup): OptimizeTask | null {
  const current = getTask(taskId)
  if (!current) return null
  const groups = [...current.groups, { ...group, ids: [...group.ids] }]
  return updateTask(taskId, {
    groups,
    total: current.total + num(group.total),
  })
}

/** 只保留最近 N 个已终态任务，避免注册表无限增长；进行中任务始终保留。 */
export function pruneTaskRegistry(maxTerminal = 12): void {
  ensureLoaded()
  const entries = Object.values(taskRegistry.tasks)
  const terminal = entries.filter((t) => !isActiveTaskStatus(t.status))
  if (terminal.length <= maxTerminal) return
  terminal.sort((a, b) => b.startedAt - a.startedAt)
  const removeIds = new Set(terminal.slice(maxTerminal).map((t) => t.taskId))
  let changed = false
  for (const id of removeIds) {
    if (taskRegistry.tasks[id]) {
      delete taskRegistry.tasks[id]
      changed = true
    }
  }
  if (changed) persistTaskRegistry()
}

export function removeTask(taskId: string): void {
  ensureLoaded()
  if (!taskRegistry.tasks[taskId]) return
  delete taskRegistry.tasks[taskId]
  persistTaskRegistry()
}

export function listTasks(): OptimizeTask[] {
  ensureLoaded()
  return Object.values(taskRegistry.tasks).sort((a, b) => b.startedAt - a.startedAt)
}

export function activeTasks(): OptimizeTask[] {
  ensureLoaded()
  return listTasks().filter((task) => isActiveTaskStatus(task.status))
}

export function hasActiveTask(): boolean {
  return activeTasks().length > 0
}

/** 测试/切账号用：清空内存与存储中的任务注册表。 */
export function resetTaskRegistryForTests(): void {
  taskRegistry.tasks = {}
  taskRegistry.loaded = true
  try {
    safeStorage()?.removeItem(TASK_REGISTRY_KEY)
  } catch {
    /* ignore */
  }
}

export function summarizeProgress(progressList: BatchProgress[]): OptimizeTaskSummary {
  const summary: OptimizeTaskSummary = {
    total: 0,
    done: 0,
    partial: 0,
    skipped: 0,
    failed: 0,
    cancelled: 0,
    interrupted: 0,
    pendingSubmission: 0,
    pendingReview: 0,
  }
  for (const group of progressList) {
    const items = group.items ?? []
    const pendingItems = items.filter((item) => isRichDraftPending(item))
    const pendingAsFailed = pendingItems.filter((item) => String(item.status) === 'failed').length
    summary.total += num(group.total)
    summary.done += num(group.done)
    summary.partial += num(group.partial)
    summary.skipped += num(group.skipped)
    // 后端若把待确认草稿条目计为 failed，前端汇总与展示统一按待确认处理，不算失败。
    summary.failed += Math.max(0, num(group.failed) - pendingAsFailed)
    summary.cancelled += num(group.cancelled)
    summary.pendingSubmission += num(group.pending_submission)
    summary.pendingReview += Math.max(num(group.pending_review), pendingItems.length)
    summary.interrupted += items.filter((item) => item.status === 'interrupted').length
  }
  return summary
}
