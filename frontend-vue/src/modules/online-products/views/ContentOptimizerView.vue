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
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { History, RefreshCw, Sparkles, Wand2 } from 'lucide-vue-next'

import { http } from '@/shared/api/http'
import { toast } from '@/shared/toast'

import GapActionList from '../components/GapActionList.vue'
import BatchOptimizeDialog from '../components/BatchOptimizeDialog.vue'
import ScoreModuleCard from '../components/ScoreModuleCard.vue'
import ScorePlanDrawer from '../components/ScorePlanDrawer.vue'
import { fetchScore, fetchScores, recheckScores, syncContentScores } from '../api/contentOptimizer'
import {
  autoOptimize,
} from '../api/contentOptimizer'
import {
  chunkIds,
  parseIdsParam,
  readSelectionHandoff,
  useScoreOptimizeFlow,
  writeActiveTask,
} from '../composables/useScoreOptimizeFlow'
import type {
  ImproveAttribute,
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
  createdAt?: string
}

const STATUS_LABELS: Record<string, string> = {
  done: '已完成',
  partial: '部分完成',
  pending_submission: '待平台确认',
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
const autoDone = ref(0)
const autoGroupId = ref('')
const autoTotal = ref(0)
const focusId = ref<number | null>(null)
const planVisible = ref(false)
const planIds = ref<number[]>([])
const optimizeVisible = ref(false)
const historyActive = ref<string[]>([])
const historyLoading = ref(false)
const historyRows = ref<HistoryRow[]>([])
const route = useRoute()
const incomingIds = ref<number[]>([])
const flow = useScoreOptimizeFlow()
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

function normalizeSummary(raw: ScoreSummary, list: ScoreRow[]): ScoreSummary {
  if (!raw) return recomputeSummary(list)
  return {
    count: num(raw.count, list.length),
    avgScore: Math.round(num(raw.avgScore) * 10) / 10,
    gradeDist: {
      low: num(raw.gradeDist?.low),
      basic: num(raw.gradeDist?.basic),
      high: num(raw.gradeDist?.high),
    },
    totalGain: Math.round(num(raw.totalGain) * 10) / 10,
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
  try {
    // 分批评分（≤200/批）：全量 688 条时分页循环在 loadAll 完成，这里只负责 ids 分批拉评分。
    const chunks = chunkIds(ids)
    const merged: ScoreRow[] = []
    let lastSummary: ScoreSummary | null = null
    for (const chunk of chunks) {
      const result = await fetchScores({ ids: chunk, refresh })
      merged.push(...(result.items ?? []).map(normalizeItem))
      if (result.summary) lastSummary = result.summary
    }
    rows.value = merged
    summary.value = normalizeSummary(lastSummary as ScoreSummary, rows.value)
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

/**
 * 跳转带入初始化（v2 M2）：解析 ?ids=（≤100 走 query）或 sessionStorage handoff（>100）。
 * 任一来源命中 → 设置 selection → 仅对 ids 执行 runScore，不 loadAll 全量；
 * 无效/已删 id toast 并剔除；query 保留，handoff 消费后清除。
 */
async function initFromRoute(): Promise<boolean> {
  const parsed = parseIdsParam(route.query.ids)
  const handoff = parsed.ids.length ? null : readSelectionHandoff(true)
  const requested = parsed.ids.length ? parsed.ids : handoff?.ids ?? []
  incomingIds.value = requested
  if (parsed.invalidCount) {
    toast(`已剔除 ${parsed.invalidCount} 个无效商品 id`, 'warning')
  }
  if (!requested.length) return false
  const ok = await runScore(requested, false)
  if (!ok) return true
  const found = new Set(rows.value.map((row) => row.id))
  const missing = requested.filter((id) => !found.has(id))
  if (missing.length) {
    incomingIds.value = requested.filter((id) => found.has(id))
    toast(`已剔除 ${missing.length} 个不存在的商品`, 'warning')
  }
  selection.value = incomingIds.value.length ? [...incomingIds.value] : currentIds()
  if (incomingIds.value.length && topRow.value) focusId.value = topRow.value.id
  return true
}

async function refreshPartial(ids: number[]) {  if (!ids.length) return
  try {
    const result = await fetchScores({ ids })
    const next = new Map((result.items ?? []).map((item) => [item.id, normalizeItem(item)]))
    rows.value = rows.value.map((row) => next.get(row.id) ?? row)
    summary.value = recomputeSummary(rows.value)
  } catch (e) {
    toast('复评后刷新失败：' + (e as Error).message, 'error')
  }
}

/* ── 评分优化（自动按缺口）：走 auto-optimize 兼容别名启动，进度统一走 useScoreOptimizeFlow ── */
async function runAutoOptimize() {
  if (autoRunning.value) return
  const ids = selection.value.length ? selection.value : viewRows.value.map((row) => row.id)
  if (!ids.length) {
    toast('请先勾选商品', 'info')
    return
  }
  autoRunning.value = true
  autoDone.value = 0
  autoTotal.value = ids.length
  try {
    // >200 分批串行建组（v2 M7）：逐批 auto-optimize，收集 groupId 后统一轮询。
    const chunks = chunkIds(ids)
    const groupIds: string[] = []
    let total = 0
    let expectedGain = 0
    for (const chunk of chunks) {
      const res = await autoOptimize({ ids: chunk })
      if (!res.started) {
        toast(res.reason || '没有可自动执行的缺口', 'warning')
        continue
      }
      if (res.groupId) groupIds.push(res.groupId)
      total += num(res.total)
      expectedGain += num(res.expectedGain)
    }
    if (!groupIds.length) {
      toast('没有可自动执行的缺口', 'warning')
      return
    }
    autoGroupId.value = groupIds[0]
    autoTotal.value = total || ids.length
    toast(`已启动评分优化：${autoTotal.value} 个商品，预计提分 +${expectedGain.toFixed(1)}`, 'success')
    // 统一轮询：写入活跃任务键（与弹窗/抽屉同一进度源），再交给 flow 轮询
    writeActiveTask({ groupIds, total: autoTotal.value, startedAt: new Date().toISOString() })
    flow.activeGroupIds.value = groupIds
    flow.started.value = true
    // 用单个 group 轮询进度计数（flow.pollOnce 已支持多组）
    await flow.pollOnce()
    // 等待终态：轮询到全部结束或超时兜底（flow 内部已有续接/退避，这里等其终态）
    const deadline = Date.now() + 30 * 60 * 1000
    while (flow.isRunning.value && Date.now() < deadline) {
      autoDone.value = flow.doneCount.value
      autoTotal.value = flow.aggregateTotal.value || autoTotal.value
      await new Promise((resolve) => setTimeout(resolve, 1500))
      await flow.pollOnce()
    }
    await recheckScores(ids).catch(() => undefined)
    await refreshPartial(ids)
    toast('已提交 Ozon，评分已复测', 'success')
  } catch (e) {
    toast('评分优化失败：' + (e as Error).message, 'error')
  } finally {
    autoRunning.value = false
    autoGroupId.value = ''
  }
}

/* ── 未评级：同步官方评分（recheck + 单商品重取） ───────────────── */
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
    const result = await syncContentScores()
    toast(
      `官方内容评分已同步：更新 ${result.updated} 个，仍无评级 ${result.unrated} 个，失败 ${result.failed} 个`,
      result.failed ? 'warning' : 'success',
    )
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

/** 在本页打开统一评分优化弹窗（已选集合）；未选时提示。 */
function openOptimizeDialog() {
  if (!selection.value.length) {
    toast('请先勾选商品', 'info')
    return
  }
  optimizeVisible.value = true
}

const optimizeItems = computed(() =>
  rows.value
    .filter((row) => selection.value.includes(row.id))
    .map((row) => ({ id: row.id, sku: row.sku, title: row.title, image: row.image, offerId: row.offerId })),
)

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
        <h1>评分优化<span class="new-badge" aria-label="新">New</span></h1>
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
          评分优化（自动按缺口）{{ selection.length ? `（${selection.length}）` : '' }}
        </el-button>
        <el-button
          :disabled="!selection.length"
          title="请先勾选商品"
          @click="openOptimizeDialog"
        >
          评分优化（自选能力）
        </el-button>
      </div>
    </header>
    <p v-if="incomingIds.length" class="incoming-note" role="status">
      已从在线商品页带入 {{ incomingIds.length }} 个商品，可在表格内勾选调整后开始优化。
    </p>

    <el-alert
      v-if="autoRunning"
      type="success"
      :closable="false"
      show-icon
      class="page-alert"
      :title="`正在生成并提交 Ozon：${autoDone}/${autoTotal}`"
    />

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon class="page-alert" />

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
          <span v-if="selectedCount" class="toolbar-selected">已选 {{ selectedCount }}</span>
          <el-button size="small" :disabled="!selection.length" title="请先勾选商品" @click="openOptimizeDialog">
            评分优化
          </el-button>
          <el-button size="small" type="primary" :disabled="!viewRows.length" @click="openPlan()">
            生成优化计划
          </el-button>
        </div>
      </div>

      <el-table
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
              <el-table-column label="评分" width="130">
                <template #default="{ row }">
                  <span class="history-rating">
                    {{ row.ratingBefore ?? '—' }} → {{ row.ratingAfter ?? '—' }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="状态" width="112">
                <template #default="{ row }">{{ STATUS_LABELS[row.status] || row.status }}</template>
              </el-table-column>
              <el-table-column label="说明" min-width="220">
                <template #default="{ row }">{{ row.resultNote || '—' }}</template>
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
      v-if="optimizeVisible"
      :ids="selection"
      :items="optimizeItems"
      @close="optimizeVisible = false"
      @finished="refreshPartial(selection)"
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

@media (max-width: 1280px) {
  .summary-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .module-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .hero-modules { grid-template-columns: 1fr; }
}
@media (max-width: 820px) {
  .summary-grid, .module-grid { grid-template-columns: 1fr; }
}
</style>
