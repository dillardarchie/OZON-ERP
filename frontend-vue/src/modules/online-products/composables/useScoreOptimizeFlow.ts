/**
 * 评分优化共享流程（入口线重构）。
 *
 * - 任务身份/范围快照/已建组/终态摘要由 `scoreTaskStore` 持久化注册表承载（按 taskId 键控），
 *   不再写入单一 active 键；每成功建一组立即持久化。
 * - 轮询运行时挂在本模块级 Map（按 taskId），组件收起/卸载不会停止已提交任务的跟踪；
 *   `v-show` 隐藏面板只是不渲染，不销毁任务状态。
 * - preflight 按 ≤200 件分块并携带逐件 items；校验每块 `resolvedIds` 与冻结快照集合完全一致，
 *   缺失/多出立即阻止提交并展示差异。
 * - POST /batch 超时/网络不确定 = 结果未知：绝不自动重试，任务标记 unknown 并提示到任务/历史核对。
 * - 首轮轮询失败不触发完成，按 4s 退避重试；`finished_pending` 显示待平台确认，不计 100%、不清任务。
 * - 终态只记录摘要并通知宿主刷新，不删除任务；清理需显式调用 deleteTask/reset 确认。
 */
import { computed, getCurrentInstance, onBeforeUnmount, reactive, ref, type ComputedRef, type Ref } from 'vue'

import { toast } from '@/shared/toast'

import {
  fetchBatchProgress,
  preflightBatch,
  startBatch,
  cancelBatch,
  BATCH_GROUP_CHUNK_SIZE,
  type BatchPayload,
  type PreflightCheck,
} from '../api/contentOptimizer'
import type { BatchItemAction, BatchOptimizeFlags, BatchProgress } from '../types'
import { num } from '../utils/scoreFormat'
import { isRichDraftPending } from '../utils/richDraft'
import {
  appendTaskGroup,
  buildBatchChunkPayload,
  buildPerItemFlags,
  consumeSelectionHandoff,
  createOptimizeTask,
  extractSharedFlags,
  getTask,
  hasActiveTask,
  isActiveTaskStatus,
  isAmbiguousBatchError,
  listTasks,
  loadTaskRegistry,
  parseIdsParam,
  pruneTaskRegistry,
  readSelectionHandoff,
  removeTask,
  resetTaskRegistryForTests,
  SELECTION_HANDOFF_KEY,
  summarizeProgress,
  taskRegistry,
  updateTask,
  validateResolvedIds,
  writeSelectionHandoff,
  type HandoffReadResult,
  type OptimizeTask,
  type OptimizeTaskSummary,
  type SelectionHandoff,
} from './scoreTaskStore'

export {
  consumeSelectionHandoff,
  hasActiveTask,
  listTasks,
  parseIdsParam,
  readSelectionHandoff,
  SELECTION_HANDOFF_KEY,
  writeSelectionHandoff,
  taskRegistry,
  type HandoffReadResult,
  type OptimizeTask,
  type OptimizeTaskSummary,
  type SelectionHandoff,
}

/** 兼容旧常量名（值不变），仅测试/迁移用；不再作为任务存储。 */
export const ACTIVE_TASK_KEY = 'geekozon.content-optimizer.active'
export const BATCH_CHUNK_SIZE = BATCH_GROUP_CHUNK_SIZE
export const ACTIVE_BATCH_STATES = ['pending', 'running', 'cancelling'] as const
export const TERMINAL_BATCH_STATES = ['finished', 'finished_pending', 'cancelled', 'interrupted'] as const
export const SETTLED_ITEM_STATES = [
  'done',
  'partial',
  'skipped',
  'failed',
  'cancelled',
  'interrupted',
  'pending_submission',
] as const

export function chunkIds(ids: number[], size: number = BATCH_CHUNK_SIZE): number[][] {
  const out: number[][] = []
  for (let i = 0; i < ids.length; i += size) out.push(ids.slice(i, i + size))
  return out
}

export function isTerminalGroupStatus(status: string | undefined): boolean {
  return (TERMINAL_BATCH_STATES as readonly string[]).includes(String(status || ''))
}

export interface PreflightResult {
  ready: boolean
  checks: PreflightCheck[]
  resolvedIds: number[]
  hasResolvedIds: boolean
}

