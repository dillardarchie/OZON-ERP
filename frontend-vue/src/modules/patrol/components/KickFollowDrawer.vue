<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import {
  HelpCircle,
  Loader2,
  Play,
  RefreshCw,
  Trash2,
  Upload,
  X,
} from 'lucide-vue-next'
import {
  batchDeleteKick,
  deleteKick,
  executeKick,
  getExchangeRate,
  getKickList,
  getKickProgress,
  getKickRecords,
  getShops,
  refreshKickCounts,
  uploadKickPsd,
} from '../api/patrol'
import type {
  ExchangeRate,
  KickConfig,
  KickProgress,
  KickRecord,
  KickRow,
  PatrolId,
  ShopOption,
  ToastType,
} from '../types'
import {
  buildKickExecuteConfirmMsg,
  buildShopCookieTip,
  cnyToRub,
  DEFAULT_APPEAL_TEXT,
  exchangeRateCnyPerRub,
  exchangeRateRubPerCny,
  extractErrorText,
  formatLogTime,
  formatPatrolPriceCny,
  kickConfigSummary,
  kickLabel,
  KICK_CONFIG_STORAGE_KEY,
  normalizeKickConfig,
  progressItemToLogLines,
  shortUrl,
  shopLabel,
  trimOrNull,
  trimTxt,
  validatePsdFile,
} from '../utils'
import { toast } from '@/shared/toast'
import ConfirmDialog from './ConfirmDialog.vue'
import PatrolPagination from './PatrolPagination.vue'
import ShopSelect from './ShopSelect.vue'

type KickTab = 'list' | 'config' | 'record' | 'log'

interface LogEntry {
  id: number
  time: string
  type: ToastType
  text: string
}

const props = withDefaults(
  defineProps<{
    visible: boolean
    exchangeRate?: ExchangeRate | null
  }>(),
  { exchangeRate: null },
)

const emit = defineEmits<{
  (e: 'update:visible', value: boolean): void
}>()

const TABS: Array<{ key: KickTab; label: string }> = [
  { key: 'list', label: '踢跟卖列表' },
  { key: 'config', label: '任务配置' },
  { key: 'record', label: '踢跟卖记录' },
  { key: 'log', label: '任务日志' },
]

const activeTab = ref<KickTab>('list')
const shops = ref<ShopOption[]>([])
const rate = ref<ExchangeRate>({ rubPerCny: null, cnyPerRub: null })

/* ----------------------------- 列表 ----------------------------- */

const list = ref<KickRow[]>([])
const listTotal = ref(0)
const listPage = ref(1)
const listPageSize = ref(10)
const listLoading = ref(false)
const listRefreshing = ref(false)
const deleteLoading = ref(false)
const kickSelIds = ref<PatrolId[]>([])
const psdUploadingId = ref<PatrolId | null>(null)
const uploadRow = ref<KickRow | null>(null)
const fileInputEl = ref<HTMLInputElement | null>(null)
let listSeq = 0

/* ----------------------------- 配置 ----------------------------- */

const config = reactive<KickConfig>({ ...normalizeKickConfig(null) })
const configSaving = ref(false)
let configTimer: ReturnType<typeof setTimeout> | null = null

/* ----------------------------- 记录 ----------------------------- */

const records = ref<KickRecord[]>([])
const recTotal = ref(0)
const recPage = ref(1)
const recPageSize = ref(10)
const recLoading = ref(false)
const recShopId = ref<PatrolId | null>(null)
const recMySku = ref('')
const recCompetitorSku = ref('')
let recSeq = 0

/* ----------------------------- 日志 ----------------------------- */

const logs = ref<LogEntry[]>([])
let logSeq = 0
const logPanelEl = ref<HTMLDivElement | null>(null)

/* ----------------------------- 执行 ----------------------------- */

const running = ref(false)
const httpBusy = ref(false)
let progressSince = 0
let progressFailCount = 0
let pollTimer: ReturnType<typeof setTimeout> | null = null
let pollSeq = 0
let attachSeq = 0

/* ----------------------------- 确认框 ----------------------------- */

const confirmState = reactive<{
  visible: boolean
  title: string
  message: string
  confirmText: string
  cancelText: string
  danger: boolean
  action: (() => void | Promise<void>) | null
}>({
  visible: false,
  title: '提示',
  message: '',
  confirmText: '确定',
  cancelText: '取消',
  danger: false,
  action: null,
})

function openConfirm(opts: {
  title?: string
  message: string
  confirmText?: string
  cancelText?: string
  danger?: boolean
  action: () => void | Promise<void>
}) {
  confirmState.title = opts.title ?? '提示'
  confirmState.message = opts.message
  confirmState.confirmText = opts.confirmText ?? '确定'
  confirmState.cancelText = opts.cancelText ?? '取消'
  confirmState.danger = opts.danger ?? false
  confirmState.action = opts.action
  confirmState.visible = true
}

async function onConfirmOk() {
  const action = confirmState.action
  confirmState.visible = false
  confirmState.action = null
  if (action) await action()
}

function onConfirmCancel() {
  confirmState.visible = false
  confirmState.action = null
}

/* ----------------------------- 计算属性 ----------------------------- */

