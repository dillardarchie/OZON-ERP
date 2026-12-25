/**
 * 巡查跟卖模块纯函数与常量（可测试的确定性逻辑）。
 * 价格解析、差价、汇率、批量搜索解析、复制文本、错误映射等均与 Lotmi 原页面行为对齐。
 */
import type {
  ExchangeRate,
  KickConfig,
  KickProgressItem,
  KickRow,
  MonitorOutput,
  MonitorTask,
  PatrolOffer,
  PatrolProductRow,
  SelectOption,
  ShopOption,
  ToastType,
} from './types'

export const PATROL_PAGE_SIZES = [10, 20, 50, 100, 200, 300, 500]

/** 默认申诉文案（俄文模板） */
export const DEFAULT_APPEAL_TEXT =
  'Данный товар не является идентичным моему товару. Отличаются технические характеристики комплектующих, дизайн деталей изделия, материал изготовления, упаковка и артикул производителя. Продавец ошибочно добавил эту ссылку как конкурентную, она не подходит для сравнения цен. Прошу удалить данную ссылку из списка конкурентных товаров.'

export const KICK_CONFIG_STORAGE_KEY = 'kickSaveConfig'

export const DEFAULT_KICK_CONFIG: KickConfig = {
  cond1: false,
  cond2: true,
  cond3: true,
  appeal: 'notMine',
  text: DEFAULT_APPEAL_TEXT,
  psd: true,
}

export const PSD_UPLOAD_MAX_SIZE = 100 * 1024 * 1024

/** 状态页签（ALL + 7 个商品状态） */
export const STATUS_TABS: SelectOption[] = [
  { value: 'ALL', label: '所有' },
  { value: 'IN_SALE', label: '销售中' },
  { value: 'TO_SUPPLY', label: '准备销售' },
  { value: 'VALIDATION_STATE_FAIL', label: '不出售' },
  { value: 'PARTIAL_APPROVED', label: '可修改' },
  { value: 'REMOVED_FROM_SALE', label: '商品已下架' },
  { value: 'ARCHIVED', label: '档案' },
  { value: 'MANUAL_ARCHIVED', label: '自动归档' },
]

/** 商品状态 -> 展示标签与 tag 类型 */
export const PRODUCT_FILTER_DICT: Record<string, { label: string; type: string }> = {
  IN_SALE: { label: '销售中', type: 'success' },
  TO_SUPPLY: { label: '准备销售', type: 'warning' },
  VALIDATION_STATE_FAIL: { label: '不出售', type: 'info' },
  PARTIAL_APPROVED: { label: '可修改', type: 'warning' },
  REMOVED_FROM_SALE: { label: '商品已下架', type: 'info' },
  ARCHIVED: { label: '档案', type: 'info' },
  MANUAL_ARCHIVED: { label: '自动归档', type: 'info' },
}

export const PATROL_STATUS_DICT: Record<string, { label: string; type: string }> = {
  '0': { label: '未巡查', type: 'primary' },
  '1': { label: '巡查中', type: 'warning' },
  '2': { label: '完成', type: 'success' },
}

export const PATROL_STAOS_DICT: Record<string, { label: string; type: string }> = {
  '0': { label: '未知', type: 'primary' },
  '1': { label: '未被跟', type: 'success' },
  '2': { label: '被跟', type: 'danger' },
}

export const PATROL_STATUS_OPTIONS: SelectOption[] = [
  { value: '0', label: '未巡查' },
  { value: '1', label: '巡查中' },
  { value: '2', label: '完成' },
]

export const PATROL_STAOS_OPTIONS: SelectOption[] = [
  { value: '0', label: '未知' },
  { value: '1', label: '未被跟' },
  { value: '2', label: '被跟' },
]

export const PAS_OPTIONS: SelectOption[] = [
  { value: '0', label: '被跟' },
  { value: '1', label: '不是最低价' },
  { value: '2', label: '是最低价' },
]

export const CARE_STATUS_OPTIONS: SelectOption[] = [
  { value: '1', label: '已加入' },
  { value: '0', label: '未加入' },
]

/** 同步商品时可选择的状态（默认 ALL，排除 MANUAL_ARCHIVED） */
export const SYNC_FILTER_OPTIONS: SelectOption[] = STATUS_TABS.filter((item) => item.value !== 'MANUAL_ARCHIVED')