export interface FlowProgress {
  taskId: string
  groupIds: string[]
  total: number
  progressedItemCount: number
  partialError?: string
  unknown?: boolean
}

export interface FlowStartOptions {
  warnIfActive?: boolean
  source?: string
  retry?: boolean
  scopeItems?: Array<{ id: number; storeId?: string | number; store?: string; offerId?: string; sku?: string; title?: string; image?: string }>
  onFinish?: (task: OptimizeTask) => void
  onCreated?: (taskId: string) => void
}

export interface ScoreOptimizeFlow {
  task: ComputedRef<OptimizeTask | null>
  taskId: Ref<string | null>
  progressList: ComputedRef<BatchProgress[]>
  isRunning: ComputedRef<boolean>
  aggregateTotal: ComputedRef<number>
  percent: ComputedRef<number>
  doneCount: ComputedRef<number>
  terminalSummary: ComputedRef<OptimizeTaskSummary | null>
  started: ComputedRef<boolean>
  starting: Ref<boolean>
  cancelling: Ref<boolean>
  pollError: ComputedRef<string>
  activeGroupIds: ComputedRef<string[]>
  runPreflight: (payload: BatchPayload) => Promise<PreflightResult>
  start: (payload: BatchPayload, options?: FlowStartOptions) => Promise<FlowProgress | null>
  pollOnce: () => Promise<BatchProgress[]>
  resume: (taskId?: string, options?: { onFinish?: (task: OptimizeTask) => void }) => Promise<BatchProgress[] | null>
  attach: (taskId: string, options?: { onFinish?: (task: OptimizeTask) => void }) => Promise<BatchProgress[] | null>
  cancel: () => Promise<void>
  waitForTerminal: (taskId?: string, timeoutMs?: number) => Promise<{ terminal: boolean; task: OptimizeTask | null }>
  stopPolling: () => void
  reset: () => void
  deleteTask: (taskId?: string) => void
}

interface RuntimeState {
  timer?: ReturnType<typeof setTimeout>
  polling: boolean
  finishNotified: boolean
  listeners: Set<(task: OptimizeTask) => void>
}

const runtimes = new Map<string, RuntimeState>()
const runtimeErrors = reactive<Record<string, string>>({})
let startLock: symbol | null = null

function ensureRuntime(taskId: string): RuntimeState {
  let runtime = runtimes.get(taskId)
  if (!runtime) {
    runtime = { polling: false, finishNotified: false, listeners: new Set() }
    runtimes.set(taskId, runtime)
  }
  return runtime
}

function addListener(runtime: RuntimeState, listener?: (task: OptimizeTask) => void): () => void {
  if (!listener) return () => undefined
  runtime.listeners.add(listener)
  return () => runtime.listeners.delete(listener)
}

function emitFinish(taskId: string, runtime: RuntimeState, task: OptimizeTask): void {
  if (!runtime.finishNotified) {
    runtime.finishNotified = true
    const summary = task.terminalSummary ?? summarizeProgress(task.progress)
    const text = `处理结束：写入成功 ${summary.done}，部分完成 ${summary.partial}，跳过 ${summary.skipped}，失败 ${summary.failed}`
      + (summary.cancelled ? `，取消 ${summary.cancelled}` : '')
      + (summary.interrupted ? `，中断 ${summary.interrupted}` : '')
      + (summary.pendingSubmission ? `，待平台确认 ${summary.pendingSubmission}` : '')
      + (summary.pendingReview ? `，富内容待确认 ${summary.pendingReview}` : '')
    let level: 'error' | 'info' | 'success' | 'warning' = 'success'
    if (task.unknown) level = 'warning'
    else if (task.incomplete || summary.failed || summary.partial || summary.interrupted) level = 'error'
    else if (summary.pendingSubmission || summary.pendingReview) level = 'warning'
    else if (!summary.done && summary.cancelled) level = 'info'
    else if (!summary.done && !summary.partial && !summary.skipped) level = 'info'
    toast(text, level)
  }
  const current = getTask(taskId)
  if (!current) return
  for (const listener of [...runtime.listeners]) {
    try {
      listener(current)
    } catch {
      /* 宿主回调异常不影响轮询 */
    }
  }
}

