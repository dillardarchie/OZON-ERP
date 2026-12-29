/**
 * 采集箱未上架内容评分与 AI 丰富信息的前端类型 / 展示纯函数。
 * 评分颜色档位（采集箱专用，与线上商品页的 50 分蓝档不同）：
 * <40 红 / 40–79.9 橙 / ≥80 绿。
 */
export interface CollectScoreGap {
  id: string
  module: 'media' | 'text' | 'other_attributes' | string
  code?: string
  label: string
  current?: number | null
  target?: number | null
  nextTarget?: number | null
  missing?: number
  deltaPoints?: number
  action?: string
  auto?: boolean
  blocked?: string
  attributes?: string[]
}

export interface RichContentPreviewBlock {
  image_id?: string
  url?: string
  title?: string
  text?: string
  fact_ids?: string[]
}

export interface RichContentPreviewOmitted {
  image_id?: string
  reason?: string
}

export interface RichContentPreview {
  blocks: RichContentPreviewBlock[]
  omitted?: RichContentPreviewOmitted[]
  layout?: string
  imageCount?: number
  warnings?: string[]
  documentDigest?: string
}

export interface RichContentMeta {
  version?: number | string
  blockCount?: number
  imageCount?: number
  layout?: string
  model?: {
    provider?: string
    model?: string
    protocol?: string
    promptVersion?: string
    actualImageCount?: number
    degradeReason?: string
    fallbackCalls?: number
    [key: string]: unknown
  }
  degradeReason?: string
}

export interface CollectScoreGroup {
  key: 'media' | 'text' | 'other_attributes' | string
  name: string
  points: number
  maxPoints: number
  percent: number
}

export interface CollectAttributeName {
  id: number
  name: string
  required?: boolean
  dictionary?: boolean
}

export interface CollectScoreAttributes {
  filled: number
  total: number
  ratio: number
  missingRequired: CollectAttributeName[]
  missingScored: CollectAttributeName[]
  estimated?: boolean
}

export interface CollectScoreCard {
  productId: string
  previewVersion: string
  score: number
  grade?: { level?: string; label?: string; color?: string } | null
  groups: CollectScoreGroup[]
  state?: Record<string, number | boolean>
  media?: {
    imageCount: number
    hasVideo: boolean
    imageTarget: number
    missingImages: number
    videoMissing: boolean
    limited: boolean
    generationAvailable?: boolean
    note?: string
  }
  text?: { descriptionLength: number; descriptionSource?: string; hasRichContent: boolean; tier: string }
  attributes?: CollectScoreAttributes
  schemaStatus?: string
  schemaNote?: string
  schemaAttributeCount?: number
  gaps: CollectScoreGap[]
  blockers?: string[]
  mediaLimited?: boolean
  attributeStatus?: string | null
  attributeStatusLabel?: string
  attributeStatusReasons?: string[]
  officialScoring?: boolean
  note?: string
  error?: string
}

export interface EnrichmentSuggestion {
  key: string
  field: 'title' | 'description' | 'hashtags' | 'attribute' | 'richContent' | string
  label: string
  before: unknown
  after: unknown
  value: unknown
  source: 'dictionary' | 'rule' | 'ai' | 'cleanup' | 'source' | 'rules' | string
  reason: string
  evidence?: Array<{ source?: string; quote?: string }>
  safe: boolean
  attributeId?: number
  preview?: RichContentPreview | null
  richMeta?: RichContentMeta | null
}

export interface EnrichmentNote {
  scope?: string
  reason: string
}

export interface EnrichmentJobItem {
  productId: string
  status: 'pending' | 'running' | 'success' | 'failed' | 'skipped' | 'interrupted' | string
  reason?: string
  error?: string
  errorCode?: string
  title?: string
  suggestions: EnrichmentSuggestion[]
  notes?: EnrichmentNote[]
  baseHash?: string
  scoreBefore?: number | null
  scoreAfterEstimate?: number | null
  estimatedGain?: number
  schemaStatus?: string
  schemaNote?: string
  actions?: string[]
  itemOptions?: Record<string, boolean> | null
}

export interface EnrichmentJob {
  id: string
  status: 'pending' | 'running' | 'completed' | 'interrupted' | string
  mode?: 'manual' | 'score_optimize' | string
  createdAt?: string
  finishedAt?: string | null
  options?: {
    allowRewriteTitle?: boolean
    allowRewriteDescription?: boolean
    allowRichContent?: boolean
    allowAi?: boolean
    optimizeTitle?: boolean
    optimizeDescription?: boolean
    optimizeHashtags?: boolean
    optimizeAttributes?: boolean
  }
  items: EnrichmentJobItem[]
  summary: {
    total: number
    pending: number
    running: number
    success: number
    failed: number
    skipped: number
    interrupted?: number
  }
  persistence?: string
  note?: string
  expectedGain?: number
}

export interface ScoreOptimizeActionDetail {
  kind: string
  option?: string
  gapId?: string
  module?: string
  action?: string
  label?: string
  deltaPoints?: number
}

export interface ScoreOptimizeBlockedGap {
  id: string
  module?: string
  code?: string
  action?: string
  label?: string
  deltaPoints?: number
  auto?: boolean
  reason?: string
}