const cnyPerRub = computed(() => exchangeRateCnyPerRub(rate.value))
const rubPerCny = computed(() => exchangeRateRubPerCny(rate.value))
const shopOptions = computed(() => shops.value.map((shop) => ({ value: shop.id, label: shopLabel(shop) })))
const selectedKickRows = computed(() => list.value.filter((row) => isKickSelected(row.id)))
const allKickSelected = computed(
  () => list.value.length > 0 && list.value.every((row) => isKickSelected(row.id)),
)
const someKickSelected = computed(() => selectedKickRows.value.length > 0 && !allKickSelected.value)

watch(
  () => props.exchangeRate,
  (value) => {
    if (value) {
      rate.value = { rubPerCny: value.rubPerCny ?? null, cnyPerRub: value.cnyPerRub ?? null }
    }
  },
  { immediate: true, deep: true },
)

/* ----------------------------- 日志辅助 ----------------------------- */

function scrollLogToBottom() {
  const el = logPanelEl.value
  if (el) el.scrollTop = el.scrollHeight
}

function pushLog(text: string, type: ToastType = 'info') {
  logs.value.push({ id: ++logSeq, time: formatLogTime(), type, text })
  if (logs.value.length > 300) logs.value.splice(0, logs.value.length - 300)
  nextTick(scrollLogToBottom)
}

function appendLogLines(lines: Array<{ type: ToastType; text: string }>) {
  for (const line of lines) pushLog(line.text, line.type)
}

/* ----------------------------- 基础加载 ----------------------------- */

async function loadShops() {
  try {
    shops.value = await getShops()
  } catch {
    shops.value = []
  }
}

async function ensureRate() {
  if (rate.value.cnyPerRub != null || rate.value.rubPerCny != null) return
  try {
    rate.value = await getExchangeRate()
  } catch {
    /* ignore */
  }
}

async function loadList() {
  const mySeq = ++listSeq
  listLoading.value = true
  kickSelIds.value = []
  try {
    const res = await getKickList({ page: listPage.value, pageSize: listPageSize.value })
    if (mySeq !== listSeq) return
    list.value = res.items
    listTotal.value = res.total
    const maxPage = Math.max(1, Math.ceil(res.total / listPageSize.value))
    if (listPage.value > maxPage) listPage.value = maxPage
  } catch (e) {
    if (mySeq === listSeq) toast(extractErrorText(e, '获取踢跟卖列表失败'), 'error')
  } finally {
    if (mySeq === listSeq) listLoading.value = false
  }
}

async function refreshCounts() {
  const ids = list.value.map((row) => row.id).filter((id) => id != null)
  if (!ids.length) return
  try {
    const res = await refreshKickCounts(ids)
    const items = Array.isArray(res?.items) ? res.items : []
    let okCount = 0
    for (const item of items) {
      if (item.ok) {
        okCount += 1
        const row = list.value.find((r) => String(r.id) === String(item.id))
        if (row) row.patrolNumber = item.patrolNumber ?? null
      }
    }
    if (items.length > 0 && okCount === 0) {
      toast('跟卖数量统计失败，请检查对应店铺 Cookie 是否已配置/有效', 'warning')
    }
  } catch (e) {
    toast(extractErrorText(e, '跟卖数量统计失败，请检查对应店铺 Cookie 是否已配置/有效'), 'warning')
  }
}

async function refreshList() {
  if (listRefreshing.value) return
  listRefreshing.value = true
  try {
    await loadList()
    await refreshCounts()
  } finally {
    listRefreshing.value = false
  }
}

async function loadRecords() {
  const mySeq = ++recSeq
  recLoading.value = true
  try {
    const res = await getKickRecords({
      page: recPage.value,
      pageSize: recPageSize.value,
      shopId: recShopId.value ?? undefined,
      mySku: trimOrNull(recMySku.value) ?? undefined,
      competitorSku: trimOrNull(recCompetitorSku.value) ?? undefined,
    })
    if (mySeq !== recSeq) return
    records.value = res.items
    recTotal.value = res.total
  } catch (e) {
    if (mySeq === recSeq) toast(extractErrorText(e, '获取踢跟卖记录失败'), 'error')
  } finally {
    if (mySeq === recSeq) recLoading.value = false
  }
}

/* ----------------------------- 配置读写 ----------------------------- */

function loadConfig() {
  let raw: unknown = null
  try {
    const stored = localStorage.getItem(KICK_CONFIG_STORAGE_KEY)
    if (stored) raw = JSON.parse(stored)
  } catch {
    raw = null
  }
  const normalized = normalizeKickConfig(raw)
  config.cond1 = normalized.cond1
  config.cond2 = normalized.cond2
  config.cond3 = normalized.cond3
  config.appeal = normalized.appeal
  config.text = normalized.text
  config.psd = normalized.psd
}

function fillDefaultText() {
  config.text = DEFAULT_APPEAL_TEXT
}

function saveConfig() {
  if (configSaving.value) return
  configSaving.value = true
  const payload: KickConfig = {
    cond1: !!config.cond1,
    cond2: !!config.cond2,
    cond3: !!config.cond3,
    appeal: config.appeal || 'notMine',
    text: config.text.trim() || DEFAULT_APPEAL_TEXT,
    psd: !!config.psd,
  }
  try {
    localStorage.setItem(KICK_CONFIG_STORAGE_KEY, JSON.stringify(payload))
  } catch {
    /* ignore */
  }
  config.text = payload.text
  toast('配置保存成功', 'success')
  configSaving.value = false
  if (configTimer) clearTimeout(configTimer)
  configTimer = setTimeout(() => {
    activeTab.value = 'list'
  }, 1200)
}

/* ----------------------------- 页签 / 开关 ----------------------------- */

