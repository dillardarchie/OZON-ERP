/**
 * 富内容（11254）草稿预览与确认 API。
 *
 * 契约来源：backend/erp/modules/content_optimizer/router.py
 * - GET  /api/content-optimizer/drafts/{draft_id}
 * - POST /api/content-optimizer/drafts/{draft_id}/confirm
 *
 * 所有请求复用 @/shared/api/http；确认只提交一次，不自动重发。
 */
import { http } from '@/shared/api/http'

export interface RichContentDraftBlock {
  image_id?: string
  imageId?: string
  url?: string
  title?: string
  text?: string
  fact_ids?: string[]
  role?: string
  [key: string]: unknown
}

export interface RichContentDraftDeliveredImage {
  image_id?: string
  imageId?: string
  index?: number
  originalUrl?: string
  url?: string
  thumbUrl?: string
  thumbDataUrl?: string
  dataUrl?: string
  mime?: string
  bytes?: number
  sha256?: string
  thumbSha256?: string
  thumbBytes?: number
  source?: string
  [key: string]: unknown
}

export interface RichContentDraftOmittedImage {
  image_id?: string
  imageId?: string
  reason?: string
  [key: string]: unknown
}

export interface RichContentDraftValidation {
  valid?: boolean
  schema?: string
  layout?: string
  blockCount?: number
  warnings?: string[]
  /** 容错：部分版本可能使用 errors/issues/reasons。 */
  issues?: unknown[]
  reasons?: unknown[]
  [key: string]: unknown
}

export interface RichContentDraftModel {
  provider?: string
  model?: string
  protocol?: string
  usage?: Record<string, unknown> | null
  maxTokens?: number | null
  promptVersion?: string
  actualImageCount?: number
  degradeReason?: string
  fallbackCalls?: number
  [key: string]: unknown
}

export interface RichContentDraftPreview {
  blocks?: RichContentDraftBlock[]
  omitted?: RichContentDraftOmittedImage[]
  deliveredImages?: RichContentDraftDeliveredImage[]
  excludedImages?: Array<Record<string, unknown>>
  selection?: Record<string, unknown>
  document?: Record<string, unknown> | null
  documentVersion?: string | number | null
  model?: RichContentDraftModel
  validation?: RichContentDraftValidation
  diff?: Record<string, unknown>
  [key: string]: unknown
}

export interface RichContentDraftPayload {
  kind?: string
  item?: Record<string, unknown>
  identity?: Record<string, unknown>
  document?: Record<string, unknown> | null
  documentVersion?: string | number | null
  blocks?: RichContentDraftBlock[]
  omitted?: RichContentDraftOmittedImage[]
  deliveredImages?: RichContentDraftDeliveredImage[]
  excludedImages?: Array<Record<string, unknown>>
  selection?: Record<string, unknown>
  model?: RichContentDraftModel
  template?: Record<string, unknown>
  validation?: RichContentDraftValidation
  original?: Record<string, unknown>
  diff?: Record<string, unknown>
  requiresExplicitOverwrite?: boolean
  overwriteRequested?: boolean
  requestedActions?: string[]
  [key: string]: unknown
}

/** GET /api/content-optimizer/drafts/{id} 的响应（字段与 service.get_draft_detail 对齐）。 */
export interface RichContentDraftDetail {
  id?: number
  draftId?: number
  recordId?: number | null
  version: number
  status: string
  sourceHash?: string
  contentHash: string
  templateId?: number | null
  templateVersion?: string
  promptVersion?: string
  provider?: string
  model?: string
  protocol?: string
  usage?: Record<string, unknown> | null
  actualImageCount?: number
  degradeReason?: string
  taskId?: string
  createdAt?: string
  reviewedBy?: string
  reviewedAt?: string
  requiresExplicitOverwrite?: boolean
  canConfirm?: boolean
  confirmBlocker?: string
  confirmed?: boolean
  payload?: RichContentDraftPayload
  document?: Record<string, unknown> | null
  validation?: RichContentDraftValidation
  preview?: RichContentDraftPreview
  diff?: Record<string, unknown>
  [key: string]: unknown
}

export interface RichContentDraftConfirmRequest {
  version: number
  contentHash: string
  requestId: string
  overwriteExisting: boolean
  reviewedBy?: string
}

export interface RichContentDraftConfirmResult {
  draftId?: number
  version?: number
  contentHash?: string
  status?: string
  taskId?: string
  message?: string
  idempotent?: boolean
  [key: string]: unknown
}

/** 单草稿预览/差异/校验结果。 */
export async function fetchRichContentDraft(draftId: number): Promise<RichContentDraftDetail> {
  const { data } = await http.get<RichContentDraftDetail>(`/api/content-optimizer/drafts/${draftId}`)
  return data
}

/** 确认草稿并单次提交 11254；requestId 由调用方每次确认尝试只生成一次。 */
export async function confirmRichContentDraft(
  draftId: number,
  payload: RichContentDraftConfirmRequest,
): Promise<RichContentDraftConfirmResult> {
  const { data } = await http.post<RichContentDraftConfirmResult>(
    `/api/content-optimizer/drafts/${draftId}/confirm`,
    payload,
  )
  return data
}

/** 生成唯一 requestId；优先 crypto.randomUUID，降级为时间戳+随机串。 */
export function generateDraftRequestId(): string {
  try {
    const cryptoObj = globalThis.crypto as Crypto | undefined
    if (cryptoObj && typeof cryptoObj.randomUUID === 'function') {
      return cryptoObj.randomUUID()
    }
  } catch {
    /* 忽略并走降级 */
  }
  const random = Math.random().toString(36).slice(2, 10)
  return `draft-${Date.now().toString(36)}-${random}`
}
