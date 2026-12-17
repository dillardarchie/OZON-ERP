<script setup lang="ts">
/**
 * 在线商品页（纯 Vue 版，替代原 legacy online-products.js 挂载）。
 *
 * 功能对齐老版：状态 Tab 筛选、关键词/分组/店铺筛选、内容评分、批量编辑/分组/删除、
 * 单项「编辑商品」（反向读取 Ozon 完整信息后进共享编辑器）/「价格库存」快速改价改库存并推送、
 * 「同步」单条回读、导出 CSV、查看详情、删除。
 * WS1 UI 重构（v2 M1–M10）：藏常空 4 列+列宽压缩至 ≤1290px 一屏、价格默认 2 行+展开、
 * 库存仓库固定顺序、三表头排序（契约 sortBy/sortDir）、评分三档图例、页签计数兼容
 * count-by-filter/旧 stats、恒 0 页签折叠、工具栏精简、行操作分级、1024 窄屏降级。
 * 价格统一人民币；库存/价格变更推送 Ozon。
 */
import { computed, nextTick, onActivated, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import {
  Download, Loader2, MoreHorizontal, Pencil, Search, Trash2, Wand2,
} from 'lucide-vue-next'
import { http } from '@/shared/api/http'
import { toast } from '@/shared/toast'
import AttributeEditDialog from '../components/AttributeEditDialog.vue'
import BatchOptimizeDialog from '../components/BatchOptimizeDialog.vue'
import MaterialsAutofillDialog from '../components/MaterialsAutofillDialog.vue'
import ContentRatingDialog from '../components/ContentRatingDialog.vue'
import PriceDetailDialog from '../components/PriceDetailDialog.vue'
import PromotionDetailDialog from '../components/PromotionDetailDialog.vue'
import ProductOptimizationStatus, { type ListingOptimizationStatus } from '../components/ProductOptimizationStatus.vue'
import ProductStatusCell from '../components/ProductStatusCell.vue'
import { writeSelectionHandoff } from '../composables/useScoreOptimizeFlow'
import {
  buildScopeSnapshot,
  getTask,
  isActiveTaskStatus,
  listTasks,
  loadTaskRegistry,
  removeTask,
} from '../composables/scoreTaskStore'
import type {
  ExitPromotionResponse,
  IssueItem,
  OnlinePriceDetail,
  OptimizeScopeItem,
  StatusDetail,
  StoreOption,
  StoreOptionsResponse,
  SyncStatusResponse,
} from '../types'
import { fetchScoreSyncStatus } from '../api/contentOptimizer'
import { formatSyncClock, parseSyncTime, scoreSyncStateOf } from '../utils/scoreFormat'
import { issueSummary, statusLabel } from '../utils/statusIssues'
import {
  createSyncJob,
  getLatestSyncJob,
  getSyncJob,
  isActiveSyncJob,
  resumeSyncJob,
  syncJobSummary,
  SYNC_JOB_POLL_MS,
  type SyncJob,
  type SyncJobKind,
} from '../api/syncJobs'

interface WarehouseItem {
  warehouseId: string
  name: string
  mode?: string
  stock: number
  status?: string
}

interface OnlineItem {
  id: number
  ozonOfferId?: string
  sku: string
  title: string
  image: string
  group: string
  rating: string
  contentScore: number | null
  optimizationStatus?: ListingOptimizationStatus
  contentGroups?: { groups?: unknown[]; rating?: number; syncedAt?: string } | null
  priceDetail?: OnlinePriceDetail | null
  status: string
  price: number
  originalPrice: number
  sales: number
  stock: number
  stocks?: WarehouseItem[] | null
  category: string
  store: string
  storeId?: string | number
  publisher: string
  time: string
  note: string
  sourceId: string
  productId: string
  mergeNo: string
  skuId: string
  ozonSkuId: string
  platformSku: string
  sourceLink: string
  sourceName: string
  ozonStatus: string
  ozonProductId?: string
  statusLabel?: string
  statusCheckedAt?: string | null
  statusDetail?: StatusDetail | null
  issues?: IssueItem[]
  issueLevel?: string
  issueCount?: number
  statusSyncError?: string
  statusStale?: boolean
  staleReason?: string
}

const STATUS_TABS = [
  { value: '', label: '全部' },
  { value: 'onsale', label: '在售中' },
  { value: 'reviewing', label: '审核中' },
  { value: 'error', label: '错误' },
  { value: 'needs_fix', label: '待修改' },
  { value: 'offline', label: '已下架' },
  { value: 'archived', label: '已归档' },
  { value: 'not_updated', label: '未更新' },
]
const GROUP_OPTIONS = ['3C数码', '家居家纺', '穿戴设备', '美妆工具', '运动户外', '未分组']

const rows = ref<OnlineItem[]>([])
const stats = ref<Record<string, number>>({})
const total = ref(0)
const page = ref(1)
const pageSize = ref(50)
const pageCount = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))
const loading = ref(false)
const busy = ref(false)
const syncingStatus = ref(false)
const exporting = ref(false)
const error = ref('')
const selected = ref<Set<number>>(new Set())
const attributeEditIds = ref<number[] | null>(null)
const activeStatus = ref('')
const filters = reactive({ keyword: '', group: '', storeId: '' })
const groups = ref<string[]>([])
const stores = ref<StoreOption[]>([])
const storeOptionsMeta = reactive({ totalStores: 0, syncableStores: 0, unboundProductCount: 0 })
let storeOptionsRequestId = 0
let requestId = 0

/** 页签计数（v2 M8 契约）：优先 WS3 的 count-by-filter 口径；未就绪时兼容旧 /stats（全量分组）；
 *  「全部」在无其他筛选时取全量总数，有筛选时取当前 total，避免搜索无结果时页签与列表矛盾。 */
const filteredCounts = ref<{ stats: Record<string, number>; total: number; filteredTotal?: number } | null>(null)
const tabCounts = computed<Record<string, number>>(() => {
  if (filteredCounts.value) {
    const f = filteredCounts.value
    return { ...f.stats, '': f.filteredTotal ?? f.total }
  }
  const hasFilter = !!(filters.keyword || filters.group || filters.storeId || activeStatus.value)
  return { ...stats.value, '': hasFilter ? total.value : (statsTotal.value || total.value) }
})
const statsTotal = ref(0)
/** 恒 0 页签默认隐藏，收进「更多状态」菜单（v2 M10 P1）。 */
const ZERO_TAB_VALUES = ['reviewing', 'error', 'needs_fix', 'offline', 'archived', 'not_updated']
function isZeroTab(tabValue: string) {
  return ZERO_TAB_VALUES.includes(tabValue) && (tabCounts.value[tabValue] ?? 0) === 0
}
const visibleTabs = computed(() => STATUS_TABS.filter(t => !isZeroTab(t.value)))
const hiddenZeroTabs = computed(() => STATUS_TABS.filter(t => isZeroTab(t.value)))

/** 列设置：常空列默认隐藏（v2 M1，藏 4 列=324px），勾选显示后恢复显示，localStorage 持久化。 */
const COLUMN_DEFS = [
  { key: 'select', label: '勾选', width: 36 },
  { key: 'product', label: '产品信息', width: 220 },
  { key: 'group', label: '分组', width: 84, defaultHidden: true },
  { key: 'score', label: '内容评分', width: 86 },
  { key: 'optimization', label: '优化状态', width: 96 },
  { key: 'status', label: '产品状态', width: 118 },
  { key: 'price', label: '价格', width: 112 },
  { key: 'sales', label: '销量', width: 64, defaultHidden: true },
  { key: 'stock', label: '库存', width: 142 },
  { key: 'category', label: '类目', width: 96 },
  { key: 'store', label: '所属店铺', width: 88 },
  { key: 'publisher', label: '发布人员', width: 80, defaultHidden: true },
  { key: 'time', label: '时间', width: 118 },
  { key: 'note', label: '备注', width: 96, defaultHidden: true },
  { key: 'actions', label: '操作', width: 168 },
] as const
const visibleColumns = reactive<Record<string, boolean>>(
  Object.fromEntries(COLUMN_DEFS.map(c => [c.key, !(c as { defaultHidden?: boolean }).defaultHidden])),
)
const visibleColDefs = computed(() => COLUMN_DEFS.filter(c => visibleColumns[c.key]))
const tableMinWidth = computed(() => visibleColDefs.value.reduce((sum, c) => sum + c.width, 0))
const showColumnSettings = ref(false)
const batchMenuOpen = ref(false)
const moreStatusOpen = ref(false)
function toggleColumn(key: string) {
  visibleColumns[key] = !visibleColumns[key]
  try { localStorage.setItem('geekozon.online-products.visibleColumns', JSON.stringify({ ...visibleColumns })) } catch {}
}

function money(value: number | null | undefined) {
  return value == null ? '-' : Number(value).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}
/** 评分三档颜色（v2 M4 冻结，等于现有线上阈值）：≥80 绿 / 50–79 蓝 / <50 红。 */
function scoreColor(score: number) { return score >= 80 ? '#16803c' : score >= 50 ? '#1a73e8' : '#c73535' }
function scoreLevel(score: number) { return score >= 80 ? '优' : score >= 50 ? '良' : '差' }
function scoreText(value?: number | null) { return value == null ? '—' : Number(value).toFixed(Number(value) % 1 ? 1 : 0) }
function rowSyncState(row: OnlineItem) {
  return scoreSyncStateOf(row.optimizationStatus)
}
/** 官方还没回读时（pending/failed），列表先展示预计分并明确标注；落定后不再显示预计。 */
function projectedScore(row: OnlineItem): number | null {
  const status = row.optimizationStatus
  const state = rowSyncState(row)
  if (!status || state === 'synced' || state === 'unchanged' || status.scoreSynced) return null
  if (status.scoreExpected == null) return null
  return status.scoreExpected
}
/** 环上优先显示预计分（与 BCS 一致），官方回读后自然切回官方分。 */
function ringScore(row: OnlineItem): number | null {
  return projectedScore(row) ?? row.contentScore
}
function ringExpectTitle(row: OnlineItem): string {
  const status = row.optimizationStatus
  const last = formatSyncClock(status?.scoreSyncLastAt)
  if (rowSyncState(row) === 'failed') {
    return `官方评分同步失败${status?.scoreSyncError ? '：' + status.scoreSyncError : ''}；点击刷新可重试，预计 ${scoreText(projectedScore(row))} 保留`
  }
  return `Ozon 当前 ${scoreText(row.contentScore)}，ERP 预计优化后 ${scoreText(projectedScore(row))}${last ? `；上次查询 ${last}` : ''}；约 5 分钟同步官方内容评级，可点击刷新提前查询`
}

/* ── 预计分自动同步：轻量状态轮询（只改状态/官方分，不整页重载、不重置勾选/筛选/滚动） ── */
const SYNC_POLL_INTERVAL_MS = 30_000
let syncPollTimer: ReturnType<typeof setTimeout> | undefined
let syncPolling = false

function needsSyncPolling(row: OnlineItem): boolean {
  const state = rowSyncState(row)
  return state === 'pending' || state === 'failed'
}
function clearSyncPollTimer() {
  if (syncPollTimer !== undefined) {
    clearTimeout(syncPollTimer)
    syncPollTimer = undefined
  }
}
function scheduleSyncPoll(delayMs?: number) {
  clearSyncPollTimer()
  if (typeof document !== 'undefined' && document.hidden) return
  const targets = rows.value.filter(needsSyncPolling)
  if (!targets.length) return
  let delay = delayMs ?? SYNC_POLL_INTERVAL_MS
  if (delayMs == null) {
    const dueTimes = targets
      .map(row => parseSyncTime(row.optimizationStatus?.scoreSyncDueAt))
      .filter((value): value is number => value != null)
    if (dueTimes.length) {
      const untilDue = Math.min(...dueTimes) - Date.now() + 1000
      if (untilDue > 0 && untilDue < delay) delay = Math.max(1000, untilDue)
    }
  }
  syncPollTimer = setTimeout(() => {
    syncPollTimer = undefined
    void pollScoreSyncStatus()
  }, Math.max(1000, delay))
}
async function refreshRowContentCache(id: number) {
  try {
    const res = await http.get<{ rating?: number; groups?: unknown[]; syncedAt?: string }>(
      `/api/online-products/${id}/content-rating`,
    )
    const row = rows.value.find(item => item.id === id)
    if (!row) return
    if (typeof res.data?.rating === 'number') row.contentScore = res.data.rating
    if (res.data?.groups?.length) row.contentGroups = res.data as OnlineItem['contentGroups']
  } catch { /* cached read failure must not break status polling */ }
}
async function pollScoreSyncStatus() {
  if (syncPolling) return
  if (typeof document !== 'undefined' && document.hidden) {
    clearSyncPollTimer()
    return
  }
  const targets = rows.value.filter(needsSyncPolling)
  if (!targets.length) {
    clearSyncPollTimer()
    return
  }
  syncPolling = true
  try {
    const data = await fetchScoreSyncStatus(targets.map(row => row.id))
    const byId = new Map((data.items ?? []).map(item => [item.id, item]))
    const cacheRefreshes: Promise<void>[] = []
    for (const row of rows.value) {
      const incoming = byId.get(row.id)
      if (!incoming) continue
      const previousState = rowSyncState(row)
      if (incoming.optimizationStatus) row.optimizationStatus = incoming.optimizationStatus as ListingOptimizationStatus
      if (incoming.contentScore !== undefined) row.contentScore = incoming.contentScore
      const nextState = rowSyncState(row)
      if ((previousState === 'pending' || previousState === 'failed')
        && (nextState === 'synced' || nextState === 'unchanged')) {
        cacheRefreshes.push(refreshRowContentCache(row.id))
      }
      if (ratingItem.value?.id === row.id) ratingItem.value = row
      if (hoverItem.value?.id === row.id) hoverItem.value = row
    }
    if (cacheRefreshes.length) await Promise.allSettled(cacheRefreshes)
  } catch { /* transient polling failure: keep list usable and retry after interval */ }
  finally {
    syncPolling = false
    scheduleSyncPoll()
  }
}
function onVisibilityChange() {
  if (document.hidden) {
    clearSyncPollTimer()
    clearSyncTimer('products')
    clearSyncTimer('ratings')
    return
  }
  if (document.visibilityState === 'visible') void loadStoreOptions()
  if (rows.value.some(needsSyncPolling)) void pollScoreSyncStatus()
  for (const kind of ['products', 'ratings'] as SyncJobKind[]) {
    const state = syncStates[kind]
    if (state.job && isActiveSyncJob(state.job) && syncTimers[kind] === null) {
      state.loading = true
      void pollSyncJob(kind, state.job.jobId)
    }
  }
}

const tableViewport = ref<HTMLDivElement | null>(null)
const productTable = ref<HTMLTableElement | null>(null)
const horizontalRail = ref<HTMLDivElement | null>(null)
const railContentWidth = ref(0)
const canScrollHorizontally = ref(false)
let tableResizeObserver: ResizeObserver | undefined

function measureHorizontalRail() {
  const viewport = tableViewport.value
  const rail = horizontalRail.value
  if (!viewport || !rail) return
  const overflow = viewport.scrollWidth - viewport.clientWidth
  canScrollHorizontally.value = overflow > 0
  // Match both scroll ranges even when the table reserves a vertical scrollbar gutter.
  railContentWidth.value = rail.clientWidth + Math.max(0, overflow)
  void nextTick(syncRailFromTable)
}
function syncRailFromTable() {
  const viewport = tableViewport.value
  const rail = horizontalRail.value
  if (viewport && rail && rail.scrollLeft !== viewport.scrollLeft) rail.scrollLeft = viewport.scrollLeft
}
function onTableScroll() {
  syncRailFromTable()
  closeRatingHover()
  closeMoreMenu()
}
function onRailScroll() {
  const viewport = tableViewport.value
  const rail = horizontalRail.value
  if (viewport && rail && viewport.scrollLeft !== rail.scrollLeft) viewport.scrollLeft = rail.scrollLeft
}
function resetTableVerticalScroll() {
  if (tableViewport.value) tableViewport.value.scrollTop = 0
}

/** 三列表头排序（v2 M8 契约）：sortBy∈{stock,content_score,listed_at}，sortDir∈{asc,desc}。
 * WS3 接口合入后透传；若后端暂未支持（422），前端回退本地排序当前页，见 sortParamRefused。 */
const sort = reactive<{ key: string; dir: 'asc' | 'desc' }>({
  key: 'updated_at', dir: 'desc',
})
const sortParamRefused = ref(false)
function inRatingRange(row: OnlineItem, value: string) {
  const s = row.contentScore
  if (value === 'unrated') return s == null
  if (s == null) return false
  const n = Number(s)
  if (value === 'low') return n < 50
  if (value === 'mid') return n >= 50 && n < 80
  if (value === 'high') return n >= 80
  return true
}
function onAdvancedRatingChange() {
  // 后端按内容评分桶（low/mid/high/unrated）做全量服务端筛选；本地 sortedRows 仍做一次兜底过滤。
  clearSelectionWithNotice('切换评分筛选')
  load()
}
const sortedRows = computed<OnlineItem[]>(() => {
  let list = rows.value
  if (advanced.rating) list = list.filter(row => inRatingRange(row, advanced.rating))
  if (!sortParamRefused.value) return list
  const dir = sort.dir === 'desc' ? -1 : 1
  return [...list].sort((a, b) => {
    if (sort.key === 'stock') return dir * (Number(a.stock || 0) - Number(b.stock || 0))
    if (sort.key === 'content_score') return dir * (Number(a.contentScore ?? -1) - Number(b.contentScore ?? -1))
    if (sort.key === 'listed_at') return dir * String(a.time || '').localeCompare(String(b.time || ''))
    return 0
  })
})
/** 可见行全选：只基于 sortedRows（当前筛选/排序后可见行），不包含隐藏行。 */
const allSelected = computed(() => sortedRows.value.length > 0 && sortedRows.value.every((row) => selected.value.has(row.id)))
const indeterminate = computed(() => {
  const hasSelected = sortedRows.value.some((row) => selected.value.has(row.id))
  return hasSelected && !allSelected.value
})
const selectedVisibleRows = computed(() => sortedRows.value.filter((row) => selected.value.has(row.id)))
const selectedStoreSummary = computed(() => {
  const counts = new Map<string, { store: string; count: number }>()
  for (const row of selectedVisibleRows.value) {
    const key = row.storeId != null && String(row.storeId).trim()
      ? `id:${row.storeId}`
      : row.store && row.store.trim() ? `name:${row.store}` : 'unknown'
    const label = row.store?.trim() || (row.storeId != null && String(row.storeId).trim() ? `店铺 ${row.storeId}` : '未知店铺')
    const found = counts.get(key)
    if (found) found.count += 1
    else counts.set(key, { store: label, count: 1 })
  }
  return [...counts.values()].map((entry) => `${entry.store} ${entry.count} 件`).join('、')
})

