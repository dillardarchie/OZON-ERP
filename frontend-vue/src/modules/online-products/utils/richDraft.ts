/**
 * 富内容草稿的纯函数解析工具：
 * - 容错解析 pending_review / draftId（进度行、历史行、report_after、media.richContent 等）。
 * - 将 GET /drafts/{id} 的响应归一化为弹窗视图数据，兼容 paired blocks 与
 *   chess raShowcase / roll raShowcase + raTextBlock / text-only 文档结构。
 */
import type {
  RichContentDraftBlock,
  RichContentDraftDetail,
} from '../api/drafts'

export interface RichDraftRef {
  draftId: number | null
  pending: boolean
  status: string
  requiresExplicitOverwrite: boolean
}

function asRecord(value: unknown): Record<string, any> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, any>) : null
}

function maybeJson(value: unknown): Record<string, any> | null {
  if (typeof value === 'string') {
    const text = value.trim()
    if (!text) return null
    try {
      return asRecord(JSON.parse(text))
    } catch {
      return null
    }
  }
  return asRecord(value)
}

function toDraftId(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null
  const n = Number(value)
  return Number.isInteger(n) && n > 0 ? n : null
}

function firstDraftId(...values: unknown[]): number | null {
  for (const value of values) {
    const id = toDraftId(value)
    if (id != null) return id
  }
  return null
}

/**
 * 从进度项/历史行/record/report_after 中容错提取富内容草稿状态与 draftId。
 * 后端集成可能返回顶层 draftId，也可能仍只在 media.richContent 或 report_after 中。
 */
export function extractRichDraftRef(raw: unknown): RichDraftRef {
  const source = asRecord(raw) ?? {}
  const media = asRecord(source.media) ?? {}
  const mediaRich = asRecord(media.richContent) ?? asRecord(media.rich_content) ?? asRecord(media.richcontent) ?? {}
  const reportAfter = maybeJson(source.report_after)
    ?? maybeJson(source.reportAfter)
    ?? maybeJson(source.record?.report_after)
    ?? maybeJson(source.record?.reportAfter)
    ?? maybeJson(source.result?.report_after)
  const reportMediaRich = asRecord(asRecord(reportAfter?.media)?.richContent) ?? {}
  const draftObj = asRecord(source.draft) ?? asRecord(reportAfter?.draft) ?? asRecord(source.result?.draft) ?? {}
  const recordObj = asRecord(source.record) ?? {}
  const statusCandidates = [
    source.status,
    source.draftStatus,
    source.draft_status,
    draftObj.status,
    mediaRich.status,
    reportMediaRich.status,
    source.result?.status,
    source.result?.draftStatus,
    source.result?.draft?.status,
  ]
  const status = String(statusCandidates.find((value) => typeof value === 'string' && value) ?? '')
  const pending = statusCandidates.some((value) => String(value || '') === 'pending_review')
    || source.pendingReview === true
    || source.richContentPending === true
    || source.richDraftPending === true
  const draftId = firstDraftId(
    source.draftId,
    source.draft_id,
    source.richDraftId,
    source.rich_draft_id,
    source.draft?.id,
    source.draft?.draftId,
    source.draft?.draft_id,
    mediaRich.draftId,
    mediaRich.draft_id,
    mediaRich.draft?.id,
    reportMediaRich.draftId,
    reportMediaRich.draft_id,
    reportAfter?.draftId,
    reportAfter?.draft_id,
    reportAfter?.draft?.id,
    reportAfter?.draft?.draftId,
    reportAfter?.draft?.draft_id,
    draftObj.id,
    draftObj.draftId,
    draftObj.draft_id,
    source.result?.draftId,
    source.result?.draft_id,
    recordObj.draftId,
    recordObj.draft_id,
  )
  const requiresExplicitOverwrite = Boolean(
    source.requiresExplicitOverwrite
    ?? source.requires_explicit_overwrite
    ?? mediaRich.requiresExplicitOverwrite
    ?? mediaRich.requires_explicit_overwrite
    ?? reportMediaRich.requiresExplicitOverwrite
    ?? draftObj.requiresExplicitOverwrite,
  )
  return {
    draftId,
    pending,
    status,
    requiresExplicitOverwrite,
  }
}

function firstNonEmptyString(...values: unknown[]): string {
  for (const value of values) {
    if (typeof value === 'string' && value.trim()) return value
  }
  return ''
}