export const KICK_PROGRESS_STATUS_LABEL: Record<string, string> = {
  pending: '等待中',
  fetching: '抓取中',
  waiting_verification: '等待验证',
  success: '已完成',
  failed: '已失败',
  skipped: '已跳过',
  plugin_missing: '无插件',
}

export const PRICE_ERROR_MAP: Array<[string, string]> = [
  ['old price is less than price', '折扣前价格不能低于售价'],
  ['minprice must be less or equals than price', '最低价格不能高于售价'],
  ['discount_too_big', '折扣过大'],
  ['discount_for_average_price_is_too_small', '折扣过小'],
  ['цена слишком низкая', '价格过低'],
  ['цена слишком высокая', '价格过高'],
  ['price_out_of_range', '价格超出允许范围'],
]

/* ------------------------------------------------------------------ */
/* 文本与输入解析                                                      */
/* ------------------------------------------------------------------ */

/** 批量搜索解析：空白/换行/中英文逗号/分号/制表符分隔，去重保序 */
export function parseBatchSearch(input: unknown): string[] {
  const raw = String(input ?? '').replace(/\u00a0/g, ' ').trim()
  if (!raw) return []
  const parts = raw
    .split(/[\s,\uFF0C;\uFF1B\t]+/)
    .map((item) => item.trim())
    .filter(Boolean)
  return Array.from(new Set(parts))
}

/** 货号/SKU 输入：中文逗号转英文逗号（Lotmi 输入时处理） */
export function normalizeOfferInput(input: unknown): string {
  return String(input ?? '').replace(/\uFF0C/g, ',')
}

/** 商品名称规范化：去首尾空白，不换行空格转普通空格，折叠空白 */
export function normalizeName(input: unknown): string {
  return String(input ?? '')
    .replace(/\u00a0/g, ' ')
    .replace(/\u3000/g, ' ')
    .trim()
    .replace(/\s+/g, ' ')
}

export function trimOrNull(input: unknown): string | null {
  if (input == null) return null
  const s = String(input).trim()
  return s === '' ? null : s
}

/** 截断文本，超出长度追加 … */
export function trimTxt(input: unknown, max: number): string {
  const s = String(input ?? '')
  if (s.length <= max) return s
  return `${s.slice(0, max)}…`
}

/** 证据链接展示：>34 字符截为 前22…后10 */
export function shortUrl(url: unknown): string {
  const s = String(url ?? '')
  if (s.length <= 34) return s
  return `${s.slice(0, 22)}…${s.slice(-10)}`
}

/* ------------------------------------------------------------------ */
/* 价格 / 汇率                                                         */
/* ------------------------------------------------------------------ */

/**
 * Lotmi processPrice：去空白、逗号转点、固定截去末位（币符）后 parseFloat。
 * 无币符时也会截去一位，保持与原页面一致。
 */
export function parsePriceValue(value: unknown): number {
  if (value == null || value === '') return 0
  const text = String(value).replace(/\s+/g, '').replace(',', '.').slice(0, -1)
  const num = parseFloat(text)
  return Number.isFinite(num) ? num : 0
}

/** 差价：cardPrice 与 patrolMin 比较 -> 「贵/便宜 + 绝对值两位」或「暂无数据」 */
export function calculateDifference(cardPrice: unknown, patrolMin: unknown): string {
  if (!cardPrice || !patrolMin) return '暂无数据'
  const diff = parsePriceValue(cardPrice) - parsePriceValue(patrolMin)
  if (diff > 0) return `贵${Math.abs(diff).toFixed(2)}`
  return `便宜${Math.abs(diff).toFixed(2)}`
}

/** 详情人民币：parseFloat(去除非数字/点) * rubPerCny -> ¥x.xx，缺失 — */
export function formatPatrolPriceCny(price: unknown, rubPerCny: unknown): string {
  if (price == null || price === '') return '—'
  const cleaned = String(price).replace(/[^\d.]/g, '')
  const num = parseFloat(cleaned)
  const rate = Number(rubPerCny)
  if (!Number.isFinite(num) || !Number.isFinite(rate) || rate <= 0) return '—'
  return `¥${(num * rate).toFixed(2)}`
}

/** 踢跟卖列表人民币 -> 卢布两位值 */
export function cnyToRub(price: unknown, cnyPerRub: unknown): string | null {
  if (price == null || price === '') return null
  const num = parseFloat(String(price).replace(/[^\d.]/g, ''))
  const rate = Number(cnyPerRub)
  if (!Number.isFinite(num) || !Number.isFinite(rate) || rate <= 0) return null
  return (num * rate).toFixed(2)
}

