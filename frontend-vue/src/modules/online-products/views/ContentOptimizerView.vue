<!--
  评分优化中心（唯一完整工作台，v2 冻结）。

  职责：评分总览、选品/计划、执行、进度、历史、复评。
  - 批量入口从在线商品页跳入：`/content-optimizer?ids=…`（≤100 条走 query，>100 条走
    sessionStorage handoff `geekozon.op.selection`，见 useScoreOptimizeFlow）。
    带 ids 时只评该批 ids（不 loadAll 全量），无效 id toast 并剔除，query 保留、handoff 消费后清除。
  - 单条入口走 BatchOptimizeDialog 宿主（同一 composable），不在本页另起炉灶。
  - 三套进度轮询已收敛为 useScoreOptimizeFlow 一份；本页「评分优化」按钮走 auto-optimize
  - 全量加载：分页循环拉全量 id（后端 pageSize 上限 5000，前端分批评分 ≤200/批，
    不再硬编码 200 条覆盖上限，v2 M6）。
  - 评分口径：官方分（content_groups）优先，未评级显示「未评级」；公式分标注「预估」。
    官方评级由 Ozon 计算，本地缓存时间仅作同步提示。
-->
<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { History, ListChecks, RefreshCw, Sparkles, Wand2 } from 'lucide-vue-next'

import { http } from '@/shared/api/http'
import { toast } from '@/shared/toast'

import GapActionList from '../components/GapActionList.vue'
import BatchOptimizeDialog from '../components/BatchOptimizeDialog.vue'
import RichContentDraftDialog from '../components/RichContentDraftDialog.vue'
import ScoreModuleCard from '../components/ScoreModuleCard.vue'
import ScorePlanDrawer from '../components/ScorePlanDrawer.vue'
import { ACTION_TO_FLAGS, autoOptimize, fetchScore, fetchScores, recheckScores, type AutoOptimizeItem } from '../api/contentOptimizer'
import { createSyncJob, getSyncJob, isActiveSyncJob, syncJobSummary, SYNC_JOB_POLL_MS } from '../api/syncJobs'
import {
  chunkIds,
  consumeSelectionHandoff,
  parseIdsParam,
  readSelectionHandoff,
  useScoreOptimizeFlow,
} from '../composables/useScoreOptimizeFlow'
import {
  buildScopeSnapshot,
  getTask,
  isActiveTaskStatus,
  listTasks,
  loadTaskRegistry,
  removeTask,
} from '../composables/scoreTaskStore'
import { extractDraftStatus, extractRichDraftRef, isRichDraftPending } from '../utils/richDraft'
import type {
  ImproveAttribute,
  OptimizeScopeItem,
  OptimizeScopeSnapshot,
  RecheckResponse,
  ScoreGap,
  ScoreItem,
  ScoreLevel,
  ScoreModule,
  ScoreModuleKey,
  ScoreRow,
  ScoreSummary,
} from '../types'
import {
  MODULE_META,
  MODULE_ORDER,
  deltaClass,
  formatCachedAt,
  formatPoints,
  isEstimated,
  isUnrated,
  levelTagType,
  moduleName,
  moduleShort,
  num,
  rate,
  rateColor,
  scoreDisplayKind,
  scoreSyncStateOf,
} from '../utils/scoreFormat'

interface ProductBrief {
  id: number
}

interface HistoryRow {
  id: number
  sku: string
  title?: string
  status: string
  resultNote?: string
  ratingBefore?: number | null
  ratingAfter?: number | null
  scoreBefore?: number | null
  scoreExpected?: number | null
  scoreSynced?: boolean
  scoreActual?: number | null
  scoreSyncState?: string | null
  scoreSyncDueAt?: string | null
  scoreSyncLastAt?: string | null
  scoreSyncError?: string | null
  createdAt?: string
  draftId?: number | string
  draft_id?: number | string
  draft?: unknown
  media?: unknown
  report_after?: unknown
  reportAfter?: unknown
  requiresExplicitOverwrite?: boolean
}

const STATUS_LABELS: Record<string, string> = {
  done: '已完成',
  partial: '部分完成',
  pending_submission: '待平台确认',
  pending_review: '富内容草稿待确认',
  pending_readback: '富内容已提交，待回读',
  platform_normalized: '平台已改写，待核对',
  unknown: '提交结果未知',
  interrupted: '已中断',
  cancelled: '已取消',
  skipped: '已跳过',
  failed: '失败',
  writing: '写入中',
  ai_running: 'AI 处理中',
  checking: '体检中',
}

/* ── 状态 ────────────────────────────────────────────────────────── */
const loading = ref(false)
const scoring = ref(false)
const syncing = ref(false)
const syncingRowId = ref<number | null>(null)
const error = ref('')
const rows = ref<ScoreRow[]>([])
const summary = ref<ScoreSummary>(emptySummary())
const selection = ref<number[]>([])
const autoRunning = ref(false)
const autoSubmitting = ref(false)
const autoPreviewVisible = ref(false)
const autoPreview = ref<AutoPreviewState | null>(null)
const chunkErrors = ref<string[]>([])
const scoreTableRef = ref<{ toggleRowSelection?: (row: ScoreRow, selected: boolean) => void } | null>(null)
let syncingSelection = false
const focusId = ref<number | null>(null)
const planVisible = ref(false)
const planIds = ref<number[]>([])
const optimizeVisible = ref(false)
const dialogSnapshot = ref<OptimizeScopeSnapshot | null>(null)
const dialogSession = ref<{
  key: string
  ids: number[]
  items: OptimizeScopeItem[]
  retry: boolean
  source: string
  taskId?: string
} | null>(null)
const taskPanelOpen = ref(false)
const historyActive = ref<string[]>([])
const historyLoading = ref(false)
const historyRows = ref<HistoryRow[]>([])
const draftDialogId = ref<number | null>(null)
const route = useRoute()
const incomingIds = ref<number[]>([])
const flow = useScoreOptimizeFlow()

interface AutoPreviewState {
  ids: number[]
  items: AutoOptimizeItem[]
  expectedGain: number
  total: number
  reason?: string
  ready: boolean
  errors: string[]
}
// 用 'all' 作哨兵而不是 ''：Element Plus 把空字符串当成「未选择」，会退回显示 placeholder「请选择」，
// 和真正想表达的全量视图语义对不上。
type LevelFilter = 'all' | ScoreLevel
type ModuleFilter = 'all' | ScoreModuleKey
const filters = reactive<{ level: LevelFilter; module: ModuleFilter }>({ level: 'all', module: 'all' })

/* ── 规范化：契约字段兜底，避免后端少给字段时模板崩 ─────────────── */
function emptySummary(): ScoreSummary {
  return { count: 0, avgScore: 0, gradeDist: { low: 0, basic: 0, high: 0 }, totalGain: 0 }
}

function placeholderModule(key: ScoreModuleKey): ScoreModule {
  const meta = MODULE_META[key]
  return {
    key,
    name: meta.name,
    weight: meta.weight,
    rating: 0,
    maxPoints: meta.maxPoints,
    points: 0,
    missingCount: 0,
    conditions: [],
    improveAttributes: [],
  }
}

function unratedScore(): ScoreItem['score'] {
  return {
    total: null,
    grade: { level: 'low', label: '低', color: '#f56c6c' },
    ready: false,
    source: 'unrated',
    syncedAt: '',
    officialTotal: null,
    estimatedTotal: null,
    formulaTotal: null,
    isEstimated: true,
    checkedAt: '',
    cached: false,
    scoreSource: 'unrated',
  }
}