/** 读取后端 history/progress 行里的草稿提交状态（draftStatus / media.richContent.status / report_after.draft.status）。 */
export function extractDraftStatus(raw: unknown): string {
  const row = asRecord(raw) ?? {}
  const media = asRecord(row.media) ?? {}
  const mediaRich = asRecord(media.richContent) ?? asRecord(media.rich_content) ?? asRecord(media.richcontent) ?? {}
  const reportAfter = maybeJson(row.report_after)
    ?? maybeJson(row.reportAfter)
    ?? maybeJson(row.record?.report_after)
    ?? maybeJson(row.record?.reportAfter)
    ?? maybeJson(row.result?.report_after)
  const reportMedia = asRecord(reportAfter?.media) ?? {}
  const reportRich = asRecord(reportMedia.richContent) ?? asRecord(reportMedia.rich_content) ?? {}
  return firstNonEmptyString(
    row.draftStatus,
    row.draft_status,
    asRecord(row.draft)?.status,
    asRecord(row.result?.draft)?.status,
    asRecord(reportAfter?.draft)?.status,
    mediaRich.status,
    reportRich.status,
  )
}

export function isRichDraftPending(raw: unknown): boolean {
  return extractRichDraftRef(raw).pending
}

/** 从富文本结构（字符串 / items / content）中提取纯文本。 */
export function richText(value: unknown): string {
  if (typeof value === 'string') return value
  const record = asRecord(value)
  if (!record) return ''
  if (Array.isArray(record.items)) {
    return record.items
      .map((item) => (typeof item === 'string' ? item : String(asRecord(item)?.content ?? '')))
      .filter((part) => part)
      .join(' ')
  }
  if (typeof record.content === 'string') return record.content
  if (Array.isArray(record.content)) {
    return record.content
      .map((item) => (typeof item === 'string' ? item : String(asRecord(item)?.content ?? '')))
      .filter((part) => part)
      .join(' ')
  }
  if (typeof record.text === 'string') return record.text
  return ''
}

export interface NormalizedDraftBlock {
  index: number
  imageId: string
  imageUrl: string
  mobileUrl: string
  title: string
  text: string
  reverse: boolean
  role: string
  factIds: string[]
}

export interface NormalizedDeliveredImage {
  index: number
  imageId: string
  previewUrl: string
  originalUrl: string
  mime: string
  bytes: string
  sha256: string
  source: string
}

export interface NormalizedOmittedImage {
  imageId: string
  reason: string
}

export interface NormalizedExcludedImage {
  originalUrl: string
  reason: string
}

export interface RichDraftView {
  id: number
  version: number
  status: string
  contentHash: string
  sourceHash: string
  item: {
    id: string
    title: string
    sku: string
    offerId: string
    productId: string
    storeId: string
  }
  validation: {
    valid: boolean
    layout: string
    schema: string
    blockCount: number
    warnings: string[]
    blocker: string
    messages: string[]
  }
  blocks: NormalizedDraftBlock[]
  omitted: NormalizedOmittedImage[]
  deliveredImages: NormalizedDeliveredImage[]
  excludedImages: NormalizedExcludedImage[]
  model: {
    provider: string
    model: string
    protocol: string
    promptVersion: string
    actualImageCount: number
    usageText: string
    usageRaw: unknown
    degradeReason: string
    degraded: boolean
    fallbackCalls: number
  }
  selection: {
    targetCount: number | null
    validCount: number | null
    manualReview: boolean
    notes: string[]
  }
  document: unknown
  originalRich: {
    exists: boolean
    valid: boolean
    status: string
    reason: string
    raw: unknown
    digest: string
  }
  requiresExplicitOverwrite: boolean
  overwriteRequested: boolean
  needsOverwrite: boolean
  canConfirm: boolean
  confirmed: boolean
  template: { id: string; name: string; version: string }
  diff: Record<string, any> | null
  productTitle: string
}

interface DocumentBlock {
  imageUrl: string
  mobileUrl: string
  title: string
  text: string
  reverse: boolean | null
}

