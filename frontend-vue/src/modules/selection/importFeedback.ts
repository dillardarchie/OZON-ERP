import type { ToastType } from '@/shared/toast'

export interface CatalogImportProduct {
  assetId?: string
  productId?: string
  title?: string
  imagesCount?: number
  hasDescription?: boolean
}

export interface CatalogImportSkip {
  assetId?: string
  sku?: string
  status?: string
  reason?: string
  error?: string
}

export type CatalogCollectMode = 'camoufox' | 'browser_tab'

export interface CatalogImportVerification {
  needHuman?: boolean
  reason?: string
  message?: string
  sku?: string
  tabUrl?: string
}

export interface CatalogImportPartialResult {
  stage?: string
  message?: string
  processed?: number
  total?: number
  currentSku?: string
  verification?: CatalogImportVerification
}

export interface CatalogImportJob {
  id?: string
  status?: string
  progress?: number
  message?: string
  result?: CatalogImportResult
  error?: string
  partial_result?: CatalogImportPartialResult
}

export interface CatalogImportProgress {
  stage: string
  message: string
  waitingVerification: boolean
  verification: CatalogImportVerification | null
}

export interface CatalogImportResult {
  status?: string
  jobId?: string
  total?: number
  converted?: number
  skipped?: number
  products?: CatalogImportProduct[]
  skippedProducts?: CatalogImportSkip[]
  collectMode?: string
  verificationSummary?: unknown
}

export interface CatalogImportFeedback {
  type: ToastType
  message: string
}

const AUTO_COMPLETE_NOTE = '已自动补全买家前台高清图、长描述与标签'
export const CATALOG_WAIT_VERIFICATION_MESSAGE = '请在 Orca 浏览器标签页中完成 Ozon 验证，完成后自动继续'

const STAGE_PROGRESS_LABEL: Record<string, string> = {
  enriching: '正在补全',
  collecting: '正在采集',
  parsing: '正在解析',
}

const STAGE_DEFAULT_MESSAGE: Record<string, string> = {
  queued: '任务已排队，等待开始…',
  enriching: '正在补全商品详情…',
  collecting: '正在采集商品…',
  parsing: '正在解析采集结果…',
  done: '导入完成',
  failed: '导入失败',
}

function toCount(value: unknown): number | null {
  if (value == null || value === '') return null
  const count = Number(value)
  return Number.isFinite(count) && count >= 0 ? Math.floor(count) : null
}

function stageFromJobStatus(status: string): string {
  if (status === 'completed') return 'done'
  if (status === 'failed' || status === 'interrupted') return 'failed'
  if (status === 'queued') return 'queued'
  if (status === 'waiting_verification') return 'waiting_verification'
  if (status === 'running') return 'collecting'
  return status || 'queued'
}

/**
 * 把后台任务（GET /api/jobs/{id}）的 status 与 partial_result 归一化为前端进度描述。
 * waiting_verification 时返回 waitingVerification=true 与 verification 明细，供持久提示条使用。
 */
export function describeCatalogImportProgress(job: CatalogImportJob | null | undefined): CatalogImportProgress {
  const data = job || {}
  const status = String(data.status || '').trim()
  const partial = data.partial_result && typeof data.partial_result === 'object' ? data.partial_result : {}
  const partialStage = String(partial.stage || '').trim()
  const waitingVerification = status === 'waiting_verification' || partialStage === 'waiting_verification'
  const rawVerification = partial.verification && typeof partial.verification === 'object'
    ? partial.verification
    : null

  if (waitingVerification) {
    const verification: CatalogImportVerification = {
      ...(rawVerification || {}),
      needHuman: rawVerification?.needHuman !== false,
    }
    const detail = String(verification.message || partial.message || data.message || '').trim()
    return {
      stage: 'waiting_verification',
      message: detail || CATALOG_WAIT_VERIFICATION_MESSAGE,
      waitingVerification: true,
      verification,
    }
  }

  const stage = partialStage || stageFromJobStatus(status)
  const processed = toCount(partial.processed)
  const total = toCount(partial.total)
  const currentSku = String(partial.currentSku || rawVerification?.sku || '').trim()

  let message = String(partial.message || '').trim()
  if (!message) {
    const label = STAGE_PROGRESS_LABEL[stage]
    if (label && currentSku) {
      const index = total != null && total > 0
        ? `第 ${Math.min(total, (processed ?? 0) + 1)}/${total} 个商品`
        : '商品'
      message = `${label}${index}：SKU ${currentSku}`
    } else if (label && total != null && total > 0) {
      message = `${label}商品（${processed ?? 0}/${total}）`
    } else {
      message = STAGE_DEFAULT_MESSAGE[stage] || (status === 'running' ? '正在导入采集箱…' : '')
    }
  }

  return {
    stage,
    message,
    waitingVerification: false,
    verification: rawVerification,
  }
}

function skipReasons(result: CatalogImportResult): string[] {
  const raw = (result.skippedProducts || [])
    .map((item) => String(item?.reason || item?.error || '').trim())
    .filter(Boolean)
  const unique = [...new Set(raw)]
  const short = unique.map((text) => (text.length > 80 ? `${text.slice(0, 80)}…` : text))
  if (!short.length) return []
  if (short.length <= 2) return short
  return [...short.slice(0, 2), `等 ${short.length} 项原因`]
}

/** 只有多图且带描述的商品才视为补全完整（与后端导入结果口径一致）。 */
export function isCompleteCatalogProduct(product: CatalogImportProduct | null | undefined): boolean {
  return Number(product?.imagesCount) > 1 && product?.hasDescription === true
}

/** 根据导入结果生成如实的前端提示（全部失败/部分成功/补全不完整/完全成功）。 */
export function describeCatalogImportResult(result: CatalogImportResult | null | undefined): CatalogImportFeedback {
  const data = result || {}
  const converted = Number(data.converted || 0)
  const skipped = Number(data.skipped || 0)
  const products = Array.isArray(data.products) ? data.products : []
  const reasons = skipReasons(data)
  const reasonText = reasons.length ? reasons.join('；') : '补全未就绪'

  if (converted === 0 && skipped > 0) {
    return {
      type: 'error',
      message: `导入失败：补全未完成，已跳过 ${skipped} 款：${reasonText}，未生成采集箱商品，可稍后重试`,
    }
  }
  if (converted === 0) {
    return {
      type: 'warning',
      message: `未导入任何商品${skipped ? `（已跳过 ${skipped} 款：${reasonText}）` : ''}，请检查所选资产后重试`,
    }
  }

  const allComplete = products.length > 0 && products.every(isCompleteCatalogProduct)
  const skippedPart = skipped > 0 ? `，跳过 ${skipped} 款：${reasonText}` : ''
  if (allComplete) {
    return {
      type: skipped > 0 ? 'warning' : 'success',
      message: `已成功导入 ${converted} 款商品至采集箱（${AUTO_COMPLETE_NOTE}）${skippedPart}`,
    }
  }
  return {
    type: 'warning',
    message: `已导入 ${converted} 款商品至采集箱，但补全不完整，可稍后重试导入${skippedPart}`,
  }
}