function normalizeItem(raw: ScoreItem): ScoreRow {
  const incoming = raw.modules ?? []
  const modules = MODULE_ORDER.map((key) => {
    const found = incoming.find((item) => item.key === key)
    const meta = MODULE_META[key]
    if (!found) return placeholderModule(key)
    return {
      ...found,
      key,
      name: found.name || meta.name,
      weight: num(found.weight, meta.weight),
      maxPoints: num(found.maxPoints, meta.maxPoints) || meta.maxPoints,
      rating: num(found.rating),
      points: num(found.points),
      missingCount: num(found.missingCount),
      conditions: found.conditions ?? [],
      improveAttributes: found.improveAttributes ?? [],
    }
  })
  const score = raw.score ?? unratedScore()
  const kind = scoreDisplayKind(score)
  // 新后端：官方分只走 total/officialTotal（未评级 null），公式分走 estimatedTotal/formulaTotal。
  // 旧后端：未评级时 total 回落公式分且 ready=false，此时 officialTotal 缺失，需按 kind 区分避免冒充官方分。
  const estimatedTotal =
    score.estimatedTotal != null
      ? num(score.estimatedTotal)
      : score.formulaTotal != null
        ? num(score.formulaTotal)
        : kind === 'estimated'
          ? num(score.total)
          : null
  const officialTotal =
    score.officialTotal != null
      ? num(score.officialTotal)
      : kind === 'official'
        ? num(score.total)
        : null
  const rated = kind === 'official' && score.ready !== false && officialTotal != null
  return {
    ...raw,
    score: {
      total: rated ? officialTotal : null,
      grade: score.grade ?? unratedScore().grade,
      ready: rated,
      source: rated ? 'official' : kind === 'unrated' ? 'unrated' : 'estimated',
      syncedAt: score.syncedAt ?? '',
      officialTotal,
      estimatedTotal,
      formulaTotal: estimatedTotal,
      isEstimated: !rated,
      checkedAt: score.checkedAt ?? '',
      cached: score.cached === true,
      scoreSource: rated ? 'official' : kind,
    },
    modules,
    gaps: raw.gaps ?? [],
    potentialGain: num(raw.potentialGain),
  }
}

function recomputeSummary(list: ScoreRow[]): ScoreSummary {
  const gradeDist: Record<ScoreLevel, number> = { low: 0, basic: 0, high: 0 }
  let rated = 0
  let total = 0
  let gain = 0
  for (const row of list) {
    gain += num(row.potentialGain)
    if (isUnrated(row.score)) continue
    rated += 1
    total += num(row.score.total)
    gradeDist[row.score.grade?.level ?? 'low'] += 1
  }
  return {
    count: list.length,
    avgScore: rated ? Math.round((total / rated) * 10) / 10 : 0,
    gradeDist,
    totalGain: Math.round(gain * 10) / 10,
  }
}

/* ── 数据加载 ───────────────────────────────────────────────────── */
/* 后端契约没部署时，FastAPI 的静态挂载会把未知 POST 回 405（空响应体）、未知 GET 回 index.html，
   直接把英文原文丢给用户等于没说。这里翻译成能指导动作的中文。 */
function describeScoreError(message: string): string {
  if (/\b405\b|method not allowed/i.test(message)) {
    return '评分接口未就绪（POST /api/content-optimizer/score 返回 405），请确认后端已部署评分契约；商品列表已加载，可先看列表里缓存的官方评分'
  }
  if (/\b404\b|not found/i.test(message)) {
    return '评分接口不存在（POST /api/content-optimizer/score 返回 404），请核对后端版本与路由挂载路径'
  }
  return message
}

async function runScore(ids: number[], refresh = false): Promise<boolean> {
  scoring.value = true
  chunkErrors.value = []
  try {
    const unique = [...new Set(ids.filter((id) => Number.isInteger(id) && id > 0))]
    const chunks = chunkIds(unique)
    const merged: ScoreRow[] = []
    const errors: string[] = []
    for (let index = 0; index < chunks.length; index += 1) {
      try {
        const result = await fetchScores({ ids: chunks[index], refresh })
        merged.push(...(result.items ?? []).map(normalizeItem))
      } catch (e) {
        const reason = describeScoreError((e as Error).message)
        errors.push(chunks.length > 1 ? `第 ${index + 1}/${chunks.length} 批评分失败：${reason}` : reason)
      }
    }
    if (!merged.length && errors.length) {
      const reason = errors.join('；')
      error.value = reason
      chunkErrors.value = errors
      toast('评分计算失败：' + reason, 'error')
      return false
    }
    rows.value = merged
    // 全量汇总：按所有分块合并后的行重算，688 件 = 4 块时 count 仍为 688（不再只取 lastSummary）。
    summary.value = recomputeSummary(merged)
    chunkErrors.value = errors
    if (errors.length) {
      error.value = `部分批次的评分失败（已展示其余商品）：${errors.join('；')}`
      toast(error.value, 'warning')
    } else {
      error.value = ''
    }
    if (!focusId.value || !rows.value.some((row) => row.id === focusId.value)) {
      focusId.value = topRow.value?.id ?? null
    }
    return true
  } catch (e) {
    const reason = describeScoreError((e as Error).message)
    error.value = reason
    toast('评分计算失败：' + reason, 'error')
    return false
  } finally {
    scoring.value = false
  }
}

/**
 * 全量加载（v2 M6）：分页循环拉全量 id（后端 pageSize 上限 5000），
 * 再分批评分；展示 total 与后端 total 一致，不再硬编码 200 条覆盖。
 * 带入 ids 时只评该批（见 initFromRoute），不调用本函数。
 */
async function loadAll(refresh = false) {
  loading.value = true
  error.value = ''
  try {
    const allIds: number[] = []
    let total = Number.POSITIVE_INFINITY
    let page = 1
    const pageSize = 500
    while (allIds.length < total) {
      const { data } = await http.get<{ list: ProductBrief[]; total?: number }>('/api/online-products', {
        params: { page, pageSize },
      })
      const list = data.list ?? []
      if (typeof data.total === 'number') total = data.total
      else total = allIds.length + list.length
      allIds.push(...list.map((item) => item.id).filter((id) => Number.isFinite(id)))
      if (!list.length) break
      if (list.length < pageSize) break
      page += 1
    }
    const ids = [...new Set(allIds)]
    if (!ids.length) {
      rows.value = []
      summary.value = emptySummary()
      return
    }
    await runScore(ids, refresh)
  } catch (e) {
    error.value = (e as Error).message
    rows.value = []
  } finally {
    loading.value = false
  }
}

async function batchScore() {
  if (!rows.value.length) {
    await loadAll(true)
    return
  }
  const ok = await runScore(currentIds(), true)
  if (ok) toast('评分已重新计算', 'success')
}

async function syncTableSelection() {
  await nextTick()
  const table = scoreTableRef.value
  if (!table || typeof table.toggleRowSelection !== 'function') return
  syncingSelection = true
  try {
    const wanted = new Set(selection.value)
    for (const row of viewRows.value) {
      table.toggleRowSelection(row, wanted.has(row.id))
    }
  } finally {
    await nextTick()
    syncingSelection = false
  }
}

/**
 * 跳转带入初始化：
 * - handoff（统一 createdAt/expiresAt，30min TTL）存在且有效时优先以完整 handoff 为准，不再被 query 前 100 条截断；
 * - 校验成功并消费后才清理 handoff；过期/损坏/存储不可用明确提示重选；
 * - 旧 ?ids= 继续兼容；请求过 ID 但全部失效时禁止回落全选，提示重选。
 */