export interface ScoreOptimizePlanItem {
  productId: string
  title?: string
  scoreBefore: number
  plannedGain: number
  scoreAfterEstimate: number
  estimatedGain?: number
  actions: string[]
  actionDetails?: ScoreOptimizeActionDetail[]
  blocked?: ScoreOptimizeBlockedGap[]
  blockers?: string[]
  skipped: boolean
  reason?: string
  itemOptions?: Record<string, boolean> | null
  grade?: { level?: string; label?: string; color?: string } | null
}

export interface ScoreOptimizePlan {
  dryRun: boolean
  started: boolean
  jobId?: string | null
  job?: EnrichmentJob | null
  reason?: string
  total: number
  runnable: number
  skippedCount?: number
  blockedCount?: number
  expectedGain: number
  officialScoring?: boolean
  note?: string
  modules?: string[]
  items: ScoreOptimizePlanItem[]
  missingIds?: string[]
  previewVersion?: string
  recheck?: { endpoint: string; productIds: string[] } | null
}

export interface EnrichmentApplyResult {
  productId: string
  ok: boolean
  status?: string
  code?: string
  error?: string
  httpStatus?: number
  appliedKeys?: string[]
  scoreBefore?: number
  scoreAfter?: number
  currentBaseHash?: string
}

export function collectScoreColor(score: number | null | undefined): string {
  const n = Number(score)
  if (!Number.isFinite(n)) return '#a3aebd'
  if (n >= 80) return '#16803c'
  if (n >= 40) return '#d98200'
  return '#c73535'
}

export function collectScoreTone(score: number | null | undefined): 'high' | 'mid' | 'low' | 'unknown' {
  const n = Number(score)
  if (!Number.isFinite(n)) return 'unknown'
  if (n >= 80) return 'high'
  if (n >= 40) return 'mid'
  return 'low'
}

export function formatCollectScore(score: number | null | undefined): string {
  if (score === null || score === undefined) return '—'
  const n = Number(score)
  if (!Number.isFinite(n)) return '—'
  return Number.isInteger(n) ? String(n) : n.toFixed(1)
}

export function scoreOptimizeActionLabel(kind: string): string {
  return ({
    extend_description: '优化描述（extend_description）',
    add_rich_content: '生成富内容（add_rich_content）',
    fill_attributes: '补全属性（fill_attributes）',
  } as Record<string, string>)[kind] || kind
}

export function enrichmentSourceLabel(source: string): string {
  return ({
    dictionary: '本地字典',
    rule: '规则匹配',
    rules: '规则清理',
    ai: 'AI 生成',
    cleanup: '重复清理',
    source: '原文特征',
  } as Record<string, string>)[source] || source
}

export function richLayoutLabel(layout: string | null | undefined): string {
  return ({
    chess: '棋盘图文（chess）',
    roll: '滚动图文（roll）',
    text: '纯文本（text）',
  } as Record<string, string>)[String(layout || '').toLowerCase()] || String(layout || 'text')
}

/**
 * 把 Ozon V03 富内容文档压缩成人类可读摘要，避免在审核卡片里展示裸 JSON。
 * 识别不了时返回空串，由调用方回退。
 */
export function summarizeRichContentValue(value: unknown): string {
  let doc: unknown = value
  if (typeof value === 'string') {
    const trimmed = value.trim()
    if (!trimmed.startsWith('{')) return ''
    try {
      doc = JSON.parse(trimmed)
    } catch {
      return ''
    }
  }
  if (!doc || typeof doc !== 'object' || Array.isArray(doc)) return ''
  const row = doc as Record<string, unknown>
  if (row.version === undefined || !Array.isArray(row.content)) return ''
  let blocks = 0
  let images = 0
  for (const widget of row.content) {
    if (!widget || typeof widget !== 'object') continue
    const item = widget as Record<string, unknown>
    const name = String(item.widgetName || item.widget || '')
    if (name === 'raShowcase') {
      const list = Array.isArray(item.blocks) ? item.blocks : []
      blocks += list.length
      const type = String(item.type || '').toLowerCase()
      if (type === 'chess') {
        images += list.length
      } else {
        images += list.filter(block => {
          const img = block && typeof block === 'object' ? (block as Record<string, unknown>).img : null
          return Boolean(img && typeof img === 'object' && (img as Record<string, unknown>).src)
        }).length
      }
    } else if (name === 'raTextBlock') {
      blocks += 1
    } else if (name === 'raImageList') {
      const list = Array.isArray(item.images) ? item.images : []
      blocks += list.length
      images += list.length
    }
  }
  if (!blocks) blocks = row.content.length
  if (images > 0) return `V03 富内容：${blocks} 块 / ${images} 张原图`
  return `V03 富内容：${blocks} 块纯文本`
}

export function displaySuggestionValue(value: unknown, field?: string): string {
  if (value === null || value === undefined || value === '') return '（空）'
  const richSummary = summarizeRichContentValue(value)
  if (richSummary && (field === 'richContent' || field === undefined)) return richSummary
  if (Array.isArray(value)) {
    const parts = value.map((item) => {
      if (typeof item === 'string' || typeof item === 'number') return String(item)
      if (item && typeof item === 'object') {
        const row = item as Record<string, unknown>
        return String(row.value ?? row.dictionary_value_id ?? '')
      }
      return ''
    }).filter(Boolean)
    return parts.length ? parts.join('、') : '（空）'
  }
  if (typeof value === 'object') {
    const row = value as Record<string, unknown>
    if (row.value !== undefined) return String(row.value)
    if (row.dictionary_value_id !== undefined) return String(row.dictionary_value_id)
    return richSummary || JSON.stringify(value)
  }
  return String(value)
}
