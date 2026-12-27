<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import {
  ChevronDown,
  ChevronUp,
  CirclePlus,
  Copy,
  Download,
  Loader2,
  Lock,
  Radar,
  RefreshCw,
  RotateCcw,
  Search,
  Ticket,
  Unlock,
  Upload,
} from 'lucide-vue-next'
import {
  addKickBatch as addKickBatchApi,
  batchCareStatus,
  cancelPatrolRun,
  createPatrolRun,
  dispenseProduct,
  exportProducts,
  getExchangeRate,
  getPatrolRun,
  getProductCounts,
  getProductOffers,
  getProducts,
  getShops,
  updateCareStatus,
} from '../api/patrol'
import type {
  ExchangeRate,
  PatrolOffer,
  PatrolProductRow,
  PatrolProductsQuery,
  PatrolProgressItem,
  PatrolRun,
  PriceSortField,
  ShopOption,
  SortDir,
} from '../types'
import {
  calculateDifference,
  copyText,
  displayValue,
  exchangeRateRubPerCny,
  extractErrorText,
  isOnSale,
  normalizeName,
  PATROL_STAOS_OPTIONS,
  PATROL_STATUS_OPTIONS,
  PAS_OPTIONS,
  CARE_STATUS_OPTIONS,
  patrolStatusMeta,
  productFilterMeta,
  resolveShopName,
  shopLabel,
  STATUS_TABS,
  triggerBlobDownload,
  trimOrNull,
} from '../utils'
import { toast } from '@/shared/toast'
import '../patrol.css'
import BatchSearchInput from '../components/BatchSearchInput.vue'
import ComplaintDialog from '../components/ComplaintDialog.vue'
import KickFollowDrawer from '../components/KickFollowDrawer.vue'
import PatrolDetailDialog from '../components/PatrolDetailDialog.vue'
import PatrolModeDialog from '../components/PatrolModeDialog.vue'
import PatrolPagination from '../components/PatrolPagination.vue'
import PatrolProgressDialog from '../components/PatrolProgressDialog.vue'
import PriceDialog from '../components/PriceDialog.vue'
import ShopSelect from '../components/ShopSelect.vue'
import SyncGoodsDialog from '../components/SyncGoodsDialog.vue'
import TaskMonitor from '../components/TaskMonitor.vue'

/* ----------------------------- 基础数据 ----------------------------- */

const shops = ref<ShopOption[]>([])
const exchangeRate = ref<ExchangeRate | null>(null)
const rows = ref<PatrolProductRow[]>([])
const total = ref(0)
const counts = ref<Record<string, number>>({})
const loading = ref(false)
const selectedIds = ref<Array<string | number>>([])
const expanded = ref(false)
const exporting = ref(false)
const copyBatchLoading = ref(false)
const copyingSkuId = ref<string | number | null>(null)
const careBusyIds = ref<string[]>([])
const kickBusyIds = ref<string[]>([])

const form = reactive({
  offerId: '',
  skus: '',
  name: '',
  patrolStatus: '',
  patrolStaos: '',
  pas: '',
  careStatus: '',
})

const query = reactive({
  shopId: null as string | number | null,
  filter: 'ALL',
  pageNum: 1,
  pageSize: 10,
  sortBy: null as PriceSortField | null,
  sortDir: null as SortDir | null,
  offerId: null as string | null,
  skus: null as string | null,
  name: null as string | null,
  patrolStatus: null as string | null,
  patrolStaos: null as string | null,
  pas: null as string | null,
  careStatus: null as string | null,
})

let listSeq = 0

const shopOptions = computed(() => shops.value.map((shop) => ({ value: shop.id, label: shopLabel(shop) })))
const rubPerCny = computed(() => exchangeRateRubPerCny(exchangeRate.value))

const selectedRows = computed(() => {
  const map = new Map(rows.value.map((row) => [String(row.id), row]))
  return selectedIds.value
    .map((id) => map.get(String(id)))
    .filter((row): row is PatrolProductRow => Boolean(row))
})

const allSelected = computed(
  () => rows.value.length > 0 && rows.value.every((row) => selectedIds.value.some((id) => String(id) === String(row.id))),
)
const someSelected = computed(() => selectedRows.value.length > 0 && !allSelected.value)

/* ----------------------------- 加载 ----------------------------- */

async function loadShops() {
  try {
    shops.value = await getShops()
  } catch {
    shops.value = []
  }
}

async function loadExchangeRate() {
  try {
    exchangeRate.value = await getExchangeRate()
  } catch {
    exchangeRate.value = null
  }
}

function buildQueryParams(): PatrolProductsQuery {
  const params: PatrolProductsQuery = {
    page: query.pageNum,
    pageSize: query.pageSize,
    status: query.filter,
  }
  if (query.shopId != null && query.shopId !== '') params.shopId = query.shopId
  if (query.offerId) params.offerId = query.offerId
  if (query.skus) params.skus = query.skus
  if (query.name) params.name = normalizeName(query.name)
  if (query.patrolStatus) params.patrolStatus = query.patrolStatus
  if (query.patrolStaos) params.patrolStaos = query.patrolStaos
  if (query.pas) params.pas = query.pas
  if (query.careStatus) params.careStatus = query.careStatus
  if (query.sortBy && query.sortDir) {
    params.sortBy = query.sortBy
    params.sortDir = query.sortDir
  }
  return params
}

async function loadCounts() {
  try {
    counts.value = await getProductCounts(query.shopId)
  } catch {
    /* 计数失败不阻塞列表 */
  }
}