async function initFromRoute(): Promise<boolean> {
  const parsed = parseIdsParam(route.query.ids)
  const handoff = readSelectionHandoff()
  let requested: number[] = []
  let usingHandoff = false
  if (handoff.status === 'ok' && handoff.ids?.length) {
    requested = handoff.ids
    usingHandoff = true
  } else if (handoff.status === 'expired' || handoff.status === 'corrupt' || handoff.status === 'storage_error') {
    toast(handoff.error || '带入的选择已失效，请返回列表重新选择商品', 'warning')
    incomingIds.value = []
    selection.value = []
    await syncTableSelection()
    return false
  } else if (parsed.ids.length) {
    requested = parsed.ids
    if (parsed.invalidCount) toast(`已剔除 ${parsed.invalidCount} 个无效商品 id`, 'warning')
  }
  if (!requested.length) return false
  incomingIds.value = requested
  const ok = await runScore(requested, false)
  if (!ok) return true
  if (usingHandoff) consumeSelectionHandoff()
  const found = new Set(rows.value.map((row) => row.id))
  const missing = requested.filter((id) => !found.has(id))
  const validIds = requested.filter((id) => found.has(id))
  if (missing.length) toast(`已剔除 ${missing.length} 个不存在的商品`, 'warning')
  incomingIds.value = validIds
  if (!validIds.length) {
    // 请求过 ID 但全部失效：禁止回落全选当前全部已载入行。
    selection.value = []
    toast('带入的商品均已失效，请重新选择商品', 'warning')
    await syncTableSelection()
    return true
  }
  selection.value = validIds
  if (topRow.value) focusId.value = topRow.value.id
  await syncTableSelection()
  return true
}

async function refreshPartial(ids: number[]) {
  const unique = [...new Set(ids.filter((id) => Number.isInteger(id) && id > 0))]
  if (!unique.length) return
  try {
    const chunks = chunkIds(unique)
    const next = new Map<number, ScoreRow>()
    const errors: string[] = []
    for (let index = 0; index < chunks.length; index += 1) {
      try {
        const result = await fetchScores({ ids: chunks[index] })
        for (const item of result.items ?? []) next.set(item.id, normalizeItem(item))
      } catch (e) {
        const message = (e as Error)?.message || '刷新失败'
        errors.push(chunks.length > 1 ? `第 ${index + 1}/${chunks.length} 批刷新失败：${message}` : message)
      }
    }
    rows.value = rows.value.map((row) => next.get(row.id) ?? row)
    summary.value = recomputeSummary(rows.value)
    if (errors.length) {
      const message = '复评后刷新部分失败：' + errors.join('；')
      error.value = message
      toast(message, 'error')
    }
  } catch (e) {
    const message = '复评后刷新失败：' + ((e as Error)?.message || String(e))
    error.value = message
    toast(message, 'error')
  }
}

/* ── 自动按缺口：先 dryRun 预览逐件动作/阻塞/影响；真实执行以后端就绪检查通过为前提 ── */
async function runAutoOptimize() {
  if (autoRunning.value) return
  const ids = selection.value.length ? [...selection.value] : viewRows.value.map((row) => row.id)
  if (!ids.length) {
    toast('请先勾选商品', 'info')
    return
  }
  autoRunning.value = true
  try {
    const chunks = chunkIds(ids)
    const allItems: AutoOptimizeItem[] = []
    const errors: string[] = []
    const reasons: string[] = []
    let expectedGain = 0
    let total = 0
    let sawReadyField = false
    let allReady = true
    for (let index = 0; index < chunks.length; index += 1) {
      try {
        const res = await autoOptimize({ ids: chunks[index], dryRun: true })
        allItems.push(...(res.items ?? []))
        expectedGain += num(res.expectedGain)
        total += num(res.total, chunks[index].length)
        if (res.reason) reasons.push(res.reason)
        if (typeof res.ready === 'boolean') {
          sawReadyField = true
          if (!res.ready) allReady = false
        } else {
          sawReadyField = false
        }
      } catch (e) {
        const message = (e as Error)?.message || '预览失败'
        errors.push(chunks.length > 1 ? `第 ${index + 1}/${chunks.length} 批预览失败：${message}` : message)
        sawReadyField = false
      }
    }
    autoPreview.value = {
      ids,
      items: allItems,
      expectedGain: Math.round(expectedGain * 10) / 10,
      total: total || ids.length,
      reason: reasons.join('；'),
      ready: sawReadyField && allReady && errors.length === 0,
      errors,
    }
    autoPreviewVisible.value = true
    if (errors.length) toast('自动按缺口预览部分失败：' + errors[0], 'error')
  } catch (e) {
    toast('自动按缺口预览失败：' + ((e as Error)?.message || String(e)), 'error')
  } finally {
    autoRunning.value = false
  }
}

function scopeItemFromRow(row: ScoreRow): OptimizeScopeItem {
  const extended = row as ScoreRow & { storeId?: string | number; store?: string }
  return {
    id: row.id,
    storeId: extended.storeId,
    store: extended.store,
    offerId: row.offerId,
    sku: row.sku,
    title: row.title,
    image: row.image,
  }
}

function buildAutoActionItems(items: AutoOptimizeItem[]) {
  const out: { id: number; flags: Record<string, boolean> }[] = []
  for (const item of items) {
    const flags: Record<string, boolean> = {}
    for (const action of item.actions ?? []) {
      const mapped = ACTION_TO_FLAGS[action as keyof typeof ACTION_TO_FLAGS]
      if (!mapped) continue
      for (const [key, value] of Object.entries(mapped)) {
        if (value === true) flags[key] = true
      }
    }
    if (Object.keys(flags).length) out.push({ id: item.id, flags })
  }
  return out
}

async function executeAutoPreview() {
  const preview = autoPreview.value
  if (!preview || autoSubmitting.value) return
  if (preview.ready !== true) {
    toast('后端逐件就绪检查尚未通过或未返回 ready，当前仅保留预览，真实执行暂未开放', 'warning')
    return
  }
  const actions = buildAutoActionItems(preview.items)
  if (!actions.length) {
    toast('预览中没有可执行的逐件动作', 'info')
    return
  }
  const ids = actions.map((item) => item.id)
  const scopeItems = rows.value.filter((row) => ids.includes(row.id)).map(scopeItemFromRow)
  autoSubmitting.value = true
  try {
    const result = await flow.start(
      { ids, flags: {}, items: actions.map((item) => ({ id: item.id, flags: item.flags })) },
      {
        source: 'auto',
        scopeItems,
        onFinish: (task) => { void refreshPartial(task.ids) },
      },
    )
    if (result?.partialError) toast(result.partialError, 'warning')
    if (result) {
      autoPreviewVisible.value = false
      taskPanelOpen.value = true
      toast('已提交自动按缺口任务，可在任务列表查看进度', 'info')
    }
  } catch (e) {
    toast('自动优化提交失败：' + ((e as Error)?.message || String(e)), 'error')
  } finally {
    autoSubmitting.value = false
  }
}

async function syncOne(row: ScoreRow) {
  if (syncingRowId.value !== null) return
  syncingRowId.value = row.id
  try {
    await recheckScores([row.id])
    const fresh = await fetchScore(row.id, true)
    const normalized = normalizeItem({
      ...fresh,
      id: row.id,
      sku: fresh.sku || row.sku,
      title: fresh.title || row.title,
      image: fresh.image || row.image,
    })
    const index = rows.value.findIndex((item) => item.id === row.id)
    if (index >= 0) rows.value.splice(index, 1, normalized)
    summary.value = recomputeSummary(rows.value)
    toast(
      isUnrated(normalized.score) ? '官方评级仍未返回，可稍后再试' : `已同步官方评分：${formatPoints(normalized.score.total)} 分`,
      isUnrated(normalized.score) ? 'warning' : 'success',
    )
  } catch (e) {
    toast('同步失败：' + (e as Error).message, 'error')
  } finally {
    syncingRowId.value = null
  }
}