function switchTab(tab: KickTab) {
  if (activeTab.value === tab) return
  activeTab.value = tab
  if (tab === 'list') loadList()
  else if (tab === 'record') loadRecords()
  else if (tab === 'log') nextTick(scrollLogToBottom)
}

function onOpen() {
  activeTab.value = 'list'
  logs.value = []
  listPage.value = 1
  kickSelIds.value = []
  recPage.value = 1
  recShopId.value = null
  recMySku.value = ''
  recCompetitorSku.value = ''
  running.value = false
  httpBusy.value = false
  stopPolling()
  loadConfig()
  ensureRate()
  loadShops()
  loadList()
  loadRecords()
  reattachProgress()
}

function onClosed() {
  stopPolling()
  running.value = false
}

watch(
  () => props.visible,
  (visible) => {
    if (visible) onOpen()
    else onClosed()
  },
)

function closeDrawer() {
  if (running.value || httpBusy.value) {
    openConfirm({
      title: '提示',
      message:
        '踢跟卖任务正在后台执行中：关闭抽屉不会取消它，重开会自动接续进度显示，但请不要在关闭期间重复执行。确定关闭吗？',
      confirmText: '仍要关闭',
      cancelText: '继续运行',
      action: () => {
        stopPolling()
        running.value = false
        emit('update:visible', false)
      },
    })
    return
  }
  emit('update:visible', false)
}

function onKeydown(event: KeyboardEvent) {
  if (!props.visible || confirmState.visible) return
  if (event.key === 'Escape') closeDrawer()
}

/* ----------------------------- 列表选择 ----------------------------- */

function isKickSelected(id: PatrolId): boolean {
  return kickSelIds.value.some((item) => String(item) === String(id))
}

function toggleKickRow(id: PatrolId, checked: boolean) {
  if (checked) {
    if (!isKickSelected(id)) kickSelIds.value = [...kickSelIds.value, id]
  } else {
    kickSelIds.value = kickSelIds.value.filter((item) => String(item) !== String(id))
  }
}

function toggleAllKick(checked: boolean) {
  kickSelIds.value = checked ? list.value.map((row) => row.id) : []
}

function onListPageChange(page: number, size: number) {
  listPage.value = page
  listPageSize.value = size
  loadList()
}

function onRecPageChange(page: number, size: number) {
  recPage.value = page
  recPageSize.value = size
  loadRecords()
}

/* ----------------------------- 列表展示辅助 ----------------------------- */

function hasOzonLink(row: KickRow): boolean {
  const n = Number(row.sku)
  return row.sku != null && String(row.sku).trim() !== '' && Number.isFinite(n) && n > 0
}

function ozonUrl(row: KickRow): string {
  return `https://www.ozon.ru/product/${row.sku}`
}

function kickCurrency(row: KickRow): string {
  return String(row.currencyCode || 'CNY').toUpperCase()
}

/** 清单售价主值：按行币种显示（RUB 行显示 ₽，其余按人民币 ¥） */
function kickMainPrice(row: KickRow): string {
  if (row.price == null || row.price === '') return '—'
  return `${kickCurrency(row) === 'RUB' ? '₽' : '¥'}${row.price}`
}

/** 清单售价换算值：RUB 行换算为人民币，CNY 行换算为卢布 */
function kickSubPrice(row: KickRow): string {
  if (row.price == null || row.price === '') return '—'
  if (kickCurrency(row) === 'RUB') {
    const cny = formatPatrolPriceCny(row.price, rubPerCny.value)
    return cny === '—' ? '— ¥' : cny
  }
  const value = cnyToRub(row.price, cnyPerRub.value)
  return value ? `${value} ₽` : '— ₽'
}

function psdFailed(row: KickRow): boolean {
  return Number(row.psdStatus) === 2
}

function recordReason(code: unknown): { label: string; type: string } {
  const c = String(code ?? '')
  if (c === 'price' || c === 'wrong_price') return { label: '价格异常', type: 'warning' }
  if (c === 'not_my_product') return { label: '非我方商品', type: 'info' }
  return { label: c || '—', type: 'info' }
}

function recordResult(result: unknown): { label: string; type: string } {
  const r = String(result ?? '')
  if (r === '成功' || r.toLowerCase() === 'success') return { label: '成功', type: 'success' }
  if (r === '失败' || r.toLowerCase() === 'failed' || r.toLowerCase() === 'fail') {
    return { label: '失败', type: 'danger' }
  }
  return { label: r || '其他', type: 'info' }
}

/* ----------------------------- 上传 PSD ----------------------------- */

function triggerUpload(row: KickRow) {
  if (row.shopId == null || row.shopId === '' || row.userShopId == null || row.userShopId === '') {
    toast('该行缺少店铺信息，无法上传', 'warning')
    return
  }
  uploadRow.value = row
  fileInputEl.value?.click()
}