async function getList() {
  const mySeq = ++listSeq
  loading.value = true
  selectedIds.value = []
  try {
    const data = await getProducts(buildQueryParams())
    if (mySeq !== listSeq) return
    rows.value = data.items || []
    total.value = Number(data.total || 0)
    if (query.pageNum === 1) loadCounts()
  } catch (e) {
    if (mySeq === listSeq) toast(extractErrorText(e, '获取商品列表失败'), 'error')
  } finally {
    if (mySeq === listSeq) loading.value = false
  }
}

onMounted(async () => {
  await Promise.all([loadShops(), loadExchangeRate()])
  await getList()
})

/* ----------------------------- 筛选 / 分页 / 页签 ----------------------------- */

function applyPasDerived() {
  if (String(query.pas ?? '') === '0' && !query.patrolStaos) query.patrolStaos = '2'
}

function handleSearch() {
  query.offerId = trimOrNull(form.offerId)
  query.skus = trimOrNull(form.skus)
  query.name = trimOrNull(form.name)
  query.patrolStatus = trimOrNull(form.patrolStatus)
  query.patrolStaos = trimOrNull(form.patrolStaos)
  query.pas = trimOrNull(form.pas)
  query.careStatus = trimOrNull(form.careStatus)
  applyPasDerived()
  query.pageNum = 1
  getList()
}

function resetQuery() {
  expanded.value = false
  form.offerId = ''
  form.skus = ''
  form.name = ''
  form.patrolStatus = ''
  form.patrolStaos = ''
  form.pas = ''
  form.careStatus = ''
  query.offerId = null
  query.skus = null
  query.name = null
  query.patrolStatus = null
  query.patrolStaos = null
  query.pas = null
  query.careStatus = null
  query.sortBy = null
  query.sortDir = null
  query.filter = 'ALL'
  query.pageNum = 1
  getList()
}

function onShopChange(value: string | number | null) {
  query.shopId = value ?? null
  query.pageNum = 1
  getList()
}

function onTabClick(value: string) {
  if (query.filter === value) return
  query.filter = value
  // Lotmi 分支：切换状态页签时清空七个普通查询条件（界面输入保留）
  query.offerId = null
  query.skus = null
  query.name = null
  query.patrolStatus = null
  query.patrolStaos = null
  query.pas = null
  query.careStatus = null
  applyPasDerived()
  query.pageNum = 1
  getList()
}

function onPageChange(page: number, size: number) {
  query.pageNum = page
  query.pageSize = size
  getList()
}

function refreshList() {
  getList()
}

function setPatrolPriceSort(by: PriceSortField, dir: SortDir) {
  if (query.sortBy === by && query.sortDir === dir) {
    query.sortBy = null
    query.sortDir = null
  } else {
    query.sortBy = by
    query.sortDir = dir
  }
  query.pageNum = 1
  getList()
}

function hasCount(key: string): boolean {
  const value = counts.value?.[key]
  return value !== undefined && value !== null
}

function formatCount(value: unknown): string {
  const n = Number(value)
  if (!Number.isFinite(n)) return ''
  return n > 9999 ? '9999+' : String(n)
}

/* ----------------------------- 选择 ----------------------------- */

function isSelected(id: string | number): boolean {
  return selectedIds.value.some((item) => String(item) === String(id))
}

function toggleRow(id: string | number, checked: boolean) {
  if (checked) {
    if (!isSelected(id)) selectedIds.value = [...selectedIds.value, id]
  } else {
    selectedIds.value = selectedIds.value.filter((item) => String(item) !== String(id))
  }
}

function toggleAll(checked: boolean) {
  selectedIds.value = checked ? rows.value.map((row) => row.id) : []
}

/* ----------------------------- 表格展示辅助 ----------------------------- */

function shopNameOf(row: PatrolProductRow): string {
  return row.shopName || resolveShopName(shops.value, row.shopId)
}

function ozonProductUrl(row: PatrolProductRow): string {
  if (row.sku == null || String(row.sku).trim() === '') return ''
  return `https://www.ozon.ru/product/${row.sku}`
}

function hasPatrolPrice(row: PatrolProductRow): boolean {
  return row.patrolMin != null && row.patrolMin !== ''
}

function careBusy(id: string | number): boolean {
  return careBusyIds.value.includes(String(id))
}

function kickBusy(id: string | number): boolean {
  return kickBusyIds.value.includes(String(id))
}

/* ----------------------------- 小黑盒 ----------------------------- */

async function toggleCare(row: PatrolProductRow) {
  const key = String(row.id)
  if (careBusyIds.value.includes(key)) return
  const prev = row.careStatus
  const next: '1' | '0' = prev === '1' ? '0' : '1'
  row.careStatus = next
  careBusyIds.value = [...careBusyIds.value, key]
  try {
    await updateCareStatus(row.id, next)
    toast(next === '1' ? '放入小黑盒成功' : '移除小黑盒成功', 'success')
  } catch (e) {
    row.careStatus = prev
    toast(extractErrorText(e, '操作失败，请稍后重试'), 'error')
  } finally {
    careBusyIds.value = careBusyIds.value.filter((item) => item !== key)
  }
}

async function batchCare(status: '1' | '0') {
  const list = selectedRows.value
  if (!list.length) {
    toast('请至少选择一个商品！', 'warning')
    return
  }
  const ids = list.map((row) => row.id)
  try {
    const res = await batchCareStatus(ids, status)
    const n = Number(res?.updated ?? ids.length)
    toast(status === '1' ? `已加入小黑盒 ${n} 条` : `移出小黑盒 ${n} 条`, 'success')
    getList()
  } catch (e) {
    toast(extractErrorText(e, '操作失败，请稍后重试'), 'error')
  }
}

/* ----------------------------- 复制 SKU ----------------------------- */

