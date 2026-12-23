<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import {
  Clock,
  FolderPlus,
  Loader2,
  Mail,
  RefreshCw,
  Pencil,
  Plus,
  RotateCcw,
  Search,
  ShieldCheck,
  Sparkles,
  Store,
  UploadCloud,
} from 'lucide-vue-next'

import { http } from '@/shared/api/http'
import { toast } from '@/shared/toast'
import {
  createMetricsRefreshJob,
  getActiveMetricsRefreshJobs,
  getMetricsRefreshJob,
  isActiveMetricsRefreshJob,
  METRICS_JOB_POLL_MS,
  type StoreMetricsRefreshJob,
} from '../api/metricsJobs'

interface StoreItem {
  id: number
  storeId: string
  alias: string
  currency: string
  storeGroup: string
  notifyOn: boolean
  authType: string
  authStatus: string
  ckStatus: '有效' | '已失效'
  credentialStatus?: string
  authTime: string | null
  todayLimit: number
  clientId: string | null
  hasApiKey?: boolean
  apiKey?: string
  keyExpiresAt: string | null
  dailyListingRemain: number | null
  totalListingRemain: number | null
  warehouseCount: number | null
  balanceAmount: number | null
  balanceCurrency?: string | null
  balanceCnyAmount?: number | null
  balanceExchangeRate?: number | null
  balanceRateUpdatedAt?: string | null
  balanceRateSource?: string | null
  balanceConvertible?: boolean
  balancePeriod: string | null
  metricsFetchedAt: string | null
  metricsError: string | null
}

interface ExchangeRateInfo {
  currencyFrom: string
  currencyTo: string
  rate: number | null
  updatedAt: string | null
  source?: string
}

const currentTab = ref<'stores' | 'ck_pool'>('stores')

/** 通知在线商品页等监听方重新拉取店铺选项（新增/编辑/删除/导入/批量删除后触发）。 */
function notifyStoresChanged() {
  window.dispatchEvent(new CustomEvent('stores:changed'))
}

interface SellerShopItem {
  id: number
  shopName: string
  clientId: string
  hasApiKey: boolean
  apiKey: string
  warehouseId: string | null
  hasCookie: boolean
  cookiePreview: string
  profileDir: string
  proxyUrl: string | null
  loginEmail: string | null
  ckStatus: 'active' | 'renewing' | 'expired'
  consecutiveFails: number
  lastKeepaliveAt: string | null
  nextRenewAt: string | null
  lastErrorMsg: string | null
  createdAt: string | null
  updatedAt: string | null
}

interface SellerShopStats {
  total: number
  active: number
  renewing: number
  expired: number
  nextRenewAt: string | null
}

const ckShops = ref<SellerShopItem[]>([])
const ckStats = ref<SellerShopStats>({ total: 0, active: 0, renewing: 0, expired: 0, nextRenewAt: null })
const ckLoading = ref(false)
const ckFilters = reactive({ status: '', keyword: '' })
const busyKeepaliveIds = ref<Set<number>>(new Set())
interface IdentityBrowserState {
  running: boolean
  verified: boolean
  sellerApiStatus: number | null
  sellerVariants: number | null
  sellerTotal: number | null
  message: string
  needLogin?: boolean
  loginEmail?: string
  currentUrl?: string
  shared?: boolean
  anchorShopId?: number
  currentShopId?: number
  currentClientId?: string
  verifiedClientId?: string
  switchError?: string
  // CK 写回结果：卖家接口 200 只代表会话在线，不代表 CK 已落库。
  // 'skipped' 时 cookieWriteReason 说明被归属守卫拒绝的具体原因。
  cookieWrite?: string
  cookieWriteReason?: string
}
const identityBrowserStatus = ref<Record<number, IdentityBrowserState>>({})
const sharedIdentityAnchorId = ref<number | null>(null)
const loginCodeInput = ref('')

// 共享账号批量切店队列（后端串行执行，前端只负责入队与轮询进度）
interface BatchSwitchItem {
  shopId: number
  shopName: string
  clientId: string
  status: string
  message: string
  sellerApiStatus: number | null
  cookieSynced: boolean
  finishedAt: string
}
interface BatchSwitchState {
  running: boolean
  stopped: boolean
  jobId: string
  anchorShopId: number | null
  total: number
  completed: number
  succeeded: number
  failed: number
  currentShopId: number | null
  currentShopName: string
  message: string
  items: BatchSwitchItem[]
  closeWhenDone: boolean
  browserClosed: boolean
}
const batchSwitch = ref<BatchSwitchState | null>(null)
const batchSwitchPolling = ref(false)
const showBatchSwitchPanel = ref(false)
const batchCloseWhenDone = ref(true)

const showCkEditor = ref(false)
const ckEditorTitle = ref('添加保活店铺')
const ckSaving = ref(false)
const ckEditor = reactive({
  id: 0,
  shopName: '',
  clientId: '',
  apiKey: '',
  warehouseId: '',
  proxyUrl: '',
  cookieHeader: '',
  loginEmail: '',
})

const showPasteCkDialog = ref(false)
const pasteCkTarget = ref<SellerShopItem | null>(null)
const pasteCkValue = ref('')
const pasteCkSaving = ref(false)

async function loadCkShops() {
  ckLoading.value = true
  try {
    const res = await http.get<{ list: SellerShopItem[]; total: number; stats: SellerShopStats }>('/api/v1/ozon/ck/shops', {
      params: { status: ckFilters.status, keyword: ckFilters.keyword },
    })
    ckShops.value = res.data.list
    ckStats.value = res.data.stats
  } catch (err) {
    toast((err as Error).message, 'error')
  } finally {
    ckLoading.value = false
  }
}

function switchTab(tab: 'stores' | 'ck_pool') {
  currentTab.value = tab
  if (tab === 'ck_pool') {
    loadCkShops()
  } else {
    // 离开保活池就停掉身份浏览器的轮询，避免后台空转
    stopIdentityPolling()
    load()
  }
}

async function triggerKeepalive(shop: SellerShopItem) {
  busyKeepaliveIds.value.add(shop.id)
  try {
    const res = await http.post<{ success: boolean; error?: string; ckStatus: string }>(`/api/v1/ozon/ck/shops/${shop.id}/keepalive`)
    if (res.data.success) {
      toast(`店铺「${shop.shopName}」静默保活成功！已置换新 Cookie`, 'success')
    } else {
      toast(`店铺「${shop.shopName}」保活未成功: ${res.data.error || '会话可能已失效'}`, 'error')
    }
    await loadCkShops()
  } catch (err) {
    toast((err as Error).message, 'error')
  } finally {
    busyKeepaliveIds.value.delete(shop.id)
  }
}

async function openIdentityBrowser(shop: SellerShopItem) {
  try {
    const response = await http.post<{ ok: boolean; message: string }>(`/api/v1/ozon/ck/shops/${shop.id}/identity-browser`)
    toast(response.data.message, 'success')
    await refreshIdentityBrowserStatus(shop)
  } catch (err) {
    toast((err as Error).message, 'error')
  }
}

async function clickLogin(shop: SellerShopItem) {
  try {
    await http.post(`/api/v1/ozon/ck/shops/${shop.id}/identity-login`, { email: shop.loginEmail || '' })
    toast(`已在身份浏览器中点击登录并填入邮箱「${shop.loginEmail || '（未配置）'}」，请到邮箱接码后填入`, 'success')
    await refreshIdentityBrowserStatus(shop)
  } catch (err) {
    toast((err as Error).message, 'error')
  }
}

async function submitLoginCode(shop: SellerShopItem) {
  const code = loginCodeInput.value.trim()
  if (!code) { toast('请输入收到的验证码', 'error'); return }
  try {
    await http.post(`/api/v1/ozon/ck/shops/${shop.id}/identity-code`, { code })
    toast('验证码已填入身份浏览器登录页', 'success')
    loginCodeInput.value = ''
    await refreshIdentityBrowserStatus(shop)
  } catch (err) {
    toast((err as Error).message, 'error')
  }
}

async function openSharedIdentityBrowser(shop: SellerShopItem) {
  try {
    const response = await http.post<{
      ok: boolean
      shared: boolean
      anchorShopId?: number
      profileDir?: string
      message: string
    }>(`/api/v1/ozon/ck/shops/${shop.id}/shared-identity-browser`)
    sharedIdentityAnchorId.value = response.data.anchorShopId || shop.id
    toast(response.data.message, 'success')
    await refreshIdentityBrowserStatus({
      ...shop,
      id: sharedIdentityAnchorId.value,
    })
  } catch (err) {
    toast((err as Error).message, 'error')
  }
}

async function switchSharedIdentityShop(target: SellerShopItem) {
  const anchorId = sharedIdentityAnchorId.value
  if (!anchorId) {
    toast('请先打开共享账号浏览器', 'error')
    return
  }
  try {
    await http.post(`/api/v1/ozon/ck/shops/${anchorId}/shared-identity-switch`, {
      targetShopId: target.id,
    })
    toast(`已请求切换到「${target.shopName}」，等待卖家接口验证`, 'success')
    await refreshIdentityBrowserStatus({ ...target, id: anchorId })
  } catch (err) {
    toast((err as Error).message, 'error')
  }
}

const identityPollTimers = new Map<number, number>()

function stopIdentityPolling() {
  for (const timer of identityPollTimers.values()) {
    window.clearTimeout(timer)
  }
  identityPollTimers.clear()
}

async function refreshIdentityBrowserStatus(shop: SellerShopItem) {
  // 同一店铺只保留一个轮询定时器：反复点击「打开浏览器」不会叠加请求
  const pending = identityPollTimers.get(shop.id)
  if (pending !== undefined) {
    window.clearTimeout(pending)
    identityPollTimers.delete(shop.id)
  }
  try {
    const response = await http.get(`/api/v1/ozon/ck/shops/${shop.id}/identity-browser`)
    identityBrowserStatus.value[shop.id] = response.data
    // 只在「保活池」页且浏览器确实在跑时才继续轮询，避免离开页面后空转
    const stillRunning = currentTab.value === 'ck_pool' && response.data?.running
    if (stillRunning) {
      const timer = window.setTimeout(() => {
        identityPollTimers.delete(shop.id)
        void refreshIdentityBrowserStatus(shop)
      }, 5000)
      identityPollTimers.set(shop.id, timer)
    }
  } catch {
    // The shop may have been removed while its browser is open.
  }
}

onUnmounted(() => {
  stopIdentityPolling()
  batchSwitchPolling.value = false
  metricsDisposed = true
  stopMetricsJobPolling()
})

// -- 共享账号批量切店 ------------------------------------------------------

function shopsInSharedAccount(): SellerShopItem[] {
  const anchorId = sharedIdentityAnchorId.value
  const anchor = ckShops.value.find((item) => item.id === anchorId)
  const anchorEmail = (anchor?.loginEmail || '').trim().toLowerCase()
  if (!anchorEmail) {
    // 没有登录邮箱时**不能**退化成「只有锚定店铺」。
    //
    // 后端 get_shared_profile_dir("") 会回落到同一个 "default" 共享目录，
    // 也就是说邮箱为空时所有店铺本来就在同一个共享浏览器里，批量切店接口
    // 也会正常接受（实测 200）。此前前端在此处只返回锚定店铺，导致面板
    // 以「请确认各店登录邮箱已填写且一致」拒绝，与后端行为不一致 ——
    // 把「标签不可读」误当成「功能不可用」。
    return anchor ? ckShops.value : []
  }
  return ckShops.value.filter(
    (item) => (item.loginEmail || '').trim().toLowerCase() === anchorEmail,
  )
}

function openBatchSwitchPanel() {
  if (!sharedIdentityAnchorId.value) {
    toast('请先打开共享账号浏览器', 'error')
    return
  }
  const accountShops = shopsInSharedAccount()
  const anchorId = sharedIdentityAnchorId.value
  const others = accountShops.filter((item) => item.id !== anchorId)
  if (!others.length) {
    toast('当前共享账号下没有其他店铺可切换（该账号仅绑定了锚定店铺这一家）', 'error')
    return
  }
  showBatchSwitchPanel.value = true
}