function schedulePoll(taskId: string, delay?: number): void {
  const runtime = runtimes.get(taskId)
  if (!runtime) return
  if (runtime.timer !== undefined) clearTimeout(runtime.timer)
  const wait = delay ?? (runtimeErrors[taskId] ? 4000 : 1500)
  runtime.timer = setTimeout(() => {
    runtime.timer = undefined
    void (async () => {
      await pollTask(taskId)
      const task = getTask(taskId)
      if (!task) return
      const stillActive = isActiveTaskStatus(task.status) && task.status !== 'unknown'
        || (task.status === 'unknown' && task.groups.length > 0 && !task.terminalSummary)
      if (stillActive) schedulePoll(taskId)
    })()
  }, wait)
}

/**
 * 拉取任务所有已建组的进度；任一组失败保留旧值并标记错误，不伪造终态。
 * 所有组读取失败时绝不触发完成回调，交给退避重试。
 */
async function pollTask(taskId: string): Promise<BatchProgress[]> {
  loadTaskRegistry()
  const task = getTask(taskId)
  if (!task) return []
  const runtime = ensureRuntime(taskId)
  if (runtime.polling) return task.progress
  if (!task.groups.length) return task.progress
  runtime.polling = true
  try {
    const groupIds = task.groups.map((group) => group.groupId)
    const results = await Promise.allSettled(groupIds.map((groupId) => fetchBatchProgress(groupId)))
    const latest = getTask(taskId)
    if (!latest) return []
    const next: BatchProgress[] = []
    let firstError = ''
    let anySuccess = false
    const failedUntracked: string[] = []
    results.forEach((result, index) => {
      const groupId = groupIds[index]
      if (result.status === 'fulfilled' && result.value) {
        anySuccess = true
        next.push({ ...result.value, groupId: result.value.groupId || groupId })
      } else {
        const reason = result.status === 'rejected'
          ? (result.reason instanceof Error ? result.reason.message : String(result.reason))
          : '进度为空'
        firstError = firstError || reason
        const previous = latest.progress.find((item) => item.groupId === groupId)
          ?? task.progress.find((item) => item.groupId === groupId)
        if (previous) next.push(previous)
        else failedUntracked.push(groupId)
      }
    })
    runtimeErrors[taskId] = firstError ? `进度读取失败：${firstError}；正在重试。` : ''
    if (!anySuccess) {
      // 首轮或某轮全部读取失败：保持任务为进行中/待重试，绝不触发完成。
      if (latest.status === 'starting' || latest.status === 'running') {
        updateTask(taskId, { progress: latest.progress, lastPolledAt: Date.now() })
      }
      return latest.progress
    }
    const pendingGroupIds = new Set(groupIds)
    const resolvedAll = pendingGroupIds.size > 0 && groupIds.every((groupId) => {
      const found = next.find((item) => item.groupId === groupId)
      return found ? isTerminalGroupStatus(found.status) : false
    }) && failedUntracked.length === 0 && next.length === groupIds.length
    const historyIds = [...new Set(
      next.flatMap((group) => (group.items ?? []).map((item) => item.historyId).filter((id): id is number => typeof id === 'number' && id > 0)),
    )]
    if (!resolvedAll) {
      updateTask(taskId, {
        progress: next,
        historyIds: historyIds.length ? historyIds : latest.historyIds,
        lastPolledAt: Date.now(),
        status: latest.status === 'starting' || latest.status === 'interrupted' ? 'running' : latest.status,
      })
      return next
    }
    const summary = summarizeProgress(next)
    let status: OptimizeTask['status'] = 'finished'
    if (summary.pendingSubmission > 0 || summary.pendingReview > 0) status = 'pending_confirmation'
    else if (summary.cancelled > 0 && summary.done + summary.partial + summary.skipped === 0 && summary.failed === 0) status = 'cancelled'
    const updated = updateTask(taskId, {
      progress: next,
      historyIds: historyIds.length ? historyIds : latest.historyIds,
      lastPolledAt: Date.now(),
      status,
      terminalSummary: summary,
    })
    if (updated) emitFinish(taskId, runtime, updated)
    return next
  } catch (error) {
    runtimeErrors[taskId] = `进度读取失败：${(error as Error).message}；正在重试。`
    return getTask(taskId)?.progress ?? []
  } finally {
    runtime.polling = false
  }
}