async function syncUnrated() {
  if (!unratedIds.value.length) {
    toast('没有未评级商品', 'info')
    return
  }
  syncing.value = true
  try {
    // 与列表页共用同一 DB 后台任务接口，避免 30s 超时和无进度问题。
    let job = await createSyncJob('ratings')
    while (isActiveSyncJob(job)) {
      await new Promise((resolve) => setTimeout(resolve, SYNC_JOB_POLL_MS))
      job = await getSyncJob(job.jobId)
    }
    const summary = syncJobSummary('ratings', job)
    const reason = job.error ? `；原因：${job.error}` : ''
    if (job.status === 'succeeded') toast(`官方内容评分已同步：${summary}`, 'success')
    else if (job.status === 'partial') toast(`官方内容评分部分同步：${summary}${reason}`, 'warning')
    else toast(`同步失败：${summary}${reason}`, 'error')
    await runScore(currentIds(), true)
  } catch (e) {
    toast('同步失败：' + (e as Error).message, 'error')
  } finally {
    syncing.value = false
  }
}

/* ── 计划 / 缺口动作 ────────────────────────────────────────────── */
function currentIds(): number[] {
  return rows.value.map((row) => row.id)
}

const topRow = computed(() => [...rows.value].sort((a, b) => b.potentialGain - a.potentialGain)[0])
const focus = computed(() => rows.value.find((row) => row.id === focusId.value) ?? null)
const ratedCount = computed(() => rows.value.filter((row) => !isUnrated(row.score)).length)
const unratedCount = computed(() => rows.value.length - ratedCount.value)
const unratedIds = computed(() => rows.value.filter((row) => isUnrated(row.score)).map((row) => row.id))
const selectedCount = computed(() => selection.value.length)

const viewRows = computed(() => {
  let list = rows.value.slice()
  if (filters.level !== 'all') list = list.filter((row) => row.score.grade?.level === filters.level)
  if (filters.module !== 'all') list = list.filter((row) => row.gaps.some((gap) => gap.module === filters.module))
  return list
})

const planTargets = computed(() =>
  rows.value.filter((row) => planIds.value.includes(row.id)).map((row) => ({ id: row.id, title: row.title, sku: row.sku })),
)

function openPlan(ids?: number[]) {
  const target = ids?.length ? ids : selection.value.length ? selection.value : viewRows.value.map((row) => row.id)
  if (!target.length) {
    toast('请先勾选商品', 'info')
    return
  }
  if (!ids?.length && !selection.value.length) {
    toast(`未勾选商品，按当前筛选的 ${target.length} 个商品生成计划`, 'info')
  }
  planIds.value = [...new Set(target)]
  planVisible.value = true
}