async function fetchOfferSkuText(id: string | number): Promise<string> {
  const res = await getProductOffers(id)
  return (res.items || [])
    .map((offer) => (offer.sku == null ? '' : String(offer.sku).trim()))
    .filter(Boolean)
    .join('\n')
}

async function copyFollowSkus(row: PatrolProductRow) {
  if (copyingSkuId.value != null) return
  copyingSkuId.value = row.id
  try {
    const text = await fetchOfferSkuText(row.id)
    if (!text) {
      toast('暂无SKU可复制', 'warning')
      return
    }
    const ok = await copyText(text)
    if (ok) toast(`已复制 ${text.split('\n').length} 个SKU`, 'success')
    else toast('复制失败，请手动复制', 'error')
  } catch {
    toast('复制失败，请稍后重试', 'error')
  } finally {
    copyingSkuId.value = null
  }
}

async function copyFollowSkusBatch() {
  if (copyBatchLoading.value) return
  const list = selectedRows.value
  if (!list.length) {
    toast('请至少选择一个商品！', 'warning')
    return
  }
  copyBatchLoading.value = true
  const chunks: string[] = []
  let failed = false
  try {
    for (const row of list) {
      if (String(row.patrolStaos) !== '2') continue
      if (row.id == null) {
        failed = true
        break
      }
      try {
        const text = await fetchOfferSkuText(row.id)
        if (text) chunks.push(text)
      } catch {
        failed = true
        break
      }
    }
  } finally {
    copyBatchLoading.value = false
  }
  if (failed) {
    toast('复制失败，请稍后重试', 'error')
    return
  }
  const text = chunks.join('\n')
  if (!text) {
    toast('暂无SKU可复制', 'warning')
    return
  }
  const ok = await copyText(text)
  if (ok) toast(`已复制 ${text.split('\n').length} 个SKU`, 'success')
  else toast('复制失败，请手动复制', 'error')
}

/* ----------------------------- 摆脱跟卖 ----------------------------- */

async function dispense(row: PatrolProductRow) {
  const pid = row.productId
  if (pid == null || (pid as unknown) === '' || Number(pid) === 0) {
    toast('因当前商品状态问题，不可摆脱跟卖！', 'warning')
    return
  }
  try {
    await dispenseProduct(row.id)
    toast('摆脱已提交，可Ozon商家后台查看商品卡片型号确认是否成功！', 'success')
  } catch (e) {
    toast(extractErrorText(e, '摆脱跟卖提交失败，请稍后重试'), 'error')
  }
}

/* ----------------------------- 导出 ----------------------------- */

const monitorRef = ref<InstanceType<typeof TaskMonitor> | null>(null)
const refreshTimers: Array<ReturnType<typeof setTimeout>> = []

function scheduleMonitorRefresh(delay: number) {
  const timer = setTimeout(() => {
    refreshMonitor()
  }, delay)
  refreshTimers.push(timer)
}

function refreshMonitor() {
  monitorRef.value?.refresh()
}

async function exportSelected() {
  if (exporting.value) return
  const list = selectedRows.value
  if (!list.length) {
    toast('请至少选择一个商品！', 'warning')
    return
  }
  if (list.some((row) => row.id == null || row.shopId == null || row.shopId === '')) {
    toast('勾选商品缺少店铺信息，请刷新列表后重试', 'warning')
    return
  }
  exporting.value = true
  try {
    const res = await exportProducts({ scope: 'selected', ids: list.map((row) => row.id) })
    triggerBlobDownload(res.blob, res.filename || `CoSelling_${Date.now()}.csv`)
  } catch (e) {
    toast(extractErrorText(e, '导出任务提交失败'), 'error')
  } finally {
    exporting.value = false
  }
}

async function exportAll() {
  if (exporting.value) return
  exporting.value = true
  try {
    const res = await exportProducts({ scope: 'all', query: buildQueryParams() })
    triggerBlobDownload(res.blob, res.filename || `CoSelling_${Date.now()}.csv`)
    toast('导出任务已提交，完成后可在任务监控中下载！', 'success')
    refreshMonitor()
    scheduleMonitorRefresh(1000)
  } catch (e) {
    toast(extractErrorText(e, '导出任务提交失败'), 'error')
  } finally {
    exporting.value = false
  }
}

/* ----------------------------- 加入踢跟卖 ----------------------------- */

async function addKickBatch() {
  const list = selectedRows.value
  if (!list.length) {
    toast('请先勾选商品！', 'warning')
    return
  }
  const inSale = list.filter(isOnSale)
  if (!inSale.length) {
    toast('所选商品均非『销售中』，无法加入踢跟卖！', 'warning')
    return
  }
  try {
    const res = await addKickBatchApi(inSale.map((row) => row.id))
    let text = `成功加入 ${res.added} 条`
    if (res.duplicates > 0) text += `，已在列表 ${res.duplicates} 条`
    const skippedTotal = res.skipped + (list.length - inSale.length)
    if (skippedTotal > 0) text += `，跳过非在售/无效 ${skippedTotal} 条`
    toast(text, res.added > 0 ? 'success' : 'warning')
  } catch (e) {
    toast(extractErrorText(e, '加入失败，请稍后重试'), 'error')
  }
}

async function addKickSingle(row: PatrolProductRow) {
  if (!isOnSale(row)) {
    toast('当前商品非『销售中』，不可加入踢跟卖（仅销售中商品可加入）！', 'error')
    return
  }
  if (kickBusy(row.id)) return
  const key = String(row.id)
  kickBusyIds.value = [...kickBusyIds.value, key]
  try {
    const res = await addKickBatchApi([row.id])
    if (res.added > 0) toast('已加入踢跟卖列表', 'success')
    else if (res.duplicates > 0) toast('该商品已在踢跟卖列表中', 'warning')
    else toast('该商品暂无法加入（可能已下架或状态变化）', 'warning')
  } catch (e) {
    toast(extractErrorText(e, '加入失败，请稍后重试'), 'error')
  } finally {
    kickBusyIds.value = kickBusyIds.value.filter((item) => item !== key)
  }
}