async function onFileChange(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files && input.files[0] ? input.files[0] : null
  try {
    input.value = ''
  } catch {
    /* ignore */
  }
  const row = uploadRow.value
  uploadRow.value = null
  if (!file || !row) return
  const error = validatePsdFile(file)
  if (error) {
    toast(error, 'error')
    return
  }
  const formData = new FormData()
  formData.append('file', file)
  formData.append('shopId', String(row.shopId))
  formData.append('userShopId', String(row.userShopId))
  if (row.productId != null && row.productId !== '') formData.append('productId', String(row.productId))
  psdUploadingId.value = row.id
  try {
    const res = await uploadKickPsd(formData)
    if (!res.psdDiskUrl) {
      toast('上传未返回网盘链接', 'error')
      return
    }
    row.psdDiskUrl = res.psdDiskUrl
    if (res.psdOssUrl) row.psdOssUrl = res.psdOssUrl
    row.psdStatus = res.status ?? 1
    toast('上传成功', 'success')
    pushLog(`[${kickLabel(row)}] 手动上传 PSD 成功，执行时将直接作为证据: ${res.psdDiskUrl}`, 'success')
  } catch (e) {
    toast(extractErrorText(e, '上传失败'), 'error')
  } finally {
    psdUploadingId.value = null
  }
}

/* ----------------------------- 删除 ----------------------------- */

function askDeleteKick(row: KickRow) {
  openConfirm({
    title: '提示',
    message: '是否确认删除该条踢跟卖记录？',
    confirmText: '确定',
    danger: true,
    action: async () => {
      try {
        await deleteKick(row.id)
        toast('删除成功', 'success')
        await loadList()
      } catch (e) {
        toast(extractErrorText(e, '删除失败，请稍后重试'), 'error')
      }
    },
  })
}

function askBatchDelete() {
  if (!kickSelIds.value.length) {
    toast('请先勾选要删除的踢跟卖记录！', 'warning')
    return
  }
  const ids = kickSelIds.value.slice()
  openConfirm({
    title: '提示',
    message: `是否确认删除选中的 ${ids.length} 条踢跟卖记录？`,
    confirmText: '确定',
    danger: true,
    action: async () => {
      deleteLoading.value = true
      try {
        await batchDeleteKick(ids)
        toast('删除成功', 'success')
        await loadList()
      } catch (e) {
        toast(extractErrorText(e, '删除失败，请稍后重试'), 'error')
      } finally {
        deleteLoading.value = false
      }
    },
  })
}

/* ----------------------------- 执行任务 ----------------------------- */

async function executeTask() {
  if (running.value || httpBusy.value) return
  const selected = selectedKickRows.value
  if (!selected.length) {
    toast('请先勾选要执行踢跟卖的商品！', 'warning')
    return
  }
  const valid = selected.filter((row) => !isPatrolEmpty(row))
  const skipped = selected.filter((row) => isPatrolEmpty(row))
  if (!valid.length) {
    toast('勾选的商品跟卖数量均为空，已自动跳过执行。请先点『刷新』统计跟卖数量后再执行。', 'warning')
    return
  }
  httpBusy.value = true
  try {
    let shopList = shops.value
    if (!shopList.length) {
      try {
        shopList = await getShops()
        shops.value = shopList
      } catch {
        shopList = []
      }
    }
    if (!shopList.length) {
      toast('店铺列表获取失败，未能校验 Cookie 状态，已跳过该校验', 'warning')
    } else {
      const badNames: string[] = []
      const seen = new Set<string>()
      for (const row of valid) {
        const key = String(row.shopId ?? '')
        if (seen.has(key)) continue
        seen.add(key)
        const shop = shopList.find((s) => String(s.id) === key)
        if (!shop || shop.cookieBound !== true) {
          const name = shop?.keyName || shop?.shopUsername || row.shopName || key || '未知店铺'
          badNames.push(String(name))
        }
      }
      if (badNames.length) {
        toast(buildShopCookieTip(badNames), 'error')
        return
      }
    }
    openConfirm({
      title: '警告',
      message: buildKickExecuteConfirmMsg(config.psd),
      confirmText: '确认提交',
      cancelText: '取消',
      danger: true,
      action: () => doExecute(valid, skipped),
    })
  } finally {
    httpBusy.value = false
  }
}

function isPatrolEmpty(row: KickRow): boolean {
  return row.patrolNumber == null || (row.patrolNumber as unknown) === ''
}

async function doExecute(valid: KickRow[], skipped: KickRow[]) {
  if (running.value) return
  httpBusy.value = true
  logs.value = []
  activeTab.value = 'log'
  const cfg: KickConfig = {
    cond1: !!config.cond1,
    cond2: !!config.cond2,
    cond3: !!config.cond3,
    appeal: config.appeal || 'notMine',
    text: config.text.trim() || DEFAULT_APPEAL_TEXT,
    psd: !!config.psd,
  }
  pushLog('任务开始运行', 'info')
  pushLog(`成功读取商品：${valid.length} 条`, 'info')
  pushLog(`任务配置：${kickConfigSummary(cfg)}`, 'info')
  if (skipped.length) {
    pushLog(`已自动跳过跟卖数量为空的商品 ${skipped.length} 条：${skipped.map(kickLabel).join('、')}`, 'info')
  }
  if (cfg.psd) {
    pushLog('「上传证据文件(Yandex)」已开启：执行时将上传商品主图到 Yandex 网盘，并附进申诉文案', 'info')
  }
  pushLog('提交申诉：开始', 'info')
  pushLog('正在拉取竞品并处理，请稍候…', 'info')
  try {
    const res = await executeKick({ ids: valid.map((row) => row.id), config: cfg, confirm: true })
    if (res.accepted) {
      running.value = true
      progressSince = 0
      progressFailCount = 0
      pushLog(`任务已受理（共 ${res.total ?? valid.length} 个商品），正在后台执行…`, 'info')
      schedulePoll(0)
    } else if (res.stalled) {
      pushLog(
        `上一次执行任务已停止更新（${res.done ?? 0}/${res.total ?? 0}），可能因服务重启而中断。点「执行任务」可重置后重新执行。`,
        'error',
      )
      running.value = false
    } else if (res.running) {
      running.value = true
      progressSince = Number(res.done ?? 0)
      progressFailCount = 0
      pushLog(`已有执行任务在后台运行中（${res.done ?? 0}/${res.total ?? 0}），已切换到该任务进度。`, 'info')
      schedulePoll(0)
    } else {
      pushLog(`任务受理被拒绝：${res.msg || '未知原因'}`, 'error')
      running.value = false
    }
  } catch (e) {
    pushLog(`执行受理失败：${extractErrorText(e, '未知错误')}`, 'error')
    running.value = false
  } finally {
    httpBusy.value = false
  }
}