function sortAriaSort(key: string) {
  if (sort.key !== key) return undefined
  return sort.dir === 'asc' ? 'ascending' : 'descending'
}
function sortIndicator(key: string) {
  if (sort.key !== key) return ''
  return sort.dir === 'asc' ? '↑' : '↓'
}
function clearSelectionWithNotice(reason: string) {
  if (selected.value.size > 0) {
    toast(`${reason}，已清空本页已选 ${selected.value.size} 件商品，请重新选择`, 'info')
  }
  selected.value = new Set()
  batchMenuOpen.value = false
}
function toggleSort(key: string) {
  if (sort.key === key) sort.dir = sort.dir === 'asc' ? 'desc' : 'asc'
  else { sort.key = key; sort.dir = 'desc' }
  clearSelectionWithNotice('切换排序')
  page.value = 1
  void load()
}
/** 高级筛选（按后端实际支持字段）：rating 后端已支持（router.py:82）；其余字段未支持前不发。 */
const showAdvanced = ref(false)
const advanced = reactive({ rating: '' })
const hasAdvanced = computed(() => !!advanced.rating)
function patchSortParams(params: Record<string, string | number>) {
  if (sort.key !== 'updated_at') { params.sortBy = sort.key; params.sortDir = sort.dir }
}

async function load(preserveSelection = false, refreshCounts = true) {
  const id = ++requestId
  loading.value = true
  error.value = ''
  try {
    // 真实分页：889 条全量渲染会让 DOM 膨胀到 13 万像素高、操作列点击明显掉帧，
    // 因此按 page/pageSize 分页拉取（后端 pageSize 上限 5000）。
    const params: Record<string, string | number> = { page: page.value, pageSize: pageSize.value }
    if (activeStatus.value) params.status = activeStatus.value
    if (filters.group) params.group = filters.group
    if (filters.storeId) params.storeId = filters.storeId
    if (filters.keyword) params.keyword = filters.keyword
    if (advanced.rating) params.rating = advanced.rating
    patchSortParams(params)
    let response
    try {
      response = await http.get<{ list: OnlineItem[]; total: number }>('/api/online-products', { params })
    } catch (e: any) {
      // WS3 排序参数未合入时后端 422：剥掉排序参数重试一次，后续排序走本地当前页排序。
      if ((sort.key !== 'updated_at') && (e?.response?.status === 422 || e?.status === 422)) {
        sortParamRefused.value = true
        delete params.sortBy; delete params.sortDir
        response = await http.get<{ list: OnlineItem[]; total: number }>('/api/online-products', { params })
      } else throw e
    }
    if (id !== requestId) return
    rows.value = response.data.list
    total.value = response.data.total
    selected.value = preserveSelection ? new Set(rows.value.filter(row => selected.value.has(row.id)).map(row => row.id)) : new Set()
    scheduleSyncPoll()
    if (refreshCounts) void loadCounts()
  } catch (e) {
    if (id === requestId) { error.value = (e as Error).message; rows.value = [] }
  } finally { if (id === requestId) loading.value = false }
}
/** 页签计数：优先 WS3 count-by-filter（带当前筛选口径，含 keyword/group/store/rating，不含 status 本身）；
 * 接口未就绪（404）时兼容旧 /stats 全量分组，tabCounts 按 filters 状态拼装「全部」计数。 */
async function loadCounts() {
  const params: Record<string, string> = {}
  if (filters.group) params.group = filters.group
  if (filters.storeId) params.storeId = filters.storeId
  if (filters.keyword) params.keyword = filters.keyword
  if (advanced.rating) params.rating = advanced.rating
  try {
    const res = await http.get<{ stats: Record<string, number>; total: number; filteredTotal?: number }>(
      '/api/online-products/count-by-filter', { params },
    )
    filteredCounts.value = res.data
    statsTotal.value = res.data.total || 0
    return
  } catch { /* WS3 接口未合入时走旧 /stats */ }
  try {
    const statResponse = await http.get<{ stats: Record<string, number>; total: number }>('/api/online-products/stats')
    stats.value = statResponse.data.stats || {}
    statsTotal.value = statResponse.data.total || 0
    filteredCounts.value = null
  } catch { /* 计数失败不阻断列表 */ }
}
function goPage(target: number) {
  const max = Math.max(1, Math.ceil(total.value / pageSize.value))
  const next = Math.min(Math.max(1, target), max)
  if (next === page.value) return
  clearSelectionWithNotice('翻页')
  page.value = next
  resetTableVerticalScroll()
  void load()
}
function changePageSize(ev: Event) {
  const next = Number((ev.target as HTMLSelectElement).value) || 50
  pageSize.value = next
  apply()
}
async function loadOptions() {
  try {
    const response = await http.get<{ list: OnlineItem[] }>('/api/online-products', { params: { page: 1, pageSize: 1000 } })
    const list = response.data.list || []
    groups.value = [...new Set(list.map(item => item.group).filter(Boolean))] as string[]
  } catch { /* 忽略：筛选下拉缺失不阻断页面 */ }
}
/** 店铺选项来自店铺表聚合接口（含零商品/未授权店铺），不再从商品行反推。 */
async function loadStoreOptions() {
  const id = ++storeOptionsRequestId
  try {
    const response = await http.get<StoreOptionsResponse>('/api/online-products/store-options')
    if (id !== storeOptionsRequestId) return
    const data = response.data || ({} as Partial<StoreOptionsResponse>)
    stores.value = Array.isArray(data.list) ? data.list : []
    storeOptionsMeta.totalStores = data.totalStores ?? stores.value.length
    storeOptionsMeta.syncableStores = data.syncableStores ?? stores.value.filter(s => s.syncable).length
    storeOptionsMeta.unboundProductCount = data.unboundProductCount ?? 0
  } catch { /* 忽略：筛选下拉缺失不阻断页面 */ }
}
const unboundOption = computed(() => storeOptionsMeta.unboundProductCount > 0)
const selectedStore = computed<StoreOption | null>(() => {
  if (!filters.storeId || filters.storeId === 'unbound') return null
  return stores.value.find(s => String(s.id) === String(filters.storeId)) || null
})
function storeStatusLabel(option: StoreOption): string {
  if (!option.syncable) {
    if (option.credentialStatus === 'unauthorized') return '未授权'
    if (option.credentialStatus === 'ck_expired') return 'CK 已失效'
    if (option.credentialStatus === 'no_api_credential') return '无 API 凭证'
    return '不可同步'
  }
  return option.productCount === 0 ? '待同步' : ''
}
function storeOptionLabel(option: StoreOption): string {
  const status = storeStatusLabel(option)
  const base = `${option.alias || option.ozonStoreId}（${option.ozonStoreId}）· ${option.productCount} 件`
  return status ? `${base} · ${status}` : base
}
const selectedStoreNotice = computed(() => {
  const store = selectedStore.value
  if (!store) return ''
  if (store.credentialStatus === 'unauthorized') {
    return `店铺「${store.alias}」未授权：缺少 API Key 或店铺未激活，请到「店铺管理」补充 Client ID 与 API Key。`
  }
  if (store.credentialStatus === 'ck_expired') {
    return `店铺「${store.alias}」Cookie 授权已失效，请到「店铺管理」重新绑定或保活 CK。`
  }
  if (store.credentialStatus === 'no_api_credential') {
    return `店铺「${store.alias}」为 Cookie 授权，未配置 API 凭证，无法通过 API 同步商品。`
  }
  if (store.productCount === 0) {
    return `店铺「${store.alias}」已授权，但尚未同步商品。点击「同步该店」或顶部「同步产品」拉取商品。`
  }
  return `店铺「${store.alias}」已授权，当前本地共 ${store.productCount} 件商品。`
})
function applyStatus(value: string) { activeStatus.value = value; moreStatusOpen.value = false; apply() }
function apply() {
  clearSelectionWithNotice('筛选/分页/店铺变化')
  page.value = 1
  resetTableVerticalScroll()
  void load()
}
function reset() {
  filters.keyword = ''; filters.group = ''; filters.storeId = ''
  advanced.rating = ''
  activeStatus.value = ''
  apply()
}
function clearFilters() { reset() }
function isFiltered() {
  return !!(filters.keyword || filters.group || filters.storeId || advanced.rating || activeStatus.value)
}
function toggleAll() {
  selected.value = allSelected.value ? new Set() : new Set(sortedRows.value.map((row) => row.id))
}
function toggle(id: number) {
  const next = new Set(selected.value)
  next.has(id) ? next.delete(id) : next.add(id)
  selected.value = next
}

// ===== 单项：价格库存快速编辑（推送 Ozon）=====
const showPriceStock = ref(false)
const editorItem = ref<OnlineItem | null>(null)
const editForm = reactive({ price: 0, originalPrice: 0, stock: 0, group: '', note: '' })
function openPriceStock(item: OnlineItem) {
  editorItem.value = item
  editForm.price = Number(item.price || 0)
  editForm.originalPrice = Number(item.originalPrice || 0)
  editForm.stock = Number(item.stock || 0)
  editForm.group = item.group || '未分组'
  editForm.note = item.note || ''
  showPriceStock.value = true
}
async function savePriceStock() {
  const item = editorItem.value
  if (!item) return
  if (!Number.isFinite(editForm.price) || editForm.price < 0 || !Number.isInteger(editForm.stock) || editForm.stock < 0) {
    toast('价格和库存格式不正确', 'error'); return
  }
  busy.value = true
  try {
    const priceChanged = editForm.price !== Number(item.price || 0)
      || editForm.originalPrice !== Number(item.originalPrice || 0)
    const stockChanged = editForm.stock !== Number(item.stock || 0)
    await http.put(`/api/online-products/${item.id}`, { group: editForm.group, note: editForm.note })
    if (priceChanged) {
      await http.put(`/api/online-products/${item.id}/price`, { price: editForm.price, oldPrice: editForm.originalPrice })
    }
    if (stockChanged) {
      await http.put(`/api/online-products/${item.id}/stock`, { stock: editForm.stock })
    }
    // 仅价格/库存实际变化时才推 Ozon 并回读；只改分组/备注不再触发 Ozon 请求。
    if (priceChanged || stockChanged) {
      await http.post(`/api/online-products/${item.id}/sync`)
      toast('已保存并从 Ozon 回读确认', 'success')
    } else {
      toast('已保存本地分组与备注（未变更价格/库存，不请求 Ozon）', 'success')
    }
    showPriceStock.value = false
    await load()
  } catch (e) { toast('保存失败：' + (e as Error).message, 'error') }
  finally { busy.value = false }
}

// ===== 单项：同步 =====
async function syncOne(item: OnlineItem) {
  busy.value = true
  try {
    await http.post(`/api/online-products/${item.id}/sync`)
    toast('商品信息同步成功', 'success')
    await load()
  } catch (e) { toast('同步失败：' + (e as Error).message, 'error') }
  finally { busy.value = false }
}

// ===== 单项：编辑商品（反向读取 Ozon 完整资料后进共享编辑器）=====
// legacy 编辑器资源（lucide + store + modal + collect.js 约 1.1MB）首次注入较慢，
// 这里做一次预热缓存，后续点击直接命中已加载状态。
let legacyWarmPromise: Promise<{ loadLegacyCollect: () => Promise<void>; installLegacyApi: () => void }> | null = null

function ensureLegacyEditor() {
  if (!legacyWarmPromise) {
    legacyWarmPromise = Promise.all([
      import('@/legacy/collect/loader'),
      import('@/legacy/collect/adapter'),
    ]).then(async ([loader, adapter]) => {
      adapter.installLegacyApi()
      await loader.loadLegacyCollect()
      return { loadLegacyCollect: loader.loadLegacyCollect, installLegacyApi: adapter.installLegacyApi }
    }).catch((e) => {
      legacyWarmPromise = null
      throw e
    })
  }
  return legacyWarmPromise
}

function preloadLegacyEditor() {
  const run = () => { void ensureLegacyEditor().catch(() => {}) }
  const w = window as unknown as { requestIdleCallback?: (cb: () => void, o?: { timeout: number }) => number }
  if (typeof w.requestIdleCallback === 'function') w.requestIdleCallback(run, { timeout: 3000 })
  else setTimeout(run, 1200)
}

// 打开编辑器期间的全屏轻量遮罩：legacy 编辑器要注入约 1.1MB 资源并批量拉类目属性，
// 首次点击到面板出现约 9 秒，必须给即时反馈，否则用户会以为按钮没反应。
const editorOpening = ref<OnlineItem | null>(null)

function waitForEditorPanel(maxMs = 25000): Promise<boolean> {
  const start = Date.now()
  return new Promise((resolve) => {
    const tick = () => {
      if (document.querySelector('.modal-overlay')) { resolve(true); return }
      if (Date.now() - start > maxMs) { resolve(false); return }
      setTimeout(tick, 120)
    }
    tick()
  })
}

async function editProduct(item: OnlineItem) {
  if (editorOpening.value) return
  busy.value = true
  editorOpening.value = item
  try {
    const [editor, response] = await Promise.all([
      ensureLegacyEditor(),
      http.get(`/api/online-products/${item.id}/edit-data`),
    ])
    editor.installLegacyApi()
    const editProductFn = (window as unknown as { editProduct?: (id: string, opts: unknown) => void }).editProduct
    if (typeof editProductFn !== 'function') {
      toast('共享编辑器未就绪', 'error')
      return
    }
    if (response.data?._offlineDraft) {
      toast('Ozon 读取超时，已用本地镜像打开只读草稿；恢复网络后请重新打开再更新', 'info')
    }
    editProductFn(String(item.id), { product: response.data, editorMode: 'online', skipFetch: true })
    // 等 legacy 面板真正挂载后再撤遮罩，避免中间出现一段空白无反馈
    const mounted = await waitForEditorPanel()
    if (!mounted) toast('编辑器打开超时，请重试')
  } catch (e) {
    toast('读取失败：' + (e as Error).message, 'error')
  } finally {
    editorOpening.value = null
    busy.value = false
  }
}

// ===== 单项：查看详情 =====
const detailItem = ref<OnlineItem | null>(null)
function viewDetail(item: OnlineItem) { detailItem.value = item }
function viewDetailById(item: { id: number }) {
  const row = rows.value.find((r) => r.id === item.id)
  if (row) viewDetail(row)
}

// ===== 单项：资料自动填写（粘贴资料 → 按类目字典校验 → 直接写属性）=====
const autofillItem = ref<OnlineItem | null>(null)
function openAutofill() {
  const ids = [...selected.value]
  if (ids.length !== 1) { toast('资料自动填写一次只处理一个商品', 'info'); return }
  const target = rows.value.find((row) => String(row.id) === String(ids[0]))
  if (!target) { toast('未找到选中的商品', 'error'); return }
  autofillItem.value = target
}

// ===== 批量：编辑（分组/状态/备注）=====
// v2 M10 P0「批量编辑价格」假功能止血：统一售价下拉永不执行，此处删除该下拉与固定价格输入（模板同步删），
// applyBatch 只提交真实生效的白名单字段；未选任何生效字段时提示且不误报「已更新」。
const showBatch = ref(false)
const batchForm = reactive({ group: '', status: '', note: '' })
function openBatch() {
  batchMenuOpen.value = false
  if (!selected.value.size) { toast('请先勾选商品', 'info'); return }
  batchForm.group = ''; batchForm.status = ''; batchForm.note = ''
  showBatch.value = true
}
async function applyBatch() {
  const ids = [...selected.value]
  const updates: Record<string, unknown> = {}
  if (batchForm.group) updates.group = batchForm.group
  if (batchForm.status) updates.status = batchForm.status
  if (batchForm.note) updates.note = batchForm.note
  if (!Object.keys(updates).length) {
    toast('未选择要修改的内容（价格请单条点行内「改价」修改）', 'info')
    return
  }
  busy.value = true
  try {
    await http.post('/api/online-products/batch/update', { ids, updates })
    showBatch.value = false
    toast(`已更新 ${ids.length} 条商品`, 'success')
    await load()
  } catch (e) { toast('批量更新失败：' + (e as Error).message, 'error') }
  finally { busy.value = false }
}
async function batchDelete() {
  const ids = [...selected.value]
  if (!ids.length) { toast('请先选择商品', 'info'); return }
  if (!window.confirm(`确定删除选中的 ${ids.length} 个本地记录？仅删除本地记录，Ozon 商品不受影响，同步后会重新出现。`)) return
  busy.value = true
  try {
    await http.post('/api/online-products/batch/delete', { ids })
    toast(`已删除 ${ids.length} 个商品`, 'success')
    await load()
  } catch (e) { toast('批量删除失败：' + (e as Error).message, 'error') }
  finally { busy.value = false }
}
async function deleteOne(item: OnlineItem) {
  if (!window.confirm(`确定删除商品「${item.sku}」？不可恢复。`)) return
  try {
    await http.delete(`/api/online-products/${item.id}`)
    toast('商品已删除', 'success')
    await load()
  } catch (e) { toast('删除失败：' + (e as Error).message, 'error') }
}

// ===== 操作列：归档 / 复制 / 监控（均走后端真实接口）=====
const archivingId = ref<number | null>(null)
const duplicatingId = ref<number | null>(null)
const monitoringId = ref<number | null>(null)

/** 已归档的商品再点「归档」= 取消归档。 */
function isArchived(row: OnlineItem) {
  return String(row.status || '') === 'archived'
}