/* ----------------------------- 巡查方式 / 进度 ----------------------------- */

const modeVisible = ref(false)
const modeItems = ref<PatrolProductRow[]>([])
const progressVisible = ref(false)
const progress = reactive({
  runId: null as string | number | null,
  skuList: [] as PatrolProgressItem[],
  percent: 0,
  completed: 0,
  total: 0,
  phase: 'running' as 'running' | 'done' | 'failed' | 'cancelled' | 'aborted',
  alert: '',
  verificationMessage: '',
  stopping: false,
})
let runPollTimer: ReturnType<typeof setTimeout> | null = null
let runPollSeq = 0
let runPollFails = 0
let runAutoCloseTimer: ReturnType<typeof setTimeout> | null = null

function openPatrolMode(items: PatrolProductRow[]) {
  if (progressVisible.value && progress.phase === 'running') {
    toast('当前已有巡查任务进行中，请稍后再试', 'warning')
    return
  }
  const list = items || []
  if (!list.length) {
    toast('请至少选择一个商品！', 'warning')
    return
  }
  const valid = list.filter((row) => row && row.sku != null && String(row.sku).trim() !== '')
  if (!valid.length) {
    toast('所选商品缺少 SKU，无法巡查！', 'warning')
    return
  }
  if (valid.length < list.length) toast(`已跳过 ${list.length - valid.length} 个缺少 SKU 的商品`, 'warning')
  modeItems.value = valid
  modeVisible.value = true
}

function onSelectMode(mode: 'popup' | 'tab') {
  if (mode === 'popup') {
    toast('小窗口插件暂未适配，请使用独立浏览器查询', 'info')
    return
  }
  modeVisible.value = false
  startTabRun(modeItems.value)
}

function stopRunPolling() {
  if (runPollTimer) {
    clearTimeout(runPollTimer)
    runPollTimer = null
  }
  runPollSeq += 1
}

async function startTabRun(items: PatrolProductRow[]) {
  const skuList: PatrolProgressItem[] = items.map((row) => ({
    productId: row.id,
    sku: String(row.sku).trim(),
    status: 'pending',
    error: '',
  }))
  if (runAutoCloseTimer) {
    clearTimeout(runAutoCloseTimer)
    runAutoCloseTimer = null
  }
  stopRunPolling()
  Object.assign(progress, {
    runId: null,
    skuList,
    percent: 0,
    completed: 0,
    total: skuList.length,
    phase: 'running',
    alert: '',
    verificationMessage: '',
    stopping: false,
  })
  progressVisible.value = true
  runPollFails = 0
  try {
    const res = await createPatrolRun({
      productIds: items.map((row) => row.id),
      scope: 'selected',
      driver: 'browser_tab',
    })
    progress.runId = res.runId
    scheduleRunPoll(0)
  } catch (e) {
    progress.phase = 'failed'
    progress.alert = extractErrorText(e, '巡查任务提交失败，请稍后重试')
  }
}

function scheduleRunPoll(delay = 1000) {
  if (runPollTimer) {
    clearTimeout(runPollTimer)
    runPollTimer = null
  }
  const mySeq = ++runPollSeq
  runPollTimer = setTimeout(async () => {
    runPollTimer = null
    if (mySeq !== runPollSeq || !progressVisible.value || progress.phase !== 'running' || progress.runId == null) return
    try {
      const run = await getPatrolRun(progress.runId)
      if (mySeq !== runPollSeq) return
      runPollFails = 0
      handleRunUpdate(run)
    } catch (e) {
      if (mySeq !== runPollSeq) return
      runPollFails += 1
      if (runPollFails >= 3) {
        progress.phase = 'failed'
        progress.alert = extractErrorText(e, '巡查进度查询失败，请稍后重试')
        return
      }
      scheduleRunPoll(1000)
    }
  }, delay)
}

function handleRunUpdate(run: PatrolRun) {
  const status = String(run.status || 'running')
  const runItems = Array.isArray(run.items) ? run.items : []
  for (const item of runItems) {
    const target = progress.skuList.find(
      (entry) =>
        (item.productId != null && entry.productId != null && String(entry.productId) === String(item.productId)) ||
        (item.sku != null && String(item.sku) === entry.sku),
    )
    if (target) {
      target.status = String(item.status || 'pending')
      target.error = item.error ? String(item.error) : ''
    }
  }
  const runTotal = Number(run.total ?? progress.total)
  if (Number.isFinite(runTotal) && runTotal > 0) progress.total = runTotal
  const completedFromItems = progress.skuList.filter((entry) =>
    ['success', 'failed', 'skipped'].includes(entry.status),
  ).length
  progress.completed = Number(run.processed ?? completedFromItems)
  const percent = Number(run.percent)
  progress.percent = Number.isFinite(percent)
    ? percent
    : progress.total
      ? Math.round((progress.completed / progress.total) * 100)
      : 0

  if (status === 'waiting_verification') {
    const verification = run.verification
    progress.verificationMessage =
      (verification?.message && String(verification.message).trim()) ||
      run.message ||
      '检测到需要人工验证，请在 ERP 独立浏览器窗口中完成验证。'
    progress.phase = 'running'
    scheduleRunPoll(1000)
    return
  }
  if (status === 'queued' || status === 'running') {
    progress.verificationMessage = ''
    progress.phase = 'running'
    scheduleRunPoll(1000)
    return
  }

  stopRunPolling()
  progress.verificationMessage = ''
  const failedCount = Number(
    run.failedCount ?? progress.skuList.filter((entry) => entry.status === 'failed').length,
  )
  if (status === 'cancelled') {
    progress.phase = 'cancelled'
    progress.alert = '已停止，未完成的商品已跳过'
  } else if (status === 'completed' && failedCount === 0) {
    progress.phase = 'done'
    progress.percent = 100
    progress.alert = ''
  } else {
    progress.phase = 'failed'
    progress.alert =
      failedCount > 0
        ? `有 ${failedCount} 个商品巡查失败，详见下方明细`
        : run.error || run.message || (status === 'partial' ? '部分商品巡查失败' : '巡查失败')
  }
  getList()
  if (progress.phase === 'done') {
    runAutoCloseTimer = setTimeout(() => {
      runAutoCloseTimer = null
      closeProgress()
    }, 600)
  }
}