export function useScoreOptimizeFlow(): ScoreOptimizeFlow {
  const currentTaskId = ref<string | null>(null)
  const starting = ref(false)
  const cancelling = ref(false)
  const localPollError = ref('')
  let removeListener: (() => void) | null = null

  const task = computed<OptimizeTask | null>(() => {
    if (!currentTaskId.value) return null
    loadTaskRegistry()
    return taskRegistry.tasks[currentTaskId.value] ?? null
  })
  const progressList = computed<BatchProgress[]>(() => task.value?.progress ?? [])
  const activeGroupIds = computed<string[]>(() => task.value?.groups.map((group) => group.groupId) ?? [])
  const terminalSummary = computed<OptimizeTaskSummary | null>(() => task.value?.terminalSummary ?? null)

  const isRunning = computed<boolean>(() => {
    const current = task.value
    if (!current) return false
    if (current.terminalSummary) return false
    if (current.status === 'starting' || current.status === 'running') return true
    if ((current.status === 'partial_failed' || current.status === 'unknown') && current.groups.length > 0) return true
    return false
  })

  const aggregateTotal = computed<number>(() => {
    const current = task.value
    if (!current) return 0
    const fromProgress = progressList.value.reduce((sum, group) => sum + num(group.total), 0)
    if (fromProgress > 0) return fromProgress
    if (current.total > 0) return current.total
    return current.ids.length
  })

  const doneCount = computed<number>(() =>
    progressList.value.reduce(
      (sum, group) => sum + num(group.done) + num(group.partial) + num(group.skipped) + num(group.failed) + num(group.cancelled),
      0,
    ),
  )

  const percent = computed<number>(() => {
    const total = aggregateTotal.value
    if (!total) return 0
    // pending_submission / 富内容草稿待确认（pending_review）不计入已结算，不会显示 100%。
    // 旧后端可能把带 pending_review 富内容媒体的条目计成 failed，这里按派生状态扣回。
    const settled = progressList.value.reduce((sum, group) => {
      const raw = num(group.done) + num(group.partial) + num(group.skipped) + num(group.failed) + num(group.cancelled)
      const pendingCountedAsSettled = (group.items ?? []).filter((item) =>
        isRichDraftPending(item) && ['done', 'partial', 'failed', 'cancelled'].includes(String(item.status)),
      ).length
      return sum + Math.max(0, raw - pendingCountedAsSettled)
    }, 0)
    return Math.min(100, Math.max(0, Math.round((settled / total) * 100)))
  })

  const started = computed<boolean>(() => {
    const current = task.value
    if (!current) return false
    return current.groups.length > 0 || current.status === 'unknown' || current.status === 'failed'
      || current.incomplete === true || current.terminalSummary != null
  })

  const pollError = computed<string>(() => {
    const id = currentTaskId.value
    return (id ? runtimeErrors[id] ?? '' : '') || localPollError.value
  })

  function bindListener(taskId: string, onFinish?: (task: OptimizeTask) => void): void {
    if (removeListener) {
      removeListener()
      removeListener = null
    }
    if (!onFinish) return
    const runtime = ensureRuntime(taskId)
    removeListener = addListener(runtime, onFinish)
  }

  async function runPreflight(payload: BatchPayload): Promise<PreflightResult> {
    const ids = [...new Set((payload.ids ?? []).map((id) => Number(id)).filter((id) => Number.isInteger(id) && id > 0))]
    const chunks = chunkIds(ids)
    if (!chunks.length) {
      return { ready: false, checks: [], resolvedIds: [], hasResolvedIds: false }
    }
    const checks: PreflightCheck[] = []
    const resolvedIds: number[] = []
    let ready = true
    let hasResolvedIds = true
    for (const chunk of chunks) {
      const chunkPayload = buildBatchChunkPayload(
        { ids, flags: payload.flags ?? {}, items: payload.items },
        chunk,
      )
      const result = await preflightBatch(chunkPayload)
      checks.push(...(result.checks ?? []))
      if (!result.ready) ready = false
      if (Array.isArray(result.resolvedIds)) {
        resolvedIds.push(...result.resolvedIds.map((id) => Number(id)).filter((id) => Number.isFinite(id)))
      } else {
        hasResolvedIds = false
      }
    }
    return {
      ready,
      checks,
      resolvedIds: [...new Set(resolvedIds)],
      hasResolvedIds,
    }
  }

  async function start(payload: BatchPayload, options: FlowStartOptions = {}): Promise<FlowProgress | null> {
    if (starting.value || startLock) return null
    const ids = [...new Set((payload.ids ?? []).map((id) => Number(id)).filter((id) => Number.isInteger(id) && id > 0))]
    if (!ids.length) {
      toast('请先勾选商品', 'info')
      return null
    }
    const lock = Symbol('score-start')
    startLock = lock
    starting.value = true
    localPollError.value = ''
    try {
      loadTaskRegistry()
      const activeBefore = listTasks().filter((item) => isActiveTaskStatus(item.status))
      if (options.warnIfActive !== false && activeBefore.length > 0) {
        toast(`已有 ${activeBefore.length} 个优化任务进行中，本次作为新任务并行提交，进度分别保存`, 'warning')
      }
      const preflight = await runPreflight(payload)
      const resolvedCheck = validateResolvedIds(ids, preflight.hasResolvedIds ? preflight.resolvedIds : undefined)
      if (!resolvedCheck.ok) {
        const parts: string[] = []
        if (resolvedCheck.missing.length) {
          parts.push(`缺少 ${resolvedCheck.missing.length} 件（ID: ${resolvedCheck.missing.slice(0, 20).join(', ')}${resolvedCheck.missing.length > 20 ? '…' : ''}）`)
        }
        if (resolvedCheck.extra.length) {
          parts.push(`多出 ${resolvedCheck.extra.length} 件（ID: ${resolvedCheck.extra.slice(0, 20).join(', ')}${resolvedCheck.extra.length > 20 ? '…' : ''}）`)
        }
        if (!preflight.hasResolvedIds) parts.push('预检未返回 resolvedIds')
        const error = new Error(`预检结果与冻结范围不一致，已阻止提交：${parts.join('；')}。请刷新列表后重新选择。`) as Error & {
          checks?: PreflightCheck[]
          missingIds?: number[]
          extraIds?: number[]
        }
        error.checks = preflight.checks
        error.missingIds = resolvedCheck.missing
        error.extraIds = resolvedCheck.extra
        throw error
      }
      if (!preflight.ready) {
        const blocking = preflight.checks.filter((check) => !check.ok && check.required !== false)
        const message = blocking.length
          ? blocking.map((check) => (check.detail ? `${check.label}（${check.detail}）` : check.label)).join('；')
          : '启动前检查未通过'
        const error = new Error(message) as Error & { checks?: PreflightCheck[] }
        error.checks = preflight.checks
        throw error
      }
      const chunks = chunkIds(ids)
      const sharedFlags = extractSharedFlags(payload.flags ?? {})
      const itemFlagMap = new Map<number, BatchOptimizeFlags>()
      for (const item of payload.items ?? []) {
        if (item && Number.isFinite(item.id)) itemFlagMap.set(Number(item.id), item.flags ?? {})
      }
      const actions: BatchItemAction[] = ids.map((id) => ({
        id,
        flags: buildPerItemFlags(itemFlagMap.get(id) ?? (itemFlagMap.size ? {} : payload.flags ?? {}), sharedFlags),
      }))
      const scopeMap = new Map((options.scopeItems ?? []).map((item) => [item.id, item]))
      const items = ids.map((id) => {
        const fromScope = scopeMap.get(id)
        if (fromScope) return { ...fromScope, id }
        return { id }
      })
      const created = createOptimizeTask({
        source: options.source ?? 'manual',
        retry: options.retry === true,
        ids,
        items,
        actions,
        flags: { ...payload.flags, ...sharedFlags },
        plannedIds: ids,
      })
      const taskId = created.taskId
      currentTaskId.value = taskId
      options.onCreated?.(taskId)
      const runtime = ensureRuntime(taskId)
      runtime.finishNotified = false
      bindListener(taskId, options.onFinish)

      let total = 0
      const groupIds: string[] = []
      let partialError: string | undefined
      let unknown = false
      let failureDetail: Record<string, unknown> = {}
      const DETAIL_KEYS = ['checks', 'missingIds', 'missingSkus', 'extraIds', 'syncOnlyIds', 'groupId', 'groupIds', 'duplicates'] as const
      for (let index = 0; index < chunks.length; index += 1) {
        const chunk = chunks[index]
        const chunkPayload = buildBatchChunkPayload(
          { ids, flags: payload.flags ?? {}, items: payload.items },
          chunk,
        )
        try {
          const response = await startBatch(chunkPayload)
          const groupTotal = num(response.total, chunk.length)
          appendTaskGroup(taskId, { groupId: response.groupId, ids: chunk, total: groupTotal })
          groupIds.push(response.groupId)
          total += groupTotal
          updateTask(taskId, { status: 'running' })
        } catch (error) {
          const message = (error as Error)?.message || '建组失败'
          if (isAmbiguousBatchError(error)) {
            unknown = true
            partialError = `第 ${index + 1}/${chunks.length} 组（${chunk.length} 件）提交超时或网络中断，结果未知；系统不会自动重试，请到任务进度/优化历史核对后再决定是否重新提交。`
            updateTask(taskId, {
              status: groupIds.length ? 'partial_failed' : 'unknown',
              incomplete: true,
              unknown: true,
              error: partialError,
              terminalSummary: undefined,
            })
          } else {
            partialError = `第 ${index + 1}/${chunks.length} 组（${chunk.length} 件）创建失败：${message}`
            const source = error as Error & Record<string, unknown>
            failureDetail = {}
            for (const key of DETAIL_KEYS) {
              if (source?.[key] !== undefined) failureDetail[key] = source[key]
            }
            const duplicates = source?.duplicates
            if (Array.isArray(duplicates) && duplicates.length) {
              const labels = duplicates
                .map((row) => {
                  const entry = row as { id?: number; offerId?: string; sku?: string }
                  return entry.offerId || entry.sku || (entry.id != null ? `#${entry.id}` : '')
                })
                .filter(Boolean)
                .join(', ')
              if (labels) partialError += `；正在其他任务中处理的商品：${labels}`
            }
            updateTask(taskId, {
              status: groupIds.length ? 'partial_failed' : 'failed',
              incomplete: true,
              error: partialError,
            })
          }
          break
        }
      }

      if (!groupIds.length) {
        if (unknown) {
          // 结果未知：保留任务记录供核对，不自动重试。
          return { taskId, groupIds: [], total: 0, progressedItemCount: 0, partialError, unknown: true }
        }
        removeTask(taskId)
        currentTaskId.value = null
        const failure = new Error(partialError || '创建优化任务失败') as Error & Record<string, unknown>
        Object.assign(failure, failureDetail)
        throw failure
      }
      // 已成功创建至少一组：立即开始跟踪（即使后续组失败也保留已建组）。
      await pollTask(taskId)
      const latest = getTask(taskId)
      if (latest && isActiveTaskStatus(latest.status) && latest.groups.length > 0) schedulePoll(taskId)
      return {
        taskId,
        groupIds,
        total,
        progressedItemCount: groupIds.reduce((sum, groupId, index) => {
          const group = latest?.groups.find((entry) => entry.groupId === groupId)
          return sum + (group ? group.ids.length : chunks[Math.min(index, chunks.length - 1)]?.length ?? 0)
        }, 0),
        partialError,
        unknown,
      }
    } finally {
      if (startLock === lock) startLock = null
      starting.value = false
      pruneTaskRegistry()
    }
  }

  async function pollOnce(): Promise<BatchProgress[]> {
    const id = currentTaskId.value
    if (!id) return []
    const result = await pollTask(id)
    const current = getTask(id)
    if (current && isActiveTaskStatus(current.status) && current.groups.length > 0 && !current.terminalSummary) {
      schedulePoll(id)
    }
    return result
  }

  async function resume(
    taskId?: string,
    options: { onFinish?: (task: OptimizeTask) => void } = {},
  ): Promise<BatchProgress[] | null> {
    loadTaskRegistry()
    let target: OptimizeTask | null = null
    if (taskId) target = getTask(taskId)
    else {
      const active = listTasks().filter((item) => isActiveTaskStatus(item.status))
      target = active[0] ?? null
    }
    if (!target) return null
    currentTaskId.value = target.taskId
    localPollError.value = ''
    bindListener(target.taskId, options.onFinish)
    if (target.groups.length) {
      const progresses = await pollTask(target.taskId)
      const latest = getTask(target.taskId)
      if (latest && isActiveTaskStatus(latest.status) && latest.terminalSummary == null && latest.groups.length > 0) {
        schedulePoll(target.taskId)
      }
      return progresses
    }
    return target.progress
  }

  async function attach(taskId: string, options: { onFinish?: (task: OptimizeTask) => void } = {}): Promise<BatchProgress[] | null> {
    return resume(taskId, options)
  }

  async function cancel(): Promise<void> {
    const current = task.value
    if (!current || cancelling.value) return
    cancelling.value = true
    try {
      const groupIds = current.groups
        .filter((group) => {
          const found = current.progress.find((item) => item.groupId === group.groupId)
          return !found || !isTerminalGroupStatus(found.status)
        })
        .map((group) => group.groupId)
      if (!groupIds.length) {
        toast('任务已结束，无需取消', 'info')
        return
      }
      const results = await Promise.allSettled(groupIds.map((groupId) => cancelBatch(groupId)))
      const failed = results.filter((result) => result.status === 'rejected').length
      if (failed) toast(`部分分组取消失败（${failed}/${groupIds.length}），请稍后在进度中重试`, 'error')
      else toast('已请求取消，当前商品处理完成后停止', 'info')
      await pollOnce()
    } catch (error) {
      toast('取消失败：' + ((error as Error)?.message || String(error)), 'error')
    } finally {
      cancelling.value = false
    }
  }

  async function waitForTerminal(
    taskId?: string,
    timeoutMs = 30 * 60 * 1000,
  ): Promise<{ terminal: boolean; task: OptimizeTask | null }> {
    const id = taskId ?? currentTaskId.value
    if (!id) return { terminal: false, task: null }
    const deadline = Date.now() + timeoutMs
    for (;;) {
      const current = getTask(id)
      if (!current) return { terminal: false, task: null }
      if (current.terminalSummary) return { terminal: true, task: current }
      if (!isActiveTaskStatus(current.status)) return { terminal: true, task: current }
      if (current.status === 'unknown' && !current.groups.length) return { terminal: true, task: current }
      if (Date.now() >= deadline) return { terminal: false, task: current }
      await new Promise<void>((resolve) => setTimeout(resolve, 300))
    }
  }

  function stopPolling(): void {
    const id = currentTaskId.value
    if (!id) return
    const runtime = runtimes.get(id)
    if (runtime?.timer !== undefined) {
      clearTimeout(runtime.timer)
      runtime.timer = undefined
    }
  }

  /** 仅从当前视图分离，不清除注册表中的任务（终态结果仍可再次查看）。 */
  function reset(): void {
    if (removeListener) {
      removeListener()
      removeListener = null
    }
    currentTaskId.value = null
    localPollError.value = ''
    cancelling.value = false
  }

  /** 显式清理任务记录（需用户确认后调用）。 */
  function deleteTask(taskId?: string): void {
    const id = taskId ?? currentTaskId.value
    if (!id) return
    const runtime = runtimes.get(id)
    if (runtime?.timer !== undefined) {
      clearTimeout(runtime.timer)
      runtime.timer = undefined
    }
    if (runtime) {
      runtime.polling = false
      runtime.listeners.clear()
    }
    runtimes.delete(id)
    delete runtimeErrors[id]
    removeTask(id)
    if (currentTaskId.value === id) currentTaskId.value = null
  }

  if (getCurrentInstance()) {
    onBeforeUnmount(() => {
      // 收起/卸载不停止模块级轮询；只移除本组件回调，任务仍可在任务列表重新查看。
      if (removeListener) {
        removeListener()
        removeListener = null
      }
    })
  }

  return {
    task,
    taskId: currentTaskId,
    progressList,
    isRunning,
    aggregateTotal,
    percent,
    doneCount,
    terminalSummary,
    started,
    starting,
    cancelling,
    pollError,
    activeGroupIds,
    runPreflight,
    start,
    pollOnce,
    resume,
    attach,
    cancel,
    waitForTerminal,
    stopPolling,
    reset,
    deleteTask,
  }
}

/** 测试辅助：清空模块级运行时、定时器与任务注册表。 */
export function __resetScoreOptimizeRuntimeForTests(): void {
  for (const runtime of runtimes.values()) {
    if (runtime.timer !== undefined) clearTimeout(runtime.timer)
    runtime.listeners.clear()
  }
  runtimes.clear()
  for (const key of Object.keys(runtimeErrors)) delete runtimeErrors[key]
  startLock = null
  resetTaskRegistryForTests()
}