/** 价格展示：数字或字符串原样，缺失 — */
export function displayValue(value: unknown, fallback = '—'): string {
  if (value == null || value === '') return fallback
  return String(value)
}

/* ------------------------------------------------------------------ */
/* 投诉文案                                                            */
/* ------------------------------------------------------------------ */

export const COMPLAINT_HEADER =
  '您好，我要投诉别的卖家未经我的允许复制了我的商品内容，严重影响了我的权益，请查证后将他们下架删除！'

export const COMPLAINT_PROOF_PLACEHOLDER_COPY =
  '请补充 PSD 源文件网盘链接，推荐 Yandex 网盘(复制替换后发送 Ozon 客服)'

export const COMPLAINT_PROOF_PLACEHOLDER_PREVIEW =
  '请先点『生成PSD证明』自动上传 Yandex 网盘(或将占位替换为真实链接)'

export function complaintProofLine(proofUrl: string | null | undefined, forCopy: boolean): string {
  if (proofUrl && String(proofUrl).trim()) return `我的证明文件链接：${String(proofUrl).trim()}`
  return `我的证明文件链接：${forCopy ? COMPLAINT_PROOF_PLACEHOLDER_COPY : COMPLAINT_PROOF_PLACEHOLDER_PREVIEW}`
}

/** 投诉文案正文（复制用：含真实链接或可替换占位） */
export function buildComplaintCopyText(
  ownSku: unknown,
  offers: Array<Pick<PatrolOffer, 'sku'>>,
  proofUrl?: string | null,
): string {
  const lines: string[] = [
    COMPLAINT_HEADER,
    `我的ozon sku id：${ownSku == null ? '' : String(ownSku)}`,
    '我要投诉抄袭的商品：',
  ]
  offers.forEach((offer, idx) => {
    lines.push(`${idx + 1}.ozon sku id:${offer?.sku == null ? '' : String(offer.sku)}`)
  })
  lines.push(complaintProofLine(proofUrl, true))
  return lines.join('\n')
}

/** 投诉文案预览行（弹窗展示） */
export function buildComplaintPreviewLines(
  ownSku: unknown,
  offers: Array<Pick<PatrolOffer, 'sku'>>,
  proofUrl?: string | null,
): string[] {
  const lines: string[] = [
    COMPLAINT_HEADER,
    `我的ozon sku id：${ownSku == null ? '' : String(ownSku)}`,
    '我要投诉抄袭的商品：',
  ]
  offers.forEach((offer, idx) => {
    lines.push(`${idx + 1}.ozon sku id:${offer?.sku == null ? '' : String(offer.sku)}`)
  })
  lines.push(complaintProofLine(proofUrl, false))
  return lines
}

/* ------------------------------------------------------------------ */
/* 价格修改错误映射                                                    */
/* ------------------------------------------------------------------ */

export function translatePriceError(message: unknown): string | null {
  const text = String(message ?? '').toLowerCase()
  if (!text) return null
  for (const [key, translated] of PRICE_ERROR_MAP) {
    if (text.includes(key.toLowerCase())) return translated
  }
  return null
}

/* ------------------------------------------------------------------ */
/* 剪贴板 / 下载                                                       */
/* ------------------------------------------------------------------ */

export async function copyText(text: string): Promise<boolean> {
  if (!text) return false
  try {
    if (
      typeof navigator !== 'undefined' &&
      navigator.clipboard &&
      typeof navigator.clipboard.writeText === 'function'
    ) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    /* 继续走降级 */
  }
  try {
    if (typeof document === 'undefined') return false
    const ta = document.createElement('textarea')
    ta.value = text
    ta.setAttribute('readonly', '')
    ta.style.position = 'fixed'
    ta.style.opacity = '0'
    ta.style.left = '-9999px'
    document.body.appendChild(ta)
    ta.select()
    const ok = typeof document.execCommand === 'function' ? document.execCommand('copy') : false
    document.body.removeChild(ta)
    return !!ok
  } catch {
    return false
  }
}

export function filenameFromDisposition(header: unknown, fallback: string): string {
  const text = String(header ?? '')
  if (!text) return fallback
  const utf8 = /filename\*=UTF-8''([^;]+)/i.exec(text)
  if (utf8 && utf8[1]) {
    try {
      return decodeURIComponent(utf8[1].trim().replace(/^"|"$/g, ''))
    } catch {
      return utf8[1].trim()
    }
  }
  const plain = /filename="?([^";]+)"?/i.exec(text)
  if (plain && plain[1]) return plain[1].trim()
  return fallback
}

