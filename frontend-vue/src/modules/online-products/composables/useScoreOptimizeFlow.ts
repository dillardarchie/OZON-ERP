/**
 * 评分优化共享流程（WS2）。
 *
 * 三条历史路径（BatchOptimizeDialog 手勾 / ScorePlanDrawer 提拉计划 /
 * ContentOptimizerView 一键优化）最终都汇入 POST /api/content-optimizer/batch。
 * 本 composable 统一封装：preflight → startBatch（>200 时前端分批串行建组）→
 * 统一进度轮询（1.5s，失败 4s 退避）→ 取消 → 终态清理。
 *
 * v2 冻结决定（M5/M6/M7）：
 * - 任何路径启动都写同一个 sessionStorage 键 `geekozon.content-optimizer.active`。
 * - 删除 pollAuto / waitProgress 两份重复轮询实现，只保留这里一份。
 * - >200 条：前端按 ≤200/批串行 startBatch 并统一轮询多个 groupId；
 *   filter 全选后置 P1。后端无互斥/幂等，本层用「已有进行中任务提示 + 防重复提交」兜底。
 * - 所有 http 直调收敛到 ../api/contentOptimizer。
 */
import { computed, onBeforeUnmount, ref, type Ref } from 'vue'

import { toast } from '@/shared/toast'

import {
  cancelBatch,
  fetchBatchProgress,
  preflightBatch,
  startBatch,
  type BatchPayload,
} from '../api/contentOptimizer'
import type { BatchProgress, BatchProgressItem } from '../types'
import { num } from '../utils/scoreFormat'

/** sessionStorage 中保存的活跃任务（与 OnlineProductsView 的 refreshOptimizeTask 共用同一键）。 */
export const ACTIVE_TASK_KEY = 'geekozon.content-optimizer.active'

/** 跨页/跳转带入已选集合的 handoff 键（v2 M2：>100 条 query 超限时走此键，TTL 30min）。 */
export const SELECTION_HANDOFF_KEY = 'geekozon.op.selection'

export const BATCH_CHUNK_SIZE = 200

export const ACTIVE_BATCH_STATES = ['pending', 'running', 'cancelling'] as const
export const SETTLED_ITEM_STATES = [
  'done',
  'partial',
  'skipped',
  'failed',
  'cancelled',
  'interrupted',
  'pending_submission',
] as const

export interface ActiveBatchTask {
  groupIds: string[]
  total: number
  startedAt: string
}

export interface PreflightResult {
  ready: boolean
  checks: Array<{ key: string; label: string; ok: boolean; required?: boolean; message?: string; detail?: string }>
}

export function chunkIds(ids: number[], size: number = BATCH_CHUNK_SIZE): number[][] {
  const chunks: number[][] = []
  for (let i = 0; i < ids.length; i += size) chunks.push(ids.slice(i, i + size))
  return chunks
}