async function startBatchSwitch() {
  const anchorId = sharedIdentityAnchorId.value
  if (!anchorId) return
  const targets = shopsInSharedAccount()
    .filter((item) => item.id !== anchorId)
    .map((item) => item.id)
  if (!targets.length) {
    toast('没有可切换的目标店铺', 'error')
    return
  }
  try {
    const res = await http.post<BatchSwitchState>('/api/v1/ozon/ck/shared-identity-batch', {
      shopIds: targets,
      anchorShopId: anchorId,
      syncCookies: true,
      closeWhenDone: batchCloseWhenDone.value,
    })
    batchSwitch.value = res.data
    toast(`已开始批量切店，共 ${res.data.total} 家店铺`, 'success')
    pollBatchSwitch()
  } catch (err) {
    toast((err as Error).message, 'error')
  }
}

async function stopBatchSwitch() {
  try {
    const res = await http.post<BatchSwitchState>('/api/v1/ozon/ck/shared-identity-batch/stop')
    batchSwitch.value = res.data
    toast('已请求停止批量切店', 'success')
  } catch (err) {
    toast((err as Error).message, 'error')
  }
}

async function resetBatchSwitch() {
  try {
    const res = await http.post<BatchSwitchState>('/api/v1/ozon/ck/shared-identity-batch/reset')
    batchSwitch.value = res.data
    batchSwitchPolling.value = false
  } catch (err) {
    toast((err as Error).message, 'error')
  }
}

async function pollBatchSwitch() {
  if (batchSwitchPolling.value) return
  batchSwitchPolling.value = true
  try {
    while (batchSwitchPolling.value) {
      const res = await http.get<BatchSwitchState>('/api/v1/ozon/ck/shared-identity-batch')
      batchSwitch.value = res.data
      if (!res.data.running) break
      await new Promise((resolve) => window.setTimeout(resolve, 2000))
    }
  } catch {
    // 轮询失败就停止，用户可手动重新查询
  } finally {
    batchSwitchPolling.value = false
    const anchorId = sharedIdentityAnchorId.value
    if (anchorId) {
      const anchor = ckShops.value.find((item) => item.id === anchorId)
      if (anchor) await refreshIdentityBrowserStatus(anchor)
    }
    await loadCkShops()
  }
}

async function refreshBatchSwitchStatus() {
  try {
    const res = await http.get<BatchSwitchState>('/api/v1/ozon/ck/shared-identity-batch')
    batchSwitch.value = res.data
    if (res.data.running) pollBatchSwitch()
  } catch {
    // 后端未启动或队列不可用时保持静默
  }
}

// -- 共享账号登录邮箱（共享 profile 由邮箱计算，必须先填）-------------------

const showSharedEmailDialog = ref(false)
const sharedEmailInput = ref('')
const sharedEmailAll = ref(true)
const sharedEmailSaving = ref(false)

function openSharedEmailDialog() {
  const anchor = ckShops.value.find((item) => item.id === sharedIdentityAnchorId.value)
  sharedEmailInput.value = (anchor?.loginEmail || '').trim()
  sharedEmailAll.value = true
  showSharedEmailDialog.value = true
}

async function saveSharedEmail() {
  const email = sharedEmailInput.value.trim()
  if (!email) {
    toast('请输入 Ozon 登录邮箱', 'error')
    return
  }
  sharedEmailSaving.value = true
  try {
    const payload: { loginEmail: string; shopIds?: number[] } = { loginEmail: email }
    if (!sharedEmailAll.value) {
      const anchorId = sharedIdentityAnchorId.value
      const targets = shopsInSharedAccount()
        .filter((item) => item.id !== anchorId)
        .map((item) => item.id)
      payload.shopIds = [anchorId as number, ...targets]
    }
    const res = await http.post<{ updated: number; message: string }>(
      '/api/v1/ozon/ck/shared-identity-set-email',
      payload,
    )
    toast(res.data.message, 'success')
    showSharedEmailDialog.value = false
    await loadCkShops()
  } catch (err) {
    toast((err as Error).message, 'error')
  } finally {
    sharedEmailSaving.value = false
  }
}

// -- 真实切换机制采样（实机排查用）-----------------------------------------

const switchMechanism = ref<Record<string, unknown> | null>(null)
const showSwitchMechanism = ref(false)
const switchMechanismLoading = ref(false)

async function dumpSwitchMechanism(shop: SellerShopItem) {
  const anchorId = sharedIdentityAnchorId.value || shop.id
  switchMechanismLoading.value = true
  try {
    const res = await http.post<{ ok: boolean; mechanism: Record<string, unknown> }>(
      `/api/v1/ozon/ck/shops/${anchorId}/shared-identity-dump-switch`,
      undefined,
      // 采样包含「观察 5 秒网络请求」+ 若干探针请求；默认 30s 客户端超时不够，
      // 会让前端提前中断并报失败（后端其实仍在正常采样）。后端等待窗口是 45s。
      { timeout: 60_000 },
    )
    switchMechanism.value = res.data.mechanism
    showSwitchMechanism.value = true
    toast('已采样真实切换机制，请把结果反馈给开发以便适配', 'success')
  } catch (err) {
    toast((err as Error).message, 'error')
  } finally {
    switchMechanismLoading.value = false
  }
}

function batchItemStatusText(item: BatchSwitchItem): string {
  switch (item.status) {
    case 'pending':
      return '等待切换'
    case 'switching':
      return '切换校验中'
    case 'success':
      return '已切换并校验'
    case 'skipped':
      return '已跳过'
    case 'failed':
      // 把后端的失败原因带出来：只说「失败」无法定位，而切店失败的原因
      // （会话失效 / company_id 不一致 / 200 但未回显 company_id）处置方式完全不同。
      return item.message ? `失败：${item.message}` : '失败'
    default:
      return item.status
  }
}

function statusForShop(shop: SellerShopItem): IdentityBrowserState | undefined {
  const direct = identityBrowserStatus.value[shop.id]
  if (direct?.running || direct?.shared) return direct
  const anchorId = sharedIdentityAnchorId.value
  const shared = anchorId ? identityBrowserStatus.value[anchorId] : undefined
  return shared?.shared ? shared : direct
}

async function syncFromStores() {
  try {
    const res = await http.post<{ message: string }>('/api/v1/ozon/ck/shops/import-from-stores')
    toast(res.data.message, 'success')
    await loadCkShops()
  } catch (err) {
    toast((err as Error).message, 'error')
  }
}

async function runDueKeepalives() {
  try {
    const res = await http.post<{ totalProcessed: number }>('/api/v1/ozon/ck/keepalive-due')
    toast(`已检查并触发 ${res.data.totalProcessed} 个续约任务`, 'success')
    await loadCkShops()
  } catch (err) {
    toast((err as Error).message, 'error')
  }
}

// 统一接码邮箱（全局一个；各店登录邮箱转发汇聚到这里）
interface MailConfig {
  enabled: boolean
  mode: 'pickup' | 'imap'
  pickup_url: string
  imap_host: string
  imap_port: number
  username: string
  password: string
  folder: string
  sender_contains: string
  code_regex: string
  poll_seconds: number
  poll_interval: number
  hasPassword?: boolean
}
const showMailDialog = ref(false)
const mailSaving = ref(false)
const mailTesting = ref(false)
const mailEditor = reactive<MailConfig>({
  enabled: false,
  mode: 'pickup',
  pickup_url: '',
  imap_host: '',
  imap_port: 993,
  username: '',
  password: '',
  folder: 'INBOX',
  sender_contains: 'ozon',
  code_regex: '\\b(\\d{4,8})\\b',
  poll_seconds: 60,
  poll_interval: 3,
})

async function openMailCodeDialog() {
  showMailDialog.value = true
  try {
    const res = await http.get<MailConfig>('/api/v1/ozon/mail-code/config')
    Object.assign(mailEditor, res.data)
  } catch (err) {
    toast((err as Error).message, 'error')
  }
}

async function saveMailConfig() {
  mailSaving.value = true
  try {
    const res = await http.put<MailConfig>('/api/v1/ozon/mail-code/config', { ...mailEditor })
    Object.assign(mailEditor, res.data)
    toast('接码邮箱配置已保存', 'success')
  } catch (err) {
    toast((err as Error).message, 'error')
  } finally {
    mailSaving.value = false
  }
}

async function testMailConfig() {
  mailTesting.value = true
  try {
    const res = await http.post<{ ok: boolean; messages: number }>('/api/v1/ozon/mail-code/test')
    toast(`连接成功，收件箱共 ${res.data.messages} 封邮件`, 'success')
  } catch (err) {
    toast((err as Error).message, 'error')
  } finally {
    mailTesting.value = false
  }
}

async function fetchCodeIntoBrowser(shop: SellerShopItem) {
  try {
    const res = await http.post<{ code: string }>(`/api/v1/ozon/ck/shops/${shop.id}/identity-code`, {})
    toast(`已从接码邮箱取到验证码 ${res.data.code} 并填入登录页`, 'success')
    await refreshIdentityBrowserStatus(shop)
  } catch (err) {
    toast((err as Error).message, 'error')
  }
}

function openCreateCkShop() {
  Object.assign(ckEditor, {
    id: 0,
    shopName: '',
    clientId: '',
    apiKey: '',
    warehouseId: '',
    proxyUrl: '',
    cookieHeader: '',
    loginEmail: '',
  })
  ckEditorTitle.value = '添加保活店铺'
  showCkEditor.value = true
}

function openEditCkShop(shop: SellerShopItem) {
  Object.assign(ckEditor, {
    id: shop.id,
    shopName: shop.shopName,
    clientId: shop.clientId,
    apiKey: '',
    warehouseId: shop.warehouseId || '',
    proxyUrl: shop.proxyUrl || '',
    cookieHeader: '',
    loginEmail: shop.loginEmail || '',
  })
  ckEditorTitle.value = '编辑保活店铺'
  showCkEditor.value = true
}

async function saveCkShop() {
  if (!ckEditor.clientId.trim()) {
    toast('Client ID (Company ID) 不能为空', 'error')
    return
  }
  ckSaving.value = true
  try {
    if (ckEditor.id) {
      await http.put(`/api/v1/ozon/ck/shops/${ckEditor.id}`, {
        shopName: ckEditor.shopName,
        apiKey: ckEditor.apiKey,
        warehouseId: ckEditor.warehouseId,
        proxyUrl: ckEditor.proxyUrl,
        cookieHeader: ckEditor.cookieHeader,
        loginEmail: ckEditor.loginEmail,
      })
      toast('店铺配置已更新', 'success')
    } else {
      await http.post('/api/v1/ozon/ck/shops', {
        shopName: ckEditor.shopName,
        clientId: ckEditor.clientId,
        apiKey: ckEditor.apiKey,
        warehouseId: ckEditor.warehouseId,
        proxyUrl: ckEditor.proxyUrl,
        cookieHeader: ckEditor.cookieHeader,
        loginEmail: ckEditor.loginEmail,
      })
      toast('店铺已添加至保活池', 'success')
    }
    showCkEditor.value = false
    await loadCkShops()
  } catch (err) {
    toast((err as Error).message, 'error')
  } finally {
    ckSaving.value = false
  }
}

function openFastPasteCk(shop: SellerShopItem) {
  pasteCkTarget.value = shop
  pasteCkValue.value = ''
  showPasteCkDialog.value = true
}