async function stopPatrol() {
  if (progress.phase !== 'running' || progress.stopping) return
  progress.stopping = true
  stopRunPolling()
  if (runAutoCloseTimer) {
    clearTimeout(runAutoCloseTimer)
    runAutoCloseTimer = null
  }
  progress.phase = 'cancelled'
  progress.alert = '已停止，未完成的商品已跳过'
  progress.verificationMessage = ''
  for (const item of progress.skuList) {
    if (['pending', 'fetching', 'waiting_verification'].includes(item.status)) item.status = 'skipped'
  }
  const completedFromItems = progress.skuList.filter((entry) =>
    ['success', 'failed', 'skipped'].includes(entry.status),
  ).length
  progress.completed = Math.max(progress.completed, completedFromItems)
  progress.percent = progress.total ? Math.round((progress.completed / progress.total) * 100) : 100
  try {
    if (progress.runId != null) await cancelPatrolRun(progress.runId)
  } catch {
    /* 忽略停止接口失败 */
  }
  progress.stopping = false
  getList()
}

function closeProgress() {
  stopRunPolling()
  if (runAutoCloseTimer) {
    clearTimeout(runAutoCloseTimer)
    runAutoCloseTimer = null
  }
  progressVisible.value = false
  if (progress.phase === 'running') progress.phase = 'cancelled'
}

/* ----------------------------- 详情 / 投诉 ----------------------------- */

const detailVisible = ref(false)
const detailRow = ref<PatrolProductRow | null>(null)
const complaintVisible = ref(false)
const complaint = reactive<{ sku: string; offers: PatrolOffer[]; proofUrl: string }>({
  sku: '',
  offers: [],
  proofUrl: '',
})

function openDetail(row: PatrolProductRow) {
  detailRow.value = row
  detailVisible.value = true
}

function openComplaint(payload: { sku: string; offers: PatrolOffer[]; proofUrl: string }) {
  complaint.sku = payload.sku
  complaint.offers = payload.offers || []
  complaint.proofUrl = payload.proofUrl || ''
  complaintVisible.value = true
}

/* ----------------------------- 改价 / 同步 / 踢跟卖抽屉 ----------------------------- */

const priceVisible = ref(false)
const priceRow = ref<PatrolProductRow | null>(null)
const syncVisible = ref(false)
const kickVisible = ref(false)

function openPrice(row: PatrolProductRow) {
  priceRow.value = row
  priceVisible.value = true
}

function openSyncDialog() {
  syncVisible.value = true
}

function onSyncSubmitted() {
  refreshMonitor()
  scheduleMonitorRefresh(2000)
}

function openKickDrawer() {
  kickVisible.value = true
}

onBeforeUnmount(() => {
  stopRunPolling()
  if (runAutoCloseTimer) clearTimeout(runAutoCloseTimer)
  for (const timer of refreshTimers) clearTimeout(timer)
})
</script>