/** 读取并校验活跃任务快照；损坏则返回 null 并自清理。 */
export function readActiveTask(): ActiveBatchTask | null {
  try {
    const raw = sessionStorage.getItem(ACTIVE_TASK_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as Partial<ActiveBatchTask> & { groupId?: string }
    const groupIds = Array.isArray(parsed.groupIds)
      ? parsed.groupIds.filter((value): value is string => typeof value === 'string' && value.length > 0)
      : typeof parsed.groupId === 'string' && parsed.groupId
        ? [parsed.groupId]
        : []
    if (!groupIds.length) return null
    return {
      groupIds,
      total: num(parsed.total),
      startedAt: typeof parsed.startedAt === 'string' ? parsed.startedAt : '',
    }
  } catch {
    return null
  }
}

export function writeActiveTask(task: ActiveBatchTask): void {
  try {
    sessionStorage.setItem(ACTIVE_TASK_KEY, JSON.stringify(task))
  } catch {
    /* 私密模式等存储受限时仍可跟踪当前任务 */
  }
}

export function clearActiveTask(): void {
  try {
    sessionStorage.removeItem(ACTIVE_TASK_KEY)
  } catch {
    /* 忽略存储限制 */
  }
}

/** 是否存在进行中任务（供入口按钮防重复提示，v2 M7）。 */
export function hasActiveTask(): boolean {
  return readActiveTask() !== null
}

/**
 * v2 M2 handoff：在线商品页 >100 条已选用此键交接（≤100 条走 ?ids=）。
 * 含来源/时间戳，TTL 30min；目标页消费后清除。
 */
export interface SelectionHandoff {
  ids: number[]
  source: string
  createdAt: number
}

const HANDOFF_TTL_MS = 30 * 60 * 1000

export function writeSelectionHandoff(ids: number[], source = 'online-products'): void {
  try {
    const payload: SelectionHandoff = { ids: [...ids], source, createdAt: Date.now() }
    sessionStorage.setItem(SELECTION_HANDOFF_KEY, JSON.stringify(payload))
  } catch {
    /* 存储受限时由 ?ids= 兜底 */
  }
}

/** 读取 handoff；过期/损坏返回 null。consume=true 时读后清除。 */
export function readSelectionHandoff(consume = true): SelectionHandoff | null {
  try {
    const raw = sessionStorage.getItem(SELECTION_HANDOFF_KEY)
    if (!raw) return null
    if (consume) sessionStorage.removeItem(SELECTION_HANDOFF_KEY)
    const parsed = JSON.parse(raw) as SelectionHandoff
    if (!Array.isArray(parsed.ids) || !parsed.ids.length) return null
    if (typeof parsed.createdAt === 'number' && Date.now() - parsed.createdAt > HANDOFF_TTL_MS) return null
    return { ids: parsed.ids.map((value) => num(value)).filter((value) => value > 0), source: String(parsed.source || ''), createdAt: num(parsed.createdAt) }
  } catch {
    return null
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

export interface ScoreOptimizeFlow {
  /** 当前轮询到的各组进度（分批时多项）。 */
  progressList: Ref<BatchProgress[]>
  /** 是否有任意一组在运行。 */
  isRunning: Ref<boolean>
  /** 全部组进度聚合后的总数（含本地待启动占位）。 */
  aggregateTotal: Ref<number>
  /** 聚合进度百分比 0~100。 */
  percent: Ref<number>
  /** 终态后已完成/跳过/失败汇总。 */
  doneCount: Ref<number>
  started: Ref<boolean>
  starting: Ref<boolean>
  cancelling: Ref<boolean>
  pollError: Ref<string>
  activeGroupIds: Ref<string[]>
  /** 跑一次 preflight（不启动）。>200 时按批串行检查，全部 ready 才算 ready。 */
  runPreflight: (payload: BatchPayload) => Promise<PreflightResult>
  /** 启动参数（含可选水印模板）；返回已建分组信息，preflight 不通过时抛错由宿主展示。 */
  /**
   * 启动优化：preflight → 分批（≤200/批）串行 startBatch → 写活跃任务 → 开始轮询。
   * notifyOnFinish=true 时终态自动 toast 并回调 onFinish（默认 false，宿主自理展示）。
   */
  start: (
    payload: BatchPayload,
    options?: { warnIfActive?: boolean; onFinish?: (progresses: BatchProgress[]) => void },
  ) => Promise<{ groupIds: string[]; total: number; progressedItemCount: number } | null>
  /** 手动拉一轮进度并返回全部组最新快照。 */
  pollOnce: () => Promise<BatchProgress[]>
  /** 续接 sessionStorage 中的活跃任务；若已终态则清除并返回终态进度。 */
  resume: () => Promise<BatchProgress[] | null>
  cancel: () => Promise<void>
  stopPolling: () => void
  reset: () => void
}

export function useScoreOptimizeFlow(): ScoreOptimizeFlow {
  const progressList = ref<BatchProgress[]>([])
  const starting = ref(false)
  const cancelling = ref(false)
  const pollError = ref('')
  const started = ref(false)
  const activeGroupIds = ref<string[]>([])
  let pollTimer: number | undefined
  let polling = false
  let disposed = false
  let finishNotified = false
  let onFinishCallback: ((progresses: BatchProgress[]) => void) | null = null

  const isRunning = computed(() =>
    progressList.value.some((item) => (ACTIVE_BATCH_STATES as readonly string[]).includes(item.status)),
  )
  const aggregateTotal = computed(() =>
    progressList.value.reduce((sum, item) => sum + num(item.total), 0),
  )
  const doneCount = computed(() =>
    progressList.value.reduce(
      (sum, item) => sum + num(item.done) + num(item.partial) + num(item.skipped) + num(item.failed) + num(item.cancelled),
      0,
    ),
  )
  const percent = computed(() => {
    const total = aggregateTotal.value
    if (!total) return 0
    // 后端 percent 是阶段加权值（batch.py），这里按已结算条目自算更可预期且与计数一致。
    const settled = progressList.value.reduce(
      (sum, item) => sum + num(item.done) + num(item.partial) + num(item.skipped) + num(item.failed) + num(item.cancelled) + num(item.pending_submission),
      0,
    )
    return Math.min(100, Math.max(0, Math.round((settled / total) * 100)))
  })

  function stopPolling(): void {
    if (pollTimer !== undefined) {
      window.clearTimeout(pollTimer)
      pollTimer = undefined
    }
  }

  async function pollOnce(): Promise<BatchProgress[]> {
    if (disposed || polling || !activeGroupIds.value.length) return progressList.value
    polling = true
    try {
      const results = await Promise.allSettled(
        activeGroupIds.value.map((groupId) => fetchBatchProgress(groupId)),
      )
      const next: BatchProgress[] = []
      let firstError = ''
      results.forEach((result, index) => {
        if (result.status === 'fulfilled') next.push(result.value)
        else {
          firstError = firstError || (result.reason instanceof Error ? result.reason.message : String(result.reason))
          const previous = progressList.value.find((item) => item.groupId === activeGroupIds.value[index])
          if (previous) next.push(previous)
        }
      })
      if (disposed) return progressList.value
      if (next.length) progressList.value = next
      pollError.value = firstError ? `进度读取失败：${firstError}；正在重试。` : ''
    } catch (error) {
      if (!disposed) pollError.value = '进度读取失败：' + (error as Error).message + '；正在重试。'
    } finally {
      polling = false
    }
    return progressList.value
  }

  function notifyFinish(): void {
    if (finishNotified) return
    finishNotified = true
    clearActiveTask()
    const progresses = progressList.value
    const failed = progresses.reduce((sum, item) => sum + num(item.failed), 0)
    const done = progresses.reduce((sum, item) => sum + num(item.done), 0)
    const partial = progresses.reduce((sum, item) => sum + num(item.partial), 0)
    const skipped = progresses.reduce((sum, item) => sum + num(item.skipped), 0)
    const cancelled = progresses.reduce((sum, item) => sum + num(item.cancelled), 0)
    const interrupted = progresses.reduce(
      (sum, item) => sum + item.items.filter((entry: BatchProgressItem) => entry.status === 'interrupted').length,
      0,
    )
    const text = `处理结束：写入成功 ${done}，部分完成 ${partial}，跳过 ${skipped}，失败 ${failed}`
      + (cancelled ? `，取消 ${cancelled}` : '')
      + (interrupted ? `，中断 ${interrupted}` : '')
    const level: 'error' | 'info' | 'success' = failed || partial || progresses.some((item) => item.status === 'interrupted')
      ? 'error'
      : !done || cancelled
        ? 'info'
        : 'success'
    toast(text, level)
    onFinishCallback?.(progresses)
  }

  function scheduleNext(): void {
    if (disposed) return
    stopPolling()
    if (!activeGroupIds.value.length) return
    pollTimer = window.setTimeout(() => {
      void (async () => {
        await pollOnce()
        if (disposed) return
        if (isRunning.value) {
          if (activeGroupIds.value.length) {
            writeActiveTask({
              groupIds: activeGroupIds.value,
              total: aggregateTotal.value,
              startedAt: new Date().toISOString(),
            })
          }
          scheduleNext()
          return
        }
        notifyFinish()
      })()
    }, pollError.value ? 4000 : 1500)
  }

  async function runPreflight(payload: BatchPayload): Promise<PreflightResult> {
    const chunks = chunkIds(payload.ids ?? [])
    if (!chunks.length) return { ready: false, checks: [] }
    const mergedChecks: PreflightResult['checks'] = []
    let ready = true
    for (const ids of chunks) {
      const result = await preflightBatch({ ids, flags: payload.flags })
      mergedChecks.push(...(result.checks ?? []))
      if (!result.ready) ready = false
    }
    return { ready, checks: mergedChecks }
  }

  async function start(
    payload: BatchPayload,
    options?: { warnIfActive?: boolean; onFinish?: (progresses: BatchProgress[]) => void },
  ): Promise<{ groupIds: string[]; total: number; progressedItemCount: number } | null> {
    if (starting.value) return null
    const ids = payload.ids ?? []
    if (!ids.length) {
      toast('请先勾选商品', 'info')
      return null
    }
    if (options?.warnIfActive !== false && hasActiveTask()) {
      toast('已有优化任务进行中，本次将并行提交（结果分别查看）', 'warning')
    }
    starting.value = true
    onFinishCallback = options?.onFinish ?? null
    try {
      const preflight = await runPreflight(payload)
      if (!preflight.ready) {
        const blocking = preflight.checks.filter((check) => !check.ok && check.required !== false)
        const message = blocking.length
          ? blocking.map((check) => (check.detail ? `${check.label}（${check.detail}）` : check.label)).join('；')
          : '启动前检查未通过'
        const error = new Error(message) as Error & { checks?: PreflightResult['checks'] }
        error.checks = preflight.checks
        throw error
      }
      const chunks = chunkIds(ids)
      const groupIds: string[] = []
      let total = 0
      // 串行建组：后端 Group/Item 先落库再起线程，串行避免瞬时建组洪峰；进度统一轮询。
      for (const chunk of chunks) {
        const startedBatch = await startBatch({ ids: chunk, flags: payload.flags })
        groupIds.push(startedBatch.groupId)
        total += num(startedBatch.total)
      }
      activeGroupIds.value = groupIds
      started.value = true
      finishNotified = false
      writeActiveTask({ groupIds, total, startedAt: new Date().toISOString() })
      await pollOnce()
      if (isRunning.value) scheduleNext()
      else notifyFinish()
      return { groupIds, total, progressedItemCount: ids.length }
    } finally {
      starting.value = false
    }
  }

  async function resume(): Promise<BatchProgress[] | null> {
    const task = readActiveTask()
    if (!task?.groupIds.length) return null
    activeGroupIds.value = task.groupIds
    started.value = true
    const progresses = await pollOnce()
    if (!progresses.length) return null
    if (isRunning.value) {
      scheduleNext()
      return progresses
    }
    // 已终态：清活跃键并交给宿主决定是否回勾选页（不自动 toast 旧结果）
    clearActiveTask()
    return progresses
  }

  async function cancel(): Promise<void> {
    if (!activeGroupIds.value.length || cancelling.value) return
    cancelling.value = true
    try {
      // 分批任务逐组取消；当前商品处理完后停止（后端语义）。
      const results = await Promise.allSettled(activeGroupIds.value.map((groupId) => cancelBatch(groupId)))
      const failed = results.filter((result) => result.status === 'rejected').length
      if (failed) toast('部分分组取消失败，请稍后在进度中重试', 'error')
      else toast('已请求取消，当前商品处理后停止', 'info')
      await pollOnce()
    } catch (error) {
      toast('取消失败：' + (error as Error).message, 'error')
    } finally {
      cancelling.value = false
    }
  }

  function reset(): void {
    stopPolling()
    activeGroupIds.value = []
    progressList.value = []
    started.value = false
    finishNotified = false
    pollError.value = ''
    onFinishCallback = null
    clearActiveTask()
  }

  onBeforeUnmount(() => {
    disposed = true
    stopPolling()
  })

  return {
    progressList,
    isRunning,
    aggregateTotal,
    percent,
    doneCount,
    started,
    starting,
    cancelling,
    pollError,
    activeGroupIds,
    runPreflight,
    start,
    pollOnce,
    resume,
    cancel,
    stopPolling,
    reset,
  }
}