function parseDocumentBlocks(document: unknown): { blocks: DocumentBlock[]; layout: string } {
  const doc = asRecord(document)
  const content = Array.isArray(doc?.content) ? doc!.content : []
  if (!content.length) return { blocks: [], layout: '' }
  const textWidgets: Array<{ title: string; text: string }> = []
  const showcaseEntries: DocumentBlock[] = []
  let hasChess = false
  let hasRoll = false
  for (const widget of content) {
    const w = asRecord(widget)
    if (!w) continue
    if (w.widgetName === 'raTextBlock') {
      textWidgets.push({ title: richText(w.title), text: richText(w.text) })
      continue
    }
    if (w.widgetName === 'raShowcase') {
      const type = String(w.type || '')
      if (type === 'chess') hasChess = true
      if (type === 'roll') hasRoll = true
      const blocks = Array.isArray(w.blocks) ? w.blocks : []
      blocks.forEach((rawBlock, index) => {
        const block = asRecord(rawBlock)
        if (!block) return
        const img = asRecord(block.img) ?? {}
        const src = String(img.src || '')
        const srcMobile = String(img.srcMobile || src)
        const title = richText(block.title)
        const text = richText(block.text)
        const reverse = typeof block.reverse === 'boolean' ? block.reverse : null
        showcaseEntries.push({
          imageUrl: src,
          mobileUrl: srcMobile,
          title,
          text,
          reverse: reverse ?? (index % 2 === 1),
        })
      })
    }
  }
  if (hasChess) {
    const blocks = showcaseEntries.map((entry, index) => ({
      ...entry,
      title: entry.title || textWidgets[index]?.title || '',
      text: entry.text || textWidgets[index]?.text || '',
      reverse: entry.reverse ?? index % 2 === 1,
    }))
    return { blocks, layout: 'chess' }
  }
  if (showcaseEntries.length || hasRoll) {
    // roll 回退布局：raShowcase/roll 只放图片，文本来自后续 raTextBlock。
    const blocks = showcaseEntries.map((entry, index) => ({
      imageUrl: entry.imageUrl,
      mobileUrl: entry.mobileUrl,
      title: textWidgets[index]?.title ?? entry.title ?? '',
      text: textWidgets[index]?.text ?? entry.text ?? '',
      reverse: false,
    }))
    const extraTexts = textWidgets.slice(showcaseEntries.length).map((item, offset) => ({
      imageUrl: '',
      mobileUrl: '',
      title: item.title,
      text: item.text,
      reverse: false,
      _index: showcaseEntries.length + offset,
    }))
    return { blocks: [...blocks, ...extraTexts], layout: 'roll' }
  }
  if (textWidgets.length) {
    return {
      blocks: textWidgets.map((item) => ({
        imageUrl: '',
        mobileUrl: '',
        title: item.title,
        text: item.text,
        reverse: false,
      })),
      layout: 'text',
    }
  }
  return { blocks: [], layout: '' }
}

function normalizeDelivered(images: unknown): NormalizedDeliveredImage[] {
  if (!Array.isArray(images)) return []
  return images.flatMap((raw, index) => {
    const row = asRecord(raw)
    if (!row) return []
    const originalUrl = String(row.originalUrl || row.url || row.src || '')
    const thumb = String(row.thumbDataUrl || row.thumbUrl || row.dataUrl || '')
    return [{
      index: typeof row.index === 'number' ? row.index : index + 1,
      imageId: String(row.image_id ?? row.imageId ?? `p${index + 1}`),
      previewUrl: thumb || originalUrl,
      originalUrl,
      mime: String(row.mime || ''),
      bytes: row.bytes != null ? String(row.bytes) : (row.thumbBytes != null ? String(row.thumbBytes) : ''),
      sha256: String(row.sha256 || row.thumbSha256 || ''),
      source: String(row.source || ''),
    }]
  })
}

function normalizeOmitted(rows: unknown): NormalizedOmittedImage[] {
  if (!Array.isArray(rows)) return []
  return rows.flatMap((raw) => {
    const row = asRecord(raw)
    if (!row) return []
    return [{
      imageId: String(row.image_id ?? row.imageId ?? row.id ?? ''),
      reason: String(row.reason ?? row.message ?? ''),
    }]
  })
}

function normalizeExcluded(rows: unknown): NormalizedExcludedImage[] {
  if (!Array.isArray(rows)) return []
  return rows.flatMap((raw) => {
    const row = asRecord(raw)
    if (!row) return []
    return [{
      originalUrl: String(row.originalUrl || row.url || row.src || ''),
      reason: String(row.reason || row.message || ''),
    }]
  })
}

function formatUsage(usage: unknown): string {
  const record = asRecord(usage)
  if (!record) return '无'
  const entries = Object.entries(record).filter(([, value]) => value !== undefined && value !== null && value !== '')
  if (!entries.length) return '无'
  const preferred = ['total_tokens', 'prompt_tokens', 'completion_tokens', 'input_tokens', 'output_tokens']
  const parts: string[] = []
  for (const key of preferred) {
    if (record[key] === undefined || record[key] === null) continue
    parts.push(`${key} ${String(record[key])}`)
  }
  for (const [key, value] of entries) {
    if (preferred.includes(key)) continue
    const text = typeof value === 'object' && value !== null ? JSON.stringify(value) : String(value)
    parts.push(`${key}: ${text}`)
  }
  return parts.join(' / ')
}