async function saveFastPasteCk() {
  if (!pasteCkTarget.value) return
  if (!pasteCkValue.value.trim()) {
    toast('请输入或粘贴 Cookie 字符串', 'error')
    return
  }
  pasteCkSaving.value = true
  try {
    const res = await http.put<{
      success?: boolean
      ckStatus?: string
      lastErrorMsg?: string | null
    }>(`/api/v1/ozon/ck/shops/${pasteCkTarget.value.id}`, {
      cookieHeader: pasteCkValue.value.trim(),
    })
    // 后端只在「结构上是合格凭证」时才会置为 active；即便如此也**没有**
    // 向 Ozon 验证过它真的可用。不要承诺「已恢复健康」。
    if (res.data?.ckStatus === 'active') {
      toast(
        `已保存店铺「${pasteCkTarget.value.shopName}」的 Cookie。` +
          `注意：这是本地保存，尚未向 Ozon 验证，请点「静默保活」确认真实可用。`,
        'success',
      )
    } else {
      toast(
        `已保存 Cookie，但未通过格式校验，店铺仍标记为需保活：` +
          `${res.data?.lastErrorMsg || '凭证结构不完整'}`,
        'error',
      )
      }
    showPasteCkDialog.value = false
    await loadCkShops()
  } catch (err) {
    toast((err as Error).message, 'error')
  } finally {
    pasteCkSaving.value = false
  }
}

async function deleteCkShop(shop: SellerShopItem) {
  if (!window.confirm(`确定从保活池中移除店铺「${shop.shopName}」(${shop.clientId})？这不会删除官方API店铺。`)) return
  try {
    await http.delete(`/api/v1/ozon/ck/shops/${shop.id}`)
    toast('已从保活池移除该店铺', 'success')
    await loadCkShops()
  } catch (err) {
    toast((err as Error).message, 'error')
  }
}

const stores = ref<StoreItem[]>([])
const groups = ref<string[]>([])
const selected = ref<Set<number>>(new Set())
const loading = ref(false)
const refreshFailures = ref<Record<string, string>>({})

// 余额折算汇率（来自定价配置，页面读缓存，不实时请求外部汇率）
const exchangeRate = ref<ExchangeRateInfo | null>(null)
const exchangeRateLoading = ref(false)
const exchangeRateError = ref('')
const showRateDialog = ref(false)
const rateInput = ref('')
const rateSaving = ref(false)

const filters = reactive({ group: '', ckStatus: '', notify: '', keyword: '' })

function formatMoney(value: number): string {
  const fixed = Number(value).toFixed(2)
  return fixed === '-0.00' ? '0.00' : fixed
}

function formatRate(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(Number(value))) return '—'
  return String(Number(value))
}

function balanceErrorText(metricsError: string | null): string {
  if (!metricsError) return ''
  const segment = metricsError
    .split(';')
    .map((part) => part.trim())
    .find((part) => part.startsWith('balance:'))
  return segment ? segment.slice('balance:'.length).trim() : ''
}

function balanceView(store: StoreItem) {
  const period = store.balancePeriod || '未知账期'
  const fetched = store.metricsFetchedAt || '未知时间'
  const rawError = balanceErrorText(store.metricsError)
  const missingCurrencyWarning = rawError.includes('balance_currency_missing')
  const metricsFailure = rawError && !missingCurrencyWarning ? rawError : ''
  const refreshError = metricsFailure || refreshFailures.value[store.storeId] || ''
  const warnTag = refreshError ? '刷新失败' : ''

  if (store.balanceAmount == null) {
    const sub = refreshError ? `上次刷新失败：${refreshError}` : ''
    return {
      main: '—',
      sub,
      tooltip: refreshError ? `余额刷新失败：${refreshError} · 指标获取 ${fetched}` : `账期 ${period}`,
      tone: 'normal' as const,
      warnTag,
    }
  }

  const raw = formatMoney(store.balanceAmount)
  const currency = (store.balanceCurrency || '').toUpperCase()
  const failureSuffix = refreshError ? ` · 上次刷新失败：${refreshError}` : ''

  if (currency === 'CNY') {
    const cny = formatMoney(store.balanceCnyAmount ?? store.balanceAmount)
    const failureText = refreshError ? `上次刷新失败，缓存于 ${fetched} · ` : ''
    return {
      main: `${cny} CNY`,
      sub: `${failureText}原币 ${raw} CNY（无需折算）`,
      tooltip: `账期 ${period} · 原币 CNY（无需折算） · 指标获取 ${fetched}${failureSuffix}`,
      tone: store.balanceAmount < 0 ? ('negative' as const) : ('normal' as const),
      warnTag,
    }
  }

  if (!currency) {
    const failureText = refreshError ? ` · 上次刷新失败，缓存于 ${fetched}` : ''
    return {
      main: `${raw} 原币未知`,
      sub: `原币未知，请点击刷新${failureText}`,
      tooltip: `账期 ${period} · 原币未知，请刷新同步余额币种 · 指标获取 ${fetched}${failureSuffix}`,
      tone: 'warning' as const,
      warnTag,
    }
  }

  if (store.balanceConvertible && store.balanceCnyAmount != null) {
    const cny = formatMoney(store.balanceCnyAmount)
    const rateText = store.balanceExchangeRate != null
      ? `汇率 1 CNY = ${formatRate(store.balanceExchangeRate)} ${currency}`
      : ''
    const failureText = refreshError ? `上次刷新失败，缓存于 ${fetched} · ` : ''
    return {
      main: `${cny} CNY`,
      sub: `${failureText}原币 ${raw} ${currency}`,
      tooltip: [
        `账期 ${period}`,
        `原币 ${raw} ${currency}`,
        rateText,
        `更新于 ${store.balanceRateUpdatedAt || '未知'}`,
        `指标获取 ${fetched}`,
        `来源 ${store.balanceRateSource || 'unavailable'}`,
      ].filter(Boolean).join(' · ') + failureSuffix,
      tone: store.balanceAmount < 0 ? ('negative' as const) : ('normal' as const),
      warnTag,
    }
  }

  const degradeText = currency === 'RUB'
    ? '汇率不可用，暂未折算人民币'
    : `暂不支持 ${currency} 折算`
  const failureText = refreshError ? ` · 上次刷新失败，缓存于 ${fetched}` : ''
  return {
    main: `${raw} ${currency}`,
    sub: `${degradeText}${failureText}`,
    tooltip: `账期 ${period} · ${degradeText} · 指标获取 ${fetched}${failureSuffix}`,
    tone: 'warning' as const,
    warnTag,
  }
}

const showEditor = ref(false)
const editorTitle = ref('添加店铺')
const saving = ref(false)
const editor = reactive({
  id: 0,
  storeId: '',
  alias: '',
  currency: 'RUB',
  group: '默认',
  notifyOn: true,
  clientId: '',
  apiKey: '',
  cookieHeader: '',
})

// 新建分组（老版 store.js:showAddGroupDialog，纯前端分组标签 + 刷新分组列表）
const showGroupDialog = ref(false)
const newGroupName = ref('')

function openGroupDialog() {
  newGroupName.value = ''
  showGroupDialog.value = true
}

async function createGroup() {
  const name = newGroupName.value.trim()
  if (!name) { toast('请输入分组名称', 'error'); return }
  if (groups.value.includes(name)) { toast(`分组「${name}」已存在`, 'info'); return }
  groups.value = [...groups.value, name]
  showGroupDialog.value = false
  toast(`分组「${name}」已创建，可在添加/编辑店铺时选用`, 'success')
}

const showBatchDialog = ref(false)
const batchMode = ref<'group' | 'currency'>('group')
const batchValue = ref('')

// Required fields for an API store and its CK-to-Client-ID association.
const fieldErrors = reactive<Record<string, string>>({})
const showApiKey = ref(false)
function clearErrors() { for (const key of Object.keys(fieldErrors)) delete fieldErrors[key] }

function validateEditor(): boolean {
  clearErrors()
  if (!editor.storeId.trim()) fieldErrors.storeId = '店铺 ID 不能为空'
  if (!editor.alias.trim()) fieldErrors.alias = '店铺别名不能为空'
  else if (editor.alias.trim().length < 2) fieldErrors.alias = '别名至少 2 个字符'
  if (!editor.currency) fieldErrors.currency = '请选择店铺币种'
  if (!editor.clientId.trim()) fieldErrors.clientId = 'Client-Id 不能为空'
  if (!editor.id && !editor.apiKey.trim()) fieldErrors.apiKey = 'API Key 不能为空'
  return Object.keys(fieldErrors).length === 0
}

const selectedIds = computed(() => Array.from(selected.value))

function toggleSelectAll(event: Event) {
  const checked = (event.target as HTMLInputElement).checked
  selected.value = checked ? new Set(stores.value.map((s) => s.id)) : new Set()
}

function toggleSelect(id: number, event: Event) {
  const checked = (event.target as HTMLInputElement).checked
  if (checked) selected.value.add(id)
  else selected.value.delete(id)
}

async function load() {
  loading.value = true
  try {
    const response = await http.get<{ list: StoreItem[] }>('/api/stores', { params: { ...filters } })
    stores.value = response.data.list
    selected.value = new Set()
  } catch (error) {
    toast((error as Error).message, 'error')
  } finally {
    loading.value = false
  }
  try {
    groups.value = await http.get<string[]>('/api/stores/groups').then((r) => r.data)
  } catch {
    groups.value = ['默认']
  }
}

function resetFilters() {
  filters.group = ''
  filters.ckStatus = ''
  filters.notify = ''
  filters.keyword = ''
  load()
}

function openCreate() {
  Object.assign(editor, {
    id: 0,
    storeId: '',
    alias: '',
    currency: 'RUB',
    group: '新店',
    notifyOn: true,
    clientId: '',
    apiKey: '',
    cookieHeader: '',
  })
  editorTitle.value = '添加店铺'
  showEditor.value = true
}

function openEdit(store: StoreItem) {
  Object.assign(editor, {
    id: store.id,
    storeId: store.storeId,
    alias: store.alias,
    currency: store.currency,
    group: store.storeGroup,
    notifyOn: store.notifyOn,
    clientId: store.clientId || '',
    apiKey: '',
    cookieHeader: '',
  })
  editorTitle.value = '编辑店铺'
  showEditor.value = true
}

async function save() {
  if (!validateEditor()) {
    toast('请检查表单中的必填项', 'error')
    return
  }
  saving.value = true
  try {
    if (editor.id) {
      await http.put(`/api/stores/${editor.id}`, {
        alias: editor.alias,
        currency: editor.currency,
        group: editor.group,
        notifyOn: editor.notifyOn,
        clientId: editor.clientId,
        apiKey: editor.apiKey || '',
        cookieHeader: editor.cookieHeader,
      })
      toast('更新成功', 'success')
    } else {
      await http.post('/api/stores', {
        storeId: editor.storeId,
        alias: editor.alias,
        currency: editor.currency,
        group: editor.group,
        notifyOn: editor.notifyOn,
        clientId: editor.clientId,
        apiKey: editor.apiKey,
        cookieHeader: editor.cookieHeader,
      })
      toast('店铺添加成功', 'success')
    }
    showEditor.value = false
    await load()
    notifyStoresChanged()
  } catch (error) {
    toast((error as Error).message, 'error')
  } finally {
    saving.value = false
  }
}

async function removeStore(store: StoreItem) {
  if (!window.confirm(`确定删除店铺「${store.alias}」？`)) return
  await http.delete(`/api/stores/${store.id}`)
  toast('删除成功', 'success')
  await load()
  notifyStoresChanged()
}

async function loadExchangeRate() {
  exchangeRateLoading.value = true
  exchangeRateError.value = ''
  try {
    const response = await http.get<ExchangeRateInfo>('/api/pricing/exchange-rate')
    exchangeRate.value = response.data
  } catch (error) {
    exchangeRate.value = null
    exchangeRateError.value = (error as Error).message || '汇率加载失败'
  } finally {
    exchangeRateLoading.value = false
  }
}

function openRateDialog() {
  rateInput.value = exchangeRate.value?.rate != null ? String(exchangeRate.value.rate) : ''
  showRateDialog.value = true
}