function stopPolling() {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
  pollSeq += 1
}

function schedulePoll(delay = 2000) {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
  const mySeq = ++pollSeq
  pollTimer = setTimeout(async () => {
    pollTimer = null
    if (mySeq !== pollSeq) return
    await pollProgressOnce(mySeq)
  }, delay)
}

async function pollProgressOnce(mySeq: number) {
  if (!running.value) return
  let res: KickProgress
  try {
    res = await getKickProgress(progressSince)
  } catch {
    if (mySeq !== pollSeq) return
    progressFailCount += 1
    if (progressFailCount >= 3) {
      pushLog('进度查询连续失败，已停止轮询。任务可能仍在后台执行，请到「踢跟卖记录」查看结果。', 'error')
      running.value = false
      return
    }
    schedulePoll(2000)
    return
  }
  if (mySeq !== pollSeq) return
  const status = String(res.status || 'NONE')
  const items = Array.isArray(res.items) ? res.items : []
  if (status === 'NONE') {
    progressFailCount += 1
    if (progressFailCount >= 3) {
      pushLog('后台任务已不存在，已停止轮询。请到「踢跟卖记录」查看已提交的结果。', 'error')
      running.value = false
      return
    }
    schedulePoll(2000)
    return
  }
  progressFailCount = 0
  if (items.length) {
    for (const item of items) appendLogLines(progressItemToLogLines(item))
    progressSince += items.length
  }
  if (status === 'DONE') {
    if (res.msg) pushLog(`任务异常结束：${trimTxt(res.msg, 120)}`, 'error')
    pushLog(
      `任务执行完成：命中 ${res.matchedCount ?? 0} 条（提交成功 ${res.okCount ?? 0}，失败 ${res.failCount ?? 0}，未命中/其他 ${res.otherCount ?? 0} 条）`,
      'success',
    )
    toast(res.msg ? '任务执行结束（有异常）' : '任务执行完成', res.msg ? 'warning' : 'success')
    running.value = false
    recPage.value = 1
    loadRecords()
    loadList()
    return
  }
  if (status === 'RUNNING') {
    if (res.stalled) {
      pushLog(
        `执行任务已停止更新超过 30 分钟（${res.done ?? 0}/${res.total ?? 0}），可能已中断。点「执行任务」可重置后重新执行。`,
        'error',
      )
      running.value = false
      return
    }
    schedulePoll(2000)
    return
  }
  schedulePoll(2000)
}

async function reattachProgress() {
  const mySeq = ++attachSeq
  try {
    const res = await getKickProgress(0)
    if (mySeq !== attachSeq || !props.visible) return
    if (res.status === 'RUNNING') {
      if (res.stalled) {
        pushLog(
          `执行任务已停止更新超过 30 分钟（${res.done ?? 0}/${res.total ?? 0}），可能已中断。点「执行任务」可重置后重新执行。`,
          'error',
        )
        running.value = false
      } else {
        running.value = true
        progressSince = Number(res.done ?? 0)
        progressFailCount = 0
        pushLog(`检测到执行中的任务（${res.done ?? 0}/${res.total ?? 0}），已接续进度显示。`, 'info')
        schedulePoll(0)
      }
    } else if (res.status === 'DONE') {
      if (res.msg) pushLog(`上一次执行任务异常结束：${trimTxt(res.msg, 120)}`, 'error')
      else pushLog('上一次执行任务已完成，可到「踢跟卖记录」查看结果。', 'info')
    }
  } catch {
    /* ignore */
  }
}

function searchRecords() {
  recPage.value = 1
  loadRecords()
}

function resetRecords() {
  recShopId.value = null
  recMySku.value = ''
  recCompetitorSku.value = ''
  recPage.value = 1
  loadRecords()
}

onMounted(() => document.addEventListener('keydown', onKeydown))
onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKeydown)
  stopPolling()
  if (configTimer) clearTimeout(configTimer)
})
</script>