async function archiveOne(row: OnlineItem) {
  if (archivingId.value != null) return
  const archived = !isArchived(row)
  const label = archived ? '归档' : '取消归档'
  if (archived && !window.confirm(`确定把「${row.title || row.sku}」归档到 Ozon？归档后可在同一入口取消归档。`)) return
  archivingId.value = row.id
  try {
    const { data: res } = await http.post<{ message?: string }>(`/api/online-products/${row.id}/archive`, { archived })
    toast(res?.message || `已${label}`, 'success')
    await load()
  } catch (e) {
    toast(`${label}失败：` + (e as Error).message, 'error')
  } finally {
    archivingId.value = null
  }
}

async function duplicateOne(row: OnlineItem) {
  if (duplicatingId.value != null) return
  duplicatingId.value = row.id
  try {
    const { data: res } = await http.post<{ product?: { id?: string }; existed?: boolean; message?: string }>(
      `/api/online-products/${row.id}/duplicate`,
    )
    toast(res?.message || '已复制', 'success')
  } catch (e) {
    toast('复制失败：' + (e as Error).message, 'error')
  } finally {
    duplicatingId.value = null
  }
}

async function monitorOne(row: OnlineItem) {
  if (monitoringId.value != null) return
  monitoringId.value = row.id
  try {
    const { data: res } = await http.post<{ message?: string; created?: boolean }>(`/api/online-products/${row.id}/monitor`)
    toast(res?.message || '已加入监控', 'success')
  } catch (e) {
    toast('加入监控失败：' + (e as Error).message, 'error')
  } finally {
    monitoringId.value = null
  }
}

// ===== BCS 价格列口径（销售 / 划线 / 促销 / 对手 / 最低 / 有效期 / 指数）=====
function saleOf(row: OnlineItem): number {
  return Number(row.priceDetail?.salePrice ?? row.price ?? 0)
}
function oldOf(row: OnlineItem): number {
  return Number(row.priceDetail?.oldPrice ?? row.originalPrice ?? 0)
}
/** 促销上限价（marketing_seller_price）：缺失返回 null，不再回落售价冒充促销价。 */
function promoOf(row: OnlineItem): number | null {
  const promo = Number(row.priceDetail?.promoPrice ?? 0)
  return promo > 0 ? promo : null
}
function priceWithCurrency(value: number | null | undefined, row: OnlineItem): string {
  if (value == null || Number(value) <= 0) return '--'
  const cur = currencyOf(row)
  return `${money(value)}${cur ? ' ' + cur : ''}`
}
function competitorOf(row: OnlineItem): number | null {
  const value = row.priceDetail?.competitorPrice
  return value == null || Number(value) <= 0 ? null : Number(value)
}
function minOf(row: OnlineItem): number | null {
  const value = row.priceDetail?.minPrice
  return value == null || Number(value) <= 0 ? null : Number(value)
}
function minValidOf(row: OnlineItem): string {
  const detail = row.priceDetail
  if (!detail) return ''
  const hasMarketing = detail.autoActionEnabled || (Array.isArray(detail.marketingActions) && detail.marketingActions.length > 0)
  if (!hasMarketing) return ''
  const raw = String(detail.minPriceValidUntil || '').trim()
  if (!raw) return ''
  return raw.replace('T', ' ').slice(0, 16)
}
/** 可选价格：null/0 显示「--」（与 BCS 一致），区别于真实 0 价。 */
function optionalMoney(value: number | null | undefined) {
  return value == null || Number(value) <= 0 ? '--' : money(value)
}

/** 币种：取价格明细里的真实 currency_code；缺失不默认回落 CNY。 */
function currencyOf(row: OnlineItem) {
  return String(row.priceDetail?.currency || '').trim().toUpperCase()
}

/**
 * Ozon 官方价格指数颜色 → 超有利 / 有利 / 一般 / 不利。
 * 兼容 COLOR_INDEX_ 前缀与 SUPER；WITHOUT_INDEX/空表示暂无指数（不显示标签，不臆测）。
 */
function priceIndexTag(row: OnlineItem): { text: string; kind: 'super' | 'good' | 'mid' | 'bad' } | null {
  const detail = row.priceDetail as Record<string, unknown> | null | undefined
  const raw = String(detail?.priceIndexKey || detail?.priceIndexColor || '').trim().toUpperCase()
  const color = raw.startsWith('COLOR_INDEX_') ? raw.slice('COLOR_INDEX_'.length) : raw
  if (color === 'SUPER') return { text: '超有利', kind: 'super' }
  if (color === 'GREEN') return { text: '有利', kind: 'good' }
  if (color === 'YELLOW') return { text: '一般', kind: 'mid' }
  if (color === 'RED') return { text: '不利', kind: 'bad' }
  return null
}

// ===== 促销活动详情与退出 =====
const promotionItem = ref<OnlineItem | null>(null)
function promotionInfo(row: OnlineItem): { count: number; titles: string[] } {
  const actions = row.priceDetail?.marketingActions
  if (!Array.isArray(actions) || !actions.length) return { count: 0, titles: [] }
  const titles = actions
    .map((action) => String(action?.title || '').trim())
    .filter(Boolean)
  return { count: actions.length, titles }
}
function openPromotions(row: OnlineItem) {
  promotionItem.value = row
}
function onPromotionExited(resp: ExitPromotionResponse) {
  const id = promotionItem.value?.id ?? resp?.promotions?.itemId
  const row = rows.value.find((item) => String(item.id) === String(id))
  if (row) {
    let nextDetail: OnlinePriceDetail = { ...(row.priceDetail || {}) }
    if (resp?.priceDetail) nextDetail = { ...nextDetail, ...resp.priceDetail }
    if (resp?.promotions?.priceBreakdown) {
      const pb = resp.promotions.priceBreakdown
      nextDetail = {
        ...nextDetail,
        salePrice: pb.sale,
        oldPrice: pb.old ?? 0,
        promoPrice: pb.promo ?? 0,
        minPrice: pb.min ?? 0,
        minPriceValidUntil: pb.minValidUntil,
        priceIndexColor: pb.priceIndexColor,
        priceIndexKey: pb.priceIndexKey,
        priceIndexLabel: pb.priceIndexLabel,
        currency: pb.currency,
      }
    }
    if (resp?.promotions) {
      const promos = resp.promotions.promotions || []
      nextDetail = {
        ...nextDetail,
        marketingActions: promos.map((promo) => ({
          title: promo.title,
          value: promo.discountValue,
          dateFrom: promo.dateFrom,
          dateTo: promo.dateTo,
        })),
      }
    }
    row.priceDetail = nextDetail
    if (promotionItem.value?.id === row.id) promotionItem.value = row
  }
  void load(true)
}

// ===== BCS 库存列：总量 + 铅笔直改弹窗（按仓）+ 查看更多明细 =====
interface StockEditRow extends WarehouseItem { input: string }

function displayStocks(row: OnlineItem): WarehouseItem[] {
  if (row.stocks?.length) return row.stocks
  return row.stock > 0
    ? [{ warehouseId: '', name: row.store || '默认仓库', mode: 'OGL', stock: row.stock }]
    : []
}
function stockModeLabel(mode?: string): string {
  const raw = String(mode || '').trim()
  if (!raw) return ''
  const key = raw.toLowerCase()
  if (key === 'ogl' || key === 'fbs') return 'OGL'
  if (key === 'rfbs') return 'rFBS'
  if (key === 'fbp') return 'fbp'
  if (key === 'fbo') return 'FBO'
  return raw
}
/** 库存仓库顺序固定（v2 §B）：OGL 在前、同模式按字典序，行间一致，不随库存变化（与原「按量降序」不同）。 */
function modePriority(mode?: string) {
  const k = String(mode || '').trim().toLowerCase()
  if (k === 'ogl') return 0
  if (k === 'fbo') return 1
  return 2
}
function sortedStocks(row: OnlineItem): WarehouseItem[] {
  return [...displayStocks(row)].sort((a, b) => {
    const pa = modePriority(a.mode); const pb = modePriority(b.mode)
    if (pa !== pb) return pa - pb
    return String(a.name || a.warehouseId || '').localeCompare(String(b.name || b.warehouseId || ''))
  })
}
function stockPreview(row: OnlineItem): WarehouseItem[] {
  return sortedStocks(row).slice(0, 2)
}
function hasMoreStocks(row: OnlineItem): boolean {
  return displayStocks(row).length > 2
}
function stocksText(row: OnlineItem): string {
  const list = displayStocks(row)
  if (!list.length) return row.stock > 0 ? String(row.stock) : '-'
  return list.map(w => (w.name || w.warehouseId) + (w.mode ? ' - ' + stockModeLabel(w.mode) : '') + '：' + w.stock).join('；')
}

const stockEditItem = ref<OnlineItem | null>(null)
const stockEditRows = ref<StockEditRow[]>([])
const stockEditSaving = ref(false)
const detailStockItem = ref<OnlineItem | null>(null)
/** 弹窗总库存：空输入按原库存计，与 BCS 修改库存弹窗一致。 */
const stockEditTotal = computed(() =>
  stockEditRows.value.reduce((sum, w) => {
    const text = w.input.trim()
    return sum + (text === '' ? Number(w.stock || 0) : Number(text) || 0)
  }, 0),
)
/** BCS：输入框为空表示不改；只要没有真实改动，“确定”保持禁用。 */
const stockEditDirty = computed(() =>
  stockEditRows.value.some(w => {
    const text = w.input.trim()
    return text !== '' && Number(text) !== Number(w.stock || 0)
  }),
)

async function openStockEdit(row: OnlineItem) {
  stockEditItem.value = row
  stockEditRows.value = sortedStocks(row).map(w => ({ ...w, input: '' }))
  try {
    const res = await http.get<{ warehouses?: WarehouseItem[] }>('/api/online-products/' + row.id + '/warehouses')
    const list = res.data?.warehouses || []
    if (list.length) {
      stockEditRows.value = list.map(w => ({
        warehouseId: String(w.warehouseId || ''),
        name: w.name || String(w.warehouseId || ''),
        mode: w.mode || '',
        stock: Number(w.stock || 0),
        input: '',
      })).sort((a, b) => (modePriority(a.mode) - modePriority(b.mode)) || String(a.name || '').localeCompare(String(b.name || '')))
    }
  } catch {
    // 拉取仓库失败时降级用列表已同步的分仓库存，弹窗仍可编辑
  }
}

async function saveStockEdit() {
  const item = stockEditItem.value
  if (!item || stockEditSaving.value) return
  const changed: StockEditRow[] = []
  for (const w of stockEditRows.value) {
    const text = w.input.trim()
    if (text === '') continue
    if (!/^[0-9]+$/.test(text)) {
      toast('仓库「' + (w.name || w.warehouseId) + '」库存必须是非负整数', 'error')
      return
    }
    if (Number(text) !== Number(w.stock || 0)) changed.push(w)
  }
  if (!changed.length) { stockEditItem.value = null; return }
  stockEditSaving.value = true
  try {
    if (changed.some(w => !w.warehouseId)) {
      await http.put('/api/online-products/' + item.id + '/stock', { stock: Number(changed[0].input.trim()) })
    } else {
      await http.put('/api/online-products/' + item.id + '/stock', {
        stocks: changed.map(w => ({ warehouseId: w.warehouseId, stock: Number(w.input.trim()) })),
      })
    }
    await http.post('/api/online-products/' + item.id + '/sync')
    stockEditItem.value = null
    toast('库存已更新并推送 Ozon', 'success')
    await load()
  } catch (e) {
    toast('库存更新失败：' + (e as Error).message, 'error')
  } finally {
    stockEditSaving.value = false
  }
}

function openStockDetail(row: OnlineItem) {
  detailStockItem.value = row
}

/** 产品信息元信息压缩为一行并在 hover 时给全量 tooltip（v2 §B：2 行截断 + title 全文）。 */
function subIdsText(row: OnlineItem) {
  const parts = [
    row.productId ? '产品ID ' + row.productId : '',
    row.mergeNo ? '合并 ' + row.mergeNo : '',
    (row.skuId || row.sku) ? 'SKU ' + (row.skuId || row.sku) : '',
    row.platformSku ? '平台 ' + row.platformSku : '',
  ].filter(Boolean)
  return parts.join(' · ') || '-'
}

/** 价格列默认 2 行（销售/划线 + 指数摘要），点「展开」显示促销/对手/最低/有效期（v2 §B）。 */
const expandedPrice = ref<Set<number>>(new Set())
function togglePriceExpand(id: number) {
  const next = new Set(expandedPrice.value)
  if (next.has(id)) next.delete(id); else next.add(id)
  expandedPrice.value = next
}

/** 类目路径：数据已是 "L1 > L2 > L3"，展示时统一用 ">" 紧凑连接。 */
function categoryPath(value: string) {
  const text = String(value || '').trim()
  if (!text) return ''
  return text.split('>').map(part => part.trim()).filter(Boolean).join(' > ')
}

// ===== 内容评级 / 售价明细弹窗（BCS 同款）=====
const ratingItem = ref<OnlineItem | null>(null)
const priceItem = ref<OnlineItem | null>(null)
/** 圆环周长：r=18 → 2πr ≈ 113.1 */
const RING_LENGTH = 2 * Math.PI * 18
const refreshingId = ref<number | null>(null)

/** 环形单元格右侧的小刷新：强制从 Ozon 重拉该商品评级并就地回填（同时结算最新 pending 优化记录） */
async function refreshRating(item: OnlineItem) {
  if (refreshingId.value != null) return
  refreshingId.value = item.id
  try {
    const res = await http.get<{
      rating?: number; groups?: unknown[]; syncedAt?: string; optimizationStatus?: ListingOptimizationStatus | null
    }>(
      `/api/online-products/${item.id}/content-rating`,
      { params: { refresh: true } },
    )
    const data = res.data
    const nextStatus = data?.optimizationStatus
    if (nextStatus) item.optimizationStatus = nextStatus
    if (typeof data?.rating === 'number') item.contentScore = data.rating
    if (data?.groups) item.contentGroups = data as OnlineItem['contentGroups']
    const state = rowSyncState(item)
    if (nextStatus && (state === 'pending' || state === 'failed')) {
      toast('已查询 Ozon，官方分尚未变化，系统将继续自动同步', 'info')
    } else if (nextStatus && state === 'unchanged') {
      toast(`已查询 Ozon：官方评分未变化（${item.contentScore != null ? Number(item.contentScore).toFixed(1) : '-'}）`, 'success')
    } else {
      toast(`已刷新内容评级：${item.contentScore != null ? Number(item.contentScore).toFixed(1) : '-'}`, 'success')
    }
    if (ratingItem.value?.id === item.id) ratingItem.value = item
    if (hoverItem.value?.id === item.id) hoverItem.value = item
    scheduleSyncPoll()
  } catch (e: any) {
    toast(e?.message || '刷新内容评级失败', 'error')
  } finally {
    refreshingId.value = null
  }
}

// ===== 悬停查看完整评级面板，与点击明细复用同一个组件 =====
const hoverItem = ref<OnlineItem | null>(null)
const hoverPos = reactive({ top: 12, left: 12 })
let hoverCloseTimer: ReturnType<typeof setTimeout> | undefined

function keepRatingHover() {
  clearTimeout(hoverCloseTimer)
  hoverCloseTimer = undefined
}
function closeRatingHover() {
  keepRatingHover()
  hoverItem.value = null
}
function hideRatingHover() {
  keepRatingHover()
  hoverCloseTimer = setTimeout(() => {
    hoverCloseTimer = undefined
    if (document.querySelector('.rating-popover:hover')) return
    hoverItem.value = null
  }, 200)
}
function showRatingHover(item: OnlineItem, ev: MouseEvent | FocusEvent) {
  if (ratingItem.value || optimizeVisible.value) return
  const el = ev.currentTarget as HTMLElement | null
  if (!el) return
  keepRatingHover()
  const rect = el.getBoundingClientRect()
  const width = Math.min(760, window.innerWidth - 24)
  // 优先放在评分右侧；空间不足时靠左，并让完整面板在视口内滚动。
  const preferredLeft = rect.right + 8 + width <= window.innerWidth - 12
    ? rect.right + 8 : rect.left - width - 8
  hoverPos.left = Math.max(12, Math.min(preferredLeft, window.innerWidth - width - 12))
  hoverPos.top = Math.max(12, Math.min(rect.top, window.innerHeight - 700))
  hoverItem.value = item
}
function updateContentRating(id: number, data: { rating: number; groups: unknown[]; syncedAt: string; optimizationStatus?: ListingOptimizationStatus | null }) {
  const item = rows.value.find(row => row.id === id)
  if (item) {
    if (typeof data.rating === 'number') item.contentScore = data.rating
    item.contentGroups = data
    if (data.optimizationStatus) item.optimizationStatus = data.optimizationStatus
    if (ratingItem.value?.id === id) ratingItem.value = item
    if (hoverItem.value?.id === id) hoverItem.value = item
    scheduleSyncPoll()
  }
}
onBeforeUnmount(keepRatingHover)

function openContentRating(item: OnlineItem) {
  closeRatingHover()
  ratingItem.value = item
}
function openPriceDetail(item: OnlineItem) {
  priceItem.value = item
}
/** 弹窗里点「优化本商品」→ 关掉弹窗，选中该商品并打开批量优化（单条；v2 M3 单写者入口，WS1 拥有）。
 * @optimize 事件名与单条 id 载荷保持不变（WS2 冻结契约）。 */
function optimizeFromRating(id: number) {
  closeRatingHover()
  ratingItem.value = null
  const target = rows.value.find((row) => row.id === id) || sortedRows.value.find((row) => row.id === id)
  if (!target) {
    toast('商品不在当前页，请刷新后重试', 'warning')
    return
  }
  // 行内单条入口只作用于目标商品，不覆盖列表原有勾选；关闭弹窗后原勾选保持不变。
  openSingleOptimize(target, false)
}
/** 弹窗里点「修改价格」→ 关掉弹窗并打开改价弹窗 */
function editPriceFromDetail(id: number) {
  const target = rows.value.find((r) => r.id === id)
  priceItem.value = null
  if (target) openPriceStock(target)
}

// ===== 评分优化弹窗 + 任务注册表入口（原地打开，不再整页跳转）=====
const optimizeVisible = ref(false)
const optimizeSession = ref<{
  key: string
  ids: number[]
  items: OptimizeScopeItem[]
  retry: boolean
  source: string
  taskId?: string
} | null>(null)
const taskPanelOpen = ref(false)

