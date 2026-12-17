/**
 * 在线商品促销活动详情与退出 API。
 *
 * 契约来源：backend/erp/modules/online_products/router.py
 * - GET  /api/online-products/{id}/promotions?refresh=true
 * - POST /api/online-products/{id}/promotions/exit
 * - GET  /api/online-products/{id}/promotions/exits/{requestId}
 *
 * 所有请求复用 @/shared/api/http；退出写操作只提交一次，不自动重发。
 */
import { http } from '@/shared/api/http'
import type {
  ExitPromotionRequest,
  ExitPromotionResponse,
  PromotionDetail,
  PromotionExitStatus,
} from '../types'

export async function getPromotions(itemId: number, refresh = false): Promise<PromotionDetail> {
  const { data } = await http.get<PromotionDetail>(`/api/online-products/${itemId}/promotions`, {
    params: refresh ? { refresh: true } : {},
  })
  return data
}

export async function exitPromotion(
  itemId: number,
  payload: ExitPromotionRequest,
): Promise<ExitPromotionResponse> {
  const { data } = await http.post<ExitPromotionResponse>(
    `/api/online-products/${itemId}/promotions/exit`,
    payload,
  )
  return data
}

export async function getExitStatus(
  itemId: number,
  requestId: string,
): Promise<PromotionExitStatus> {
  const { data } = await http.get<PromotionExitStatus>(
    `/api/online-products/${itemId}/promotions/exits/${encodeURIComponent(requestId)}`,
  )
  return data
}

/** 生成唯一 requestId；优先 crypto.randomUUID，降级为时间戳+随机串。 */
export function generatePromotionRequestId(): string {
  try {
    const cryptoObj = globalThis.crypto as Crypto | undefined
    if (cryptoObj && typeof cryptoObj.randomUUID === 'function') {
      return cryptoObj.randomUUID()
    }
  } catch {
    /* 忽略并走降级 */
  }
  const random = Math.random().toString(36).slice(2, 10)
  return `promo-${Date.now().toString(36)}-${random}`
}