<template>
  <div class="patrol-page">
    <!-- 筛选区 -->
    <div class="pt-card pt-filter-card">
      <div class="pt-filter" :class="{ 'is-expanded': expanded }">
        <div class="pt-filter-grid" :class="{ 'is-collapsed': !expanded }">
          <div class="pt-filter-item">
            <ShopSelect
              v-model="query.shopId"
              :options="shopOptions"
              placeholder="请选择店铺"
              @change="onShopChange"
            />
          </div>
          <div class="pt-filter-item">
            <BatchSearchInput v-model="form.offerId" label="货号" @enter="handleSearch" />
          </div>
          <div class="pt-filter-item">
            <BatchSearchInput v-model="form.skus" label="SKU" @enter="handleSearch" />
          </div>
          <div class="pt-filter-item">
            <input
              v-model="form.name"
              class="pt-input"
              type="text"
              placeholder="请输入商品名称"
              aria-label="商品名称"
              @keyup.enter="handleSearch"
            />
          </div>
          <div class="pt-filter-item">
            <select v-model="form.patrolStatus" class="pt-select" aria-label="巡查状态">
              <option value="">请选择巡查状态</option>
              <option v-for="opt in PATROL_STATUS_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
            </select>
          </div>
          <div class="pt-filter-item">
            <select v-model="form.patrolStaos" class="pt-select" aria-label="被跟状态">
              <option value="">请选择被跟状态</option>
              <option v-for="opt in PATROL_STAOS_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
            </select>
          </div>
          <div class="pt-filter-item">
            <select v-model="form.pas" class="pt-select" aria-label="跟卖筛选">
              <option value="">请选择跟卖筛选</option>
              <option v-for="opt in PAS_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
            </select>
          </div>
          <div class="pt-filter-item">
            <select v-model="form.careStatus" class="pt-select" aria-label="小黑盒">
              <option value="">请选择小黑盒</option>
              <option v-for="opt in CARE_STATUS_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
            </select>
          </div>
          <div v-if="expanded" class="pt-filter-actions">
            <button type="button" class="pt-btn pt-btn--primary pt-filter-btn" @click="handleSearch">
              <Search :size="14" /><span>查询</span>
            </button>
            <button type="button" class="pt-btn pt-btn--default pt-filter-btn" @click="resetQuery">
              <RotateCcw :size="14" /><span>重置</span>
            </button>
            <button type="button" class="pt-btn pt-btn--text pt-filter-btn pt-filter-toggle" @click="expanded = !expanded">
              <ChevronUp :size="14" /><span>收起</span>
            </button>
          </div>
        </div>
        <div v-if="!expanded" class="pt-filter-actions pt-filter-actions--outside">
          <button type="button" class="pt-btn pt-btn--primary pt-filter-btn" @click="handleSearch">
            <Search :size="14" /><span>查询</span>
          </button>
          <button type="button" class="pt-btn pt-btn--default pt-filter-btn" @click="resetQuery">
            <RotateCcw :size="14" /><span>重置</span>
          </button>
          <button type="button" class="pt-btn pt-btn--text pt-filter-btn pt-filter-toggle" @click="expanded = !expanded">
            <ChevronDown :size="14" /><span>展开</span>
          </button>
        </div>
      </div>
    </div>

    <!-- 主卡片：工具栏 + 状态页签 + 表格 + 分页 -->
    <div class="pt-card pt-main-card">
      <div class="pt-toolbar">
        <div class="pt-toolbar__buttons">
          <button type="button" class="pt-btn pt-btn--primary" @click="openPatrolMode(selectedRows)">
            <Radar :size="14" /><span>巡查跟卖</span>
          </button>
          <button type="button" class="pt-btn pt-btn--primary-plain" :disabled="exporting" @click="exportSelected">
            <Download :size="14" /><span>导出选中被跟</span>
          </button>
          <button type="button" class="pt-btn pt-btn--primary-plain" @click="batchCare('1')">
            <Lock :size="14" /><span>加入小黑盒</span>
          </button>
          <button type="button" class="pt-btn pt-btn--primary-plain" @click="batchCare('0')">
            <Unlock :size="14" /><span>移出小黑盒</span>
          </button>
          <button type="button" class="pt-btn pt-btn--primary-plain" :disabled="loading" @click="refreshList">
            <RefreshCw :size="14" :class="{ 'pt-spin': loading }" /><span>刷新</span>
          </button>
          <span class="pt-new-wrap">
            <button type="button" class="pt-btn pt-btn--primary-plain" :disabled="exporting" @click="exportAll">
              <Download :size="14" /><span>导出全部被跟</span>
            </button>
            <span class="pt-new-badge">New</span>
          </span>
          <button type="button" class="pt-btn pt-btn--primary-plain" @click="openSyncDialog">
            <Upload :size="14" /><span>加载数据</span>
          </button>
          <button type="button" class="pt-btn pt-btn--primary-plain" @click="addKickBatch">
            <CirclePlus :size="14" /><span>加入踢跟卖</span>
          </button>
          <button type="button" class="pt-btn pt-btn--primary-plain" @click="openKickDrawer">
            <Ticket :size="14" /><span>踢跟卖列表</span>
          </button>
          <span class="pt-new-wrap">
            <button
              type="button"
              class="pt-btn pt-btn--primary-plain"
              :disabled="copyBatchLoading"
              @click="copyFollowSkusBatch"
            >
              <Copy :size="14" /><span>批量复制跟卖sku</span>
            </button>
            <span class="pt-new-badge">New</span>
          </span>
        </div>
        <div class="pt-toolbar__note">数据仅保留30天，到期自动清空且无法恢复</div>
      </div>

      <div class="pt-tabs" role="tablist">
        <button
          v-for="tab in STATUS_TABS"
          :key="tab.value"
          type="button"
          role="tab"
          class="pt-tab"
          :class="{ 'is-active': query.filter === tab.value }"
          :aria-selected="query.filter === tab.value"
          @click="onTabClick(tab.value)"
        >
          <span class="pt-tab__label">{{ tab.label }}</span>
          <span
            v-if="hasCount(tab.value)"
            class="pt-tab__badge"
            :class="{ 'is-active': query.filter === tab.value }"
          >{{ formatCount(counts[tab.value]) }}</span>
        </button>
      </div>

      <div class="pt-table-wrap">
        <table class="pt-table pt-main-table">
          <thead>
            <tr>
              <th class="pt-col-select pt-sticky-left" style="width: 48px">
                <input
                  type="checkbox"
                  aria-label="全选当前页"
                  :checked="allSelected"
                  :indeterminate.prop="someSelected"
                  @change="toggleAll(($event.target as HTMLInputElement).checked)"
                />
              </th>
              <th style="width: 180px">店铺</th>
              <th style="min-width: 200px">商品信息</th>
              <th style="min-width: 168px">标识规格</th>
              <th style="width: 72px">小黑盒</th>
              <th style="width: 160px">状态</th>
              <th style="width: 90px">巡查记录</th>
              <th style="min-width: 180px">
                <div class="pt-price-head">
                  <span>价格信息</span>
                  <span class="pt-sort">
                    <button
                      type="button"
                      class="pt-sort__btn"
                      :class="{ 'is-active': query.sortBy === 'patrol_min' && query.sortDir === 'asc' }"
                      title="跟卖最低价升序"
                      aria-label="跟卖最低价升序"
                      @click="setPatrolPriceSort('patrol_min', 'asc')"
                    >
                      <ChevronUp :size="12" />
                    </button>
                    <button
                      type="button"
                      class="pt-sort__btn"
                      :class="{ 'is-active': query.sortBy === 'patrol_min' && query.sortDir === 'desc' }"
                      title="跟卖最低价降序"
                      aria-label="跟卖最低价降序"
                      @click="setPatrolPriceSort('patrol_min', 'desc')"
                    >
                      <ChevronDown :size="12" />
                    </button>
                    <button
                      type="button"
                      class="pt-sort__btn"
                      :class="{ 'is-active': query.sortBy === 'patrol_max' && query.sortDir === 'asc' }"
                      title="跟卖最高价升序"
                      aria-label="跟卖最高价升序"
                      @click="setPatrolPriceSort('patrol_max', 'asc')"
                    >
                      <ChevronUp :size="12" />
                    </button>
                    <button
                      type="button"
                      class="pt-sort__btn"
                      :class="{ 'is-active': query.sortBy === 'patrol_max' && query.sortDir === 'desc' }"
                      title="跟卖最高价降序"
                      aria-label="跟卖最高价降序"
                      @click="setPatrolPriceSort('patrol_max', 'desc')"
                    >
                      <ChevronDown :size="12" />
                    </button>
                  </span>
                </div>
              </th>
              <th style="width: 200px">PSD地址</th>
              <th class="pt-col-action pt-sticky-right" style="width: 124px">操作</th>
            </tr>
          </thead>
          <tbody v-if="rows.length">
            <tr v-for="row in rows" :key="String(row.id)" :class="{ 'is-selected': isSelected(row.id) }">
              <td class="pt-col-select pt-sticky-left">
                <div class="pt-cell">
                  <input
                    type="checkbox"
                    :aria-label="`选择 ${row.sku ?? row.id}`"
                    :checked="isSelected(row.id)"
                    @change="toggleRow(row.id, ($event.target as HTMLInputElement).checked)"
                  />
                </div>
              </td>
              <td>
                <div class="pt-cell pt-shop-cell" :title="shopNameOf(row)">{{ shopNameOf(row) }}</div>
              </td>
              <td>
                <div class="pt-cell pt-product-cell">
                  <div class="pt-product-img">
                    <img v-if="row.image" :src="row.image" :alt="row.name || ''" />
                    <span v-else>无图片</span>
                  </div>
                  <div class="pt-product-info">
                    <div class="pt-product-name" :title="row.name || ''">{{ row.name || '—' }}</div>
                    <a
                      v-if="ozonProductUrl(row)"
                      class="pt-link pt-product-link"
                      :href="ozonProductUrl(row)"
                      target="_blank"
                      rel="noopener"
                    >Ozon 链接</a>
                  </div>
                </div>
              </td>
              <td>
                <div class="pt-cell pt-spec-cell">
                  <div><span class="pt-spec-label">SKU：</span>{{ displayValue(row.sku) }}</div>
                  <div><span class="pt-spec-label">货号：</span>{{ displayValue(row.offerId) }}</div>
                  <div><span class="pt-spec-label">ID：</span>{{ displayValue(row.productId) }}</div>
                  <div><span class="pt-spec-label">型号：</span>{{ displayValue(row.xh) }}</div>
                  <div><span class="pt-spec-label">颜色：</span>{{ displayValue(row.color) }}</div>
                </div>
              </td>
              <td>
                <div class="pt-cell pt-care-cell">
                  <button
                    type="button"
                    class="pt-switch pt-switch--small"
                    :class="{ 'is-on': row.careStatus === '1' }"
                    role="switch"
                    :aria-checked="row.careStatus === '1'"
                    :aria-label="`小黑盒 ${row.sku ?? row.id}`"
                    :disabled="careBusy(row.id)"
                    @click="toggleCare(row)"
                  >
                    <span class="pt-switch__dot"></span>
                  </button>
                </div>
              </td>
              <td>
                <div class="pt-cell pt-status-cell">
                  <div class="pt-status-row">
                    <span class="pt-status-label">巡查</span>
                    <span
                      v-if="patrolStatusMeta(row.patrolStatus)"
                      class="pt-tag"
                      :class="`pt-tag--${patrolStatusMeta(row.patrolStatus)!.type}`"
                    >{{ patrolStatusMeta(row.patrolStatus)!.label }}</span>
                    <span v-else class="pt-muted">—</span>
                  </div>
                  <div class="pt-status-row">
                    <span class="pt-status-label">被跟</span>
                    <button
                      type="button"
                      class="pt-patrol-qty"
                      :class="{ 'is-link': Number(row.patrolNumber) > 0 }"
                      title="查看巡查详情"
                      @click="openDetail(row)"
                    >{{ row.patrolNumber ?? '—' }}</button>
                  </div>
                  <div v-if="String(row.patrolStaos) === '2'" class="pt-status-row">
                    <button
                      type="button"
                      class="pt-copy-sku-btn"
                      :disabled="copyingSkuId === row.id"
                      @click="copyFollowSkus(row)"
                    >{{ copyingSkuId === row.id ? '复制中...' : '复制SKU' }}</button>
                  </div>
                  <div class="pt-status-row">
                    <span class="pt-status-label">商品</span>
                    <span
                      v-if="productFilterMeta(row.filter)"
                      class="pt-tag"
                      :class="`pt-tag--${productFilterMeta(row.filter)!.type}`"
                    >{{ productFilterMeta(row.filter)!.label }}</span>
                    <span v-else class="pt-muted">—</span>
                  </div>
                </div>
              </td>
              <td>
                <div class="pt-cell pt-patrol-record">{{ row.createdPatrol || '未巡查过' }}</div>
              </td>
              <td>
                <div class="pt-cell pt-price-cell">
                  <div v-if="hasPatrolPrice(row)" class="pt-price-group">
                    <div class="pt-price-title">跟卖价</div>
                    <div class="pt-price-line">
                      低 {{ displayValue(row.patrolMin) }} / 高 {{ displayValue(row.patrolMax) }}
                    </div>
                    <div class="pt-price-diff">差 {{ calculateDifference(row.cardPrice, row.patrolMin) }}</div>
                  </div>
                  <div v-if="row.cardPrice != null && row.cardPrice !== ''" class="pt-price-group">
                    <div class="pt-price-title">店铺价</div>
                    <div class="pt-price-line">会员 {{ row.cardPrice }}</div>
                    <div class="pt-price-line">售价 {{ displayValue(row.sprice) }}</div>
                    <div class="pt-price-line">原价 {{ displayValue(row.originalPrice) }}</div>
                  </div>
                  <div class="pt-price-group">
                    <div class="pt-price-title pt-price-title--green">在售</div>
                    <div class="pt-price-line">
                      当前价格 <span class="pt-price-current">{{ row.price ?? '—' }}</span>
                      <span v-if="row.currencyCode" class="pt-price-currency">{{ ' ' + row.currencyCode }}</span>
                    </div>
                    <div class="pt-price-line">
                      折扣前
                      <span v-if="row.oldPrice != null && row.oldPrice !== ''" class="pt-price-strike">{{ row.oldPrice }}</span>
                      <span v-else class="pt-muted">暂未</span>
                    </div>
                  </div>
                </div>
              </td>
              <td>
                <div class="pt-cell pt-psd-cell">
                  <a
                    v-if="row.psdDiskUrl"
                    class="pt-link pt-psd-link"
                    :href="row.psdDiskUrl"
                    target="_blank"
                    rel="noopener"
                    :title="row.psdDiskUrl"
                  >{{ row.psdDiskUrl }}</a>
                  <span
                    v-else-if="row.psdOssUrl"
                    class="pt-psd-pending"
                    title="PSD 已生成但未上传网盘（地址仅在 OSS），重跑只会补传网盘、不重复扣积分"
                  >待传网盘</span>
                  <span
                    v-else-if="Number(row.psdStatus) === 2"
                    class="pt-psd-failed"
                    :title="row.psdErrorMsg || '生成失败（未记录原因）'"
                  >生成失败</span>
                  <span v-else class="pt-psd-none">未生成</span>
                </div>
              </td>
              <td class="pt-col-action pt-sticky-right">
                <div class="pt-cell pt-actions-cell">
                  <button type="button" class="pt-row-btn pt-row-btn--primary" @click="openPatrolMode([row])">
                    本地巡查
                  </button>
                  <button type="button" class="pt-row-btn" @click="dispense(row)">摆脱跟卖</button>
                  <button type="button" class="pt-row-btn" @click="openPrice(row)">修改价格</button>
                  <span class="pt-row-btn-wrap" :title="isOnSale(row) ? '' : '仅销售中商品可加入踢跟卖列表'">
                    <button
                      type="button"
                      class="pt-row-btn"
                      :disabled="!isOnSale(row) || kickBusy(row.id)"
                      @click="addKickSingle(row)"
                    >踢跟卖</button>
                  </span>
                </div>
              </td>
            </tr>
          </tbody>
        </table>

        <div v-if="loading && !rows.length" class="pt-table-state">
          <Loader2 :size="18" class="pt-spin" />
          <span>加载中...</span>
        </div>
        <div v-else-if="!loading && !rows.length" class="pt-empty">
          <div class="pt-empty__text">暂无数据</div>
          <button type="button" class="pt-btn pt-btn--primary" @click="openSyncDialog">
            <Upload :size="14" /><span>加载数据</span>
          </button>
        </div>
      </div>

      <PatrolPagination
        v-if="total > 0"
        :total="total"
        :page="query.pageNum"
        :page-size="query.pageSize"
        @change="onPageChange"
      />
    </div>

    <!-- 弹窗与抽屉 -->
    <PatrolModeDialog
      :visible="modeVisible"
      @update:visible="modeVisible = $event"
      @select="onSelectMode"
    />
    <PatrolProgressDialog
      :visible="progressVisible"
      :percent="progress.percent"
      :completed="progress.completed"
      :total="progress.total"
      :items="progress.skuList"
      :phase="progress.phase"
      :alert="progress.alert"
      :verification-message="progress.verificationMessage"
      :stopping="progress.stopping"
      @stop="stopPatrol"
      @close="closeProgress"
    />
    <PatrolDetailDialog
      :visible="detailVisible"
      :row="detailRow"
      :rub-per-cny="rubPerCny"
      @update:visible="detailVisible = $event"
      @complaint="openComplaint"
    />
    <ComplaintDialog
      :visible="complaintVisible"
      :sku="complaint.sku"
      :offers="complaint.offers"
      :proof-url="complaint.proofUrl"
      @update:visible="complaintVisible = $event"
    />
    <PriceDialog
      :visible="priceVisible"
      :row="priceRow"
      @update:visible="priceVisible = $event"
      @saved="getList"
    />
    <SyncGoodsDialog
      :visible="syncVisible"
      :shops="shops"
      :default-shop-id="query.shopId"
      @update:visible="syncVisible = $event"
      @submitted="onSyncSubmitted"
    />
    <KickFollowDrawer
      :visible="kickVisible"
      :exchange-rate="exchangeRate"
      @update:visible="kickVisible = $event"
    />
    <TaskMonitor ref="monitorRef" />
  </div>
</template>