function rowToScopeItem(row: OnlineItem): OptimizeScopeItem {
  return {
    id: row.id,
    storeId: row.storeId,
    store: row.store,
    offerId: row.ozonOfferId,
    sku: row.sku,
    title: row.title,
    image: row.image,
  }
}

function openNewOptimize() {
  const rowsToUse = selectedVisibleRows.value
  if (!rowsToUse.length) {
    toast('请先勾选本页商品', 'info')
    return
  }
  const snapshot = buildScopeSnapshot('list', rowsToUse.map(rowToScopeItem))
  optimizeSession.value = {
    key: `new-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
    ids: [...snapshot.ids],
    items: snapshot.items.map((item) => ({ ...item })),
    retry: false,
    source: 'list',
  }
  optimizeVisible.value = true
}

function openSingleOptimize(row: OnlineItem, retry: boolean) {
  const snapshot = buildScopeSnapshot(retry ? 'retry' : 'single', [rowToScopeItem(row)], { retry })
  optimizeSession.value = {
    key: `${retry ? 'retry' : 'single'}-${row.id}-${Date.now()}`,
    ids: [...snapshot.ids],
    items: snapshot.items.map((item) => ({ ...item })),
    retry,
    source: retry ? 'retry' : 'single',
  }
  optimizeVisible.value = true
}

function closeOptimize() {
  optimizeVisible.value = false
}

function retryOptimization(row: OnlineItem) {
  closeRatingHover()
  openSingleOptimize(row, true)
}

/** 兼容旧入口命名：列表工具栏主按钮打开原地弹窗（空选提示且不发请求）。 */
function openBatchOptimize() {
  openNewOptimize()
}

function onOptimizeFinished() {
  // 终态后重载当前页；保留列表原有勾选（load(true) 仅保留当前页仍存在的交集）。
  void load(true)
}

function onOptimizeRefreshed(payload: { optimizationStatus?: ListingOptimizationStatus | null }) {
  const status = payload?.optimizationStatus
  if (status) {
    const row = rows.value.find(item => item.optimizationStatus?.recordId === status.recordId)
    if (row) {
      row.optimizationStatus = status
      if (status.scoreSynced && status.scoreActual != null) row.contentScore = status.scoreActual
      if (ratingItem.value?.id === row.id) ratingItem.value = row
      if (hoverItem.value?.id === row.id) hoverItem.value = row
      void refreshRowContentCache(row.id)
    }
  }
  if (rows.value.some(needsSyncPolling)) void pollScoreSyncStatus()
  else scheduleSyncPoll()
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
  interrupted: '已中断/待核对',
  finished: '已结束',
  pending_confirmation: '待平台确认',
  cancelled: '已取消',
  failed: '启动失败',
}
function taskStatusLabel(status: string): string {
  return TASK_STATUS_LABELS[status] || status
}
function viewTask(taskId: string) {
  const target = getTask(taskId)
  optimizeSession.value = {
    key: `view-${taskId}`,
    ids: target?.ids ? [...target.ids] : [],
    items: [],
    retry: false,
    source: target?.source || 'list',
    taskId,
  }
  optimizeVisible.value = true
  taskPanelOpen.value = false
}
function removeTaskRecord(taskId: string) {
  const target = getTask(taskId)
  if (target && isActiveTaskStatus(target.status)) {
    toast('任务仍在进行中，请等待终态后再清理记录', 'warning')
    return
  }
  removeTask(taskId)
}

/** 批次进度/任务均在任务注册表与弹窗中展示；列表页只显示进行中任务数量。 */
const optimizing = computed(() => activeTaskCount.value > 0)

/** 次入口：分析已选 N 件 → 评分优化中心（≤100 条 query，>100 条只走 handoff，不再同时截断放 query）。 */
function goScoreOptimize() {
  const rowsToGo = selectedVisibleRows.value
  if (!rowsToGo.length) {
    toast('请先勾选本页商品', 'info')
    return
  }
  const ids = rowsToGo.map((row) => row.id)
  if (ids.length > 100) {
    const result = writeSelectionHandoff(ids, 'online-products')
    if (!result.ok) {
      toast(result.error || '本地存储不可用，无法带入超过 100 件的选择，请减少选择后重试', 'error')
      return
    }
    window.location.href = '/content-optimizer'
    return
  }
  window.location.href = '/content-optimizer?ids=' + ids.join(',')
}

/** 精简概览统计（v2 M8 overview 可选接口）：未就绪则按现有 stats/total 降级展示（本月新增待 WS3 补）。 */
const overview = ref<{ onsale?: number; lowScore?: number; pendingOptimize?: number; addedThisMonth?: number } | null>(null)
async function loadOverview() {
  try {
    const res = await http.get<{ onsale?: number; lowScore?: number; pendingOptimize?: number; addedThisMonth?: number }>(
      '/api/online-products/overview',
    )
    overview.value = res.data || null
  } catch { overview.value = null /* WS3 未就绪时降级本地估算 */ }
}
const overviewOnsale = computed(() => overview.value?.onsale ?? tabCounts.value.onsale ?? 0)
const overviewLowScore = computed(() =>
  overview.value?.lowScore ?? rows.value.filter(r => r.contentScore != null && Number(r.contentScore) < 60).length,
)
const overviewPending = computed(() => (overview.value?.pendingOptimize ?? (optimizing.value ? 1 : 0)))

// ===== 同步内容评分 / 全量同步 / 同步状态 耗时提示 =====
// 防重复点击：任务/请求期间按钮禁用；调用期间记录开始时间，完成后给耗时提示（v2 M10 P1）。
let syncStartedAt = 0
function syncElapsed() {
  const s = Math.round((Date.now() - syncStartedAt) / 1000)
  return s >= 2 ? `（耗时约 ${s} 秒）` : ''
}

// ===== 后台同步任务（products / ratings 各自独立状态、轮询、恢复） =====
interface SyncButtonState {
  job: SyncJob | null
  loading: boolean
  error: string
}
const syncStates = reactive<Record<SyncJobKind, SyncButtonState>>({
  products: { job: null, loading: false, error: '' },
  ratings: { job: null, loading: false, error: '' },
})
const syncTimers: Record<SyncJobKind, ReturnType<typeof setTimeout> | null> = {
  products: null,
  ratings: null,
}
const syncNotifiedJob: Record<SyncJobKind, string> = { products: '', ratings: '' }
const syncHandledJob: Record<SyncJobKind, string> = { products: '', ratings: '' }
const syncPollErrors: Record<SyncJobKind, number> = { products: 0, ratings: 0 }

function clearSyncTimer(kind: SyncJobKind) {
  const timer = syncTimers[kind]
  if (timer) clearTimeout(timer)
  syncTimers[kind] = null
}
function scheduleSyncJobPoll(kind: SyncJobKind, jobId: string, delay = SYNC_JOB_POLL_MS) {
  clearSyncTimer(kind)
  syncTimers[kind] = setTimeout(() => {
    syncTimers[kind] = null
    void pollSyncJob(kind, jobId)
  }, delay)
}
function syncBusy(kind: SyncJobKind): boolean {
  return syncStates[kind].loading || isActiveSyncJob(syncStates[kind].job)
}
function syncPercent(kind: SyncJobKind): number {
  return Math.max(0, Math.min(100, Number(syncStates[kind].job?.percent || 0)))
}
const selectedSyncIds = computed<number[]>(() => selectedVisibleRows.value.map(row => row.id))
function syncBaseLabel(kind: SyncJobKind): string {
  const count = selectedSyncIds.value.length
  if (kind === 'products') return count > 0 ? `同步所选（${count}）` : '同步产品'
  return count > 0 ? `同步所选评级（${count}）` : '同步内容评级'
}
function syncJobLabel(kind: SyncJobKind, job: SyncJob | null): string {
  const ids = job?.result?.request?.ids
  const count = Array.isArray(ids) ? ids.length : 0
  if (count > 0) return kind === 'products' ? `同步所选（${count} 件）` : `同步所选评级（${count} 件）`
  if (kind === 'products' && job?.storeId != null) {
    const store = stores.value.find(item => String(item.id) === String(job.storeId))
    return store ? `同步店铺「${store.alias}」` : '同步产品'
  }
  return kind === 'products' ? '同步产品' : '同步内容评级'
}
function syncButtonLabel(kind: SyncJobKind): string {
  const state = syncStates[kind]
  if (syncBusy(kind)) {
    const job = state.job
    if (!job) return '同步中…'
    return `同步中 ${job.processed ?? 0}/${job.total ?? 0}（${syncPercent(kind)}%）`
  }
  if (state.job && ['failed', 'interrupted', 'partial'].includes(state.job.status)) return `重试${syncBaseLabel(kind)}`
  return syncBaseLabel(kind)
}
function syncButtonTitle(kind: SyncJobKind): string {
  const count = selectedSyncIds.value.length
  let base: string
  if (kind === 'products') {
    base = count > 0
      ? `仅后台同步所选 ${count} 件商品（按所在店铺分组，只回读选中商品，不做孤儿清理）`
      : '后台同步全部可同步店铺商品（逐店处理，跳过未授权/CK 失效店铺）'
  } else {
    base = count > 0
      ? `仅后台同步所选 ${count} 件商品的官方内容评级（不触发全量）`
      : '后台同步官方内容评级并回填列表（按店铺逐批处理）'
  }
  const job = syncStates[kind].job
  if (job && isActiveSyncJob(job)) {
    const beat = job.heartbeatAt || job.updatedAt
    if (beat) base += `；最后进度时间 ${beat}（长时间无变化可能在等待 Ozon 响应，刷新/重开页面会自动恢复轮询）`
  }
  if (job && !isActiveSyncJob(job) && job.error) return `${base}；上次失败原因：${job.error}`
  return base
}
function syncResultText(kind: SyncJobKind): string {
  const state = syncStates[kind]
  const job = state.job
  if (!job || state.loading || isActiveSyncJob(job)) return ''
  const statusLabel: Record<string, string> = {
    succeeded: '成功',
    partial: '部分完成',
    failed: '失败',
    interrupted: '已中断/待核对',
    cancelled: '已取消',
  }
  const title = kind === 'products' ? '同步产品' : '同步评级'
  return `${title}上次：${statusLabel[job.status] || job.status}（${syncJobSummary(kind, job)}）`
}
async function handleSyncTerminal(kind: SyncJobKind, job: SyncJob, showToast: boolean) {
  const state = syncStates[kind]
  state.loading = false
  clearSyncTimer(kind)
  if (syncHandledJob[kind] === job.jobId) return
  syncHandledJob[kind] = job.jobId
  if (showToast && syncNotifiedJob[kind] !== job.jobId) {
    syncNotifiedJob[kind] = job.jobId
    const base = syncJobLabel(kind, job)
    const summary = syncJobSummary(kind, job)
    const reason = job.error ? `；原因：${job.error}` : ''
    if (job.status === 'succeeded') toast(`${base}完成：${summary}`, 'success')
    else if (job.status === 'partial') toast(`${base}部分完成：${summary}${reason}`, 'warning')
    else if (job.status === 'interrupted') toast(`${base}已中断/待核对：${summary}${reason || '；请重新点击同步'}`, 'warning')
    else if (job.status === 'cancelled') toast(`${base}已取消：${summary}`, 'info')
    else toast(`${base}失败：${summary}${reason}`, 'error')
  }
  try {
    // 列表、计数、概览、店铺选项各刷新一次：避免 load() 内部再重复拉一次计数。
    await load(true, false)
    await Promise.all([loadCounts(), loadOverview(), loadStoreOptions()])
  } catch { /* 刷新失败不覆盖任务终态提示 */ }
}
function syncSelectedStore() {
  const store = selectedStore.value
  if (!store || syncBusy('products')) return
  void startSyncJob('products', { storeId: store.id })
}
async function pollSyncJob(kind: SyncJobKind, jobId: string) {
  clearSyncTimer(kind)
  const state = syncStates[kind]
  if (state.job?.jobId !== jobId) return
  try {
    const job = await getSyncJob(jobId)
    if (state.job?.jobId !== jobId) return
    state.job = job
    state.error = ''
    syncPollErrors[kind] = 0
    if (isActiveSyncJob(job)) {
      state.loading = true
      scheduleSyncJobPoll(kind, jobId, SYNC_JOB_POLL_MS)
      return
    }
    await handleSyncTerminal(kind, job, true)
  } catch (e) {
    if (state.job?.jobId !== jobId) return
    state.error = (e as Error)?.message || String(e)
    syncPollErrors[kind] += 1
    if (state.job && isActiveSyncJob(state.job)) {
      // 轮询瞬时失败继续退避轮询（封顶 10s），不伪造终态也不停止轮询。
      const delay = Math.min(SYNC_JOB_POLL_MS * (2 ** Math.min(syncPollErrors[kind], 3)), 10000)
      scheduleSyncJobPoll(kind, jobId, delay)
    } else {
      state.loading = false
      toast(`读取同步任务进度失败：${state.error}`, 'error')
    }
  }
}
async function startSyncJob(
  kind: SyncJobKind,
  options?: { storeId?: string | number | null; ids?: number[] },
) {
  if (syncBusy(kind)) return
  const state = syncStates[kind]
  state.loading = true
  state.error = ''
  syncNotifiedJob[kind] = ''
  syncPollErrors[kind] = 0
  const ids = options?.ids && options.ids.length > 0 ? [...options.ids] : undefined
  const selectedIds = ids ?? (kind === 'ratings' && !options?.storeId && selected.value.size > 0 ? [...selected.value] : undefined)
  const requestLabel = ids
    ? (kind === 'products' ? `同步所选（${ids.length} 件）` : `同步所选评级（${ids.length} 件）`)
    : null
  const previous = state.job
  const canResume = kind === 'ratings'
    && !selectedIds
    && options?.storeId == null
    && !!previous
    && ['failed', 'partial', 'interrupted', 'cancelled'].includes(previous.status)
  try {
    if (requestLabel) toast(`正在${requestLabel}，请稍候…`, 'info')
    const job = canResume && previous
      ? await resumeSyncJob(previous.jobId)
      : await createSyncJob(kind, options?.storeId ?? undefined, ids)
    state.job = job
    if (isActiveSyncJob(job)) {
      state.loading = true
      // 幂等返回已有运行中任务时继续轮询该任务，不重复触发 Ozon。
      await pollSyncJob(kind, job.jobId)
    } else {
      await handleSyncTerminal(kind, job, true)
    }
  } catch (e) {
    state.loading = false
    toast(`${requestLabel || syncBaseLabel(kind)}启动失败：${(e as Error)?.message || String(e)}`, 'error')
  }
}
async function restoreSyncJobs() {
  for (const kind of ['products', 'ratings'] as SyncJobKind[]) {
    try {
      const job = await getLatestSyncJob(kind)
      if (!job || !job.jobId) continue
      const state = syncStates[kind]
      if (state.job?.jobId && state.job.jobId !== job.jobId) continue
      state.job = job
      if (isActiveSyncJob(job)) {
        state.loading = true
        await pollSyncJob(kind, job.jobId)
      } else {
        state.loading = false
        syncHandledJob[kind] = job.jobId
        syncNotifiedJob[kind] = job.jobId
      }
    } catch { /* latest 查询失败不阻断页面加载 */ }
  }
}
function syncAll() {
  const ids = selectedSyncIds.value
  void startSyncJob('products', ids.length > 0 ? { ids } : undefined)
}
function syncContentScores() {
  // 有勾选行时只同步所选商品评级；未勾选时全量同步（失败/部分完成后走 resume）。
  const ids = selectedSyncIds.value
  void startSyncJob('ratings', ids.length > 0 ? { ids } : undefined)
}

/** 轻量批量同步商品状态与问题（只拉 info/list，不拉价格库存评级）。 */
async function syncStatus() {
  if (syncingStatus.value) return
  syncingStatus.value = true
  syncStartedAt = Date.now()
  toast('正在同步商品状态与问题，请稍候…', 'info')
  try {
    const response = await http.post<SyncStatusResponse>('/api/online-products/sync-status', {})
    const d = response.data || ({} as SyncStatusResponse)
    const failedStores = (d.storeSummary || []).filter(
      (s) => s.status === 'failed' || s.status === 'partial' || (s.status === 'skipped' && !!s.message),
    )
    const reasons = failedStores
      .map((s) => `${s.storeName || s.storeId || '未知店铺'}：${s.message || s.status}`)
      .filter(Boolean)
    const base = `商品状态同步完成：检查 ${d.checked || 0} 件，更新 ${d.updated || 0}，失败 ${d.failed || 0}，跳过 ${d.skipped || 0}${syncElapsed()}`
    const summary = reasons.length ? `${base}；店铺异常：${reasons.join('；')}` : base
    toast(summary, (d.failed || 0) > 0 ? 'warning' : 'success')
    await load()
    await loadOverview()
  } catch (e) { toast('同步商品状态失败：' + (e as Error).message, 'error') }
  finally { syncingStatus.value = false }
}

/** 单商品状态同步/行内更新后：就地刷新行与计数，不发整页重载。 */
function onStatusUpdated(updated: Partial<OnlineItem> & { id?: number }) {
  if (!updated || updated.id == null) return
  const idx = rows.value.findIndex((row) => row.id === updated.id)
  if (idx >= 0) rows.value[idx] = { ...rows.value[idx], ...updated }
  if (detailItem.value && detailItem.value.id === updated.id) {
    detailItem.value = { ...detailItem.value, ...updated }
  }
  void loadCounts()
  void loadOverview()
}

// ===== 导出 CSV =====
// 分页后 rows 只有当前页，导出必须按当前筛选条件重新拉全量，否则只能导出 50 条。
async function exportCsv() {
  if (exporting.value) return
  exporting.value = true
  try {
    const baseParams: Record<string, string | number> = { pageSize: 1000 }
    if (activeStatus.value) baseParams.status = activeStatus.value
    if (filters.group) baseParams.group = filters.group
    if (filters.storeId) baseParams.storeId = filters.storeId
    if (filters.keyword) baseParams.keyword = filters.keyword
    if (advanced.rating) baseParams.rating = advanced.rating
    patchSortParams(baseParams)
    // 导出按当前筛选/排序分页拉全量（每页 1000），不再受单次 5000 上限截断。
    const all: OnlineItem[] = []
    let exportTotal = 0
    for (let exportPage = 1; exportPage <= 1000; exportPage += 1) {
      const response = await http.get<{ list: OnlineItem[]; total: number }>('/api/online-products', {
        params: { ...baseParams, page: exportPage },
      })
      const pageRows = response.data.list || []
      exportTotal = response.data.total || exportTotal
      all.push(...pageRows)
      if (!pageRows.length || all.length >= exportTotal) break
      if (pageRows.length < Number(baseParams.pageSize)) break
    }
    if (!all.length) { toast('当前筛选条件下没有可导出的商品', 'info'); return }
    const esc = (v: unknown) => {
      const s = v == null ? '' : String(v)
      return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
    }
    const header = ['ID', 'SKU', '标题', '分组', '内容评分', '状态', '问题摘要', '销售价格', '划线价格', '促销价格', '对手价格', '最低价格', '最低价有效期', '价格指数', '销量', '库存', '分仓明细', '店铺', '人员', '时间']
    const lines = [header.join(',')]
    for (const p of all) {
      lines.push([p.id, p.sku, p.title, p.group, p.contentScore == null ? '未评级' : p.contentScore, statusLabel(p.status, p.statusLabel), issueSummary(p),
        saleOf(p), oldOf(p), promoOf(p), competitorOf(p) ?? '', minOf(p) ?? '', minValidOf(p), priceIndexTag(p)?.text || '', p.sales, p.stock, stocksText(p), p.store, p.publisher, p.time].map(esc).join(','))
    }
    const blob = new Blob(['\ufeff' + lines.join('\n')], { type: 'text/csv;charset=utf-8' })
    const link = document.createElement('a')
    link.href = URL.createObjectURL(blob)
    link.download = `在线商品_${new Date().toISOString().slice(0, 10)}.csv`
    link.click()
    URL.revokeObjectURL(link.href)
    toast(`导出成功：${all.length} 条数据`, 'success')
  } catch (e) { toast('导出失败：' + (e as Error).message, 'error') }
  finally { exporting.value = false }
}

// 「更多」菜单：表格容器与 .page-container 都是 overflow:hidden，绝对定位会被裁切，
// 因此用 Teleport 挂到 body + position:fixed，并按按钮位置实时计算坐标（含上下翻转）。
const showMoreMenu = ref<number | null>(null)
const moreMenuRef = ref<HTMLElement | null>(null)
const moreMenuPos = reactive({ x: 0, y: 0 })
// 菜单共 7 项（改属性/同步/监控/复制草稿/归档/查看详情/删除）；实际高度优先取 offsetHeight，
// 渲染前/测试环境用项数估算兜底，避免写死常量在贴底行翻转时截断。
const MORE_MENU_ITEM_COUNT = 7
const MORE_MENU_ITEM_HEIGHT = 32
const MORE_MENU_PADDING = 8
const moreMenuRow = computed<OnlineItem | null>(
  () => rows.value.find(row => row.id === showMoreMenu.value) || null,
)
function positionMoreMenu(rect: DOMRect | null, height: number) {
  const width = 128
  let x = rect ? rect.right - width : 0
  let y = rect ? rect.bottom + 4 : 0
  if (x < 8) x = 8
  if (x + width > window.innerWidth - 8) x = window.innerWidth - width - 8
  if (y + height > window.innerHeight - 8) {
    y = rect ? Math.max(8, rect.top - height - 4) : Math.max(8, window.innerHeight - height - 8)
  }
  moreMenuPos.x = x
  moreMenuPos.y = y
}
function toggleMore(row: OnlineItem, ev: MouseEvent) {
  if (showMoreMenu.value === row.id) { showMoreMenu.value = null; return }
  const el = ev.currentTarget as HTMLElement | null
  const rect = el ? el.getBoundingClientRect() : null
  showMoreMenu.value = row.id
  void nextTick(() => {
    const measured = moreMenuRef.value?.offsetHeight || 0
    const height = measured || MORE_MENU_ITEM_COUNT * MORE_MENU_ITEM_HEIGHT + MORE_MENU_PADDING
    positionMoreMenu(rect, height)
  })
}
function closeMoreMenu() { showMoreMenu.value = null; batchMenuOpen.value = false; moreStatusOpen.value = false; showColumnSettings.value = false; taskPanelOpen.value = false }
/** Esc 关闭「更多」菜单并把焦点回落到触发钮（v2 无障碍最低要求）；同一 handler 亦关闭批量操作/更多状态菜单。 */
function onMoreKeydown(ev: KeyboardEvent) {
  if (ev.key !== 'Escape') return
  const wasOpen = showMoreMenu.value != null || batchMenuOpen.value || moreStatusOpen.value || showColumnSettings.value
  if (!wasOpen) return
  closeMoreMenu()
  nextTick(() => {
    const btn = document.querySelector('.more-btn:focus, .more-btn')
    if (btn instanceof HTMLElement) btn.focus()
  })
}
function onDocClickForMore(ev: MouseEvent) {
  if (!showMoreMenu.value && !batchMenuOpen.value && !moreStatusOpen.value && !showColumnSettings.value) return
  const target = ev.target as HTMLElement | null
  if (target && target.closest('.more-menu, .more-btn, .batch-menu, .batch-btn, .more-status, .column-settings, .task-wrap, .task-panel')) return
  closeMoreMenu()
}

// 点击放大（旧版是悬浮就地放大，点击再看大图）。
const zoom = ref<{ src: string; label: string } | null>(null)
function openZoom(item: OnlineItem) {
  if (!item.image) return
  zoom.value = { src: item.image, label: item.title || item.sku }
}

function onLegacyProductsRefresh() {
  void load()
  void loadStoreOptions()
}
function onStoresChanged() {
  void loadStoreOptions()
}
onActivated(() => {
  void loadStoreOptions()
})
onMounted(() => {
  try {
    const saved = localStorage.getItem('geekozon.online-products.visibleColumns')
    if (saved) Object.assign(visibleColumns, JSON.parse(saved))
  } catch {}
  tableResizeObserver = new ResizeObserver(measureHorizontalRail)
  for (const node of [tableViewport.value, productTable.value, horizontalRail.value]) {
    if (node) tableResizeObserver.observe(node)
  }
  measureHorizontalRail()
  void load()
  void loadOptions()
  void loadStoreOptions()
  void loadOverview()
  void restoreSyncJobs()
  document.addEventListener('click', onDocClickForMore, true)
  document.addEventListener('keydown', onMoreKeydown)
  document.addEventListener('visibilitychange', onVisibilityChange)
  window.addEventListener('online-products:refresh', onLegacyProductsRefresh)
  window.addEventListener('stores:changed', onStoresChanged)
  preloadLegacyEditor()
})
onBeforeUnmount(() => {
  clearSyncPollTimer()
  tableResizeObserver?.disconnect()
  clearSyncTimer('products')
  clearSyncTimer('ratings')
  document.removeEventListener('click', onDocClickForMore, true)
  document.removeEventListener('keydown', onMoreKeydown)
  document.removeEventListener('visibilitychange', onVisibilityChange)
  window.removeEventListener('online-products:refresh', onLegacyProductsRefresh)
  window.removeEventListener('stores:changed', onStoresChanged)
  keepRatingHover()
})
</script>

<template>
  <section class="online-page">
    <header class="page-heading">
      <div><h1>在线商品</h1><p>管理所有已发布的在线商品，支持状态跟踪、同步、监控等操作</p></div>
    </header>

    <div class="toolbar">
      <div class="toolbar-left">
        <button class="btn primary sync-btn" :disabled="syncBusy('products')" :title="syncButtonTitle('products')" @click="syncAll">
          <Loader2 v-if="syncBusy('products')" :size="13" class="spin" />
          <span class="sync-btn-label">{{ syncButtonLabel('products') }}</span>
          <span v-if="syncBusy('products')" class="sync-bar" aria-hidden="true"><span :style="{ width: syncPercent('products') + '%' }"></span></span>
        </button>
        <span v-if="syncResultText('products')" class="sync-result" :class="`is-${syncStates.products.job?.status || ''}`" :title="syncResultText('products')">{{ syncResultText('products') }}</span>
        <button class="btn" :disabled="syncingStatus" title="批量同步各店铺商品状态与问题（只拉取状态，不拉价格库存评级）" @click="syncStatus">
          <Loader2 v-if="syncingStatus" :size="13" class="spin" /> 同步商品状态
        </button>
        <button class="btn optimize" title="勾选本页商品后原地打开评分优化弹窗（不跳页、不调用评分）"
          @click="openBatchOptimize">
          评分优化（{{ selected.size }}）<span v-if="selected.size" class="sel-badge">{{ selected.size }}</span>
        </button>
        <button class="btn" :disabled="!selected.size" :title="selected.size ? '分析已选商品并进入评分优化中心' : '请先勾选本页商品'"
          @click="goScoreOptimize">
          分析已选 {{ selected.size }} 件 → 评分优化中心
        </button>
        <div class="task-wrap">
          <button class="btn" :aria-expanded="taskPanelOpen" title="查看进行中任务与历史任务进度（独立于新建评分优化）" @click="taskPanelOpen = !taskPanelOpen">
            <Loader2 v-if="optimizing" :size="13" class="spin" />
            进行中任务/查看进度（{{ activeTaskCount }}）
          </button>
          <div v-if="taskPanelOpen" class="task-panel column-settings-anchor" @click.stop>
            <div v-if="!taskList.length" class="task-empty">暂无任务记录</div>
            <div v-for="task in taskList" :key="task.taskId" class="task-row">
              <span class="task-id">{{ task.taskId }}</span>
              <span>{{ task.ids.length }} 件</span>
              <span class="task-status">{{ taskStatusLabel(task.status) }}</span>
              <button class="batch-item" @click="viewTask(task.taskId)">查看进度</button>
              <button class="batch-item danger" @click="removeTaskRecord(task.taskId)">清理记录</button>
            </div>
          </div>
        </div>
        <button class="btn sync-btn" :disabled="syncBusy('ratings')" :title="syncButtonTitle('ratings')" @click="syncContentScores">
          <Loader2 v-if="syncBusy('ratings')" :size="13" class="spin" />
          <span class="sync-btn-label">{{ syncButtonLabel('ratings') }}</span>
          <span v-if="syncBusy('ratings')" class="sync-bar" aria-hidden="true"><span :style="{ width: syncPercent('ratings') + '%' }"></span></span>
        </button>
        <span v-if="syncResultText('ratings')" class="sync-result" :class="`is-${syncStates.ratings.job?.status || ''}`" :title="syncResultText('ratings')">{{ syncResultText('ratings') }}</span>
        <div class="batch-wrap">
          <button class="btn batch-btn" :disabled="busy" aria-haspopup="true" :aria-expanded="batchMenuOpen" title="批量操作（下拉）" @click="batchMenuOpen = !batchMenuOpen"><MoreHorizontal :size="13" /> 批量操作 ▾</button>
          <div v-if="batchMenuOpen" class="batch-menu column-settings-anchor" @click.stop>
            <button class="batch-item" :disabled="busy || !selected.size" :title="!selected.size ? '请先勾选商品' : ''" @click="openBatch">批量编辑</button>
            <button class="batch-item" :disabled="busy || !selected.size" :title="!selected.size ? '请先勾选商品' : ''" @click="attributeEditIds = [...selected]">调整特征属性</button>
            <button class="batch-item" :disabled="busy" @click="attributeEditIds = []">属性修改记录</button>
            <button class="batch-item" :disabled="busy || selected.size !== 1" :title="selected.size !== 1 ? '资料自动填写一次只处理一个商品，请先勾选恰好 1 条' : ''" @click="openAutofill"><Wand2 :size="13" /> 资料自动填写</button>
            <button class="batch-item danger" :disabled="busy || !selected.size" :title="!selected.size ? '请先勾选商品' : '仅删本地行，有二次确认'" @click="batchDelete"><Trash2 :size="13" /> 批量删除</button>
            <button class="batch-item" :disabled="exporting" @click="exportCsv"><Loader2 v-if="exporting" :size="13" class="spin" /><Download v-else :size="13" /> 导出 CSV</button>
          </div>
        </div>
        <div class="column-settings">
          <button class="btn" aria-label="列设置" title="列设置：控制分组/销量/发布人员/备注等列显示" @click="showColumnSettings = !showColumnSettings">列设置</button>
          <div v-if="showColumnSettings" class="column-settings-panel" @click.stop>
            <label v-for="c in COLUMN_DEFS" :key="c.key" class="column-check">
              <input type="checkbox" :checked="visibleColumns[c.key]" @change="toggleColumn(c.key)" /> {{ c.label }}
            </label>
          </div>
        </div>
      </div>
      <div class="toolbar-right">
        <label class="search"><Search :size="14" /><input v-model="filters.keyword" placeholder="搜索标题 / SKU / 备注" @keydown.enter="apply" /></label>
        <select v-model="filters.group" @change="apply"><option value="">全部分组</option><option v-for="g in groups" :key="g" :value="g">{{ g }}</option></select>
        <select v-model="filters.storeId" aria-label="店铺筛选" @change="apply">
          <option value="">全部店铺</option>
          <option v-for="s in stores" :key="s.id" :value="String(s.id)">{{ storeOptionLabel(s) }}</option>
          <option v-if="unboundOption" value="unbound">未关联/已删除店铺 · {{ storeOptionsMeta.unboundProductCount }} 件</option>
        </select>
        <button class="btn" @click="apply">搜索</button>
        <button class="btn" @click="reset">重置</button>
        <button class="btn" :aria-expanded="showAdvanced" :title="hasAdvanced ? '已启用高级筛选' : '高级筛选（评分区间）'" @click="showAdvanced = !showAdvanced">高级筛选 {{ showAdvanced ? '收起' : '展开' }}{{ hasAdvanced ? '（已启用）' : '' }}</button>
      </div>
    </div>

    <div v-if="filters.storeId === 'unbound' && unboundOption" class="store-notice" role="status">
      <span>已选「未关联/已删除店铺」：共 {{ storeOptionsMeta.unboundProductCount }} 件商品未关联当前店铺表。</span>
    </div>
    <div v-else-if="selectedStore" class="store-notice" :class="{ 'store-notice-warn': !selectedStore.syncable }" role="status">
      <span>{{ selectedStoreNotice }}</span>
      <button
        v-if="selectedStore.syncable"
        class="btn"
        :disabled="syncBusy('products')"
        :title="`仅同步店铺「${selectedStore.alias}」全部商品（后台任务，不计入其它店铺）`"
        @click="syncSelectedStore"
      >
        <Loader2 v-if="syncBusy('products') && String(syncStates.products.job?.storeId ?? '') === String(selectedStore.id)" :size="13" class="spin" />
        同步该店
      </button>
    </div>

    <div class="overview-strip" role="status" aria-label="概览统计">
      <span class="overview-item">总数 <strong>{{ tabCounts[''] ?? total }}</strong></span>
      <span class="overview-sep">·</span>
      <span class="overview-item">在售 <strong>{{ overviewOnsale }}</strong></span>
      <span class="overview-sep">·</span>
      <template v-if="(tabCounts.stale ?? 0) > 0">
        <span class="overview-item">状态未更新 <strong>{{ tabCounts.stale }}</strong></span>
        <span class="overview-sep">·</span>
      </template>
      <span class="overview-item">待优化 <strong>{{ overviewPending }}</strong></span>
      <span class="overview-sep">·</span>
      <span class="overview-item">本页低分（&lt;60） <strong>{{ overviewLowScore }}</strong></span>
      <span v-if="overview && overview.addedThisMonth != null" class="overview-sep">·</span>
      <span v-if="overview && overview.addedThisMonth != null" class="overview-item">本月新增 <strong>{{ overview.addedThisMonth }}</strong></span>
      <span class="score-legend" title="内容评分颜色：≥80 优（绿）、50–79 良（蓝）、&lt;50 差（红）">
        <i class="legend-dot good"></i>≥80 优 <i class="legend-dot mid"></i>50–79 良 <i class="legend-dot bad"></i>&lt;50 差
      </span>
    </div>

    <div v-if="showAdvanced" class="advanced-filters">
      <label class="advanced-field">内容评分区间（全量筛选）
        <select v-model="advanced.rating" @change="onAdvancedRatingChange">
          <option value="">不限</option>
          <option value="low">低分 &lt;50</option>
          <option value="mid">良 50–79</option>
          <option value="high">优 ≥80</option>
          <option value="unrated">未评级</option>
        </select>
      </label>
      <span class="advanced-hint">按官方内容评分服务端全量筛选、排序与导出；未评级商品单列“未评级”，不会混入已评分结果。</span>
    </div>

    <div class="tabs">
      <button v-for="tab in visibleTabs" :key="tab.value" class="tab" :class="{ active: activeStatus === tab.value }" @click="applyStatus(tab.value)">
        {{ tab.label }}<span class="tab-count">({{ tabCounts[tab.value] ?? 0 }})</span>
      </button>
      <span v-if="hiddenZeroTabs.length" class="more-status">
        <button class="tab more-tab" :aria-expanded="moreStatusOpen" @click="moreStatusOpen = !moreStatusOpen">更多状态 ▾</button>
        <span v-if="moreStatusOpen" class="more-status-panel">
          <button v-for="tab in hiddenZeroTabs" :key="tab.value" class="tab" :class="{ active: activeStatus === tab.value }" @click="applyStatus(tab.value)">
            {{ tab.label }}<span class="tab-count">({{ tabCounts[tab.value] ?? 0 }})</span>
          </button>
        </span>
      </span>
    </div>

    <div v-if="error" class="error" role="alert">{{ error }} <button @click="load()">重试</button></div>

    <div id="online-products-table" ref="tableViewport" class="table-scroll" role="region" aria-label="在线商品表格" :aria-busy="loading" tabindex="0" @scroll.passive="onTableScroll">
      <table ref="productTable" :style="{ minWidth: Math.max(1024, tableMinWidth) + 'px' }">
        <colgroup>
          <col v-for="c in visibleColDefs" :key="c.key" :style="{ width: c.width + 'px' }" />
        </colgroup>
        <thead>
          <tr>
            <th v-if="visibleColumns.select"><input type="checkbox" :checked="allSelected" :indeterminate.prop="indeterminate" aria-label="选择本页" @change="toggleAll" /></th>
            <th v-if="visibleColumns.product">产品信息</th>
            <th v-if="visibleColumns.group" class="col-group">分组</th>
            <th v-if="visibleColumns.score" :aria-sort="sortAriaSort('content_score')">
              <button type="button" class="sort-btn" title="按内容评分排序" @click="toggleSort('content_score')">内容评分 {{ sortIndicator('content_score') }}</button>
              <span class="thead-legend" title="≥80 优（绿）/ 50–79 良（蓝）/ &lt;50 差（红）">优/良/差</span>
            </th>
            <th v-if="visibleColumns.optimization" scope="col" class="optimization-col">优化状态</th>
            <th v-if="visibleColumns.status">产品状态</th>
            <th v-if="visibleColumns.price" class="price-col">价格</th>
            <th v-if="visibleColumns.sales" class="numeric col-sales">销量</th>
            <th v-if="visibleColumns.stock" class="stock-col" :aria-sort="sortAriaSort('stock')">
              <button type="button" class="sort-btn" title="按库存排序" @click="toggleSort('stock')">库存 {{ sortIndicator('stock') }}</button>
            </th>
            <th v-if="visibleColumns.category" class="col-category">类目</th>
            <th v-if="visibleColumns.store" class="col-store">所属店铺</th>
            <th v-if="visibleColumns.publisher" class="col-publisher">发布人员</th>
            <th v-if="visibleColumns.time" class="col-time" :aria-sort="sortAriaSort('listed_at')">
              <button type="button" class="sort-btn" title="按时间排序" @click="toggleSort('listed_at')">时间 {{ sortIndicator('listed_at') }}</button>
            </th>
            <th v-if="visibleColumns.note" class="col-note">备注</th>
            <th v-if="visibleColumns.actions" class="actions-col">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in sortedRows" :key="row.id">
            <td v-if="visibleColumns.select"><input type="checkbox" :checked="selected.has(row.id)" :aria-label="`选择 ${row.sku}`" @change="toggle(row.id)" /></td>
            <td v-if="visibleColumns.product">
              <div class="product-cell">
                <button class="thumb" type="button" :disabled="!row.image" :aria-label="`放大 ${row.sku} 的图片`" @click="openZoom(row)">
                  <img :src="row.image" alt="" loading="lazy" referrerpolicy="no-referrer" @error="($event.target as HTMLImageElement).style.visibility='hidden'" />
                </button>
                <div class="product-meta">
                  <div class="product-name" :title="row.title">{{ row.title }}</div>
                  <div class="product-sub product-sub-ids" :title="subIdsText(row)">{{ subIdsText(row) }}</div>
                  <div class="product-sub">
                    货源：<span>{{ row.sourceName || '非妙手采集' }}</span>
                    <a
                      v-if="row.sourceLink"
                      class="source-link"
                      :href="row.sourceLink"
                      target="_blank"
                      rel="noopener noreferrer"
                      title="打开货源链接"
                    >+</a>
                  </div>
                </div>
              </div>
            </td>
            <td v-if="visibleColumns.group" class="col-group"><span class="badge">{{ row.group || '-' }}</span></td>
            <td v-if="visibleColumns.score">
              <div class="rating-wrap">
              <div class="rating-cell" @mouseenter="showRatingHover(row, $event)" @mouseleave="hideRatingHover" @focusin="showRatingHover(row, $event)" @focusout="hideRatingHover">
                <button
                  class="ring-btn"
                  :aria-label="ringScore(row) != null ? `内容评分 ${ringScore(row)}` : '内容评分未评级'"
                  :title="ringScore(row) != null ? '查看内容评级明细（三模块分数拆分）' : '点击查看内容评级'"
                  @click="openContentRating(row)"
                >
                  <svg class="rating-gauge-svg" viewBox="0 0 44 44" aria-hidden="true">
                    <circle class="ring-track" cx="22" cy="22" r="18" />
                    <circle
                      v-if="ringScore(row) != null"
                      class="ring-value"
                      cx="22"
                      cy="22"
                      r="18"
                      :style="{
                        stroke: scoreColor(Number(ringScore(row))),
                        strokeDasharray: RING_LENGTH,
                        strokeDashoffset: RING_LENGTH * (1 - Math.max(0, Math.min(100, Number(ringScore(row)))) / 100),
                      }"
                    />
                  </svg>
                  <span
                    class="ring-num"
                    :style="ringScore(row) != null ? { color: scoreColor(Number(ringScore(row))) } : undefined"
                  >{{ ringScore(row) != null ? Number(ringScore(row)).toFixed(Number(ringScore(row)) % 1 ? 1 : 0) : '—' }}</span>
                </button>
                <button
                  class="ring-refresh"
                  :class="{ busy: refreshingId === row.id }"
                  aria-label="刷新本行评分"
                  title="刷新本行评分（从 Ozon 拉取本商品评级）"
                  @click.stop="refreshRating(row)"
                >
                  <svg viewBox="0 0 24 24" aria-hidden="true">
                    <path d="M20 11a8 8 0 1 0-2.3 5.7" />
                    <path d="M20 4v7h-7" />
                  </svg>
                </button>
              </div>
              <span v-if="projectedScore(row) != null" class="ring-expect" :class="{ failed: rowSyncState(row) === 'failed' }"
                :title="ringExpectTitle(row)">
                {{ rowSyncState(row) === 'failed' ? '同步失败' : '预计' }}
              </span>
              <span v-else-if="ringScore(row) != null" class="ring-level" :title="`${scoreLevel(Number(ringScore(row)))}（${scoreText(ringScore(row))} 分）`">{{ scoreLevel(Number(ringScore(row))) }}</span>
              <span v-else class="ring-unrated" title="未评级：尚未同步官方内容评分，或 Ozon 未返回该商品评分">未评级</span>
              </div>
            </td>
            <td v-if="visibleColumns.optimization" class="optimization-col">
              <ProductOptimizationStatus :result="row.optimizationStatus" :retry-disabled="busy"
                @retry="retryOptimization(row)" @refresh="refreshRating(row)" />
            </td>
            <td v-if="visibleColumns.status" class="status-col">
              <ProductStatusCell :item="row" @updated="onStatusUpdated" @view-detail="viewDetailById" />
              <button
                v-if="promotionInfo(row).count > 0"
                class="promo-entry"
                type="button"
                :title="promotionInfo(row).titles.join('、') || '查看已参与促销活动'"
                @click="openPromotions(row)"
              >
                已参与促销活动<span v-if="promotionInfo(row).count > 1">（{{ promotionInfo(row).count }}）</span> · <span class="promo-link">详情</span>
              </button>
            </td>
            <td v-if="visibleColumns.price" class="price-col bcs-price">
              <div class="bcs-price-lines">
                <div class="bcs-price-row"><span class="bcs-price-label">销售价格</span><span class="bcs-price-value">{{ money(saleOf(row)) }} {{ currencyOf(row) }}</span></div>
                <div class="bcs-price-row"><span class="bcs-price-label">划线价格</span><span class="bcs-old-value">{{ money(oldOf(row)) }} {{ currencyOf(row) }}</span></div>
                <template v-if="expandedPrice.has(row.id)">
                  <div class="bcs-price-row"><span class="bcs-price-label" title="卖家促销上限价（marketing_seller_price），非最终结算价">促销价格</span><span class="bcs-price-value">{{ priceWithCurrency(promoOf(row), row) }}</span></div>
                  <div class="bcs-price-row"><span class="bcs-price-label">对手价格</span><span class="bcs-price-value">{{ optionalMoney(competitorOf(row)) }}</span></div>
                  <div class="bcs-price-row"><span class="bcs-price-label">最低价格</span><span class="bcs-price-value">{{ optionalMoney(minOf(row)) }}</span></div>
                  <div class="bcs-price-row"><span class="bcs-price-label">最低价有效期</span><span class="bcs-price-value bcs-ellipsis" :title="minValidOf(row)">{{ minValidOf(row) }}</span></div>
                </template>
              </div>
              <div class="bcs-price-foot">
                <button class="cell-btn detail-entry" title="查看售价明细（划线价 / 促销价 / 对手价 / 佣金）" @click="openPriceDetail(row)">明细</button>
                <button class="cell-btn detail-entry" :aria-expanded="expandedPrice.has(row.id)" :title="expandedPrice.has(row.id) ? '收起价格明细' : '展开促销/对手/最低价'" @click="togglePriceExpand(row.id)">{{ expandedPrice.has(row.id) ? '收起' : '展开' }}</button>
                <span v-if="priceIndexTag(row)" class="bcs-index" :class="priceIndexTag(row)?.kind" :title="priceIndexTag(row)?.text">
                  <svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><path d="M8 1.8 L14.8 13.5 H1.2 Z" fill="currentColor"/><rect x="7.35" y="6.2" width="1.3" height="3.6" fill="#fff"/><rect x="7.35" y="10.6" width="1.3" height="1.3" fill="#fff"/></svg>
                  {{ priceIndexTag(row)?.text }}
                </span>
                <span v-else class="bcs-no-index">无价格指数</span>
              </div>
            </td>
            <td v-if="visibleColumns.sales" class="numeric col-sales">{{ row.sales > 0 ? row.sales : '-' }}</td>
            <td v-if="visibleColumns.stock" class="stock-col bcs-stock" :class="{ warn: row.stock > 0 && row.stock <= 10 }">
              <div class="bcs-stock-inner">
                <div class="bcs-stock-total">
                  <span>{{ row.stock }}</span>
                  <button class="bcs-stock-edit" title="修改库存（按仓库）" @click="openStockEdit(row)"><Pencil :size="12" /></button>
                </div>
                <div v-for="w in stockPreview(row)" :key="w.warehouseId" class="bcs-stock-warehouse">
                  <span class="bcs-wh-name" :title="w.name">{{ w.name }}</span>
                  <span class="bcs-wh-num">{{ w.stock }}</span>
                </div>
                <button v-if="hasMoreStocks(row)" class="bcs-stock-more" @click="openStockDetail(row)">查看更多</button>
              </div>
            </td>
            <td v-if="visibleColumns.category" class="col-category"><span class="cat" :title="categoryPath(row.category)">{{ categoryPath(row.category) || '-' }}</span></td>
            <td v-if="visibleColumns.store" class="col-store"><span class="badge">{{ row.store || '-' }}</span></td>
            <td v-if="visibleColumns.publisher" class="col-publisher">{{ row.publisher || '-' }}</td>
            <td v-if="visibleColumns.time" class="time col-time" :title="row.time">{{ row.time || '-' }}</td>
            <td v-if="visibleColumns.note" class="note col-note" :title="row.note">{{ row.note || '-' }}</td>
            <td v-if="visibleColumns.actions" class="actions-col col-actions">
              <div class="actions">
                <div class="arow">
                  <button class="link" title="编辑商品（从 Ozon 反读全量后进编辑器）" @click="editProduct(row)">编辑</button>
                  <button class="link" title="快速修改价格与库存并推送 Ozon" @click="openPriceStock(row)">改价</button>
                  <div class="more">
                    <button class="link more-btn" :aria-expanded="showMoreMenu === row.id" aria-label="更多操作" title="更多操作（改属性/同步/监控/复制/归档/详情/删除）" @click="toggleMore(row, $event)">更多 <MoreHorizontal :size="12" /></button>
                  </div>
                </div>
              </div>
            </td>
          </tr>
          <tr v-if="!rows.length"><td :colspan="visibleColDefs.length" class="empty">
            <template v-if="loading">正在加载商品…</template>
            <template v-else-if="isFiltered()">当前筛选条件下暂无商品 <button class="cell-btn detail-entry" @click="clearFilters">清空筛选</button></template>
            <template v-else>暂无在线商品。</template>
          </td></tr>
        </tbody>
      </table>
    </div>

    <!-- 「更多」菜单：Teleport 到 body，规避表格/页面容器的 overflow:hidden 裁切 -->
    <Teleport to="body">
      <div
        v-if="showMoreMenu !== null && moreMenuRow"
        ref="moreMenuRef"
        class="more-menu"
        :style="{ left: moreMenuPos.x + 'px', top: moreMenuPos.y + 'px' }"
      >
        <a href="#" title="人工调整单个特征属性并提交到 Ozon" @click.prevent="attributeEditIds = [moreMenuRow.id]; closeMoreMenu()">改属性</a>
        <a href="#" title="单条同步（从 Ozon 回读该商品）" @click.prevent="syncOne(moreMenuRow); closeMoreMenu()">同步</a>
        <a href="#" :disabled="monitoringId === moreMenuRow.id" title="加入选品监控库" @click.prevent="monitorOne(moreMenuRow); closeMoreMenu()">监控</a>
        <a href="#" :disabled="duplicatingId === moreMenuRow.id" title="生成本地采集箱草稿，不动 Ozon" @click.prevent="duplicateOne(moreMenuRow); closeMoreMenu()">复制草稿（到采集箱）</a>
        <a href="#" :disabled="archivingId === moreMenuRow.id" :title="isArchived(moreMenuRow) ? '取消归档（调 Ozon 取消归档）' : '归档到 Ozon（有二次确认）'" @click.prevent="archiveOne(moreMenuRow); closeMoreMenu()">{{ isArchived(moreMenuRow) ? '取消归档' : '归档' }}</a>
        <a href="#" title="查看只读详情（本地镜像字段）" @click.prevent="viewDetail(moreMenuRow); closeMoreMenu()">查看详情</a>
        <a href="#" class="danger" title="仅删除 ERP 本地行（Ozon 商品仍在，同步后复活），有二次确认" @click.prevent="deleteOne(moreMenuRow); closeMoreMenu()">删除商品（仅本地）</a>
      </div>
    </Teleport>

    <!-- 打开编辑器期间的即时反馈遮罩（legacy 编辑器首次约需 9 秒，不能没有任何回应） -->
    <Teleport to="body">
      <div v-if="editorOpening" class="editor-opening">
        <div class="editor-opening-box">
          <div class="editor-opening-spinner"></div>
          <div class="editor-opening-title">正在打开编辑器…</div>
          <div class="editor-opening-sub">{{ editorOpening.title }}</div>
          <div class="editor-opening-hint">首次加载约需数秒，之后会明显更快</div>
        </div>
      </div>
    </Teleport>

    <div
      ref="horizontalRail"
      class="table-hscroll"
      role="region"
      aria-label="在线商品横向滚动"
      aria-controls="online-products-table"
      :tabindex="canScrollHorizontally ? 0 : -1"
      @scroll.passive="onRailScroll"
    ><div aria-hidden="true" :style="{ width: `${railContentWidth}px` }"></div></div>

    <footer class="footer">
      <div class="footer-left">
        <span>本页已选 <strong>{{ selected.size }}</strong> 条（本页可见 {{ sortedRows.length }} 件）</span>
        <span v-if="selected.size" class="scope-hint">店铺：{{ selectedStoreSummary || '未知店铺' }}；范围仅本页可见商品</span>
        <span class="footer-hint">批量操作在顶部「批量操作」菜单中</span>
      </div>
      <div class="footer-right-group">
        <span class="footer-right">共 <strong>{{ total }}</strong> 条数据</span>
        <nav class="pager" role="navigation" aria-label="分页">
          <button class="pg" :disabled="page <= 1 || loading" @click="goPage(1)" title="首页">«</button>
          <button class="pg" :disabled="page <= 1 || loading" @click="goPage(page - 1)" title="上一页">‹</button>
          <span class="pg-info">{{ page }} / {{ pageCount }}</span>
          <button class="pg" :disabled="page >= pageCount || loading" @click="goPage(page + 1)" title="下一页">›</button>
          <button class="pg" :disabled="page >= pageCount || loading" @click="goPage(pageCount)" title="末页">»</button>
        </nav>
        <select class="pg-size" :value="pageSize" :disabled="loading" aria-label="每页条数" @change="changePageSize">
          <option :value="50">50 条/页</option>
          <option :value="100">100 条/页</option>
          <option :value="200">200 条/页</option>
        </select>
      </div>
    </footer>

    <!-- 价格库存编辑 -->
    <div v-if="showPriceStock && editorItem" class="overlay" @click.self="showPriceStock = false">
      <section class="dialog" role="dialog" aria-modal="true">
        <header><h2>快速修改价格与库存 · {{ editorItem.sku }}</h2><button class="x" @click="showPriceStock = false">×</button></header>
        <div class="dialog-body">
          <div class="field full"><label>产品标题</label><textarea :value="editorItem.title" rows="2" disabled></textarea></div>
          <div class="grid2">
            <div class="field"><label>售价 (¥)</label><input type="number" step="0.01" v-model.number="editForm.price" /></div>
            <div class="field"><label>原价 (¥)</label><input type="number" step="0.01" v-model.number="editForm.originalPrice" /></div>
            <div class="field"><label>库存</label><input type="number" step="1" v-model.number="editForm.stock" /></div>
            <div class="field"><label>分组</label><select v-model="editForm.group"><option v-for="g in GROUP_OPTIONS" :key="g" :value="g">{{ g }}</option></select></div>
          </div>
          <div class="field full"><label>备注</label><textarea v-model="editForm.note" rows="2"></textarea></div>
          <p class="hint">仅价格/库存实际变化时推送 Ozon 并回读确认；只改分组/备注不请求 Ozon。价格按人民币提交。</p>
        </div>
        <footer class="dialog-foot">
          <button class="btn" @click="showPriceStock = false">取消</button>
          <button class="btn primary" :disabled="busy" @click="savePriceStock"><Loader2 v-if="busy" :size="13" class="spin" /> 保存修改</button>
        </footer>
      </section>
    </div>

    <!-- 批量编辑 -->
    <div v-if="showBatch" class="overlay" @click.self="showBatch = false">
      <section class="dialog" role="dialog" aria-modal="true">
        <header><h2>批量编辑 · 已选 {{ selected.size }} 条</h2><button class="x" @click="showBatch = false">×</button></header>
        <div class="dialog-body">
          <div class="grid2">
            <div class="field"><label>设置分组</label><select v-model="batchForm.group"><option value="">不修改</option><option v-for="g in GROUP_OPTIONS" :key="g" :value="g">{{ g }}</option></select></div>
            <div class="field"><label>设置状态（仅本地状态，不推 Ozon）</label><select v-model="batchForm.status"><option value="">不修改</option><option value="onsale">在售中</option><option value="offline">已下架</option></select></div>
          </div>
          <div class="field full"><label>批量备注（覆盖）</label><textarea v-model="batchForm.note" rows="2" placeholder="覆盖备注内容（将替换原有备注）…"></textarea></div>
          <p class="hint">状态与备注仅更新本地状态（不推 Ozon）；备注为覆盖写入。统一售价调整已下线：请单条点行内「改价」修改并推送到 Ozon。</p>
        </div>
        <footer class="dialog-foot">
          <button class="btn" @click="showBatch = false">取消</button>
          <button class="btn primary" :disabled="busy" @click="applyBatch">应用修改</button>
        </footer>
      </section>
    </div>

    <!-- 修改库存（BCS 同款：按仓库编辑 + 总库存汇总） -->
    <div v-if="stockEditItem" class="overlay" @click.self="stockEditItem = null">
      <section class="dialog bcs-stock-dialog bcs-stock-edit-dialog" role="dialog" aria-modal="true">
        <header><h2>修改库存</h2><button class="x" @click="stockEditItem = null">×</button></header>
        <div class="bcs-stock-meta">
          <span>货号：{{ stockEditItem.ozonOfferId || stockEditItem.sku || '-' }}</span>
          <span>SKU：{{ stockEditItem.ozonSkuId || stockEditItem.skuId || stockEditItem.sku || '-' }}</span>
        </div>
        <div class="dialog-body">
          <table class="bcs-stock-table bcs-stock-edit-table">
            <colgroup><col style="width:24%" /><col style="width:30%" /><col style="width:25%" /><col style="width:21%" /></colgroup>
            <thead><tr><th>店铺</th><th>仓库-模式</th><th>库存</th><th>总库存</th></tr></thead>
            <tbody>
              <tr v-for="(w, i) in stockEditRows" :key="w.warehouseId">
                <td class="bcs-stock-store">{{ stockEditItem.store || '-' }}</td>
                <td class="bcs-stock-wh">{{ w.name }}<template v-if="stockModeLabel(w.mode)"> - {{ stockModeLabel(w.mode) }}</template></td>
                <td><div class="bcs-stock-input-wrap"><input v-model="w.input" class="bcs-stock-input" inputmode="numeric" :placeholder="String(w.stock ?? 0)" :disabled="stockEditSaving" /><span class="bcs-stock-unit">件</span></div></td>
                <td v-if="i === 0" :rowspan="stockEditRows.length" class="bcs-stock-total-cell">{{ stockEditTotal }}</td>
              </tr>
              <tr v-if="!stockEditRows.length"><td colspan="4" class="empty">暂无仓库信息，保存将按原库存回读同步。</td></tr>
            </tbody>
          </table>
        </div>
        <footer class="dialog-foot">
          <button class="btn" :disabled="stockEditSaving" @click="stockEditItem = null">取消</button>
          <button class="btn primary" :disabled="stockEditSaving || !stockEditDirty" @click="saveStockEdit()">{{ stockEditSaving ? '保存中…' : '确定' }}</button>
        </footer>
      </section>
    </div>

    <!-- 库存明细（查看更多） -->
    <div v-if="detailStockItem" class="overlay" @click.self="detailStockItem = null">
      <section class="dialog bcs-stock-dialog" role="dialog" aria-modal="true">
        <header><h2>库存明细</h2><button class="x" @click="detailStockItem = null">×</button></header>
        <div class="bcs-stock-meta"><span>货号：{{ detailStockItem.ozonOfferId || detailStockItem.sku || '-' }}</span><span>SKU：{{ detailStockItem.ozonSkuId || detailStockItem.skuId || detailStockItem.sku || '-' }}</span></div>
        <div class="dialog-body">
          <table class="bcs-stock-table">
            <thead><tr><th>店铺 / 仓库-模式</th><th>库存</th></tr></thead>
            <tbody>
              <tr v-for="w in displayStocks(detailStockItem)" :key="w.warehouseId">
                <td>{{ detailStockItem.store || '-' }} {{ w.name }}{{ w.mode ? '-' + w.mode : '' }}</td>
                <td>{{ w.stock }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <footer class="dialog-foot"><button class="btn" @click="detailStockItem = null">关闭</button></footer>
      </section>
    </div>

    <!-- 查看详情 -->
    <div v-if="detailItem" class="overlay" @click.self="detailItem = null">
      <section class="dialog" role="dialog" aria-modal="true">
        <header><h2>商品详情 · {{ detailItem.sku }}</h2><button class="x" @click="detailItem = null">×</button></header>
        <div class="dialog-body detail-grid">
          <div><span>ID</span><b>{{ detailItem.id }}</b></div>
          <div><span>SKU</span><b>{{ detailItem.sku }}</b></div>
          <div class="full"><span>标题</span><b>{{ detailItem.title }}</b></div>
          <div class="full detail-status-block">
            <span>状态与问题</span>
            <ProductStatusCell :item="detailItem" presentation="inline" @updated="onStatusUpdated" />
          </div>
          <div><span>销售价格</span><b>{{ money(saleOf(detailItem)) }} {{ currencyOf(detailItem) }}</b></div>
          <div><span>促销价格</span><b>{{ priceWithCurrency(promoOf(detailItem), detailItem) }}</b></div>
          <div><span>对手价格</span><b>{{ optionalMoney(competitorOf(detailItem)) }}</b></div>
          <div><span>最低价格</span><b>{{ optionalMoney(minOf(detailItem)) }}</b></div>
          <div><span>价格指数</span><b>{{ priceIndexTag(detailItem)?.text || '暂无价格指数' }}</b></div>
          <div><span>库存</span><b>{{ detailItem.stock }}</b></div>
          <div class="full"><span>分仓明细</span><b>{{ stocksText(detailItem) }}</b></div>
          <div><span>店铺</span><b>{{ detailItem.store }}</b></div>
          <div class="full"><span>Ozon 原始状态</span><b>{{ detailItem.ozonStatus || '-' }}</b></div>
          <div class="full"><span>备注</span><b>{{ detailItem.note || '-' }}</b></div>
        </div>
        <footer class="dialog-foot"><button class="btn" @click="detailItem = null">关闭</button></footer>
      </section>
    </div>

    <!-- 点击放大 -->
    <teleport to="body">
      <div v-if="zoom" class="zoom-mask" @click.self="zoom = null" @keydown.esc="zoom = null">
        <figure class="zoom-box">
          <figcaption>{{ zoom.label }}<button class="btn" aria-label="关闭放大图" @click="zoom = null">×</button></figcaption>
          <img :src="zoom.src" :alt="zoom.label" referrerpolicy="no-referrer" />
        </figure>
      </div>
    </teleport>

    <AttributeEditDialog v-if="attributeEditIds !== null" :ids="attributeEditIds" @close="attributeEditIds = null" />

    <!-- 资料自动填写：粘贴资料 → 校验 → 写入属性 -->
    <MaterialsAutofillDialog
      v-if="autofillItem"
      :id="autofillItem.id"
      :title="autofillItem.title"
      :sku="autofillItem.sku"
      :offer-id="autofillItem.ozonOfferId"
      @close="autofillItem = null"
      @finished="load()"
    />

    <!-- 评分优化弹窗：收起只隐藏（v-show），不销毁控制器/任务；新建/单条/查看进度各自独立 key -->
    <BatchOptimizeDialog
      v-if="optimizeSession"
      v-show="optimizeVisible"
      :key="optimizeSession.key"
      :ids="optimizeSession.ids"
      :items="optimizeSession.items"
      :retry="optimizeSession.retry"
      :task-id="optimizeSession.taskId"
      :source="optimizeSession.source"
      @close="closeOptimize"
      @finished="onOptimizeFinished"
      @refreshed="onOptimizeRefreshed"
    />

    <!-- 内容评级明细（BCS 同款：三模块分数 + 推荐补充属性） -->
    <ContentRatingDialog
      v-if="ratingItem"
      :item="ratingItem"
      @close="ratingItem = null"
      @optimize="optimizeFromRating"
      @updated="updateContentRating"
    />

    <!-- 售价明细（BCS / Ozon 卖家后台同款） -->
    <PriceDetailDialog
      v-if="priceItem"
      :item="priceItem"
      @close="priceItem = null"
      @edit="editPriceFromDetail"
    />

    <!-- 促销活动详情与退出 -->
    <PromotionDetailDialog
      v-if="promotionItem"
      :key="promotionItem.id"
      :item="promotionItem"
      @close="promotionItem = null"
      @exited="onPromotionExited"
    />

    <!-- 悬停和点击展示相同的完整内容评级，鼠标可进入面板操作 -->
    <teleport to="body">
      <ContentRatingDialog
        v-if="hoverItem && !ratingItem && !optimizeVisible"
        :key="hoverItem.id"
        :item="hoverItem"
        presentation="popover"
        :position="hoverPos"
        @enter="keepRatingHover"
        @leave="hideRatingHover"
        @close="closeRatingHover"
        @optimize="optimizeFromRating"
        @updated="updateContentRating"
      />
    </teleport>
  </section>
</template>

<style scoped>
.task-wrap{position:relative}
.task-panel{position:absolute;top:calc(100% + 6px);left:0;z-index:60;min-width:420px;max-width:560px;max-height:320px;overflow:auto;background:#fff;border:1px solid #dcdfe6;border-radius:8px;box-shadow:0 8px 24px #0f172a22;padding:8px}
.task-row{display:flex;align-items:center;gap:8px;padding:4px 2px;font-size:12px;border-top:1px solid #eef2f7}
.task-row:first-of-type{border-top:0}
.task-id{color:#8293a9;font-family:ui-monospace,monospace}
.task-status{font-weight:600;color:#344766}
.task-empty{padding:8px;font-size:12px;color:#8293a9}
.scope-hint{font-size:12px;color:#5a6f92}
.online-page{padding:12px;color:#1f2d3d;background:#f5f7fa;flex:1;min-width:0;min-height:0;overflow:hidden;display:flex;flex-direction:column}
.page-heading{margin-bottom:14px;flex-shrink:0}
h1{font-size:22px;font-weight:700}
.page-heading p{color:#8492a6;font-size:12px;margin-top:4px}
.toolbar{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;flex-shrink:0;margin-bottom:12px}
.toolbar-left,.toolbar-right{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;border:1px solid #dcdfe6;background:white;border-radius:4px;padding:7px 12px;font-size:13px;color:#5a6a7d;cursor:pointer;white-space:nowrap}
.btn:hover:not(:disabled){color:#1a73e8;border-color:#b9d4f5}
.btn:disabled{opacity:.5;cursor:default}
.btn.primary{background:#1a73e8;border-color:#1a73e8;color:white}
.btn.primary:hover:not(:disabled){background:#1667d1;color:white}
.btn.optimize{border-color:#1a73e8;color:#1a73e8}
.btn.optimize:hover:not(:disabled){background:#eaf2fe}
.sync-btn{position:relative;overflow:hidden}
.sync-bar{position:absolute;left:0;right:0;bottom:0;height:2px;background:#ffffff59;pointer-events:none}
.sync-bar>span{display:block;height:100%;background:#fff;transition:width .3s ease}
.btn:not(.primary) .sync-bar{background:#1a73e826}
.btn:not(.primary) .sync-bar>span{background:#1a73e8}
.sync-result{max-width:280px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:12px;color:#5a6f92}
.sync-result.is-succeeded{color:#16803c}
.sync-result.is-partial{color:#b26a00}
.sync-result.is-failed,.sync-result.is-interrupted{color:#c73535}

.search{display:flex;align-items:center;gap:6px;background:white;border:1px solid #dcdfe6;border-radius:4px;padding:0 10px;color:#a3aebd}
.search input{border:0;width:190px;padding:7px 0;font-size:13px}
.toolbar select{border:1px solid #dcdfe6;border-radius:4px;padding:7px 8px;font-size:13px;color:#1f2d3d;background:white}
.tabs{display:flex;gap:8px;flex-wrap:wrap;flex-shrink:0;margin-bottom:12px}
.tab{border:1px solid #dcdfe6;background:white;border-radius:16px;padding:5px 14px;font-size:13px;color:#5a6a7d;cursor:pointer}
.tab.active{background:#1a73e8;border-color:#1a73e8;color:white}
.tab-count{font-size:12px;opacity:.8;margin-left:2px}
.error{padding:10px;background:#fef0f0;color:#e64545;margin-bottom:8px;border-radius:4px}
.error button{text-decoration:underline}
.table-scroll{overflow:auto;overscroll-behavior:contain;scrollbar-gutter:stable;border:1px solid #e4e8ee;border-radius:4px;background:white;flex:1 1 0;min-height:100px;min-width:0}
.table-scroll::-webkit-scrollbar{width:12px;height:0}
.table-scroll::-webkit-scrollbar-track,.table-hscroll::-webkit-scrollbar-track{background:#eef1f6}
.table-scroll::-webkit-scrollbar-thumb,.table-hscroll::-webkit-scrollbar-thumb{background:#b4bfce;border:2px solid #eef1f6;border-radius:8px}
.table-hscroll{flex:0 0 12px;min-width:0;margin-top:4px;background:#eef1f6;border-radius:6px;overflow-x:scroll;overflow-y:hidden;overscroll-behavior-x:contain}
.table-hscroll>div{height:1px}
.table-hscroll::-webkit-scrollbar{height:12px}
.table-hscroll::-webkit-scrollbar-thumb:hover{background:#8797ac}
.table-scroll:focus-visible,.table-hscroll:focus-visible{outline:2px solid #74a9ee;outline-offset:-2px}
table{border-collapse:separate;border-spacing:0;width:100%;min-width:1540px;font-size:13px;table-layout:fixed}
th,td{padding:8px 10px;border-bottom:1px solid #ebeef5;vertical-align:middle;text-align:left}
th{font-weight:600;background:#fafbfc;color:#606266;position:sticky;top:0;z-index:2}
td{overflow:hidden;text-overflow:ellipsis}
.optimization-col{text-align:center;padding-inline:4px}
.product-cell{display:flex;gap:10px;align-items:flex-start;overflow:visible}
/* 图片就地放大（对齐旧版 pages.css：hover 时 scale(4)，从左上角展开，带过渡与阴影）。 */
.thumb{position:relative;border:1px solid #ebeef5;padding:0;background:#f5f7fa;border-radius:4px;width:56px;height:56px;flex-shrink:0;cursor:zoom-in;overflow:hidden}
.thumb:disabled{cursor:default}
.thumb img{width:100%;height:100%;object-fit:contain;display:block}
/* hover 时图片就地放大 4 倍：从左上角展开、提升层级、加阴影（对齐旧版 .product-thumb:hover）。 */
/* hover 放大关闭（v2 §B）：行高压缩后 4 倍放大遮行严重，仅保留点击看大图。 */
.thumb:hover{box-shadow:0 4px 16px rgba(0,0,0,.12)}
.thumb{transition:transform .25s cubic-bezier(.22,1,.36,1),box-shadow .25s ease;transform-origin:top left}
td{overflow:hidden}
tbody tr, tbody td:nth-child(2){overflow:visible}
/* ===== 操作列右固定：滚动横向时始终贴右，用左侧阴影与内容分隔 ===== */
th.actions-col,td.actions-col{position:sticky;right:0;background:white;box-shadow:-6px 0 8px -6px #1f2d3d2e;z-index:1}
th.actions-col{background:#fafbfc;z-index:3}
.zoom-mask{position:fixed;inset:0;background:#1f2d3d8c;z-index:100;display:grid;place-items:center;padding:24px}
.zoom-box{margin:0;background:white;border-radius:8px;padding:14px;max-width:min(90vw,900px);max-height:92vh;display:flex;flex-direction:column}
.zoom-box figcaption{display:flex;align-items:center;justify-content:space-between;gap:16px;font-size:14px;font-weight:600;color:#1f2d3d;margin-bottom:10px}
.zoom-box img{max-width:100%;max-height:80vh;object-fit:contain;background:#f5f7fa;border-radius:4px}
.product-meta{min-width:0;flex:1}
.product-name{font-weight:500;line-height:1.4;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.product-sub{font-size:12px;color:#8492a6;margin-top:3px;line-height:1.35;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.product-sub span{color:#5a6a7d}
.source-link{display:inline-flex;align-items:center;justify-content:center;width:14px;height:14px;margin-left:4px;border-radius:3px;background:#eef4fe;color:#1a73e8;font-size:12px;font-weight:700;line-height:1;text-decoration:none;vertical-align:-1px}
.source-link:hover{background:#1a73e8;color:white}
.badge{display:inline-block;background:#f4f4f5;color:#909399;border:1px solid #ececf0;border-radius:3px;padding:2px 8px;font-size:12px}
.score{min-width:76px}
/* 可点击单元格（内容评分 / 售价明细入口） */
.cell-btn{display:inline-block;border:0;background:transparent;padding:2px 4px;margin:0;border-radius:4px;font:inherit;color:inherit;cursor:pointer;text-align:left;transition:background .15s}
.cell-btn:hover{background:#eef4fe}
.cell-btn:focus-visible{outline:2px solid #1a73e8;outline-offset:1px}
.price-col{padding-top:8px;padding-bottom:8px}
.detail-entry{font-size:12px;color:#1a73e8;padding:0}
/* ===== 库存列 ===== */
.stock-col{white-space:nowrap}
/* 环形内容评分 + 旁侧刷新 */
.rating-wrap{display:flex;flex-direction:column;align-items:center;gap:2px}
.rating-cell{display:flex;align-items:center;gap:2px}
.ring-expect{color:#d98200;font-size:12px;line-height:1.25;font-variant-numeric:tabular-nums;cursor:default}
.ring-expect.failed{color:#a82b2b}
.ring-level{font-size:11px;color:#8492a6;line-height:1.25}
.ring-unrated{font-size:11px;color:#a3aebd;line-height:1.25;cursor:default}
.ring-btn{position:relative;display:inline-flex;align-items:center;justify-content:center;width:42px;height:42px;padding:0;border:0;background:transparent;cursor:pointer;border-radius:50%;transition:background .15s}
.ring-btn:hover{background:#f2f7ff}
.ring-btn:focus-visible{outline:2px solid #1a73e8;outline-offset:1px}
.rating-gauge-svg{width:42px;height:42px;transform:rotate(-90deg);display:block}
.ring-track{fill:none;stroke:#e8edf5;stroke-width:3.5}
.ring-value{fill:none;stroke-width:3.5;stroke-linecap:round;transition:stroke-dashoffset .35s ease}
.ring-num{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-size:13px;font-weight:700;font-variant-numeric:tabular-nums;color:#a3aebd;pointer-events:none}
.ring-refresh{display:inline-flex;align-items:center;justify-content:center;width:20px;height:20px;padding:0;border:0;border-radius:50%;background:transparent;color:#b6c0cf;cursor:pointer;transition:background .15s,color .15s}
.ring-refresh:hover{background:#eef4fe;color:#1a73e8}
.ring-refresh svg{width:13px;height:13px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.ring-refresh.busy{color:#1a73e8}
.ring-refresh.busy svg{animation:ring-spin .9s linear infinite}
@keyframes ring-spin{to{transform:rotate(360deg)}}
.status-badge{display:inline-block;border-radius:3px;padding:2px 8px;font-size:12px;border:1px solid transparent}
.status-badge.s-onsale{background:#f0f9eb;color:#4caf50;border-color:#e1f3d8}
.status-badge.s-ready{background:#ecf5ff;color:#1a73e8;border-color:#d9ecff}
.status-badge.s-reviewing{background:#fdf6ec;color:#e6a23c;border-color:#faecd8}
.status-badge.s-rejected{background:#fef0f0;color:#e64545;border-color:#fde2e2}
.status-badge.s-offline,.status-badge.s-archived{background:#f4f4f5;color:#909399;border-color:#ececf0}
.numeric{text-align:right;font-variant-numeric:tabular-nums}
.numeric.warn{color:#e6a23c}
.out{color:#e64545}
.muted{color:#a3aebd}
.cat{color:#5a6a7d;font-size:12px;line-height:1.45;display:block;word-break:break-word}
.time{color:#8492a6;font-size:12px}
.note{color:#8492a6;font-size:12px}
.actions{display:flex;flex-direction:column;gap:5px;align-items:flex-start;white-space:nowrap}
.arow{display:flex;align-items:center;gap:10px;line-height:1.15}
.vsep{width:1px;height:11px;background:#dcdfe6;flex:0 0 auto}
.link{border:0;background:none;color:#24bdbc;cursor:pointer;font-size:13px;padding:0;display:inline-flex;align-items:center;gap:2px}
.link:disabled{opacity:.4;cursor:not-allowed}
.link:hover:not(:disabled){text-decoration:underline}
.more{position:relative}
.more-menu{position:fixed;background:#fff;border:1px solid #e4e8ee;border-radius:6px;box-shadow:0 8px 24px #1f2d3d26;z-index:3000;min-width:128px;padding:4px}
.more-menu a{display:block;padding:6px 10px;font-size:13px;color:#1f2d3d;border-radius:4px;text-decoration:none;white-space:nowrap}
.more-menu a:hover{background:#ecf5ff}
.more-menu a.danger{color:#e64545}
.editor-opening{position:fixed;inset:0;z-index:2500;background:#0f172a66;backdrop-filter:blur(2px);display:grid;place-items:center}
.editor-opening-box{background:#fff;border-radius:10px;padding:26px 34px;min-width:320px;box-shadow:0 16px 40px #0f172a33;display:flex;flex-direction:column;align-items:center;gap:8px}
.editor-opening-spinner{width:30px;height:30px;border:3px solid #dbe7f3;border-top-color:#1a73e8;border-radius:50%;animation:eospin .8s linear infinite;margin-bottom:4px}
@keyframes eospin{to{transform:rotate(360deg)}}
.editor-opening-title{font-size:14px;font-weight:600;color:#1f2d3d}
.editor-opening-sub{font-size:12px;color:#5a6a7d;max-width:320px;text-align:center;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.editor-opening-hint{font-size:11px;color:#909399}
.empty{text-align:center;padding:55px 20px;color:#909399}
.footer{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 2px 0;flex-shrink:0}
.footer-left{display:flex;align-items:center;gap:10px}
.footer-left span,.footer-right{font-size:13px;color:#5a6a7d}
.footer-hint{font-size:12px;color:#a3aebd}
/* ===== 概览条 + 评分图例（v2 M4/M10）===== */
.overview-strip{display:flex;align-items:center;flex-wrap:wrap;gap:8px;padding:8px 12px;margin-bottom:12px;background:#fff;border:1px solid #e4e8ee;border-radius:4px;font-size:13px;color:#5a6a7d;flex-shrink:0}
.overview-item strong{color:#1f2d3d}
.overview-sep{color:#c9cdd4}
.score-legend{margin-left:auto;display:inline-flex;align-items:center;gap:4px;font-size:12px;color:#8492a6}
.legend-dot{width:9px;height:9px;border-radius:50%;display:inline-block}
.legend-dot.good{background:#16803c}.legend-dot.mid{background:#1a73e8}.legend-dot.bad{background:#c73535}
.sel-badge{display:inline-flex;align-items:center;justify-content:center;min-width:18px;height:16px;padding:0 4px;border-radius:8px;background:#1a73e8;color:#fff;font-size:11px;line-height:1}
/* ===== 高级筛选 + 更多状态 + 批量/列设置菜单 ===== */
.advanced-filters{display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:10px 12px;margin-bottom:12px;background:#fff;border:1px dashed #dcdfe6;border-radius:4px;font-size:13px;color:#5a6a7d;flex-shrink:0}
.advanced-field{display:inline-flex;align-items:center;gap:6px}
.advanced-field select{border:1px solid #dcdfe6;border-radius:4px;padding:6px 8px;font-size:13px;background:#fff}
.advanced-hint{font-size:12px;color:#a3aebd}
.more-status{position:relative;display:inline-flex}
.more-tab{border-radius:16px}
.more-status-panel{position:absolute;left:0;top:calc(100% + 4px);z-index:20;display:flex;gap:6px;flex-wrap:wrap;background:#fff;border:1px solid #e4e8ee;border-radius:6px;box-shadow:0 8px 24px #1f2d3d26;padding:8px;min-width:220px}
.batch-wrap{position:relative}
.batch-menu{position:absolute;left:0;top:calc(100% + 4px);z-index:30;min-width:190px;background:#fff;border:1px solid #e4e8ee;border-radius:6px;box-shadow:0 8px 24px #1f2d3d26;padding:4px;display:flex;flex-direction:column}
.batch-item{display:flex;align-items:center;gap:6px;border:0;background:none;padding:7px 10px;font-size:13px;color:#1f2d3d;border-radius:4px;cursor:pointer;text-align:left;white-space:nowrap}
.batch-item:hover:not(:disabled){background:#ecf5ff}
.batch-item:disabled{opacity:.45;cursor:default}
.batch-item.danger{color:#e64545}
.column-settings{position:relative}
.column-settings-panel{position:absolute;left:0;top:calc(100% + 4px);z-index:30;min-width:180px;background:#fff;border:1px solid #e4e8ee;border-radius:6px;box-shadow:0 8px 24px #1f2d3d26;padding:8px;display:flex;flex-direction:column;gap:4px}
.column-check{display:flex;align-items:center;gap:6px;font-size:13px;color:#1f2d3d;cursor:pointer;white-space:nowrap}
/* ===== 表格密度 / 排序表头 / 截断（v2 M1：总宽 ≤1290px 一屏、行高 90–120px）===== */
.sort-btn{border:0;background:none;font:inherit;font-weight:600;color:inherit;cursor:pointer;padding:0;display:inline-flex;align-items:center;gap:2px}
.sort-btn:hover{color:#1a73e8}
.sort-btn:focus-visible{outline:2px solid #1a73e8;outline-offset:1px}
.thead-legend{margin-left:4px;font-size:11px;font-weight:400;color:#a3aebd}
.product-cell{min-width:0}
.product-sub-ids{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
td.cat-cell{text-overflow:ellipsis}
.col-category .cat{overflow:hidden;text-overflow:ellipsis;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;word-break:break-word}
.col-time{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.more-menu a[disabled]{opacity:.45;pointer-events:none}
/* ===== 窄屏 ≤1100px：优先隐藏次要列 + 工具栏换行（QA P1 返修）=====
 * 隐藏优先级（与列设置无关，仅窄屏 CSS）：类目/时间/店铺/发布人员/备注/销量/分组全隐；
 * 核心列（勾选/产品信息/评分/优化/状态/价格/库存/操作）保留；表格 minWidth 下限降到 720px，
 * 1024 视口下核心列总宽约 36+220+86+96+88+112+142+168=948px 靠保底横滚兜底，不截断库存/价格数字。 */
@media (max-width:1100px){
  .col-category,.col-time,.col-store,.col-publisher,.col-note,.col-sales,.col-group{display:none}
  table{min-width:720px !important}
  .toolbar-right{flex-wrap:wrap}
  .search input{width:140px}
  .bcs-wh-name{max-width:64px}
}
.footer-right-group{display:flex;align-items:center;gap:14px}
.pager{display:flex;align-items:center;gap:4px}
.pg{min-width:26px;height:26px;padding:0 6px;border:1px solid #dcdfe6;background:#fff;border-radius:4px;color:#1f2d3d;font-size:13px;line-height:1;cursor:pointer;transition:border-color .15s,color .15s}
.pg:hover:not(:disabled){border-color:#24bdbc;color:#24bdbc}
.pg:disabled{opacity:.4;cursor:not-allowed}
.pg-info{font-size:13px;color:#5a6a7d;padding:0 4px;white-space:nowrap}
.pg-size{height:26px;border:1px solid #dcdfe6;border-radius:4px;background:#fff;color:#1f2d3d;font-size:13px;padding:0 4px;cursor:pointer}
.overlay{position:fixed;inset:0;background:#1f2d3d8c;z-index:100;display:grid;place-items:center;padding:24px}
.dialog{width:min(680px,94vw);max-height:90vh;overflow:auto;background:white;border-radius:8px;display:flex;flex-direction:column}
.dialog>header{display:flex;align-items:center;justify-content:space-between;padding:16px 20px;border-bottom:1px solid #ebeef5}
.dialog h2{font-size:16px;font-weight:700}
.x{border:0;background:none;font-size:22px;line-height:1;color:#8492a6;cursor:pointer}
.dialog-body{padding:18px 20px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.field{display:flex;flex-direction:column;gap:6px;font-size:12px;color:#8492a6}
.field.full{grid-column:1 / -1;margin-top:12px}
.field input,.field select,.field textarea{border:1px solid #dcdfe6;border-radius:4px;padding:8px 10px;font-size:13px;color:#1f2d3d;background:white}
.field textarea:disabled{background:#f5f7fa;color:#8492a6}
.hint{font-size:12px;color:#8492a6;margin-top:12px}
.dialog-foot{display:flex;justify-content:flex-end;gap:10px;padding:14px 20px;border-top:1px solid #ebeef5}
.detail-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;font-size:13px}
.detail-grid .full{grid-column:1 / -1}
.detail-grid>div{display:flex;flex-direction:column;gap:4px}
.detail-grid span{color:#8492a6;font-size:12px}
.detail-status-block{border:1px solid #e4e8ee;border-radius:6px;padding:10px 12px;background:#fbfcfe}
.spin{animation:spin .9s linear infinite}
@keyframes spin{from{transform:rotate(0)}to{transform:rotate(360deg)}}
input:focus,select:focus,textarea:focus{outline:none;border-color:#1a73e8;box-shadow:0 0 0 2px #1a73e81f}
.bcs-price{display:flex;flex-direction:column;gap:3px;white-space:nowrap}
.bcs-price-lines{display:flex;flex-direction:column;gap:3px}
.bcs-price-row{display:flex;gap:8px;align-items:baseline;font-size:12px}
.bcs-price-label{color:#666;min-width:56px}
.bcs-price-value{color:#222;font-weight:600}
.bcs-old-value{color:#909399;text-decoration:line-through}
.bcs-ellipsis{display:inline-block;max-width:88px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;vertical-align:bottom}
.bcs-price-foot{display:flex;align-items:center;gap:8px;margin-top:2px}
.bcs-index{display:inline-flex;align-items:center;gap:3px;font-size:12px}
.bcs-index.super{color:#0b6b2e;font-weight:600}
.bcs-index.good{color:#00b42a}
.bcs-index.mid{color:#ff7d00}
.bcs-index.bad{color:#f53c14}
.status-col{white-space:nowrap;overflow:hidden}
.promo-entry{display:block;max-width:100%;margin:3px 0 0;padding:0;border:0;background:none;font:inherit;font-size:11px;line-height:1.3;color:#5a6a7d;text-align:left;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.promo-entry:hover .promo-link{text-decoration:underline}
.promo-link{color:#1a73e8}
.bcs-no-index{font-size:12px;color:#c9cdd4}
/* td 保持 table-cell，vertical-align:middle 才能在整行高度内上下居中；列内排版交给内层 flex。 */
.bcs-stock{position:relative;vertical-align:middle;white-space:nowrap;font-size:12px;padding:10px;text-align:center}
.bcs-stock-inner{display:flex;flex-direction:column;align-items:center;gap:3px}
th.stock-col{padding-left:10px;padding-right:10px;text-align:center}
.bcs-stock-total{display:flex;align-items:center;justify-content:center;gap:4px;padding-right:0;font-size:13px;font-weight:600;color:#222}
.bcs-stock-total .out{color:#f53c14}
.bcs-stock-edit{position:static;display:inline-flex;align-items:center;justify-content:center;color:#86909c;background:none;border:0;cursor:pointer;padding:2px;margin-left:0;flex:0 0 auto}
.bcs-stock-edit:hover{color:#1a73e8}
.bcs-stock-warehouse{display:flex;gap:6px;align-items:baseline;justify-content:center;padding-right:0}
.bcs-wh-name{flex:0 1 auto;min-width:0;color:#666;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bcs-wh-num{flex:0 0 auto;color:#222;font-weight:600;margin-left:0}
.bcs-stock-more{align-self:center;color:#1a73e8;background:none;border:0;cursor:pointer;font-size:12px;padding:0}
.bcs-stock-dialog{width:min(760px,94vw)}
.bcs-stock-dialog .dialog-body{padding:10px 24px 8px}
.bcs-stock-input-wrap{display:flex;align-items:center;width:calc(100% - 20px);height:36px;margin:0 auto;padding:0;gap:0;border:1px solid #c9cdd4;border-radius:4px;background:#fff;box-sizing:border-box}
.bcs-stock-input{flex:1 1 auto;width:100%;min-width:0;height:34px;padding:0 12px;border:0;border-radius:0;text-align:left;background:transparent;font-size:13px;color:#333;box-sizing:border-box}
.bcs-stock-input::placeholder{color:#c9cdd4}
.bcs-stock-input:disabled{background:transparent}
.bcs-stock-unit{flex:0 0 55px;text-align:center;color:#333;font-size:13px}
.bcs-stock-meta{display:flex;gap:18px;flex-wrap:wrap;padding:10px 24px 0;font-size:13px;color:#333}
.bcs-stock-table{width:100%;min-width:0;border-collapse:collapse;table-layout:fixed;font-size:13px}
.bcs-stock-table th{text-align:center;color:#666;font-weight:600;font-size:14px;line-height:22px;padding:16px 0;border-bottom:1px solid #e5e6eb}
.bcs-stock-table td{padding:16px 0;border-bottom:1px solid #f2f3f5;vertical-align:middle}
.bcs-stock-table td.bcs-stock-store,.bcs-stock-table td.bcs-stock-wh{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;padding-left:16px;padding-right:16px}
.bcs-stock-wh{color:#333}
.bcs-stock-total-cell{text-align:center;vertical-align:middle;font-weight:700}
.bcs-stock-table .empty{text-align:center;color:#86909c;padding:18px 8px}
/* 修改库存弹窗（参照 BCS 目标图）：约 680px、带完整边框的四列表格，文字全部居中；仅作用于编辑弹窗，不影响「库存明细」。 */
.bcs-stock-edit-dialog{width:min(680px,94vw)}
.bcs-stock-edit-dialog .dialog-body{padding:12px 24px 14px}
.bcs-stock-edit-dialog .dialog-foot{padding:12px 20px 16px;gap:8px}
.bcs-stock-edit-dialog .dialog-foot .btn{padding:6px 18px;font-size:13px;border-radius:4px}
.bcs-stock-edit-dialog .dialog-foot .btn:not(.primary){border-color:#1a73e8;color:#1a73e8;background:#fff}
.bcs-stock-edit-dialog .dialog-foot .btn:not(.primary):hover:not(:disabled){background:#eaf2fe}
.bcs-stock-edit-dialog .bcs-stock-meta{padding:10px 24px 0;font-size:12px;color:#86909c}
.bcs-stock-edit-table{border:1px solid #d9dee6;border-radius:2px}
.bcs-stock-edit-table th{background:#f2f4f7;color:#333;font-weight:600;font-size:13px;line-height:20px;padding:10px 8px;border:1px solid #d9dee6;text-align:center}
.bcs-stock-edit-table td{padding:12px 8px;border:1px solid #d9dee6;text-align:center;vertical-align:middle}
.bcs-stock-edit-table td.bcs-stock-store,.bcs-stock-edit-table td.bcs-stock-wh{padding-left:8px;padding-right:8px;text-align:center}
.bcs-stock-edit-table .bcs-stock-input-wrap{width:min(150px,86%);height:32px;border-color:#c9cdd4}
.bcs-stock-edit-table .bcs-stock-input{height:30px;padding:0 10px;text-align:left}
.bcs-stock-edit-table .bcs-stock-unit{flex:0 0 34px;font-size:13px;color:#333}
.bcs-stock-edit-table .bcs-stock-total-cell{text-align:center;font-weight:700}
.bcs-stock-edit-table .empty{text-align:center;color:#86909c}
.store-notice{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:8px 12px;margin-bottom:10px;border:1px solid #bfe3c6;background:#f0f9eb;color:#2f6b3a;border-radius:6px;font-size:13px}
.store-notice-warn{border-color:#f5dab1;background:#fdf6ec;color:#8a5a12}
.sync-report{padding:8px 12px;margin-bottom:10px;border:1px solid #d9dee6;background:#f7f8fa;border-radius:6px;font-size:12px;color:#333}
.sync-report-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:4px}
.sync-report ul{margin:0;padding-left:18px;line-height:1.7}
</style>