/** 在本页打开统一评分优化弹窗：冻结当前选中范围为只读快照；未选时提示且不发请求。 */
function openOptimizeDialog() {
  if (!selection.value.length) {
    toast('请先勾选商品', 'info')
    return
  }
  const wanted = new Set(selection.value)
  const items = rows.value.filter((row) => wanted.has(row.id)).map(scopeItemFromRow)
  if (!items.length) {
    toast('所选商品不在当前列表中，请重新选择', 'info')
    return
  }
  dialogSnapshot.value = buildScopeSnapshot('center', items)
  dialogSession.value = {
    key: `new-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
    ids: [...dialogSnapshot.value.ids],
    items: dialogSnapshot.value.items.map((item) => ({ ...item })),
    retry: false,
    source: 'center',
  }
  optimizeVisible.value = true
}

const taskList = computed(() => {
  loadTaskRegistry()
  return listTasks()
})
const activeTaskCount = computed(() => taskList.value.filter((task) => isActiveTaskStatus(task.status)).length)
const TASK_STATUS_LABELS: Record<string, string> = {
  starting: '准备中',
  running: '进行中',
  partial_failed: '部分建组失败/进行中',
  unknown: '结果未知/待核对',
  finished: '已结束',
  pending_confirmation: '待平台确认',
  cancelled: '已取消',
  failed: '启动失败',
}
function blockedReasonText(item: AutoOptimizeItem): string {
  return (item.blocked ?? []).map((entry) => entry.reason).filter(Boolean).join('；')
}

function taskStatusLabel(status: string): string {
  return TASK_STATUS_LABELS[status] || status
}
function viewTask(taskId: string) {
  const target = getTask(taskId)
  dialogSession.value = {
    key: `view-${taskId}`,
    ids: target?.ids ? [...target.ids] : [],
    items: [],
    retry: false,
    source: target?.source || 'center',
    taskId,
  }
  optimizeVisible.value = true
  taskPanelOpen.value = false
}
function closeOptimize() {
  optimizeVisible.value = false
}
function removeTaskRecord(taskId: string) {
  const target = getTask(taskId)
  if (target && isActiveTaskStatus(target.status)) {
    toast('任务仍在进行中，请等待终态后再清理记录', 'warning')
    return
  }
  removeTask(taskId)
}
function onOptimizeDialogFinished(taskId?: string) {
  const target = taskId ? getTask(taskId) : null
  const ids = target?.ids?.length ? target.ids : dialogSession.value?.ids ?? []
  void refreshPartial(ids)
}

function onRowClick(row: ScoreRow) {
  focusId.value = row.id
}

function handleGapAction(gap: ScoreGap) {
  const row = focus.value
  if (!row) return
  if (gap.action?.type === 'sync_rating') {
    void syncOne(row)
    return
  }
  openPlan([row.id])
  toast(`已把「${gap.action?.label || gap.label}」加入提拉计划，确认后执行`, 'info')
}

function handleFillAttribute(payload: { moduleKey: ScoreModuleKey; attribute: ImproveAttribute }) {
  const row = focus.value
  if (!row) return
  const related = row.gaps.find((gap) => (gap.attributes ?? []).some((item) => item.id === payload.attribute.id))
  openPlan([row.id])
  toast(
    `${moduleName(payload.moduleKey)}：${payload.attribute.name} 将通过「${related?.action?.label || '属性补全'}」处理`,
    'info',
  )
}

function handleAiGenerate(payload: { moduleKey: ScoreModuleKey; attributes: ImproveAttribute[] }) {
  const row = focus.value
  if (!row) return
  openPlan([row.id])
  const names = payload.attributes.map((item) => item.name).join('、')
  toast(`${moduleName(payload.moduleKey)} 的 AI 补齐已加入计划${names ? `（${names}）` : ''}`, 'info')
}

function onRechecked(payload: RecheckResponse) {
  const ids = (payload.items ?? []).map((item) => item.id)
  void refreshPartial(ids)
}

/* ── 展示辅助 ───────────────────────────────────────────────────── */
function pctOf(module: ScoreModule): number {
  return Math.round(rate(module.points, module.maxPoints) * 100)
}

const ringPercent = computed(() => {
  const row = focus.value
  if (!row || isUnrated(row.score)) return 0
  return Math.min(100, Math.max(0, Math.round(num(row.score.total))))
})

const ringColor = computed(() => {
  const row = focus.value
  if (!row || isUnrated(row.score)) return '#c0c4cc'
  return row.score.grade?.color || rateColor(row.score.total, 100)
})

function gapSort(a: ScoreRow, b: ScoreRow): number {
  return (a.gaps?.length ?? 0) - (b.gaps?.length ?? 0)
}

function rowClassName({ row }: { row: ScoreRow }): string {
  return row.id === focusId.value ? 'is-focus' : ''
}

function formatTime(value?: string): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', { hour12: false })
}

function onSelectionChange(picked: ScoreRow[]) {
  if (syncingSelection) return
  selection.value = picked.map((row) => row.id)
}

/* ── 优化历史（保留既有入口） ──────────────────────────────────── */
async function loadHistory() {
  historyLoading.value = true
  try {
    const { data } = await http.get<{ items: HistoryRow[] }>('/api/content-optimizer/history')
    historyRows.value = data.items ?? []
  } catch (e) {
    toast('优化历史读取失败：' + (e as Error).message, 'error')
  } finally {
    historyLoading.value = false
  }
}

function onHistoryChange(value: unknown) {
  const active = Array.isArray(value) ? value : [value]
  if (active.includes('history') && !historyRows.value.length && !historyLoading.value) {
    void loadHistory()
  }
}

function historyDraftId(row: HistoryRow): number | null {
  return extractRichDraftRef(row).draftId
}
function historyPending(row: HistoryRow): boolean {
  return isRichDraftPending(row)
}
function historyStatusLabel(row: HistoryRow): string {
  if (historyPending(row)) return '富内容草稿待确认'
  const draftStatus = extractDraftStatus(row)
  if (draftStatus === 'pending_readback' || draftStatus === 'submitted') return '已提交，待回读'
  if (draftStatus === 'platform_normalized') return '平台已改写，待核对'
  return STATUS_LABELS[row.status] || row.status
}
function historySyncState(row: HistoryRow) {
  return scoreSyncStateOf({
    scoreSynced: row.scoreSynced,
    scoreSyncState: row.scoreSyncState,
    scoreExpected: row.scoreExpected,
    scoreActual: row.scoreActual,
  })
}
function historyScoreBefore(row: HistoryRow): number | string {
  const value = row.ratingBefore ?? row.scoreBefore
  return value == null ? '—' : value
}
function historyScoreAfter(row: HistoryRow): number | string {
  const value = row.ratingAfter ?? row.scoreActual
  return value == null ? '—' : value
}
function openHistoryDraft(row: HistoryRow) {
  const id = historyDraftId(row)
  if (id != null) draftDialogId.value = id
}
async function onHistoryDraftConfirmed() {
  await loadHistory()
  void flow.pollOnce().catch(() => undefined)
}

onMounted(async () => {
  const fromRoute = await initFromRoute()
  if (!fromRoute) void loadAll(false)
})

// query 变化时（如从在线商品页再次带 ids 跳入）重新初始化
watch(
  () => route.query.ids,
  async () => {
    const fromRoute = await initFromRoute()
    if (!fromRoute && !rows.value.length) void loadAll(false)
  },
)
</script>

<template>
  <div class="optimizer-page">
    <header class="page-head">
      <div class="head-text">
        <h1>评分优化中心<span class="new-badge" aria-label="新">New</span></h1>
        <p>
          官方三模块口径：图片和视频 45 分 · 描述和富文本描述 25 分 · 其他属性 30 分。
          缺口按边际收益排序，执行后自动复评。官方评级由 Ozon 计算，公式预估分会标注「预估」。
        </p>
      </div>
      <div class="head-actions">
        <el-button :loading="loading" @click="loadAll(false)">
          <RefreshCw :size="14" />
          刷新商品
        </el-button>
        <el-button :loading="scoring" @click="batchScore">批量评分</el-button>
        <el-button v-if="unratedCount" :loading="syncing" @click="syncUnrated">
          同步官方评分（{{ unratedCount }}）
        </el-button>
        <el-button type="primary" :disabled="!viewRows.length" @click="openPlan()">
          <Wand2 :size="14" />
          生成优化计划
        </el-button>
        <el-button
          type="success"
          :loading="autoRunning"
          :disabled="!viewRows.length"
          @click="runAutoOptimize()"
        >
          <Sparkles v-if="!autoRunning" :size="14" />
          自动按缺口（先预览）{{ selection.length ? `（${selection.length}）` : '' }}
        </el-button>
        <el-button
          :disabled="!selection.length"
          title="请先勾选商品"
          @click="openOptimizeDialog"
        >
          评分优化（自选能力）{{ selection.length ? `（${selection.length}）` : '' }}
        </el-button>
        <el-button @click="taskPanelOpen = !taskPanelOpen">
          <ListChecks :size="14" />
          进行中任务/查看进度（{{ activeTaskCount }}）
        </el-button>
      </div>
    </header>
    <p v-if="incomingIds.length" class="incoming-note" role="status">
      已带入 {{ incomingIds.length }} 件商品（本页范围），已在表格中回显勾选；可按需调整后开始优化。
    </p>

    <el-alert
      v-if="autoRunning"
      type="info"
      :closable="false"
      show-icon
      class="page-alert"
      title="正在按缺口做 dryRun 预览（不写入 Ozon）…"
    />

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon class="page-alert" />
    <el-alert
      v-for="(chunkError, idx) in chunkErrors"
      :key="`score-err-${idx}`"
      :title="chunkError"
      type="warning"
      :closable="false"
      show-icon
      class="page-alert"
    />

    <section v-if="autoPreviewVisible && autoPreview" class="auto-preview">
      <header class="block-head">
        <h3>自动按缺口预览（dryRun）· {{ autoPreview.total }} 件 · 预计 +{{ formatPoints(autoPreview.expectedGain) }}</h3>
        <span class="block-sub">仅预览，不写入 Ozon；逐件展示将执行动作、阻塞与影响</span>
      </header>
      <p v-if="autoPreview.errors.length" class="preview-error" role="alert">
        部分批次预览失败：{{ autoPreview.errors.join('；') }}
      </p>
      <p v-if="autoPreview.reason" class="preview-note">{{ autoPreview.reason }}</p>
      <ul class="preview-list">
        <li v-for="item in autoPreview.items" :key="item.id">
          <span class="preview-offer">{{ item.offerId || item.sku || `#${item.id}` }}</span>
          <span class="preview-title" :title="item.title">{{ item.title || '—' }}</span>
          <span class="preview-actions">
            动作：{{ item.actions?.length ? item.actions.join('、') : '无可自动执行动作' }}
            <template v-if="item.blocked?.length"> · 阻塞：{{ blockedReasonText(item) }}</template>
          </span>
          <span class="preview-gain">+{{ formatPoints(item.plannedGain) }}</span>
        </li>
        <li v-if="!autoPreview.items.length" class="preview-empty">没有可自动执行的缺口</li>
      </ul>
      <div class="preview-foot">
        <span class="preview-run-hint">
          <template v-if="autoPreview.ready">后端逐件就绪检查通过，确认后可提交 Ozon。</template>
          <template v-else>真实执行需以后端逐件就绪检查通过（ready=true）为前提；当前仅保留预览，真实提交已禁用。</template>
        </span>
        <el-button size="small" @click="autoPreviewVisible = false">关闭预览</el-button>
        <el-button
          size="small"
          type="primary"
          :loading="autoSubmitting"
          :disabled="autoPreview.ready !== true"
          @click="executeAutoPreview"
        >
          确认并提交 Ozon（{{ autoPreview.items.length }}）
        </el-button>
      </div>
    </section>

    <section v-if="taskPanelOpen" class="task-panel">
      <header class="block-head">
        <h3>任务记录（按 taskId 分开保存，新建/重试/查看进度互不覆盖）</h3>
        <el-button size="small" link @click="taskPanelOpen = false">收起</el-button>
      </header>
      <div v-if="!taskList.length" class="task-empty">暂无任务记录</div>
      <div v-for="task in taskList" :key="task.taskId" class="task-row">
        <span class="task-id">{{ task.taskId }}</span>
        <span>{{ task.ids.length }} 件</span>
        <span class="task-status">{{ taskStatusLabel(task.status) }}</span>
        <span v-if="task.error" class="task-error" :title="task.error">{{ task.error }}</span>
        <el-button size="small" @click="viewTask(task.taskId)">查看进度</el-button>
        <el-button size="small" link type="danger" @click="removeTaskRecord(task.taskId)">清理记录</el-button>
      </div>
    </section>

    <!-- ① 总分卡：大号分数 + 等级徽章 + 圆环 + 三模块条 -->
    <section v-if="focus" class="hero">
      <div class="hero-top">
        <div class="hero-score-block">
          <div class="hero-score" :style="{ color: isUnrated(focus.score) ? 'var(--text-tertiary)' : focus.score.grade?.color }">
            <template v-if="isUnrated(focus.score)">未评级</template>
            <template v-else>
              {{ formatPoints(focus.score.total) }}<span class="hero-total">/100</span>
            </template>
          </div>
          <div class="hero-badges">
            <el-tag
              v-if="!isUnrated(focus.score)"
              effect="dark"
              :color="focus.score.grade?.color"
              class="grade-tag"
            >
              {{ focus.score.grade?.label }}
            </el-tag>
            <el-tag v-else type="info" effect="plain">未评级</el-tag>
            <span class="hero-gain">潜在提分 +{{ formatPoints(focus.potentialGain) }}</span>
          </div>
          <p class="hero-title">{{ focus.title || focus.sku }}</p>
          <p class="hero-sub">
            SKU {{ focus.sku || '—' }} · Offer {{ focus.offerId || '—' }} ·
            {{ focus.score.syncedAt ? `官方评级由 Ozon 计算 · ${formatCachedAt(focus.score.syncedAt)}` : '尚未同步官方评级' }}
            <template v-if="isEstimated(focus.score) && focus.score.formulaTotal != null">
              · 预估分 {{ formatPoints(focus.score.formulaTotal) }}（按本地规则推算，未评级）
            </template>
          </p>
          <el-button
            v-if="isUnrated(focus.score)"
            size="small"
            type="primary"
            class="hero-sync-btn"
            :loading="syncingRowId === focus.id"
            @click="syncOne(focus)"
          >
            同步官方评分
          </el-button>
        </div>

        <div class="hero-ring">
          <el-progress
            v-if="!isUnrated(focus.score)"
            type="circle"
            :percentage="ringPercent"
            :width="132"
            :stroke-width="10"
            :color="ringColor"
            :show-text="false"
          >
            <template #default>
              <div class="ring-inner">
                <b>{{ formatPoints(focus.score.total) }}</b>
                <span>三模块合计 / 100</span>
              </div>
            </template>
          </el-progress>
          <div v-else class="ring-pending">
            <b>待评级</b>
            <span>同步官方评分后显示</span>
          </div>
        </div>
      </div>

      <div class="hero-modules">
        <div v-for="module in focus.modules" :key="module.key" class="hero-module">
          <div class="hm-head">
            <span class="hm-name">{{ module.name }}</span>
            <span class="hm-score">
              {{ formatPoints(module.points) }}<i>/{{ formatPoints(module.maxPoints) }}</i>
            </span>
          </div>
          <el-progress
            :percentage="pctOf(module)"
            :color="rateColor(module.points, module.maxPoints)"
            :stroke-width="8"
            :show-text="false"
          />
        </div>
      </div>
    </section>

    <!-- ② 概览统计 -->
    <section class="summary-grid">
      <article class="stat-card">
        <span class="stat-label">待优化商品数</span>
        <span class="stat-value">{{ summary.count }}</span>
        <span class="stat-sub">已评级 {{ ratedCount }} · 未评级 {{ unratedCount }}</span>
      </article>
      <article class="stat-card">
        <span class="stat-label">平均分</span>
        <span class="stat-value">{{ ratedCount ? formatPoints(summary.avgScore) : '—' }}</span>
        <span class="stat-sub">只统计已评级商品</span>
      </article>
      <article class="stat-card">
        <span class="stat-label">等级分布</span>
        <div class="dist">
          <span class="dist-item"><i class="dot dot-low" />低 {{ summary.gradeDist.low }}</span>
          <span class="dist-item"><i class="dot dot-basic" />基础 {{ summary.gradeDist.basic }}</span>
          <span class="dist-item"><i class="dot dot-high" />高 {{ summary.gradeDist.high }}</span>
        </div>
        <span class="stat-sub">官方档位：&lt;40 低 / &lt;80 基础 / ≥80 高</span>
      </article>
      <article class="stat-card">
        <span class="stat-label">可提分合计</span>
        <span class="stat-value gain">+{{ formatPoints(summary.totalGain) }}</span>
        <span class="stat-sub">全部缺口补齐后的理论上限</span>
      </article>
    </section>

    <!-- ③ 三模块明细 + 缺口清单 -->
    <template v-if="focus">
      <section class="module-grid">
        <ScoreModuleCard
          v-for="module in focus.modules"
          :key="module.key"
          :module="module"
          :rated="!isUnrated(focus.score)"
          @fill-attribute="handleFillAttribute"
          @ai-generate="handleAiGenerate"
        />
      </section>

      <section class="focus-gaps">
        <header class="block-head">
          <h3>可执行缺口</h3>
          <span class="block-sub">缺口按分值排序，行内动作只发起请求，不做隐式写入</span>
        </header>
        <GapActionList :gaps="focus.gaps" @action="handleGapAction" />
      </section>
    </template>

    <!-- ④ 批量表格 -->
    <section class="table-block">
      <header class="block-head">
        <h3>批量视图</h3>
        <span class="block-sub">默认按潜在提分降序；勾选后可生成优化计划或开始评分优化</span>
      </header>

      <div class="table-toolbar">
        <div class="toolbar-left">
          <el-select v-model="filters.level" size="small" style="width: 140px">
            <el-option label="全部等级" value="all" />
            <el-option label="低（低于 40）" value="low" />
            <el-option label="基础（40–79）" value="basic" />
            <el-option label="高（80 及以上）" value="high" />
          </el-select>
          <el-select v-model="filters.module" size="small" style="width: 170px">
            <el-option label="全部模块" value="all" />
            <el-option label="图片和视频" value="media" />
            <el-option label="描述和富文本描述" value="text" />
            <el-option label="其他属性" value="other_attributes" />
          </el-select>
          <span class="toolbar-count">共 {{ viewRows.length }} 个商品</span>
        </div>
        <div class="toolbar-right">
          <span v-if="selectedCount" class="toolbar-selected">本页已选 {{ selectedCount }} 件</span>
          <el-button size="small" :disabled="!selection.length" title="请先勾选商品" @click="openOptimizeDialog">
            评分优化（{{ selection.length }}）
          </el-button>
          <el-button size="small" type="primary" :disabled="!viewRows.length" @click="openPlan()">
            生成优化计划
          </el-button>
        </div>
      </div>

      <el-table
        ref="scoreTableRef"
        v-loading="loading || scoring"
        :data="viewRows"
        row-key="id"
        size="small"
        highlight-current-row
        :default-sort="{ prop: 'potentialGain', order: 'descending' }"
        :row-class-name="rowClassName"
        empty-text="没有符合条件的商品"
        class="score-table"
        @selection-change="onSelectionChange"
        @row-click="onRowClick"
      >
        <el-table-column type="selection" width="42" />
        <el-table-column label="商品" min-width="280">
          <template #default="{ row }">
            <div class="product-cell">
              <img v-if="row.image" :src="row.image" alt="" class="product-image" />
              <div class="product-text">
                <span class="product-title">{{ row.title || '未命名商品' }}</span>
                <span class="product-sub">SKU {{ row.sku || '—' }}</span>
              </div>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="当前分" width="112" prop="score.total">
          <template #default="{ row }">
            <div class="cell-score">
              <template v-if="isUnrated(row.score)">
                <span class="unrated">未评级</span>
                <span v-if="isEstimated(row.score) && row.score.formulaTotal != null" class="estimated">预估 {{ formatPoints(row.score.formulaTotal) }}</span>
                <el-button
                  link
                  type="primary"
                  size="small"
                  :loading="syncingRowId === row.id"
                  @click.stop="syncOne(row)"
                >
                  同步
                </el-button>
              </template>
              <b v-else :style="{ color: row.score.grade?.color }">{{ formatPoints(row.score.total) }}</b>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="等级" width="96" prop="score.grade.level">
          <template #default="{ row }">
            <el-tag
              v-if="!isUnrated(row.score)"
              size="small"
              effect="light"
              :type="levelTagType(row.score.grade?.level)"
              :style="{ color: row.score.grade?.color, borderColor: row.score.grade?.color }"
            >
              {{ row.score.grade?.label }}
            </el-tag>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="三模块（45 / 25 / 30）" min-width="330">
          <template #default="{ row }">
            <div v-if="isUnrated(row.score)" class="muted">未评级</div>
            <div v-else class="mini-bars">
              <div v-for="module in row.modules" :key="module.key" class="mini">
                <span class="mini-name">{{ moduleShort(module.key) }}</span>
                <span class="mini-track">
                  <i :style="{ width: pctOf(module) + '%', background: rateColor(module.points, module.maxPoints) }" />
                </span>
                <span class="mini-value">{{ formatPoints(module.points) }}/{{ formatPoints(module.maxPoints) }}</span>
              </div>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="潜在提分" width="118" prop="potentialGain" sortable>
          <template #default="{ row }">
            <span :class="deltaClass(row.potentialGain)">+{{ formatPoints(row.potentialGain) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="缺口数" width="96" prop="gaps" sortable :sort-method="gapSort">
          <template #default="{ row }">
            <span class="gap-count" :class="{ zero: !row.gaps.length }">{{ row.gaps.length }}</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="156" fixed="right">
          <template #default="{ row }">
            <div class="row-actions">
              <el-button link type="primary" size="small" @click.stop="onRowClick(row)">看详解</el-button>
              <el-button link type="primary" size="small" @click.stop="openPlan([row.id])">生成计划</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </section>

    <!-- ⑤ 优化历史（保留既有入口） -->
    <section class="history-block">
      <el-collapse v-model="historyActive" @change="onHistoryChange">
        <el-collapse-item name="history">
          <template #title>
            <span class="collapse-title">
              <History :size="14" />
              优化历史（最近的 AI 改写与写入结果）
            </span>
          </template>
          <div v-loading="historyLoading">
            <el-table :data="historyRows" size="small" empty-text="暂无优化记录" class="history-table">
              <el-table-column label="时间" width="170">
                <template #default="{ row }">{{ formatTime(row.createdAt) }}</template>
              </el-table-column>
              <el-table-column label="SKU" width="130" prop="sku" />
              <el-table-column label="商品" min-width="220" prop="title" />
              <el-table-column label="评分" width="190">
                <template #default="{ row }">
                  <span class="history-rating" :data-sync-state="historySyncState(row)">
                    <template v-if="historySyncState(row) === 'unchanged'">
                      {{ historyScoreBefore(row) }} <em class="history-sync unchanged">官方未变化</em>
                    </template>
                    <template v-else-if="historySyncState(row) === 'pending' || historySyncState(row) === 'failed'">
                      {{ historyScoreBefore(row) }} → 预计 {{ formatPoints(row.scoreExpected) }}
                      <em v-if="historySyncState(row) === 'failed'" class="history-sync failed" :title="row.scoreSyncError || '官方评分同步失败'">同步失败</em>
                      <em v-else class="history-sync pending">待同步</em>
                    </template>
                    <template v-else-if="historySyncState(row) === 'synced'">
                      {{ historyScoreBefore(row) }} → {{ historyScoreAfter(row) }}
                      <em class="history-sync synced">已同步</em>
                    </template>
                    <template v-else>
                      {{ row.ratingBefore ?? '—' }} → {{ row.ratingAfter ?? '—' }}
                    </template>
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="状态" width="150">
                <template #default="{ row }">
                  <span :data-history-status="historyPending(row) ? 'pending_review' : row.status">{{ historyStatusLabel(row) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="说明" min-width="260">
                <template #default="{ row }">
                  <div>{{ row.resultNote || '—' }}</div>
                  <button
                    v-if="historyDraftId(row) != null"
                    type="button"
                    class="history-draft-btn"
                    data-action="open-draft"
                    @click.stop="openHistoryDraft(row)"
                  >{{ historyPending(row) ? '查看并确认富内容草稿' : '查看富内容草稿' }}</button>
                  <small v-else-if="historyPending(row)" class="history-draft-missing">
                    草稿待确认，但后端暂未返回 draftId；请刷新历史。
                  </small>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </el-collapse-item>
      </el-collapse>
    </section>

    <ScorePlanDrawer
      v-model="planVisible"
      :ids="planIds"
      :items="planTargets"
      @rechecked="onRechecked"
    />

    <BatchOptimizeDialog
      v-if="dialogSession"
      v-show="optimizeVisible"
      :key="dialogSession.key"
      :ids="dialogSession.ids"
      :items="dialogSession.items"
      :retry="dialogSession.retry"
      :task-id="dialogSession.taskId"
      :source="dialogSession.source"
      @close="closeOptimize"
      @finished="onOptimizeDialogFinished"
      @refreshed="loadHistory"
      @draft-confirmed="onHistoryDraftConfirmed"
    />
    <RichContentDraftDialog
      v-if="draftDialogId != null"
      :draft-id="draftDialogId"
      @close="draftDialogId = null"
      @confirmed="onHistoryDraftConfirmed"
    />
  </div>
</template>

<style scoped>
.optimizer-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: 18px 20px 32px;
  color: var(--text-primary);
}
.page-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; flex-wrap: wrap; }
.head-text h1 { margin: 0 0 4px; font-size: 20px; font-weight: 650; display: flex; align-items: center; gap: 8px; }
.new-badge { font-size: 10px; font-weight: 700; color: #fff; background: #f23d3d; border-radius: 6px; padding: 1px 6px; line-height: 1.4; }
.head-text p { margin: 0; font-size: 12px; color: var(--text-tertiary); line-height: 1.6; }
.head-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.page-alert { margin: 0; }
.incoming-note { margin: 0; padding: 8px 12px; border: 1px solid var(--border-color); border-radius: 10px; background: var(--bg-secondary); font-size: 12px; color: var(--text-secondary); }
.auto-preview, .task-panel { padding: 12px 14px; border: 1px solid var(--border-color); border-radius: 12px; background: var(--bg-card); display: flex; flex-direction: column; gap: 8px; }
.preview-list { list-style: none; margin: 0; padding: 0; max-height: 220px; overflow: auto; border: 1px solid var(--border-color); border-radius: 8px; }
.preview-list li { display: flex; gap: 10px; align-items: center; padding: 6px 10px; border-top: 1px solid var(--border-color-light); font-size: 12px; }
.preview-list li:first-child { border-top: 0; }
.preview-offer { flex: none; min-width: 90px; color: var(--el-color-primary); }
.preview-title { flex: 1; min-width: 120px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.preview-actions { flex: 2; color: var(--text-secondary); }
.preview-gain { flex: none; color: #67c23a; font-weight: 600; }
.preview-empty { color: var(--text-tertiary); justify-content: center; }
.preview-foot { display: flex; align-items: center; justify-content: flex-end; gap: 8px; flex-wrap: wrap; }
.preview-run-hint { margin-right: auto; font-size: 12px; color: var(--text-tertiary); }
.preview-note { margin: 0; font-size: 12px; color: var(--text-secondary); }
.preview-error { margin: 0; font-size: 12px; color: #c42b2b; }
.task-row { display: flex; align-items: center; gap: 10px; font-size: 12px; padding: 4px 0; border-top: 1px solid var(--border-color-light); }
.task-row:first-of-type { border-top: 0; }
.task-id { color: var(--text-tertiary); font-family: ui-monospace, monospace; }
.task-status { font-weight: 600; color: var(--text-secondary); }
.task-error { flex: 1; color: #c42b2b; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.task-empty { font-size: 12px; color: var(--text-tertiary); }

/* 总分卡 */
.hero {
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: 18px 20px;
  border: 1px solid var(--border-color);
  border-radius: 14px;
  background: var(--bg-card);
  box-shadow: var(--shadow-sm);
}
.hero-top { display: flex; align-items: center; justify-content: space-between; gap: 20px; flex-wrap: wrap; }
.hero-score-block { display: flex; flex-direction: column; gap: 8px; min-width: 260px; flex: 1; }
.hero-score { font-size: 52px; font-weight: 700; line-height: 1; font-variant-numeric: tabular-nums; display: flex; align-items: baseline; gap: 4px; }
.hero-total { font-size: 16px; font-weight: 500; color: var(--text-tertiary); }
.hero-badges { display: flex; align-items: center; gap: 10px; }
.grade-tag { border: none; font-weight: 600; }
.hero-gain { font-size: 13px; font-weight: 600; color: #67c23a; }
.hero-title { margin: 2px 0 0; font-size: 14px; font-weight: 600; line-height: 1.4; }
.hero-sub { margin: 0; font-size: 12px; color: var(--text-tertiary); }
.hero-ring { display: flex; align-items: center; justify-content: center; }
.ring-inner { display: flex; flex-direction: column; align-items: center; gap: 2px; }
.ring-inner b { font-size: 26px; font-weight: 700; color: var(--text-primary); font-variant-numeric: tabular-nums; }
.ring-inner span { font-size: 11px; color: var(--text-tertiary); }
.hero-sync-btn { align-self: flex-start; margin-top: 2px; }
.ring-pending {
  width: 132px;
  height: 132px;
  border-radius: 50%;
  border: 2px dashed var(--border-color);
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  text-align: center;
  padding: 0 14px;
  box-sizing: border-box;
}
.ring-pending b { font-size: 15px; font-weight: 600; color: var(--text-secondary); }
.ring-pending span { font-size: 11px; line-height: 1.4; color: var(--text-tertiary); }
.hero-modules { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 14px; }
.hero-module { display: flex; flex-direction: column; gap: 6px; }
.hm-head { display: flex; align-items: baseline; justify-content: space-between; font-size: 12px; color: var(--text-secondary); }
.hm-name { font-weight: 600; color: var(--text-primary); }
.hm-score { font-variant-numeric: tabular-nums; }
.hm-score i { color: var(--text-tertiary); font-style: normal; }

/* 概览 */
.summary-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
.stat-card {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 14px 16px;
  border: 1px solid var(--border-color);
  border-radius: 12px;
  background: var(--bg-card);
  box-shadow: var(--shadow-sm);
}
.stat-label { font-size: 12px; color: var(--text-tertiary); }
.stat-value { font-size: 24px; font-weight: 700; line-height: 1.1; font-variant-numeric: tabular-nums; }
.stat-value.gain { color: #67c23a; }
.stat-sub { font-size: 11px; color: var(--text-tertiary); }
.dist { display: flex; gap: 12px; font-size: 13px; color: var(--text-secondary); }
.dist-item { display: inline-flex; align-items: center; gap: 4px; }
.dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
.dot-low { background: #f56c6c; }
.dot-basic { background: #e6a23c; }
.dot-high { background: #67c23a; }

/* 模块与缺口 */
.module-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
.focus-gaps, .table-block, .history-block {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 16px;
  border: 1px solid var(--border-color);
  border-radius: 12px;
  background: var(--bg-card);
  box-shadow: var(--shadow-sm);
}
.block-head { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; }
.block-head h3 { margin: 0; font-size: 15px; font-weight: 650; }
.block-sub { font-size: 12px; color: var(--text-tertiary); }

/* 批量表 */
.table-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.toolbar-left { display: flex; align-items: center; gap: 8px; }
.toolbar-right { display: flex; align-items: center; gap: 8px; }
.toolbar-count, .toolbar-selected { font-size: 12px; color: var(--text-tertiary); }
.toolbar-selected { color: var(--el-color-primary); font-weight: 600; }
.score-table :deep(.el-table__inner-wrapper::before) { display: none; }
.score-table :deep(.is-focus) { background: rgba(64, 158, 255, 0.06); }
.product-cell { display: flex; align-items: center; gap: 10px; min-width: 0; }
.product-image { width: 40px; height: 40px; border-radius: 8px; object-fit: cover; background: var(--bg-hover); flex: none; }
.product-text { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.product-title { font-size: 13px; color: var(--text-primary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.product-sub { font-size: 11px; color: var(--text-tertiary); }
.cell-score { display: flex; align-items: center; gap: 6px; }
.cell-score b { font-size: 16px; font-variant-numeric: tabular-nums; }
.unrated { font-size: 12px; color: var(--text-tertiary); }
.estimated { font-size: 11px; color: #b36b00; }
.muted { color: var(--text-tertiary); font-size: 12px; }
.mini-bars { display: flex; flex-direction: column; gap: 4px; }
.mini { display: flex; align-items: center; gap: 6px; font-size: 11px; color: var(--text-tertiary); }
.mini-name { width: 62px; flex: none; }
.mini-track { position: relative; flex: 1; height: 6px; border-radius: 3px; background: var(--bg-secondary); overflow: hidden; }
.mini-track i { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 3px; }
.mini-value { width: 58px; text-align: right; font-variant-numeric: tabular-nums; flex: none; }
.gap-count { font-size: 13px; font-weight: 600; font-variant-numeric: tabular-nums; }
.gap-count.zero { color: var(--text-tertiary); font-weight: 400; }
.row-actions { display: flex; align-items: center; gap: 4px; }

/* 历史 */
.collapse-title { display: inline-flex; align-items: center; gap: 6px; font-size: 14px; font-weight: 600; }
.history-table :deep(.el-table__inner-wrapper::before) { display: none; }
.history-rating { font-variant-numeric: tabular-nums; color: var(--text-secondary); }
.history-sync { font-style: normal; font-size: 11px; font-weight: 600; color: #8a5308; margin-left: 3px; }
.history-sync.unchanged, .history-sync.synced { color: #257b46; }
.history-sync.failed { color: #a82b2b; }
.history-draft-btn { margin-top: 4px; border: 1px solid #b9d0ff; border-radius: 6px; background: #f2f7ff; color: #1c56d6; padding: 2px 8px; font-size: 11px; font-weight: 650; cursor: pointer; }
.history-draft-missing { display: block; margin-top: 4px; color: #a56810; font-size: 11px; }

@media (max-width: 1280px) {
  .summary-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .module-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .hero-modules { grid-template-columns: 1fr; }
}
@media (max-width: 820px) {
  .summary-grid, .module-grid { grid-template-columns: 1fr; }
}
</style>