<template>
  <div v-if="visible" class="pt-drawer-mask" @click.self="closeDrawer">
    <aside class="pt-drawer" role="dialog" aria-modal="true" aria-label="跟卖保护">
      <div class="pt-drawer__header">
        <div class="pt-drawer__heading">
          <div class="pt-drawer__title">跟卖保护</div>
          <div class="pt-drawer__sub">对巡查到的在售商品发起申诉，保护本店售价与链接</div>
        </div>
        <button type="button" class="pt-drawer__close" aria-label="关闭" @click="closeDrawer">
          <X :size="20" />
        </button>
      </div>

      <div class="pt-drawer__tabs" role="tablist">
        <button
          v-for="tab in TABS"
          :key="tab.key"
          type="button"
          role="tab"
          class="pt-drawer__tab"
          :class="{ 'is-active': activeTab === tab.key }"
          :aria-selected="activeTab === tab.key"
          @click="switchTab(tab.key)"
        >
          {{ tab.label }}
        </button>
      </div>

      <div class="pt-drawer__body">
        <!-- 踢跟卖列表 -->
        <div v-if="activeTab === 'list'" class="pt-kick-panel">
          <div class="pt-kick-card">
            <div class="pt-kick-toolbar">
              <button
                type="button"
                class="pt-btn pt-btn--primary pt-btn--small"
                :disabled="running || httpBusy"
                @click="executeTask"
              >
                <Play :size="13" />
                <span>执行任务</span>
              </button>
              <button
                type="button"
                class="pt-btn pt-btn--danger pt-btn--small"
                :disabled="deleteLoading"
                @click="askBatchDelete"
              >
                <Trash2 :size="13" />
                <span>批量删除</span>
              </button>
              <button
                type="button"
                class="pt-btn pt-btn--primary-plain pt-btn--small"
                :disabled="listRefreshing"
                @click="refreshList"
              >
                <RefreshCw :size="13" :class="{ 'pt-spin': listRefreshing }" />
                <span>刷新</span>
              </button>
              <span class="pt-kick-toolbar__sel">已选 <strong>{{ selectedKickRows.length }}</strong> 条</span>
            </div>

            <div class="pt-drawer-table-scroll">
              <table class="pt-table pt-kick-table">
                <thead>
                  <tr>
                    <th style="width: 46px">
                      <input
                        type="checkbox"
                        aria-label="全选"
                        :checked="allKickSelected"
                        :indeterminate.prop="someKickSelected"
                        @change="toggleAllKick(($event.target as HTMLInputElement).checked)"
                      />
                    </th>
                    <th style="min-width: 380px">商品信息</th>
                    <th style="width: 120px">跟卖数量</th>
                    <th style="min-width: 150px">售价(¥/₽)</th>
                    <th style="width: 150px">PSD证据</th>
                    <th style="width: 200px">操作</th>
                  </tr>
                </thead>
                <tbody v-if="list.length">
                  <tr v-for="row in list" :key="String(row.id)" :class="{ 'is-selected': isKickSelected(row.id) }">
                    <td>
                      <div class="pt-cell">
                        <input
                          type="checkbox"
                          :aria-label="`选择 ${row.sku ?? row.id}`"
                          :checked="isKickSelected(row.id)"
                          @change="toggleKickRow(row.id, ($event.target as HTMLInputElement).checked)"
                        />
                      </div>
                    </td>
                    <td>
                      <div class="pt-cell pt-kick-product">
                        <div class="pt-kick-product__img">
                          <img v-if="row.image" :src="row.image" alt="" />
                          <span v-else>无图</span>
                        </div>
                        <div class="pt-kick-product__info">
                          <a
                            v-if="hasOzonLink(row)"
                            class="pt-kick-product__name pt-link"
                            :href="ozonUrl(row)"
                            target="_blank"
                            rel="noopener"
                            :title="row.name || ''"
                          >{{ row.name || '—' }}</a>
                          <div v-else class="pt-kick-product__name" :title="row.name || ''">{{ row.name || '—' }}</div>
                          <div class="pt-kick-product__meta">
                            sku：{{ row.sku ?? '—' }} · productId：{{ row.productId ?? '—' }}
                          </div>
                          <div class="pt-kick-product__meta">货号：{{ row.offerId || '—' }}</div>
                        </div>
                      </div>
                    </td>
                    <td>
                      <div class="pt-cell">
                        <span v-if="row.patrolNumber != null && (row.patrolNumber as unknown) !== ''" class="pt-kick-count">
                          {{ row.patrolNumber }}
                        </span>
                        <span v-else class="pt-muted">—</span>
                      </div>
                    </td>
                    <td>
                      <div class="pt-cell">
                        <template v-if="row.price != null && row.price !== ''">
                          <div class="pt-kick-price">{{ kickMainPrice(row) }}</div>
                          <div class="pt-kick-price-sub">{{ kickSubPrice(row) }}</div>
                        </template>
                        <span v-else class="pt-muted">—</span>
                      </div>
                    </td>
                    <td>
                      <div class="pt-cell pt-kick-evidence">
                        <template v-if="row.psdOssUrl || row.psdDiskUrl">
                          <div v-if="row.psdOssUrl" class="pt-evidence-line">
                            <a class="pt-link" :href="row.psdOssUrl" target="_blank" rel="noopener">OSS 源文件</a>
                          </div>
                          <div v-if="row.psdDiskUrl" class="pt-evidence-line">
                            <a class="pt-link" :href="row.psdDiskUrl" target="_blank" rel="noopener">Yandex 网盘</a>
                          </div>
                          <div v-else class="pt-evidence-line pt-muted">网盘待上传</div>
                        </template>
                        <template v-else-if="psdFailed(row)">
                          <span class="pt-tag pt-tag--danger">生成失败</span>
                          <div class="pt-evidence-reason" :title="row.psdErrorMsg || '未记录原因'">
                            {{ trimTxt(row.psdErrorMsg || '未记录原因', 20) }}
                          </div>
                        </template>
                        <span v-else-if="config.psd" class="pt-muted">未生成</span>
                        <span
                          v-else
                          class="pt-tag pt-tag--info"
                          title="任务配置里「上传证据文件(Yandex)」未开启，执行任务时不会生成 PSD 证据。如需生成，请到「任务配置」页签开启后重跑。"
                        >未开启</span>
                      </div>
                    </td>
                    <td>
                      <div class="pt-cell pt-kick-actions">
                        <button
                          type="button"
                          class="pt-btn pt-btn--small pt-btn--primary-plain"
                          :disabled="psdUploadingId === row.id"
                          @click="triggerUpload(row)"
                        >
                          <Loader2 v-if="psdUploadingId === row.id" :size="12" class="pt-spin" />
                          <Upload v-else :size="12" />
                          <span>上传PSD</span>
                        </button>
                        <button
                          type="button"
                          class="pt-btn pt-btn--small pt-btn--danger-plain"
                          @click="askDeleteKick(row)"
                        >
                          <Trash2 :size="12" />
                          <span>删除</span>
                        </button>
                      </div>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div v-if="!list.length" class="pt-drawer-empty">
              {{ listLoading ? '加载中...' : '清单为空，可回到「巡查跟卖」页把销售中商品加入踢跟卖' }}
            </div>
            <PatrolPagination
              v-if="listTotal > 0"
              :total="listTotal"
              :page="listPage"
              :page-size="listPageSize"
              :page-sizes="[10, 20, 50, 100]"
              :show-jump="false"
              @change="onListPageChange"
            />
          </div>
        </div>

        <!-- 任务配置 -->
        <div v-else-if="activeTab === 'config'" class="pt-kick-panel">
          <div class="pt-kick-card pt-kick-config">
            <section class="pt-config-section">
              <h3 class="pt-config-title">踢跟卖触发条件</h3>
              <div class="pt-config-options">
                <label class="pt-checkbox-label">
                  <input v-model="config.cond1" type="checkbox" />
                  <span>比我贵的</span>
                </label>
                <label class="pt-checkbox-label">
                  <input v-model="config.cond2" type="checkbox" />
                  <span>比我便宜的</span>
                  <span class="pt-rec-tag">推荐</span>
                </label>
                <label class="pt-checkbox-label">
                  <input v-model="config.cond3" type="checkbox" />
                  <span>和我相同的</span>
                  <span class="pt-rec-tag">推荐</span>
                </label>
              </div>
            </section>

            <section class="pt-config-section">
              <h3 class="pt-config-title">汇率</h3>
              <div class="pt-config-rate">
                实时汇率：1人民币 = <strong>{{ cnyPerRub ?? '—' }}</strong> ₽
              </div>
            </section>

            <section class="pt-config-section">
              <h3 class="pt-config-title">申诉</h3>
              <div class="pt-config-options">
                <label class="pt-radio-label">
                  <input v-model="config.appeal" type="radio" value="price" />
                  <span>价格异常</span>
                </label>
                <label class="pt-radio-label">
                  <input v-model="config.appeal" type="radio" value="notMine" />
                  <span>非我方商品</span>
                  <span class="pt-rec-tag">推荐</span>
                </label>
              </div>
            </section>

            <section class="pt-config-section">
              <div class="pt-form-item__label">申诉内容：</div>
              <textarea
                v-model="config.text"
                class="pt-textarea pt-kick-config__textarea"
                rows="5"
                placeholder="请输入申诉内容..."
                aria-label="申诉内容"
              ></textarea>
              <div class="pt-kick-config__fill">
                <button type="button" class="pt-btn pt-btn--small pt-btn--primary-plain" @click="fillDefaultText">
                  填入默认申诉文案
                </button>
              </div>
            </section>

            <section class="pt-config-section pt-config-switch-row">
              <div class="pt-config-switch-row__head">
                <div class="pt-config-switch-row__label-wrap">
                  <span class="pt-config-switch-row__label">上传证据文件(Yandex)</span>
                  <span
                    class="pt-help"
                    title="开启后执行时把已生成的商品PSD上传到Yandex网盘，公开链接会附进申诉文案与执行记录；PSD生成失败的商品不带证据上传；列表里手动上传过证据的商品直接用该链接，不再重新生成"
                  >
                    <HelpCircle :size="14" />
                  </span>
                </div>
                <button
                  type="button"
                  class="pt-switch"
                  :class="{ 'is-on': config.psd }"
                  role="switch"
                  aria-label="上传证据文件(Yandex)"
                  :aria-checked="config.psd"
                  @click="config.psd = !config.psd"
                >
                  <span class="pt-switch__dot"></span>
                </button>
              </div>
              <div class="pt-config-switch-row__tip">
                生成 PSD 需消耗积分，按图层数计费：35 积分/层，生成成功才扣费。图层数由 AI 拆解结果决定，每个商品的实际消耗会在执行日志里逐条列出。
              </div>
            </section>

            <div class="pt-kick-config__footer">
              <button type="button" class="pt-btn pt-btn--primary" :disabled="configSaving" @click="saveConfig">
                保存配置
              </button>
            </div>
          </div>
        </div>

        <!-- 踢跟卖记录 -->
        <div v-else-if="activeTab === 'record'" class="pt-kick-panel">
          <div class="pt-kick-record-filter">
            <ShopSelect
              v-model="recShopId"
              class="pt-kick-record-filter__shop"
              :options="shopOptions"
              placeholder="全部店铺"
              small
              @change="searchRecords"
            />
            <input
              v-model="recMySku"
              class="pt-input pt-input--small"
              type="text"
              placeholder="我方SKU"
              aria-label="我方SKU"
              @keyup.enter="searchRecords"
            />
            <input
              v-model="recCompetitorSku"
              class="pt-input pt-input--small"
              type="text"
              placeholder="竞品SKU"
              aria-label="竞品SKU"
              @keyup.enter="searchRecords"
            />
            <button type="button" class="pt-btn pt-btn--small pt-btn--primary" @click="searchRecords">查询</button>
            <button type="button" class="pt-btn pt-btn--small pt-btn--default" @click="resetRecords">重置</button>
          </div>
          <div class="pt-kick-card">
            <div class="pt-drawer-table-scroll">
              <table class="pt-table pt-kick-table pt-kick-record-table">
                <thead>
                  <tr>
                    <th style="width: 130px">店铺</th>
                    <th style="min-width: 120px">我方SKU</th>
                    <th style="width: 120px">我方售价(₽)</th>
                    <th style="min-width: 120px">竞品SKU</th>
                    <th style="width: 120px">竞品售价(₽)</th>
                    <th style="width: 110px">申诉类型</th>
                    <th style="min-width: 200px">任务配置</th>
                    <th style="min-width: 240px">申诉说明</th>
                    <th style="width: 230px">证据链接(Yandex)</th>
                    <th style="width: 170px">执行时间</th>
                    <th class="pt-sticky-right" style="width: 120px">
                      <span class="pt-th-with-help">
                        上传结果
                        <span
                          class="pt-help"
                          title="证据已提交至 Ozon 平台，等待官方审核处理。可稍后刷新页面，查看跟卖数量的更新结果。"
                        >
                          <HelpCircle :size="13" />
                        </span>
                      </span>
                    </th>
                  </tr>
                </thead>
                <tbody v-if="records.length">
                  <tr v-for="rec in records" :key="String(rec.id)">
                    <td>
                      <div class="pt-cell" :title="rec.shopName || ''">{{ rec.shopName || '—' }}</div>
                    </td>
                    <td>
                      <div class="pt-cell">{{ rec.mySku || '—' }}</div>
                    </td>
                    <td>
                      <div class="pt-cell">{{ rec.myPriceRub != null && rec.myPriceRub !== '' ? `${rec.myPriceRub} ₽` : '—' }}</div>
                    </td>
                    <td>
                      <div class="pt-cell" :title="rec.competitorUrl || ''">{{ rec.competitorSku || '—' }}</div>
                    </td>
                    <td>
                      <div class="pt-cell">{{ rec.priceRub != null && rec.priceRub !== '' ? `${rec.priceRub} ₽` : '—' }}</div>
                    </td>
                    <td>
                      <div class="pt-cell">
                        <span class="pt-tag" :class="`pt-tag--${recordReason(rec.reasonCode).type}`">
                          {{ recordReason(rec.reasonCode).label }}
                        </span>
                      </div>
                    </td>
                    <td>
                      <div class="pt-cell pt-record-ellipsis" :title="rec.taskConfig || ''">{{ rec.taskConfig || '—' }}</div>
                    </td>
                    <td>
                      <div class="pt-cell pt-record-ellipsis" :title="rec.reasonMessage || ''">{{ rec.reasonMessage || '—' }}</div>
                    </td>
                    <td>
                      <div class="pt-cell">
                        <a
                          v-if="rec.psdUrl"
                          class="pt-link"
                          :href="rec.psdUrl"
                          target="_blank"
                          rel="noopener"
                          :title="rec.psdUrl"
                        >{{ shortUrl(rec.psdUrl) }}</a>
                        <span v-else class="pt-muted">—</span>
                      </div>
                    </td>
                    <td>
                      <div class="pt-cell">{{ rec.createTime || '—' }}</div>
                    </td>
                    <td class="pt-sticky-right">
                      <div class="pt-cell">
                        <span class="pt-tag" :class="`pt-tag--${recordResult(rec.result).type}`">
                          {{ recordResult(rec.result).label }}
                        </span>
                      </div>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div v-if="!records.length" class="pt-drawer-empty">
              {{ recLoading ? '加载中...' : '暂无执行记录，点击「执行任务」后生成' }}
            </div>
            <PatrolPagination
              v-if="recTotal > 0"
              :total="recTotal"
              :page="recPage"
              :page-size="recPageSize"
              :page-sizes="[10, 20, 50, 100]"
              :show-jump="false"
              @change="onRecPageChange"
            />
          </div>
        </div>

        <!-- 任务日志 -->
        <div v-else class="pt-kick-panel">
          <div ref="logPanelEl" class="pt-kick-log">
            <template v-if="logs.length">
              <div
                v-for="log in logs"
                :key="log.id"
                class="pt-kick-log__line"
                :class="`is-${log.type}`"
              >
                <span class="pt-kick-log__time">[{{ log.time }}]</span>
                <span class="pt-kick-log__text">{{ log.text }}</span>
              </div>
            </template>
            <div v-else class="pt-kick-log__empty">暂无日志</div>
          </div>
        </div>
      </div>

      <input
        ref="fileInputEl"
        class="pt-hidden-file"
        type="file"
        accept=".psd"
        @change="onFileChange"
      />
    </aside>

    <ConfirmDialog
      :visible="confirmState.visible"
      :title="confirmState.title"
      :message="confirmState.message"
      :confirm-text="confirmState.confirmText"
      :cancel-text="confirmState.cancelText"
      :danger="confirmState.danger"
      @update:visible="confirmState.visible = $event"
      @confirm="onConfirmOk"
      @cancel="onConfirmCancel"
    />
  </div>
</template>
