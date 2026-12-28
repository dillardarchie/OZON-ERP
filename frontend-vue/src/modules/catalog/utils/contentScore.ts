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
  field: 'title' | 'description' | 'hashtags' | 'attribute' | string
  label: string
  before: unknown
  after: unknown
  value: unknown
  source: 'dictionary' | 'rule' | 'ai' | 'cleanup' | 'source' | 'rules' | string
  reason: string
  evidence?: Array<{ source?: string; quote?: string }>
  safe: boolean
  attributeId?: number
}

export interface EnrichmentNote {
  scope?: string
  reason: string
}

export interface EnrichmentJobItem {
  productId: string
  status: 'pending' | 'running' | 'success' | 'failed' | 'skipped' | string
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
}

export interface EnrichmentJob {
  id: string
  status: 'pending' | 'running' | 'completed' | string
  createdAt?: string
  finishedAt?: string | null
  options?: { allowRewriteTitle?: boolean; allowRewriteDescription?: boolean; allowAi?: boolean }
  items: EnrichmentJobItem[]
  summary: { total: number; pending: number; running: number; success: number; failed: number; skipped: number }
  persistence?: string
  note?: string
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

export function displaySuggestionValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return '（空）'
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
    return String(row.value ?? row.dictionary_value_id ?? JSON.stringify(value))
  }
  return String(value)
}