export function triggerBlobDownload(blob: Blob, filename: string): void {
  if (typeof document === 'undefined') return
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.style.display = 'none'
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  setTimeout(() => {
    try {
      URL.revokeObjectURL(url)
    } catch {
      /* ignore */
    }
  }, 0)
}

/* ------------------------------------------------------------------ */
/* 店铺 / 行辅助                                                       */
/* ------------------------------------------------------------------ */

export function shopLabel(shop: Pick<ShopOption, 'keyName' | 'currencyCode'>): string {
  const name = String(shop?.keyName ?? '')
  const cur = shop?.currencyCode ? String(shop.currencyCode) : ''
  return cur ? `${name} ${cur}` : name
}

export function resolveShopName(shops: ShopOption[], shopId: unknown): string {
  if (shopId == null || shopId === '') return '多店铺'
  const found = shops.find((s) => String(s.id) === String(shopId))
  return found ? found.keyName : '—'
}

export function isOnSale(row: Pick<PatrolProductRow, 'filter'>): boolean {
  return String(row?.filter ?? '') === 'IN_SALE'
}

/** 跟卖数量为空判断（数字 0 不算空） */
export function isPatrolNumberEmpty(row: Pick<KickRow, 'patrolNumber'>): boolean {
  const n = row?.patrolNumber
  return n == null || (n as unknown) === ''
}

export function kickLabel(row: Pick<KickRow, 'sku' | 'offerId' | 'userShopId'>): string {
  const sku = row?.sku
  if (sku != null && String(sku).trim() !== '') return `SKU ${sku}`
  if (row?.offerId && String(row.offerId).trim() !== '') return `货号 ${row.offerId}`
  if (row?.userShopId != null && String(row.userShopId).trim() !== '') return `商品#${row.userShopId}`
  return '商品'
}

export function buildShopCookieTip(badNames: string[]): string {
  const names = badNames.slice(0, 5).join('、')
  const more = badNames.length > 5 ? ` 等 ${badNames.length} 个店铺` : ''
  return `店铺Cookie不可用，请重新绑定后重试（涉及店铺：${names}${more}）`
}

/* ------------------------------------------------------------------ */
/* 踢跟卖配置 / 日志 / 执行                                            */
/* ------------------------------------------------------------------ */

export function normalizeKickConfig(raw: unknown): KickConfig {
  const fallback: KickConfig = { ...DEFAULT_KICK_CONFIG }
  if (!raw || typeof raw !== 'object') return fallback
  const obj = raw as Partial<KickConfig> & { conds?: unknown }
  const conds: string[] = Array.isArray(obj.conds)
    ? (obj.conds as string[])
    : [
        obj.cond1 ? 'cond1' : '',
        obj.cond2 ? 'cond2' : '',
        obj.cond3 ? 'cond3' : '',
      ].filter(Boolean)
  const text = String(obj.text ?? '').trim()
  return {
    cond1: conds.includes('cond1'),
    cond2: conds.includes('cond2'),
    cond3: conds.includes('cond3'),
    appeal: obj.appeal === 'price' || obj.appeal === 'notMine' ? obj.appeal : 'notMine',
    text: text || DEFAULT_APPEAL_TEXT,
    psd: obj.psd == null ? true : !!obj.psd,
  }
}

export function buildKickExecuteConfirmMsg(psd: boolean): string {
  if (psd) {
    return '将对符合踢跟卖条件的商品逐条向 Ozon 平台提交申诉：生成 PSD 按实际图层数计算积分，每图层 35 积分。已生成的商品不扣积分。提交后无法撤回，请确认申诉文案与触发条件无误后再继续。'
  }
  return '将对符合踢跟卖条件的商品逐条向 Ozon 平台提交申诉：提交后无法撤回，请确认申诉文案与触发条件无误后再继续。'
}

export function kickConfigSummary(config: KickConfig): string {
  const conds: string[] = []
  if (config.cond1) conds.push('比我贵的')
  if (config.cond2) conds.push('比我便宜的')
  if (config.cond3) conds.push('和我相同的')
  const appeal = config.appeal === 'price' ? '价格异常' : '非我方商品'
  return `触发条件=${conds.length ? conds.join('、') : '无'}；申诉=${appeal}；上传证据(PSD)=${config.psd ? '开启' : '关闭'}；文案长度=${config.text.length}`
}