async function saveExchangeRate() {
  const parsed = Number(rateInput.value)
  if (!Number.isFinite(parsed) || parsed <= 0) {
    toast('请输入大于 0 的汇率', 'error')
    return
  }
  rateSaving.value = true
  try {
    const response = await http.post<ExchangeRateInfo>('/api/pricing/exchange-rate', { rate: parsed })
    exchangeRate.value = response.data
    exchangeRateError.value = ''
    showRateDialog.value = false
    toast('汇率已更新，余额折算已同步刷新', 'success')
    await load()
  } catch (error) {
    toast((error as Error).message, 'error')
  } finally {
    rateSaving.value = false
  }
}

// 店铺指标：后台持久化任务逐店刷新，前端轮询进度，避免长耗时 Ozon 请求撞上 30s axios 超时。
const allMetricsJob = ref<StoreMetricsRefreshJob | null>(null)
const storeMetricsJobs = reactive<Record<number, StoreMetricsRefreshJob>>({})
const metricsPollTimers = new Map<string, number>()
const metricsPollErrors = new Map<string, number>()
const metricsHandledJobs = new Set<string>()
const metricsNotifiedJobs = new Set<string>()
let metricsDisposed = false

const refreshingAll = computed(() => isActiveMetricsRefreshJob(allMetricsJob.value))

function updateMetricsJob(job: StoreMetricsRefreshJob) {
  if (job.scope === 'all') {
    allMetricsJob.value = job
  } else if (job.storePk != null) {
    storeMetricsJobs[job.storePk] = job
  }
}

function findMetricsJob(jobId: string): StoreMetricsRefreshJob | null {
  if (allMetricsJob.value?.jobId === jobId) return allMetricsJob.value
  for (const job of Object.values(storeMetricsJobs)) {
    if (job.jobId === jobId) return job
  }
  return null
}

function storeMetricsJob(storeId: number): StoreMetricsRefreshJob | null {
  const job = storeMetricsJobs[storeId]
  return job && isActiveMetricsRefreshJob(job) ? job : null
}

function isStoreMetricsRefreshing(store: StoreItem): boolean {
  return refreshingAll.value || storeMetricsJob(store.id) != null
}

function metricsAllButtonLabel(job: StoreMetricsRefreshJob | null): string {
  if (!job || !isActiveMetricsRefreshJob(job)) return '同步店铺 API 状态'
  return `同步中 ${job.processed ?? 0}/${job.total ?? 0}（${Math.max(0, Math.min(100, job.percent ?? 0))}%）`
}

function metricsJobProgressTitle(job: StoreMetricsRefreshJob): string {
  const beat = job.heartbeatAt || job.updatedAt
  const suffix = beat ? `，最后进度时间 ${beat}（等待 Ozon 响应时可能较久，页面重开会继续恢复）` : ''
  return `已处理 ${job.processed}/${job.total}（${job.percent}%）${suffix}`
}

function clearMetricsTimer(jobId: string) {
  const timer = metricsPollTimers.get(jobId)
  if (timer !== undefined) window.clearTimeout(timer)
  metricsPollTimers.delete(jobId)
}

function stopMetricsJobPolling() {
  for (const timer of metricsPollTimers.values()) window.clearTimeout(timer)
  metricsPollTimers.clear()
}

function scheduleMetricsPoll(jobId: string, delay = METRICS_JOB_POLL_MS) {
  clearMetricsTimer(jobId)
  const timer = window.setTimeout(() => {
    metricsPollTimers.delete(jobId)
    void pollMetricsJob(jobId)
  }, delay)
  metricsPollTimers.set(jobId, timer)
}

function applyMetricsFailures(results: NonNullable<StoreMetricsRefreshJob['result']>['results']) {
  if (!Array.isArray(results) || results.length === 0) return
  const next = { ...refreshFailures.value }
  for (const item of results) {
    if (item.ok) {
      delete next[item.storeId]
    } else {
      next[item.storeId] = item.balanceError || item.error || '未知原因'
    }
  }
  refreshFailures.value = next
}

async function handleMetricsJobTerminal(job: StoreMetricsRefreshJob, notify = true) {
  clearMetricsTimer(job.jobId)
  if (metricsHandledJobs.has(job.jobId)) return
  metricsHandledJobs.add(job.jobId)
  const results = job.result?.results ?? []
  applyMetricsFailures(results)
  if (notify && !metricsNotifiedJobs.has(job.jobId)) {
    metricsNotifiedJobs.add(job.jobId)
    if (job.scope === 'store') {
      const item = results[0]
      const alias = item?.alias || stores.value.find((store) => store.id === job.storePk)?.alias || '店铺'
      if (job.status === 'succeeded' && item?.ok) {
        toast('指标已刷新', 'success')
      } else if (job.status === 'interrupted') {
        toast(`刷新任务已中断（${alias}），请重新刷新`, 'error')
      } else {
        const reason = item?.error || item?.balanceError || job.error || '未知原因'
        toast(`刷新失败（${alias}）：${reason}`, 'error')
      }
    } else {
      const failed = results.filter((item) => !item.ok)
      const detail = failed
        .map((item) => `${item.alias}：${item.balanceError || item.error || '未知原因'}`)
        .join('；')
      const failedCount = job.failed ?? failed.length
      const summary = `刷新完成：成功 ${job.succeeded}/${job.total}${failedCount ? `，失败 ${failedCount} 家${detail ? `（${detail}）` : ''}` : ''}`
      toast(summary, failed.length || job.status !== 'succeeded' ? 'error' : 'success')
    }
  }
  if (!metricsDisposed) {
    await Promise.all([load(), loadExchangeRate()])
  }
}

async function pollMetricsJob(jobId: string) {
  if (metricsDisposed) return
  clearMetricsTimer(jobId)
  const current = findMetricsJob(jobId)
  if (!current || !isActiveMetricsRefreshJob(current)) return
  try {
    const job = await getMetricsRefreshJob(jobId)
    if (metricsDisposed) return
    updateMetricsJob(job)
    metricsPollErrors.delete(jobId)
    if (isActiveMetricsRefreshJob(job)) {
      scheduleMetricsPoll(jobId)
    } else {
      await handleMetricsJobTerminal(job)
    }
  } catch {
    if (metricsDisposed) return
    const latest = findMetricsJob(jobId)
    if (!latest || !isActiveMetricsRefreshJob(latest)) return
    const errors = (metricsPollErrors.get(jobId) ?? 0) + 1
    metricsPollErrors.set(jobId, errors)
    const delay = Math.min(METRICS_JOB_POLL_MS * (2 ** Math.min(errors, 3)), 10000)
    scheduleMetricsPoll(jobId, delay)
  }
}

async function startMetricsJob(store?: StoreItem) {
  if (store ? isStoreMetricsRefreshing(store) : refreshingAll.value) return
  const failedPrefix = store ? `刷新失败（${store.alias}）：` : ''
  try {
    const job = await createMetricsRefreshJob(store?.id ?? null)
    updateMetricsJob(job)
    if (isActiveMetricsRefreshJob(job)) {
      await pollMetricsJob(job.jobId)
    } else {
      await handleMetricsJobTerminal(job)
    }
  } catch (error) {
    toast(`${failedPrefix}${(error as Error).message || '刷新任务启动失败'}`, 'error')
  }
}

async function refreshMetrics(store: StoreItem) {
  await startMetricsJob(store)
}

async function refreshAllStores() {
  await startMetricsJob()
}

async function restoreMetricsJobs() {
  try {
    const jobs = await getActiveMetricsRefreshJobs()
    for (const job of jobs) {
      if (metricsDisposed) return
      updateMetricsJob(job)
      void pollMetricsJob(job.jobId)
    }
  } catch {
    // 任务列表暂时读取失败时保留店铺列表可用，用户仍可重新点击刷新。
  }
}

function keyDaysRemaining(value: string | null) {
  if (!value) return null
  const expires = new Date(value).getTime()
  if (!Number.isFinite(expires)) return null
  return Math.ceil((expires - Date.now()) / 86400000)
}
// 批量添加店铺：上传 XLSX/CSV（店铺名称 / Client ID / API Key / 货币类型），逐行校验后入库。
interface ImportResult { added: number; updated: number; failed: { row: number; reason: string }[] }
const showImportDialog = ref(false)
const importing = ref(false)
const importFileInput = ref<HTMLInputElement | null>(null)
const importResult = ref<ImportResult | null>(null)

function openImport() {
  importResult.value = null
  showImportDialog.value = true
}
function pickImportFile() { importFileInput.value?.click() }
function downloadTemplate() {
  const csv = '\ufeff店铺名称,Client ID,API Key,货币类型,Cookie\n示例店铺,1234567890,xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx,RUB,__Secure-access-token=替换为真实Token; sc_company_id=1234567890\n'
  const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }))
  const link = document.createElement('a')
  link.href = url
  link.download = '店铺导入模板.csv'
  link.click()
  URL.revokeObjectURL(url)
}
async function onImportFile(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  importing.value = true
  importResult.value = null
  try {
    const form = new FormData()
    form.append('file', file)
    const response = await http.post<ImportResult>('/api/stores/import', form)
    importResult.value = response.data
    const summary = `导入完成：新增 ${response.data.added}，更新 ${response.data.updated}，失败 ${response.data.failed.length}`
    toast(summary, response.data.failed.length ? 'info' : 'success')
    await load()
    notifyStoresChanged()
  } catch (error) {
    toast((error as Error).message, 'error')
  } finally {
    importing.value = false
  }
}

function openBatch(mode: 'group' | 'currency') {
  if (!selectedIds.value.length) {
    toast('请先选择店铺', 'error')
    return
  }
  batchMode.value = mode
  batchValue.value = mode === 'group' ? '默认' : 'RUB'
  showBatchDialog.value = true
}

async function confirmBatch() {
  const ids = selectedIds.value
  try {
    if (batchMode.value === 'group') {
      const response = await http.put<{ message: string }>('/api/stores/batch/group', {
        ids,
        group: batchValue.value,
      })
      toast(response.data.message, 'success')
    } else {
      const response = await http.put<{ message: string }>('/api/stores/batch/currency', {
        ids,
        currency: batchValue.value,
      })
      toast(response.data.message, 'success')
    }
    showBatchDialog.value = false
    await load()
  } catch (error) {
    toast((error as Error).message, 'error')
  }
}

async function batchDelete() {
  if (!selectedIds.value.length) {
    toast('请先选择店铺', 'error')
    return
  }
  if (!window.confirm(`确定删除选中的 ${selectedIds.value.length} 个店铺？`)) return
  await http.post('/api/stores/batch/delete', { ids: selectedIds.value })
  toast('批量删除成功', 'success')
  await load()
  notifyStoresChanged()
}

onMounted(() => {
  metricsDisposed = false
  load()
  loadExchangeRate()
  void restoreMetricsJobs()
})
</script>