function firstString(...values: unknown[]): string {
  for (const value of values) {
    if (typeof value === 'string' && value.trim()) return value
    if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  }
  return ''
}

function firstNumber(...values: unknown[]): number | null {
  for (const value of values) {
    if (value === null || value === undefined || value === '') continue
    const n = Number(value)
    if (Number.isFinite(n)) return n
  }
  return null
}

function collectValidationMessages(
  validation: Record<string, any>,
  selectionNotes: string[],
  blocker: string,
): string[] {
  const messages: string[] = []
  const push = (value: unknown) => {
    if (typeof value === 'string' && value.trim() && !messages.includes(value.trim())) messages.push(value.trim())
    else if (Array.isArray(value)) value.forEach(push)
    else if (value && typeof value === 'object') {
      const row = asRecord(value)
      const text = firstString(row?.message, row?.reason, row?.label, row?.code)
      if (text) push(text)
    }
  }
  push(validation.warnings)
  push(validation.issues)
  push(validation.reasons)
  push(selectionNotes)
  if (blocker) push(blocker)
  return messages
}

/** 将草稿详情归一化为模板直接可用的视图模型。 */
export function buildRichDraftView(detail: RichContentDraftDetail): RichDraftView {
  const payload = asRecord(detail.payload) ?? {}
  const preview = asRecord(detail.preview) ?? {}
  const validationRaw = asRecord(preview.validation) ?? asRecord(detail.validation) ?? asRecord(payload.validation) ?? {}
  const modelRaw = asRecord(preview.model) ?? asRecord(payload.model) ?? {}
  const selectionRaw = asRecord(preview.selection) ?? asRecord(payload.selection) ?? {}
  const document = detail.document ?? payload.document ?? preview.document ?? null
  const original = asRecord(payload.original) ?? {}
  const originalRich = asRecord(original.richContent) ?? {}
  const itemInfo = asRecord(payload.item) ?? asRecord((detail as Record<string, unknown>).item) ?? {}
  const templateRaw = asRecord(payload.template) ?? {}

  const deliveredImages = normalizeDelivered(preview.deliveredImages ?? payload.deliveredImages)
  const deliveredById = new Map(deliveredImages.map((img) => [img.imageId, img]))
  const deliveredByUrl = new Map(deliveredImages.filter((img) => img.originalUrl).map((img) => [img.originalUrl, img]))
  const parsedDocument = parseDocumentBlocks(document)
  const rawBlocks = Array.isArray(preview.blocks)
    ? preview.blocks
    : (Array.isArray(payload.blocks) ? payload.blocks : null)

  let blocks: NormalizedDraftBlock[]
  if (rawBlocks && rawBlocks.length) {
    blocks = rawBlocks.flatMap((raw: RichContentDraftBlock, index: number) => {
      const row = asRecord(raw)
      if (!row) return []
      const imageId = String(row.image_id ?? row.imageId ?? parsedDocument.blocks[index]?.imageUrl ?? '')
      const delivered = deliveredById.get(imageId) ?? deliveredByUrl.get(String(row.url || ''))
      const docBlock = parsedDocument.blocks[index]
      const imageUrl = String(row.url || delivered?.originalUrl || docBlock?.imageUrl || '')
      return [{
        index: index + 1,
        imageId: String(row.image_id ?? row.imageId ?? delivered?.imageId ?? `p${index + 1}`),
        imageUrl,
        mobileUrl: docBlock?.mobileUrl || imageUrl,
        title: richText(row.title),
        text: richText(row.text),
        reverse: typeof row.reverse === 'boolean' ? row.reverse : (docBlock?.reverse ?? index % 2 === 1),
        role: String(row.role || ''),
        factIds: Array.isArray(row.fact_ids) ? row.fact_ids.map(String) : [],
      }]
    })
  } else {
    blocks = parsedDocument.blocks.map((entry, index) => {
      const delivered = deliveredByUrl.get(entry.imageUrl)
      return {
        index: index + 1,
        imageId: delivered?.imageId ?? (entry.imageUrl ? `p${index + 1}` : ''),
        imageUrl: entry.imageUrl || delivered?.originalUrl || '',
        mobileUrl: entry.mobileUrl || entry.imageUrl || delivered?.originalUrl || '',
        title: entry.title,
        text: entry.text,
        reverse: entry.reverse ?? index % 2 === 1,
        role: '',
        factIds: [],
      }
    })
  }

  const omitted = normalizeOmitted(preview.omitted ?? payload.omitted)
  const excludedImages = normalizeExcluded(preview.excludedImages ?? payload.excludedImages)
  const selectionNotes = Array.isArray(selectionRaw.notes) ? selectionRaw.notes.map(String).filter(Boolean) : []
  const blocker = firstString(detail.confirmBlocker)
  const warnings = Array.isArray(validationRaw.warnings) ? validationRaw.warnings.map(String).filter(Boolean) : []
  const validationValid = validationRaw.valid === undefined ? true : Boolean(validationRaw.valid)
  const layout = firstString(validationRaw.layout, parsedDocument.layout) || 'chess'
  const modelProvider = firstString(modelRaw.provider, detail.provider, payload.provider, preview.provider)
  const modelName = firstString(modelRaw.model, detail.model, payload.model, preview.model)
  const degradeReason = firstString(modelRaw.degradeReason, detail.degradeReason, payload.degradeReason, preview.degradeReason)
  const actualImageCount = firstNumber(modelRaw.actualImageCount, detail.actualImageCount, deliveredImages.length) ?? deliveredImages.length
  const status = firstString(detail.status, payload.status) || 'pending_review'
  const version = firstNumber(detail.version, payload.version) ?? 0
  const contentHash = firstString(detail.contentHash, payload.contentHash)
  const requiresExplicitOverwrite = Boolean(
    detail.requiresExplicitOverwrite ?? payload.requiresExplicitOverwrite ?? false,
  )
  const originalRichExists = Boolean(originalRich.exists)
  const canConfirm = detail.canConfirm !== undefined ? Boolean(detail.canConfirm) : status === 'pending_review'
  const productTitle = firstString(
    original.title,
    itemInfo.title,
    (detail as Record<string, unknown>).title,
    itemInfo.sku,
    itemInfo.offerId,
    itemInfo.id ? `商品 #${String(itemInfo.id)}` : '',
  )
  return {
    id: firstNumber(detail.id, detail.draftId, payload.draftId) ?? 0,
    version,
    status,
    contentHash,
    sourceHash: firstString(detail.sourceHash, payload.sourceHash),
    item: {
      id: firstString(itemInfo.id, itemInfo.itemId, (detail as Record<string, unknown>).itemId),
      title: productTitle,
      sku: firstString(itemInfo.sku, itemInfo.skuId),
      offerId: firstString(itemInfo.ozonOfferId, itemInfo.offerId, itemInfo.offer_id),
      productId: firstString(itemInfo.ozonProductId, itemInfo.productId, itemInfo.product_id),
      storeId: firstString(itemInfo.storeId, itemInfo.store_id),
    },
    validation: {
      valid: validationValid,
      layout,
      schema: firstString(validationRaw.schema),
      blockCount: firstNumber(validationRaw.blockCount, blocks.length) ?? blocks.length,
      warnings,
      blocker,
      messages: collectValidationMessages(validationRaw, selectionNotes, blocker),
    },
    blocks,
    omitted,
    deliveredImages,
    excludedImages,
    model: {
      provider: modelProvider,
      model: modelName,
      protocol: firstString(modelRaw.protocol, detail.protocol),
      promptVersion: firstString(modelRaw.promptVersion, detail.promptVersion),
      actualImageCount,
      usageText: formatUsage(modelRaw.usage ?? detail.usage ?? payload.usage),
      usageRaw: modelRaw.usage ?? detail.usage ?? payload.usage ?? null,
      degradeReason,
      degraded: Boolean(degradeReason),
      fallbackCalls: firstNumber(modelRaw.fallbackCalls, 0) ?? 0,
    },
    selection: {
      targetCount: firstNumber(selectionRaw.targetCount),
      validCount: firstNumber(selectionRaw.validCount),
      manualReview: Boolean(selectionRaw.manualReview),
      notes: selectionNotes,
    },
    document,
    originalRich: {
      exists: originalRichExists,
      valid: Boolean(originalRich.valid),
      status: firstString(originalRich.status),
      reason: firstString(originalRich.reason),
      raw: originalRich.raw,
      digest: firstString(originalRich.digest),
    },
    requiresExplicitOverwrite,
    overwriteRequested: Boolean(payload.overwriteRequested),
    needsOverwrite: requiresExplicitOverwrite || originalRichExists,
    canConfirm,
    confirmed: Boolean(detail.confirmed),
    template: {
      id: firstString(templateRaw.id),
      name: firstString(templateRaw.name),
      version: firstString(templateRaw.version),
    },
    diff: asRecord(detail.diff) ?? asRecord(preview.diff) ?? asRecord(payload.diff),
    productTitle,
  }
}