export function validatePsdFile(file: { name?: string; size?: number } | null | undefined): string | null {
  if (!file) return null
  const name = String(file.name ?? '')
  if (!/\.psd$/i.test(name)) return '仅支持 .psd 文件'
  if (Number(file.size ?? 0) > PSD_UPLOAD_MAX_SIZE) return '文件超过 100MB，请压缩后再上传'
  return null
}

export function formatLogTime(date: Date = new Date()): string {
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

export function progressItemToLogLines(item: KickProgressItem): Array<{ type: ToastType; text: string }> {
  const lines: Array<{ type: ToastType; text: string }> = []
  const label = kickLabel({ sku: item.sku, offerId: item.offerId, userShopId: item.userShopId })
  if (item.ok) {
    const total = Number(item.total ?? 0)
    const matched = Number(item.matched ?? 0)
    const skipped = Number(item.skipped ?? 0)
    lines.push({
      type: 'info',
      text: `[${label}] 竞品共 ${total} 条，命中 ${matched} 条${skipped > 0 ? `，未命中/跳过 ${skipped} 条` : ''}`,
    })
    const complaints = Array.isArray(item.complaints) ? item.complaints : []
    for (const c of complaints) {
      const sku = c?.competitorSku ?? ''
      const priceText = c?.priceRub != null && c?.priceRub !== '' ? ` 价${c.priceRub}₽` : ''
      if (c?.result === '成功') {
        lines.push({ type: 'success', text: `[成功] SKU ${sku}${priceText}` })
      } else if (c?.result === '失败') {
        lines.push({
          type: 'error',
          text: `[失败] SKU ${sku}${c?.msg ? ` ${trimTxt(c.msg, 40)}` : ''}`,
        })
      } else {
        const prefix = c?.matched ? '[命中·未提交]' : '[未命中]'
        lines.push({ type: 'info', text: `${prefix} SKU ${sku}${priceText}` })
      }
    }
  } else {
    lines.push({
      type: 'error',
      text: `[${label}] ${item.msg ? trimTxt(item.msg, 120) : '处理失败'}`,
    })
  }
  return lines
}

/* ------------------------------------------------------------------ */
/* 任务监控辅助                                                        */
/* ------------------------------------------------------------------ */

export const MONITOR_TASK_TYPES = 'EXPORT_COSELLING,SYNC'

export const MONITOR_TASK_TYPE_LABEL: Record<string, string> = {
  EXPORT_COSELLING: '导出被跟数据',
  SYNC: '商品同步',
}

export function parseOutputs(outputs: MonitorTask['outputs']): MonitorOutput[] {
  if (!outputs) return []
  if (Array.isArray(outputs)) return outputs
  if (typeof outputs === 'string') {
    try {
      const parsed = JSON.parse(outputs)
      return Array.isArray(parsed) ? parsed : []
    } catch {
      return []
    }
  }
  return []
}

export function formatFileSize(size: unknown): string {
  const n = Number(size)
  if (!Number.isFinite(n) || n <= 0) return ''
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`
  return `${(n / 1024 / 1024 / 1024).toFixed(1)} GB`
}

/** 任务时间展示：取 HH:mm:ss */
export function formatTaskClock(time: unknown): string {
  const s = String(time ?? '')
  if (!s) return ''
  const m = /(\d{1,2}:\d{2}(?::\d{2})?)/.exec(s)
  return m ? m[1] : s
}

export function parseTimeMs(time: unknown): number | null {
  if (time == null || time === '') return null
  if (typeof time === 'number') return time
  const s = String(time).trim()
  if (/^\d{10}$/.test(s)) return Number(s) * 1000
  if (/^\d{13}$/.test(s)) return Number(s)
  const normalized = s.replace(' ', 'T')
  const ms = Date.parse(normalized)
  return Number.isFinite(ms) ? ms : null
}

/** 任务耗时：执行中按 now-create；已完成按 update-create；其它返回空 */
export function taskDurationMs(task: Pick<MonitorTask, 'status' | 'createTime' | 'updateTime'>, now: number): number | null {
  const status = Number(task.status)
  const create = parseTimeMs(task.createTime)
  if (create == null) return null
  if (status === 0) return Math.max(0, now - create)
  if (status === 1) {
    const update = parseTimeMs(task.updateTime)
    if (update == null) return null
    return Math.max(0, update - create)
  }
  return null
}

export function formatDurationMs(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms)) return ''
  const value = Math.max(0, ms)
  if (value < 1000) return `${Math.round(value)}毫秒`
  const totalSec = Math.floor(value / 1000)
  if (totalSec < 60) return `${totalSec}秒`
  const totalMin = Math.floor(totalSec / 60)
  if (totalMin < 60) {
    const sec = totalSec % 60
    return sec ? `${totalMin}分${sec}秒` : `${totalMin}分`
  }
  const hours = Math.floor(totalMin / 60)
  const min = totalMin % 60
  return min ? `${hours}小时${min}分` : `${hours}小时`
}

export function monitorTaskProgress(task: Pick<MonitorTask, 'completedCount' | 'totalCount'>): number {
  const total = Number(task.totalCount ?? 0)
  if (!total) return 0
  const completed = Number(task.completedCount ?? 0)
  return Math.max(0, Math.min(100, Math.floor((completed / total) * 100)))
}

/* ------------------------------------------------------------------ */
/* 分页                                                                */
/* ------------------------------------------------------------------ */

export function buildPagerItems(current: number, totalPages: number): Array<number | 'prev-more' | 'next-more'> {
  const pageCount = Math.max(1, Math.floor(totalPages))
  const cur = Math.min(Math.max(1, Math.floor(current)), pageCount)
  if (pageCount <= 7) {
    return Array.from({ length: pageCount }, (_, i) => i + 1)
  }
  const showPrevMore = cur > 4
  const showNextMore = cur < pageCount - 3
  const items: Array<number | 'prev-more' | 'next-more'> = [1]
  if (showPrevMore) items.push('prev-more')
  let start = 2
  let end = pageCount - 1
  if (!showPrevMore && showNextMore) {
    start = 2
    end = 6
  } else if (showPrevMore && !showNextMore) {
    start = pageCount - 5
    end = pageCount - 1
  } else if (showPrevMore && showNextMore) {
    start = cur - 2
    end = cur + 2
  }
  for (let p = start; p <= end; p++) items.push(p)
  if (showNextMore) items.push('next-more')
  items.push(pageCount)
  return items
}

/* ------------------------------------------------------------------ */
/* 汇率                                                                */
/* ------------------------------------------------------------------ */

export function exchangeRateCnyPerRub(rate: ExchangeRate | null | undefined): number | null {
  const n = Number(rate?.cnyPerRub)
  return Number.isFinite(n) && n > 0 ? n : null
}

export function exchangeRateRubPerCny(rate: ExchangeRate | null | undefined): number | null {
  const n = Number(rate?.rubPerCny)
  return Number.isFinite(n) && n > 0 ? n : null
}

/** 从后端错误对象提取消息（兼容 axios / Error / 字符串） */
export function extractErrorText(err: unknown, fallback = ''): string {
  if (!err) return fallback
  if (typeof err === 'string') return err
  const e = err as {
    message?: string
    response?: { data?: { detail?: unknown; msg?: unknown; message?: unknown } }
  }
  const data = e.response?.data
  if (data) {
    const detail = data.detail
    if (typeof detail === 'string' && detail.trim()) return detail
    if (detail && typeof detail === 'object') {
      const d = detail as { message?: unknown; msg?: unknown }
      if (typeof d.message === 'string' && d.message.trim()) return d.message
      if (typeof d.msg === 'string' && d.msg.trim()) return d.msg
    }
    if (typeof data.msg === 'string' && data.msg.trim()) return data.msg
    if (typeof data.message === 'string' && data.message.trim()) return data.message
  }
  if (typeof e.message === 'string' && e.message.trim()) return e.message
  return fallback
}

/** 状态 tag 类型（含 primary） */
export function statusTagClass(type: string): string {
  return `pt-tag--${type}`
}

/** 巡查状态字典安全读取 */
export function patrolStatusMeta(value: unknown): { label: string; type: string } | null {
  if (value == null || value === '') return null
  return PATROL_STATUS_DICT[String(value)] ?? { label: String(value), type: 'info' }
}

export function patrolStaosMeta(value: unknown): { label: string; type: string } | null {
  if (value == null || value === '') return null
  return PATROL_STAOS_DICT[String(value)] ?? { label: String(value), type: 'info' }
}

export function productFilterMeta(value: unknown): { label: string; type: string } | null {
  if (value == null || value === '') return null
  return PRODUCT_FILTER_DICT[String(value)] ?? { label: String(value), type: 'info' }
}