<template>
  <!-- 结构与 class 对应旧版 js/pages/store.js -->
  <div>
    <div class="store-page-header">
      <div>
        <h2 class="store-page-title">店铺管理</h2>
        <p class="store-page-desc">管理 Ozon 官方店铺 API 授权，以及卖家 Cookie 专属沙箱保活池</p>
      </div>
        <div v-if="currentTab === 'stores'" class="store-header-actions">
        <button class="btn btn-sm btn-ghost" :disabled="loading" @click="load">
          <Loader2 v-if="loading" :size="14" class="spin" /><RefreshCw v-else :size="14" /> 刷新页面
        </button>
        <button
          class="btn btn-sm btn-ghost"
          :disabled="refreshingAll"
          :title="allMetricsJob && refreshingAll ? metricsJobProgressTitle(allMetricsJob) : undefined"
          @click="refreshAllStores"
        >
          <Loader2 v-if="refreshingAll" :size="14" class="spin" /><RefreshCw v-else :size="14" />
          {{ metricsAllButtonLabel(allMetricsJob) }}
        </button>
        <button class="btn btn-sm btn-ghost" @click="openGroupDialog"><FolderPlus :size="14" /> 新建分组</button>
        <button class="btn btn-sm btn-ghost" :disabled="importing" @click="openImport"><UploadCloud :size="14" /> 批量添加店铺</button>
        <button class="btn btn-sm btn-primary" @click="openCreate"><Plus :size="14" /> 添加店铺</button>
      </div>
      <div v-else class="store-header-actions">
        <button class="btn btn-sm btn-ghost" @click="openMailCodeDialog"><Mail :size="14" /> 接码邮箱设置</button>
        <button class="btn btn-sm btn-ghost" @click="syncFromStores"><Sparkles :size="14" /> 从店铺列表同步</button>
        <button class="btn btn-sm btn-ghost" @click="runDueKeepalives"><Clock :size="14" /> 检查到期续约</button>
        <button class="btn btn-sm btn-primary" @click="openCreateCkShop"><Plus :size="14" /> 添加保活店铺</button>
      </div>
    </div>

    <!-- 顶部通道切换标签 -->
    <div class="channel-tabs-bar">
      <button class="channel-tab-btn" :class="{ active: currentTab === 'stores' }" @click="switchTab('stores')">
        <Store :size="15" /> 官方店铺列表 (API 通道)
        <span class="tab-badge">{{ stores.length }}</span>
      </button>
      <button class="channel-tab-btn" :class="{ active: currentTab === 'ck_pool' }" @click="switchTab('ck_pool')">
        <ShieldCheck :size="15" /> 卖家 CK 自动保活池 (选品通道)
        <span v-if="ckStats.active" class="tab-badge-active">{{ ckStats.active }} 活跃</span>
      </button>
    </div>

    <!-- TAB 1: 官方店铺列表 (原有内容) -->
    <div v-if="currentTab === 'stores'">
      <div class="store-toolbar">
        <div class="store-toolbar-left">
          <select v-model="filters.group" class="form-select filter-select" @change="load">
            <option value="">全部分组</option>
            <option v-for="group in groups" :key="group" :value="group">{{ group }}</option>
          </select>
          <select v-model="filters.ckStatus" class="form-select filter-select" @change="load">
            <option value="">全部 CK 状态</option>
            <option value="有效">CK 有效</option>
            <option value="已失效">CK 已失效</option>
          </select>
          <select v-model="filters.notify" class="form-select filter-select" @change="load">
            <option value="">全部通知</option>
            <option value="on">已开启</option>
            <option value="off">未开启</option>
          </select>
          <div class="search-input-group">
            <input
              v-model="filters.keyword"
              type="text"
              class="form-input search-input"
              placeholder="搜索店铺ID/别名..."
              @keydown.enter="load"
            />
          </div>
        </div>
        <div class="store-toolbar-right">
          <button class="btn btn-sm btn-primary" @click="load"><Search :size="14" /> 搜索</button>
          <button class="btn btn-sm btn-ghost" @click="resetFilters"><RotateCcw :size="14" /> 重置</button>
        </div>
      </div>

      <div class="rate-bar">
        <template v-if="exchangeRate && exchangeRate.rate != null">
          <span class="rate-text">
            余额汇率：1 {{ exchangeRate.currencyFrom || 'CNY' }} = {{ formatRate(exchangeRate.rate) }} {{ exchangeRate.currencyTo || 'RUB' }}
            <template v-if="exchangeRate.updatedAt"> · 更新于 {{ exchangeRate.updatedAt }}</template>
          </span>
        </template>
        <span v-else-if="exchangeRateLoading" class="rate-text">余额汇率加载中...</span>
        <span v-else class="rate-warning">汇率不可用，余额将按原币展示{{ exchangeRateError ? `（${exchangeRateError}）` : '' }}</span>
        <button class="btn btn-sm btn-ghost rate-update-btn" @click="openRateDialog"><Pencil :size="12" /> 更新汇率</button>
        <span class="rate-hint">影响余额折算与定价，不自动修改历史数据</span>
      </div>

      <div class="store-table-wrap">
        <table v-if="stores.length" class="collect-table">
          <thead>
            <tr>
              <th><input type="checkbox" class="table-check-all" :checked="selected.size === stores.length && stores.length > 0" @change="toggleSelectAll" /></th>
              <th>店铺ID</th>
              <th>店铺别名</th>
              <th>API Key 时效</th>
              <th>上架额度（今日/总）</th>
              <th>仓库数</th>
              <th title="按 Ozon 财务接口返回的余额原币折算为人民币">余额（折合人民币）</th>
              <th title="刊登/定价合同币种，非余额原币">合同币种</th>
              <th>分组</th>
              <th>CK 状态</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="store in stores" :key="store.id">
              <td><input type="checkbox" class="table-check-item" :checked="selected.has(store.id)" @change="toggleSelect(store.id, $event)" /></td>
              <td>{{ store.storeId }}</td>
              <td><span class="alias-text">{{ store.alias }}</span></td>
              <td>
                <div v-if="store.keyExpiresAt" class="key-expiry-cell">
                  <strong :class="{ 'key-days-expired': (keyDaysRemaining(store.keyExpiresAt) ?? 0) < 0, 'key-days-soon': (keyDaysRemaining(store.keyExpiresAt) ?? 999) >= 0 && (keyDaysRemaining(store.keyExpiresAt) ?? 999) <= 30 }">
                    {{ (keyDaysRemaining(store.keyExpiresAt) ?? 0) < 0 ? `已过期 ${Math.abs(keyDaysRemaining(store.keyExpiresAt) ?? 0)} 天` : `${keyDaysRemaining(store.keyExpiresAt)} 天` }}
                  </strong>
                  <span>{{ store.keyExpiresAt }}</span>
                </div>
                <span v-else class="muted-cell">—</span>
              </td>
              <td>
                <template v-if="store.dailyListingRemain != null || store.totalListingRemain != null">
                  <span class="quota-cell">{{ store.dailyListingRemain ?? '—' }} / {{ store.totalListingRemain ?? '—' }}</span>
                </template>
                <span v-else class="muted-cell">—</span>
              </td>
              <td><span class="quota-cell">{{ store.warehouseCount ?? '—' }}</span></td>
              <td class="balance-cell">
                <span
                  class="balance-main"
                  :class="`balance-${balanceView(store).tone}`"
                  :title="balanceView(store).tooltip"
                >{{ balanceView(store).main }}</span>
                <span
                  v-if="balanceView(store).sub"
                  class="balance-sub"
                  :class="{ 'balance-sub-warning': balanceView(store).tone === 'warning' }"
                >{{ balanceView(store).sub }}</span>
                <span
                  v-if="balanceView(store).warnTag"
                  class="balance-error-tag"
                  :title="balanceView(store).tooltip"
                >{{ balanceView(store).warnTag }}</span>
              </td>
              <td>
                <span class="currency-badge" title="刊登/定价合同币种，非余额原币">{{ store.currency }}</span>
              </td>
              <td><span class="group-badge">{{ store.storeGroup }}</span></td>
              <td>
                <span
                  v-if="store.authType === 'API授权'"
                  class="status-badge status-published"
                  title="API 授权店铺使用 Client ID + API Key，无需 Cookie 保活"
                >API 授权（无需 CK）</span>
                <span v-else class="status-badge" :class="`status-${store.ckStatus === '有效' ? 'published' : 'failed'}`">
                  {{ store.ckStatus }}
                </span>
              </td>
              <td>
                <div class="action-btns">
                  <button
                    class="action-link"
                    :disabled="isStoreMetricsRefreshing(store)"
                    :title="storeMetricsJob(store.id) ? metricsJobProgressTitle(storeMetricsJob(store.id)!) : undefined"
                    @click="refreshMetrics(store)"
                  >
                    <Loader2 v-if="isStoreMetricsRefreshing(store)" :size="11" class="spin" />
                    {{ isStoreMetricsRefreshing(store) ? '刷新中' : '刷新' }}
                  </button>
                  <button class="action-link" @click="openEdit(store)"><Pencil :size="11" /> 编辑</button>
                  <button class="action-link danger" @click="removeStore(store)">删除</button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>

        <div v-else class="empty-state">
          <div class="empty-icon">📋</div>
          <p>{{ loading ? '加载中...' : '暂无店铺数据' }}</p>
          <p style="font-size: 12px; margin-top: 4px">点击「添加店铺」开始绑定您的第一个店铺</p>
        </div>
      </div>

      <div class="store-footer-bar">
        <div class="store-footer-left">
          <span class="select-info">已选 <strong>{{ selected.size }}</strong> 条</span>
          <button class="btn btn-sm btn-ghost" @click="openBatch('group')">批量设分组</button>
          <button class="btn btn-sm btn-ghost" @click="openBatch('currency')">批量设合同币种</button>
          <button class="btn btn-sm btn-ghost danger" @click="batchDelete">批量删除</button>
        </div>
        <div class="store-footer-right">
          <span class="total-info">共 <strong>{{ stores.length }}</strong> 个店铺</span>
        </div>
      </div>
    </div>

    <!-- TAB 2: 卖家 CK 自动保活池 -->
    <div v-else class="ck-pool-wrap">
      <!-- 统计卡片 -->
      <div class="ck-stats-grid">
        <div class="ck-stat-card">
          <div class="ck-stat-num">{{ ckStats.total }}</div>
          <div class="ck-stat-label">池内店铺总数</div>
        </div>
        <div class="ck-stat-card active">
          <div class="ck-stat-num">{{ ckStats.active }}</div>
          <div class="ck-stat-label">活跃健康 (75m续期)</div>
        </div>
        <div class="ck-stat-card renewing">
          <div class="ck-stat-num">{{ ckStats.renewing }}</div>
          <div class="ck-stat-label">待续约 / 续约中</div>
        </div>
        <div class="ck-stat-card expired">
          <div class="ck-stat-num">{{ ckStats.expired }}</div>
          <div class="ck-stat-label">已失效 (需换登)</div>
        </div>
        <div class="ck-stat-card next-renew">
          <div class="ck-stat-val">{{ ckStats.nextRenewAt || '—' }}</div>
          <div class="ck-stat-label">最近计划续期时间</div>
        </div>
      </div>

      <!-- 保活池工具栏 -->
      <div class="store-toolbar">
        <div class="store-toolbar-left">
          <select v-model="ckFilters.status" class="form-select filter-select" @change="loadCkShops">
            <option value="">全部状态</option>
            <option value="active">活跃健康 (active)</option>
            <option value="renewing">续约中 (renewing)</option>
            <option value="expired">已失效 (expired)</option>
          </select>
          <div class="search-input-group">
            <input
              v-model="ckFilters.keyword"
              type="text"
              class="form-input search-input"
              placeholder="搜索店铺名 / Client ID..."
              @keydown.enter="loadCkShops"
            />
          </div>
        </div>
        <div class="store-toolbar-right">
          <button class="btn btn-sm btn-primary" @click="loadCkShops"><Search :size="14" /> 搜索</button>
          <button class="btn btn-sm btn-ghost" @click="ckFilters.status=''; ckFilters.keyword=''; loadCkShops()"><RotateCcw :size="14" /> 重置</button>
        </div>
      </div>

      <!-- 保活池表格 -->
      <div class="store-table-wrap">
        <table v-if="ckShops.length" class="collect-table">
          <thead>
            <tr>
              <th>店铺名称</th>
              <th>Client ID (Company ID)</th>
              <th>运行状态</th>
              <th>连续失败</th>
              <th>Cookie 凭证</th>
              <th>最近保活时间</th>
              <th>下次计划续期</th>
              <th>身份浏览器/接口验证</th>
              <th>独立沙箱目录</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="shop in ckShops" :key="shop.id">
              <td><strong>{{ shop.shopName }}</strong></td>
              <td><code>{{ shop.clientId }}</code></td>
              <td>
                <span class="status-badge" :class="`status-${shop.ckStatus === 'active' ? 'published' : shop.ckStatus === 'renewing' ? 'pending' : 'failed'}`">
                  {{ shop.ckStatus === 'active' ? '活跃健康' : shop.ckStatus === 'renewing' ? '续约中' : '已失效' }}
                </span>
                <div v-if="shop.lastErrorMsg" class="error-tip" :title="shop.lastErrorMsg">{{ shop.lastErrorMsg }}</div>
              </td>
              <td><span :style="{ color: shop.consecutiveFails ? '#dc2626' : '#64748b' }">{{ shop.consecutiveFails }}</span></td>
              <td>
                <!--
                  不要把「有 CK 字段」说成「凭证有效」。
                  hasCookie 只代表数据库里存过一串 Cookie，与它是否还能通过
                  Ozon 校验无关 —— 实测 23 家店都有 CK，但 ck_status=active 的
                  是 0 家。旧文案「✓ 5域凭证有效」会让全部失效店铺看起来正常。
                -->
                <span
                  v-if="shop.ckStatus === 'active' && shop.hasCookie"
                  class="cookie-tag active"
                  :title="shop.cookiePreview"
                >✓ 凭证有效</span>
                <span
                  v-else-if="shop.hasCookie"
                  class="cookie-tag missing"
                  :title="shop.lastErrorMsg || shop.cookiePreview"
                >⚠ 凭证已失效</span>
                <span v-else class="cookie-tag missing">待采集/未导入</span>
              </td>
              <td><span class="time-cell">{{ shop.lastKeepaliveAt || '—' }}</span></td>
              <td><span class="time-cell">{{ shop.nextRenewAt || '—' }}</span></td>
              <td>
                 <span v-if="statusForShop(shop)?.running" :style="{color: statusForShop(shop)?.verified ? '#059669' : '#d97706'}">
                   ● {{ statusForShop(shop)?.verified ? `接口200 / variants=${statusForShop(shop)?.sellerVariants ?? 0}` : `浏览器运行中 / HTTP ${statusForShop(shop)?.sellerApiStatus ?? '验证中'}` }}
                   <span v-if="statusForShop(shop)?.shared" class="muted-cell">
                     （当前：{{ statusForShop(shop)?.currentShopId === shop.id ? '此店' : `店铺#${statusForShop(shop)?.currentShopId}` }}）
                   </span>
                 </span>
                <span v-else class="muted-cell">未打开</span>
                 <div v-if="statusForShop(shop)?.message" class="error-tip" :title="statusForShop(shop)?.message">
                   {{ statusForShop(shop)?.message }}
                </div>
                <div
                  v-if="statusForShop(shop)?.cookieWrite === 'skipped'"
                  class="error-tip"
                  :title="statusForShop(shop)?.cookieWriteReason || ''"
                >
                  ⚠️ CK 未写回数据库：{{ statusForShop(shop)?.cookieWriteReason || '归属校验未通过' }}
                </div>
              </td>
              <td><span class="profile-dir-cell" :title="shop.profileDir">{{ shop.profileDir }}</span></td>
              <td>
                <div class="action-btns">
                  <button class="action-link" :disabled="busyKeepaliveIds.has(shop.id)" @click="triggerKeepalive(shop)">
                    <Loader2 v-if="busyKeepaliveIds.has(shop.id)" :size="11" class="spin" />
                    {{ busyKeepaliveIds.has(shop.id) ? '保活中...' : '静默保活' }}
                  </button>
                   <button class="action-link" @click="openIdentityBrowser(shop)">打开固定身份浏览器</button>
                   <button class="action-link" @click="openSharedIdentityBrowser(shop)">打开共享账号浏览器</button>
                   <button
                     v-if="sharedIdentityAnchorId && statusForShop(shop)?.shared"
                     class="action-link"
                     @click="switchSharedIdentityShop(shop)"
                   >
                     切换到此店
                   </button>
                   <button
                     v-if="shop.id === sharedIdentityAnchorId && statusForShop(shop)?.shared"
                     class="action-link"
                     @click="openBatchSwitchPanel"
                   >
                     批量切店
                   </button>
                   <button
                     v-if="shop.id === sharedIdentityAnchorId && statusForShop(shop)?.shared"
                     class="action-link"
                     @click="openSharedEmailDialog"
                   >
                     设置登录邮箱
                   </button>
                   <button
                     v-if="shop.id === sharedIdentityAnchorId && statusForShop(shop)?.shared"
                     class="action-link"
                     :disabled="switchMechanismLoading"
                     @click="dumpSwitchMechanism(shop)"
                   >
                     {{ switchMechanismLoading ? '采样中...' : '采样切换机制' }}
                   </button>
                  <button class="action-link" @click="clickLogin(shop)">点击登录</button>
                  <button class="action-link" @click="openFastPasteCk(shop)">粘贴CK</button>
                  <button class="action-link" @click="openEditCkShop(shop)"><Pencil :size="11" /> 编辑</button>
                  <button class="action-link danger" @click="deleteCkShop(shop)">移除</button>
                </div>
                <div v-if="identityBrowserStatus[shop.id]?.needLogin" class="login-code-row">
                  <input v-model="loginCodeInput" type="text" maxlength="8" class="form-input login-code-input" placeholder="验证码" />
                  <button class="action-link" @click="submitLoginCode(shop)">填入验证码</button>
                  <button class="action-link" @click="fetchCodeIntoBrowser(shop)">从接码邮箱自动取码</button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
        <div v-else class="empty-state">
          <div class="empty-icon">🛡️</div>
          <p>{{ ckLoading ? '加载中...' : '保活池中暂无店铺' }}</p>
          <p style="font-size: 12px; margin-top: 4px">可点击上方「从店铺列表同步」一键将官方店铺导入专属沙箱池</p>
        </div>
      </div>

      <!-- 共享账号批量切店进度面板 -->
      <div v-if="showBatchSwitchPanel" class="batch-switch-panel">
        <div class="batch-switch-head">
          <strong>共享账号批量切店</strong>
          <span class="muted-cell">
            同账号店铺：{{ shopsInSharedAccount().length }} 家（不含锚定店铺则无目标）
          </span>
          <button class="action-link" @click="showBatchSwitchPanel = false">收起</button>
        </div>

        <div class="batch-switch-actions">
          <button
            class="action-link primary"
            :disabled="batchSwitch?.running"
            @click="startBatchSwitch"
          >
            {{ batchSwitch?.running ? '执行中...' : '开始批量切店' }}
          </button>
          <button
            class="action-link"
            :disabled="!batchSwitch?.running"
            @click="stopBatchSwitch"
          >
            停止
          </button>
          <button
            class="action-link"
            :disabled="batchSwitch?.running"
            @click="resetBatchSwitch"
          >
            重置
          </button>
          <button class="action-link" @click="refreshBatchSwitchStatus">刷新状态</button>
          <label class="batch-switch-option">
            <input v-model="batchCloseWhenDone" type="checkbox" :disabled="batchSwitch?.running" />
            全部完成后自动关闭共享浏览器
          </label>
          <span v-if="batchSwitch?.running" class="muted-cell">
            正在处理：{{ batchSwitch?.currentShopName || '—' }}
          </span>
        </div>

        <div v-if="batchSwitch && batchSwitch.total" class="batch-switch-summary">
          <span>共 {{ batchSwitch.total }} 家</span>
          <span style="color: #059669">成功 {{ batchSwitch.succeeded }}</span>
          <span style="color: #dc2626">失败 {{ batchSwitch.failed }}</span>
          <span
            v-if="!batchSwitch.running && batchSwitch.browserClosed"
            class="cookie-tag active"
          >共享浏览器已关闭</span>
          <span class="muted-cell">{{ batchSwitch.message }}</span>
        </div>

        <table v-if="batchSwitch?.items?.length" class="collect-table batch-switch-table">
          <thead>
            <tr>
              <th>店铺</th>
              <th>Client ID</th>
              <th>结果</th>
              <th>卖家接口</th>
              <th>CK 回写</th>
              <th>说明</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in batchSwitch.items" :key="item.shopId">
              <td>{{ item.shopName }}</td>
              <td><code>{{ item.clientId || '—' }}</code></td>
              <td>
                <span
                  class="status-badge"
                  :class="`status-${item.status === 'success' ? 'published' : item.status === 'failed' ? 'failed' : 'pending'}`"
                >
                  {{ batchItemStatusText(item) }}
                </span>
              </td>
              <td>{{ item.sellerApiStatus ?? '—' }}</td>
              <td>
                <span v-if="item.cookieSynced" class="cookie-tag active">✓ 已回写</span>
                <span v-else class="muted-cell">—</span>
              </td>
              <td><span class="batch-switch-msg">{{ item.message || '—' }}</span></td>
            </tr>
          </tbody>
        </table>
        <p v-else class="muted-cell" style="margin-top: 8px">
          尚未运行。开始后每店会依次「切换 → 校验卖家接口 company_id → 回写 CK」，失败不影响后续店铺。
        </p>
      </div>

      <!-- 真实切换机制采样结果 -->
      <div v-if="showSwitchMechanism" class="modal-overlay" @click.self="showSwitchMechanism = false">
        <div class="modal-dialog">
          <div class="modal-header">
            <h2>真实店铺切换机制采样</h2>
            <button class="modal-close" @click="showSwitchMechanism = false">×</button>
          </div>
          <div class="modal-body">
            <p class="import-hint">
              这是从正在运行的 Ozon 卖家后台页面抓到的真实证据：公司列表接口返回、
              切换器 DOM 与 Cookie 中的公司标识。<strong>请把以下内容整段复制给开发</strong>，
              用于把切店适配从「接口校验」升级为「按真实控件切换」。
            </p>
            <pre class="mechanism-dump">{{ JSON.stringify(switchMechanism, null, 2) }}</pre>
          </div>
          <div class="modal-footer">
            <button class="btn" @click="showSwitchMechanism = false">关闭</button>
          </div>
        </div>
      </div>

      <!-- 设置共享账号登录邮箱 -->
      <div v-if="showSharedEmailDialog" class="modal-overlay" @click.self="showSharedEmailDialog = false">
        <div class="modal-dialog modal-sm">
          <div class="modal-header">
            <h2>设置共享账号登录邮箱</h2>
            <button class="modal-close" @click="showSharedEmailDialog = false">×</button>
          </div>
          <div class="modal-body">
            <p class="import-hint">
              共享浏览器 profile 由该邮箱计算：<strong>同一 Ozon 登录账号下的店铺必须填同一个邮箱</strong>，
              否则会被当成不同账号、无法共用一次登录。<br />
              留空的店铺会全部落到同一个「default」profile，导致共享分组不成立。
            </p>
            <div class="form-group">
              <label class="form-label">Ozon 登录邮箱 *</label>
              <input
                v-model="sharedEmailInput"
                type="text"
                class="form-input"
                placeholder="例如：ozon-main@example.com"
              />
            </div>
            <label class="batch-switch-option">
              <input v-model="sharedEmailAll" type="checkbox" />
              应用到保活池全部店铺（推荐：本池确为同一账号时）
            </label>
            <p v-if="!sharedEmailAll" class="muted-cell" style="margin-top: 6px; font-size: 12px">
              未勾选时只写入当前锚定店铺与同账号已分组的店铺。
            </p>
          </div>
          <div class="modal-footer">
            <button class="btn" @click="showSharedEmailDialog = false">取消</button>
            <button class="btn btn-primary" :disabled="sharedEmailSaving" @click="saveSharedEmail">
              {{ sharedEmailSaving ? '保存中...' : '保存' }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 添加/编辑店铺弹窗（旧 modal 样式） -->
    <div v-if="showEditor" class="modal-overlay store-editor-modal" @click.self="showEditor = false">
      <div class="modal-dialog modal-sm">
        <div class="modal-header">
          <h2>{{ editorTitle }}</h2>
          <button class="modal-close" @click="showEditor = false">×</button>
        </div>
        <div class="modal-body">
          <div class="form-group">
            <label class="form-label">店铺ID (Ozon) *</label>
            <input v-model="editor.storeId" type="text" class="form-input" :disabled="!!editor.id" placeholder="Ozon 店铺 ID" />
            <div v-if="fieldErrors.storeId" class="field-error">{{ fieldErrors.storeId }}</div>
          </div>
          <div class="form-group">
            <label class="form-label">店铺别名 *</label>
            <input v-model="editor.alias" type="text" class="form-input" placeholder="如：主店铺" />
            <div v-if="fieldErrors.alias" class="field-error">{{ fieldErrors.alias }}</div>
          </div>
          <div class="form-group">
            <label class="form-label">店铺币种</label>
            <select v-model="editor.currency" class="form-select">
              <option value="RUB">RUB（俄罗斯卢布）</option>
              <option value="USD">USD（美元）</option>
              <option value="EUR">EUR（欧元）</option>
              <option value="CNY">CNY（人民币，跨境）</option>
              <option value="KZT">KZT（哈萨克斯坦坚戈）</option>
              <option value="BYN">BYN（白俄罗斯卢布）</option>
            </select>
            <div v-if="fieldErrors.currency" class="field-error">{{ fieldErrors.currency }}</div>
          </div>
          <div class="form-group">
            <label class="form-label">分组</label>
            <input v-model="editor.group" type="text" class="form-input" list="store-groups-list" placeholder="默认" />
            <datalist id="store-groups-list">
              <option v-for="group in groups" :key="group" :value="group" />
            </datalist>
          </div>
          <div class="credentials-section">
            <div class="form-group">
              <label class="form-label">Client-Id</label>
              <input v-model="editor.clientId" type="text" class="form-input" placeholder="Ozon API Client-Id" />
              <div v-if="fieldErrors.clientId" class="field-error">{{ fieldErrors.clientId }}</div>
            </div>
            <div class="form-group">
              <label class="form-label">Api-Key</label>
              <div class="password-field">
                <input
                  v-model="editor.apiKey"
                  :type="showApiKey ? 'text' : 'password'"
                  class="form-input"
                  :placeholder="editor.id ? '留空则不修改密钥' : 'Ozon API Key（加密存储）'"
                />
                <button type="button" class="password-toggle" :title="showApiKey ? '隐藏' : '显示'" @click="showApiKey = !showApiKey">
                  {{ showApiKey ? '隐藏' : '显示' }}
                </button>
              </div>
              <div v-if="fieldErrors.apiKey" class="field-error">{{ fieldErrors.apiKey }}</div>
            </div>
            <div class="form-group">
              <label class="form-label">卖家后台 Cookie（CK，可选）</label>
              <textarea v-model="editor.cookieHeader" class="form-textarea" rows="3" placeholder="粘贴该 Client-Id 对应的完整卖家后台 Cookie；保存后自动关联到 CK 保活池"></textarea>
              <div class="field-error-hint">按 Client-Id 自动对应 CK 池；编辑时留空不会清除已保存的 CK。</div>
            </div>
          </div>
        </div>
        <div class="modal-footer">
          <button class="btn btn-ghost" @click="showEditor = false">取消</button>
          <button class="btn btn-primary" :disabled="saving" @click="save">
            {{ saving ? '保存中...' : '保存' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 新建分组弹窗（老版 store.js:showAddGroupDialog） -->
    <div v-if="showGroupDialog" class="modal-overlay" @click.self="showGroupDialog = false">
      <div class="modal-dialog modal-xs">
        <div class="modal-header">
          <h2>新建分组</h2>
          <button class="modal-close" @click="showGroupDialog = false">×</button>
        </div>
        <div class="modal-body">
          <div class="form-group">
            <label class="form-label">分组名称 *</label>
            <input v-model="newGroupName" class="form-input" placeholder="输入分组名称..." @keydown.enter="createGroup" />
          </div>
          <div class="existing-groups">
            <p class="existing-groups-title">已有分组：</p>
            <div class="group-tags">
              <span v-for="g in groups" :key="g" class="group-tag">{{ g }}</span>
              <span v-if="!groups.length" class="group-tag-empty">暂无分组</span>
            </div>
          </div>
        </div>
        <div class="modal-footer">
          <button class="btn btn-ghost" @click="showGroupDialog = false">取消</button>
          <button class="btn btn-primary" @click="createGroup">创建</button>
        </div>
      </div>
    </div>

    <!-- 批量设置弹窗 -->
    <div v-if="showBatchDialog" class="modal-overlay" @click.self="showBatchDialog = false">
      <div class="modal-dialog modal-xs">
        <div class="modal-header">
          <h2>{{ batchMode === 'group' ? '批量设置分组' : '批量设置合同币种' }}</h2>
          <button class="modal-close" @click="showBatchDialog = false">×</button>
        </div>
        <div class="modal-body">
          <div class="form-group">
            <label class="form-label">{{ batchMode === 'group' ? '分组名称' : '合同币种（刊登/定价，非余额原币）' }}</label>
            <select v-if="batchMode === 'group'" v-model="batchValue" class="form-select">
              <option v-for="group in groups" :key="group" :value="group">{{ group }}</option>
            </select>
            <select v-else v-model="batchValue" class="form-select">
              <option value="RUB">RUB</option>
              <option value="USD">USD</option>
              <option value="EUR">EUR</option>
              <option value="CNY">CNY</option>
            </select>
          </div>
        </div>
        <div class="modal-footer">
          <button class="btn btn-ghost" @click="showBatchDialog = false">取消</button>
          <button class="btn btn-primary" @click="confirmBatch"><FolderPlus :size="14" /> 确认</button>
        </div>
      </div>
    </div>

    <!-- 更新余额折算汇率（复用定价配置 CNY→RUB 汇率） -->
    <div v-if="showRateDialog" class="modal-overlay" @click.self="!rateSaving && (showRateDialog = false)">
      <div class="modal-dialog modal-xs">
        <div class="modal-header">
          <h2>更新余额折算汇率</h2>
          <button class="modal-close" :disabled="rateSaving" @click="showRateDialog = false">×</button>
        </div>
        <div class="modal-body">
          <p class="rate-dialog-hint">
            该汇率与定价配置共用（1 CNY = ? RUB），保存后余额人民币折算立即按新汇率重算，并会影响后续定价计算；不会自动改写历史数据。
          </p>
          <div class="form-group">
            <label class="form-label">1 CNY = ? RUB</label>
            <input
              v-model="rateInput"
              type="number"
              min="0.0001"
              step="0.01"
              class="form-input"
              placeholder="例如 12.5"
              @keydown.enter="saveExchangeRate"
            />
          </div>
        </div>
        <div class="modal-footer">
          <button class="btn btn-ghost" :disabled="rateSaving" @click="showRateDialog = false">取消</button>
          <button class="btn btn-primary" :disabled="rateSaving" @click="saveExchangeRate">
            {{ rateSaving ? '保存中...' : '保存并刷新折算' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 批量添加店铺（对齐 BCS：XLSX/CSV 模板导入，逐行校验） -->
    <div v-if="showImportDialog" class="modal-overlay" @click.self="!importing && (showImportDialog = false)">
      <div class="modal-dialog modal-xs">
        <div class="modal-header">
          <h2>批量添加店铺</h2>
          <button class="modal-close" :disabled="importing" @click="showImportDialog = false">×</button>
        </div>
        <div class="modal-body">
          <p class="import-hint">五列依次为「店铺名称 / Client ID / API Key / 货币类型 / Cookie」。第四、五列可留空；Cookie 可粘贴完整卖家后台 Cookie。支持 .csv，每行一家店铺。</p>
          <button class="btn btn-sm btn-ghost import-template" type="button" @click="downloadTemplate"><UploadCloud :size="14" /> 下载导入模板</button>
          <div class="import-dropzone" :class="{ dragging: false }" @click="!importing && pickImportFile()">
            <Loader2 v-if="importing" :size="22" class="spin" />
            <UploadCloud v-else :size="22" />
            <span>{{ importing ? '正在校验店铺授权并导入…' : '点击选择 CSV 文件' }}</span>
            <small>每行一家；Client ID 已存在的会用文件里的信息覆盖</small>
          </div>
          <input ref="importFileInput" type="file" accept=".csv,.xlsx,.txt" style="display:none" @change="onImportFile" />
          <div v-if="importResult" class="import-result">
            <p>新增 <strong>{{ importResult.added }}</strong>，更新 <strong>{{ importResult.updated }}</strong>，失败 <strong>{{ importResult.failed.length }}</strong></p>
            <ul v-if="importResult.failed.length" class="import-fail">
              <li v-for="item in importResult.failed.slice(0, 20)" :key="item.row">第 {{ item.row }} 行：{{ item.reason }}</li>
            </ul>
          </div>
        </div>
        <div class="modal-footer">
          <button class="btn btn-ghost" :disabled="importing" @click="showImportDialog = false">关闭</button>
        </div>
      </div>
    </div>

    <!-- 添加/编辑保活店铺弹窗 -->
    <div v-if="showCkEditor" class="modal-overlay" @click.self="showCkEditor = false">
      <div class="modal-dialog modal-sm">
        <div class="modal-header">
          <h2>{{ ckEditorTitle }}</h2>
          <button class="modal-close" @click="showCkEditor = false">×</button>
        </div>
        <div class="modal-body">
          <div class="auth-tip-banner">
            <span>基于 Playwright 独立目录持久化沙箱，自动每 75 分钟静默换签，平时 0 内存常驻。</span>
          </div>
          <div class="form-group">
            <label class="form-label">店铺名称 *</label>
            <input v-model="ckEditor.shopName" type="text" class="form-input" placeholder="如：AI-23" />
          </div>
          <div class="form-group">
            <label class="form-label">Client ID (Company ID) *</label>
            <input v-model="ckEditor.clientId" type="text" class="form-input" :disabled="!!ckEditor.id" placeholder="如：5894629" />
          </div>
          <div class="form-group">
            <label class="form-label">登录邮箱（Ozon 验证码登录用）</label>
            <input v-model="ckEditor.loginEmail" type="email" class="form-input" placeholder="该店登录 Ozon 用的邮箱，如 ozon@你的域名" />
            <div class="field-error-hint">掉线时用于自动填入邮箱并发码，配合邮箱接码恢复登录。</div>
          </div>
          <div class="form-group">
            <label class="form-label">绑定固定代理 IP (选填)</label>
            <input v-model="ckEditor.proxyUrl" type="text" class="form-input" placeholder="http://user:pass@ip:port" />
          </div>
          <div class="form-group">
            <label class="form-label">默认仓库 ID (选填)</label>
            <input v-model="ckEditor.warehouseId" type="text" class="form-input" placeholder="如：1020005030426650" />
          </div>
          <div v-if="!ckEditor.id" class="form-group">
            <label class="form-label">初始 Cookie 字符串 (选填，支持直接粘贴)</label>
            <textarea v-model="ckEditor.cookieHeader" class="form-textarea" rows="3" placeholder="粘贴含有 __Secure-access-token 的 Cookie 字符串..."></textarea>
          </div>
        </div>
        <div class="modal-footer">
          <button class="btn btn-ghost" @click="showCkEditor = false">取消</button>
          <button class="btn btn-primary" :disabled="ckSaving" @click="saveCkShop">
            {{ ckSaving ? '保存中...' : '保存' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 统一接码邮箱设置弹窗（全局一个；各店登录邮箱转发汇聚到此） -->
    <div v-if="showMailDialog" class="modal-overlay" @click.self="showMailDialog = false">
      <div class="modal-dialog modal-sm">
        <div class="modal-header">
          <h2>接码邮箱设置（统一汇聚）</h2>
          <button class="modal-close" @click="showMailDialog = false">×</button>
        </div>
        <div class="modal-body">
          <div class="auth-tip-banner">
            <span>各店 Ozon 登录邮箱的邮件转发汇聚到统一接码邮箱；ERP 只从这里取验证码，不碰各店登录邮箱。</span>
          </div>
          <div class="form-group">
            <label class="form-label">取码方式</label>
            <select v-model="mailEditor.mode" class="form-select">
              <option value="pickup">取件链接（推荐，最轻，接口已提取好验证码）</option>
              <option value="imap">IMAP 邮箱（自建/域名邮箱）</option>
            </select>
          </div>
          <template v-if="mailEditor.mode === 'pickup'">
            <div class="form-group">
              <label class="form-label">接码取件链接</label>
              <input v-model="mailEditor.pickup_url" type="text" class="form-input" placeholder="https://pickup.xxx.win/api/TOKEN" />
              <div class="field-error-hint">填 JSON 取件接口地址（通常是把接码页链接里的 /m/ 换成 /api/）。</div>
            </div>
          </template>
          <template v-else>
            <div class="form-group">
              <label class="form-label">IMAP 服务器</label>
              <input v-model="mailEditor.imap_host" type="text" class="form-input" placeholder="如 imap.exmail.qq.com / imap.feishu.cn" />
            </div>
            <div class="form-group">
              <label class="form-label">IMAP 端口</label>
              <input v-model.number="mailEditor.imap_port" type="number" class="form-input" placeholder="993" />
            </div>
            <div class="form-group">
              <label class="form-label">邮箱账号</label>
              <input v-model="mailEditor.username" type="text" class="form-input" placeholder="统一接码邮箱地址" />
            </div>
            <div class="form-group">
              <label class="form-label">授权码 / 密码</label>
              <input v-model="mailEditor.password" type="password" class="form-input" :placeholder="mailEditor.hasPassword ? '已保存，留空不修改' : 'IMAP 授权码（非登录密码）'" />
            </div>
            <div class="form-group">
              <label class="form-label">邮件文件夹</label>
              <input v-model="mailEditor.folder" type="text" class="form-input" placeholder="INBOX" />
            </div>
            <div class="form-group">
              <label class="form-label">发件人关键词过滤</label>
              <input v-model="mailEditor.sender_contains" type="text" class="form-input" placeholder="ozon" />
            </div>
            <div class="form-group">
              <label class="form-label">验证码正则（捕获组）</label>
              <input v-model="mailEditor.code_regex" type="text" class="form-input" placeholder="\b(\d{4,8})\b" />
            </div>
          </template>
        </div>
        <div class="modal-footer">
          <button class="btn btn-ghost" :disabled="mailTesting" @click="testMailConfig">
            {{ mailTesting ? '测试中...' : '测试连接' }}
          </button>
          <button class="btn btn-primary" :disabled="mailSaving" @click="saveMailConfig">
            {{ mailSaving ? '保存中...' : '保存' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 快速更新 Cookie 弹窗 -->
    <div v-if="showPasteCkDialog" class="modal-overlay" @click.self="showPasteCkDialog = false">
      <div class="modal-dialog modal-sm">
        <div class="modal-header">
          <h2>录入/更新 Cookie · {{ pasteCkTarget?.shopName }}</h2>
          <button class="modal-close" @click="showPasteCkDialog = false">×</button>
        </div>
        <div class="modal-body">
          <p style="font-size: 13px; color: var(--text-secondary); margin-bottom: 10px">
            为店铺 <code>{{ pasteCkTarget?.clientId }}</code> 粘贴最新的卖家后台 Cookie。保存后系统将写入独立沙箱，并自动开始 75 分钟周期静默保活。
          </p>
          <div class="form-group">
            <label class="form-label">Cookie 全量字符串 *</label>
            <textarea
              v-model="pasteCkValue"
              class="form-textarea"
              rows="6"
              placeholder="必须包含 __Secure-access-token 等核心凭证..."
            ></textarea>
          </div>
        </div>
        <div class="modal-footer">
          <button class="btn btn-ghost" @click="showPasteCkDialog = false">取消</button>
          <button class="btn btn-primary" :disabled="pasteCkSaving" @click="saveFastPasteCk">
            {{ pasteCkSaving ? '正在保存...' : '确认激活' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 顶部通道导航标签 */
.channel-tabs-bar { display: flex; gap: 8px; margin-bottom: 18px; border-bottom: 1px solid var(--border-color-light); padding-bottom: 10px; }
.channel-tab-btn { display: inline-flex; align-items: center; gap: 8px; padding: 8px 18px; border-radius: 8px; border: 1px solid transparent; background: transparent; color: var(--text-secondary); font-size: 13px; font-weight: 500; cursor: pointer; transition: all 0.2s; }
.channel-tab-btn:hover { background: var(--bg-card); color: var(--text-primary); }
.channel-tab-btn.active { background: #eff6ff; color: #2563eb; border-color: #bfdbfe; font-weight: 600; }
.tab-badge { font-size: 11px; padding: 1px 6px; border-radius: 999px; background: #e2e8f0; color: #475569; }
.tab-badge-active { font-size: 11px; padding: 1px 6px; border-radius: 999px; background: #dcfce7; color: #15803d; font-weight: 600; }

/* 保活池统计卡片网格 */
.ck-stats-grid { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 12px; margin-bottom: 18px; }
.ck-stat-card { background: var(--bg-card); border: 1px solid var(--border-color-light); border-radius: 8px; padding: 14px 16px; display: flex; flex-direction: column; justify-content: center; }
.ck-stat-num { font-size: 22px; font-weight: 700; color: var(--text-primary); line-height: 1.2; }
.ck-stat-val { font-size: 13px; font-weight: 600; color: var(--text-primary); line-height: 1.4; word-break: break-all; }
.ck-stat-label { font-size: 11px; color: var(--text-tertiary); margin-top: 4px; }
.ck-stat-card.active .ck-stat-num { color: #16a34a; }
.ck-stat-card.renewing .ck-stat-num { color: #d97706; }
.ck-stat-card.expired .ck-stat-num { color: #dc2626; }
.ck-stat-card.next-renew { background: #f8fafc; }

/* Cookie 标签与表格样式 */
.cookie-tag { display: inline-block; font-size: 11px; padding: 2px 7px; border-radius: 4px; font-weight: 500; }
.cookie-tag.active { background: #ecfdf5; color: #059669; border: 1px solid #a7f3d0; }
.cookie-tag.missing { background: #f1f5f9; color: #64748b; border: 1px solid #e2e8f0; }
.profile-dir-cell { font-family: monospace; font-size: 11px; color: #64748b; max-width: 140px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; display: block; }
.error-tip { font-size: 11px; color: #dc2626; max-width: 160px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; margin-top: 2px; }

.existing-groups { margin-top: 8px; }
.existing-groups-title { margin: 0 0 8px; color: #9ca3af; font-size: 12px; }
.group-tags { display: flex; flex-wrap: wrap; gap: 6px; }
.group-tag { padding: 3px 9px; border: 1px solid var(--border-color-light); border-radius: 999px; background: var(--bg-input); color: var(--text-secondary); font-size: 12px; }
.group-tag-empty { color: var(--text-tertiary); font-size: 12px; }
/* 店铺指标列（密钥过期 / 上架额度 / 仓库数 / 余额） */
.muted-cell { color: var(--text-tertiary); }
.quota-cell { font-variant-numeric: tabular-nums; color: var(--text-primary); }

/* 余额折算展示 */
.balance-cell { min-width: 170px; line-height: 1.35; }
.balance-main { display: block; font-variant-numeric: tabular-nums; font-weight: 600; font-size: 13px; color: var(--text-primary); white-space: nowrap; }
.balance-main.balance-negative { color: #dc2626; }
.balance-main.balance-warning { color: #d97706; }
.balance-sub { display: block; margin-top: 2px; font-size: 11px; color: var(--text-tertiary); font-variant-numeric: tabular-nums; }
.balance-sub.balance-sub-warning { color: #b45309; }
.balance-error-tag { display: inline-block; margin-top: 3px; padding: 1px 6px; border-radius: 4px; font-size: 10.5px; font-weight: 600; color: #b91c1c; background: #fef2f2; border: 1px solid #fecaca; }

/* 余额汇率条 */
.rate-bar { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; padding: 8px 12px; border: 1px solid var(--border-color-light); border-radius: 8px; background: var(--bg-card); font-size: 12px; }
.rate-text { color: var(--text-secondary); font-variant-numeric: tabular-nums; }
.rate-warning { color: #b45309; font-weight: 600; }
.rate-update-btn { padding: 3px 9px; font-size: 12px; }
.rate-hint { color: var(--text-tertiary); font-size: 11px; }
.rate-dialog-hint { margin: 0 0 12px; font-size: 12px; line-height: 1.6; color: var(--text-secondary); }
.key-expiry-cell { display: flex; flex-direction: column; gap: 3px; white-space: nowrap; font-size: 11px; color: var(--text-tertiary); }
.key-expiry-cell strong { font-size: 13px; color: #15803d; }
.key-expiry-cell .key-days-soon { color: #d97706; }
.key-expiry-cell .key-days-expired { color: #dc2626; }
.login-code-row { display: flex; align-items: center; gap: 6px; margin-top: 6px; }
.login-code-input { max-width: 130px; padding: 5px 8px; font-size: 12px; }
.store-editor-modal .modal-dialog { max-height: calc(100vh - 24px); }
.store-editor-modal .modal-body { padding-top: 12px; padding-bottom: 10px; }
.store-editor-modal .form-group { margin-bottom: 10px; }
.store-editor-modal .form-label { margin-bottom: 5px; font-size: 13px; }
.store-editor-modal .form-input,
.store-editor-modal .form-select { padding-top: 9px; padding-bottom: 9px; }
.credentials-section { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); column-gap: 14px; }
.credentials-section .form-group:last-child { grid-column: 1 / -1; }
.credentials-section .form-textarea { min-height: 64px; }
@media (max-width: 640px) {
  .credentials-section { grid-template-columns: 1fr; }
  .credentials-section .form-group:last-child { grid-column: auto; }
}
.expire-badge { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 12px; background: #f0f9eb; color: #4caf50; border: 1px solid #e1f3d8; font-variant-numeric: tabular-nums; }
.expire-badge.soon { background: #fdf6ec; color: #e6a23c; border-color: #faecd8; }
.expire-badge.expired { background: #fef0f0; color: #e64545; border-color: #fde2e2; }
/* 批量导入弹窗 */
.import-hint { font-size: 12px; color: var(--text-secondary); line-height: 1.7; margin: 0 0 10px; }
.import-template { margin-bottom: 10px; }
.import-dropzone { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 6px; padding: 22px; border: 1px dashed var(--border-color-light); border-radius: 8px; cursor: pointer; color: var(--text-secondary); background: var(--bg-input); }
.import-dropzone:hover { border-color: #91caff; color: #1677ff; }
.import-dropzone small { color: var(--text-tertiary); }
.import-result { margin-top: 12px; font-size: 13px; color: var(--text-primary); }
.import-fail { margin: 6px 0 0; padding-left: 18px; color: #e64545; font-size: 12px; max-height: 160px; overflow: auto; }
/* 刷新按钮转圈 */
.spin { animation: spin 0.9s linear infinite; }
@keyframes spin { from { transform: rotate(0); } to { transform: rotate(360deg); } }

/* 共享账号批量切店面板 */
.batch-switch-panel { margin-top: 14px; padding: 14px 16px; border: 1px solid var(--border-color-light); border-radius: 8px; background: var(--bg-card); }
.batch-switch-head { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; font-size: 13px; }
.batch-switch-head .action-link { margin-left: auto; }
.batch-switch-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
.batch-switch-actions .action-link.primary { background: #eff6ff; color: #2563eb; border: 1px solid #bfdbfe; border-radius: 6px; padding: 5px 12px; font-weight: 600; }
.batch-switch-actions .action-link.primary:disabled { opacity: 0.55; cursor: not-allowed; }
.batch-switch-summary { display: flex; align-items: center; gap: 14px; font-size: 12px; margin-bottom: 10px; flex-wrap: wrap; }
.batch-switch-table { font-size: 12px; }
.batch-switch-msg { font-size: 11px; color: var(--text-secondary); display: block; max-width: 420px; word-break: break-word; }
.batch-switch-option { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; color: var(--text-secondary); cursor: pointer; }
.batch-switch-option input { cursor: pointer; }
.mechanism-dump { max-height: 380px; overflow: auto; padding: 10px; border: 1px solid var(--border-color-light); border-radius: 6px; background: var(--bg-input); font-family: monospace; font-size: 11px; line-height: 1.6; white-space: pre-wrap; word-break: break-all; }
</style>
