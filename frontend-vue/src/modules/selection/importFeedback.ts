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

export interface CatalogImportResult {
  converted?: number
  skipped?: number
  products?: CatalogImportProduct[]
  skippedProducts?: CatalogImportSkip[]
}

export interface CatalogImportFeedback {
  type: ToastType
  message: string
}

const AUTO_COMPLETE_NOTE = '已自动补全买家前台高清图、长描述与标签'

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
