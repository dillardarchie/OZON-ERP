/**
 * 内容评分 API 薄封装。
 *
 * 所有请求复用 `@/shared/api/http`（统一 baseURL / 超时 / 错误消息提取），
 * 不新建 axios 实例。
 *
 * 契约：POST /api/content-optimizer/score、GET /api/content-optimizer/score/{id}、
 *       POST /api/content-optimizer/plan、POST /api/content-optimizer/recheck。
 * 执行阶段没有独立端点，复用既有 POST /api/content-optimizer/batch（持久化后台编排）
 * 与 GET /api/content-optimizer/batch/progress/{groupId}，见 actionTypesToFlags()。
 */
import { http } from '@/shared/api/http'

import type {
  BatchItemAction,
  BatchOptimizeFlags,
  BatchProgress,
  GapActionType,
  ListingOptimizationStatus,
  RecheckResponse,
  ScoreItem,
  ScoreModuleKey,
  ScorePlanResponse,
  ScoreResponse,
  ScoreSyncStatusResponse,
} from '../types'

/** 后端单次评分/计划/复评上限（scoring/router.py MAX_SCORING_ITEMS=500）。 */
export const SCORE_REQUEST_CHUNK_SIZE = 500
/** 前端批量建组块大小（≤200/组，与既有批次编排一致）。 */
export const BATCH_GROUP_CHUNK_SIZE = 200

export interface ScoreRequest {
  ids?: number[]
  skus?: string[]
  /** true 时忽略缓存、重新计算。 */
  refresh?: boolean
}

export interface PlanRequest {
  ids: number[]
  modules?: ScoreModuleKey[]
  maxActions?: number
}

export interface PreflightCheck {
  key: string
  label: string
  ok: boolean
  required?: boolean
  message?: string
  detail?: string
}

/** 批量评分（零 AI 成本）。 */
export async function fetchScores(payload: ScoreRequest = {}): Promise<ScoreResponse> {
  const { data } = await http.post<ScoreResponse>('/api/content-optimizer/score', payload)
  return data
}

/** 单商品评分。 */
export async function fetchScore(id: number, refresh = false): Promise<ScoreItem> {
  const { data } = await http.get<ScoreItem>(`/api/content-optimizer/score/${id}`, { params: { refresh } })
  return data
}

/** 生成提拉计划（按边际收益排序的动作清单）。 */
export async function fetchPlan(payload: PlanRequest): Promise<ScorePlanResponse> {
  const { data } = await http.post<ScorePlanResponse>('/api/content-optimizer/plan', payload)
  return data
}

function chunkList<T>(list: T[], size: number): T[][] {
  const out: T[][] = []
  for (let i = 0; i < list.length; i += size) out.push(list.slice(i, i + size))
  return out
}

/**
 * 执行后复评：返回 before / after / delta。
 * 后端单次最多 500 条，这里自动分块；任一块失败不吞掉其余结果，错误按块写入 errors 供界面逐条展示。
 */
export async function recheckScores(ids: number[]): Promise<RecheckResponse> {
  const unique = [...new Set(ids.filter((id) => Number.isFinite(id) && id > 0))]
  if (!unique.length) return { items: [], errors: [] }
  const chunks = chunkList(unique, SCORE_REQUEST_CHUNK_SIZE)
  const items: RecheckResponse['items'] = []
  const errors: string[] = []
  for (let index = 0; index < chunks.length; index += 1) {
    const chunk = chunks[index]
    try {
      const { data } = await http.post<RecheckResponse>('/api/content-optimizer/recheck', { ids: chunk })
      items.push(...(data.items ?? []))
      if (Array.isArray(data.errors)) {
        for (const err of data.errors) {
          const message = typeof err === 'string' ? err : JSON.stringify(err)
          errors.push(chunks.length > 1 ? `第 ${index + 1}/${chunks.length} 批：${message}` : message)
        }
      }
    } catch (error) {
      const message = (error as Error).message || '复评请求失败'
      errors.push(chunks.length > 1 ? `第 ${index + 1}/${chunks.length} 批复评失败：${message}` : message)
    }
  }
  return { items, errors }
}

/**
 * 动作类型 → 既有批量优化的勾选项。
 * 计划里的 Action 没有独立执行端点，只能映射到 batch 的 flags 上：
 *   - sync_rating 不发批处理，只触发 recheck（见 ScorePlanDrawer 的 execute()）。
 */
export const ACTION_TO_FLAGS: Record<GapActionType, BatchOptimizeFlags> = {
  add_images: { optimizeImages: true, completeImageSet: true },
  add_video: { generateVideo: true },
  extend_description: { optimizeDescription: true },
  add_rich_content: { optimizeRichContent: true },
  fill_attributes: { optimizeAttributes: true },
  rewrite_title: { optimizeTitle: true },
  sync_rating: {},
}

/** 合并多个动作类型为一份 flags（同键取 true）。 */
export function actionTypesToFlags(types: GapActionType[]): BatchOptimizeFlags {
  const merged: BatchOptimizeFlags = {}
  for (const type of types) {
    const flags = ACTION_TO_FLAGS[type] ?? {}
    for (const [key, value] of Object.entries(flags)) {
      if (value === true) (merged as Record<string, boolean | number>)[key] = value
    }
  }
  return merged
}

export interface BatchStartResponse {
  groupId: string
  total: number
  /** 后端实际解析到的商品 ID（含仅同步评分件）。 */
  resolvedIds?: number[]
  /** 本次请求中仅需复评、未进入写入批次的商品 ID。 */
  syncOnlyIds?: number[]
}

export interface PreflightResponse {
  ready: boolean
  checks: PreflightCheck[]
  /** 后端实际解析到的商品 ID；调用方须与冻结快照集合完全一致。 */
  resolvedIds?: number[]
  /** 逐件动作中没有任何内容动作、只需复评的商品 ID。 */
  syncOnlyIds?: number[]
  /** 显式 ids/items 中未解析到的 ID（filter 不做全命中校验）。 */
  missingIds?: number[]
  /** 显式 skus 中未解析到的 SKU。 */
  missingSkus?: string[]
  capabilities?: Record<string, unknown>
}

/** 统一批量载荷：三条路径（弹窗手勾 / 提拉计划 / 自动按缺口）共用同一形态。 */
export interface BatchPayload {
  ids: number[]
  flags: BatchOptimizeFlags
  /** 逐件动作（可选）：每项只带自己的动作 flags，绝不把多商品动作取并集。 */
  items?: BatchItemAction[]
}

/** 启动前检查（不消耗 AI）。 */
export async function preflightBatch(payload: BatchPayload): Promise<PreflightResponse> {
  const { data } = await http.post<PreflightResponse>(
    '/api/content-optimizer/preflight',
    payload,
  )
  return data
}

/** 启动批量优化（后台编排，进度用 groupId 轮询）。 */
export async function startBatch(payload: BatchPayload): Promise<BatchStartResponse> {
  const { data } = await http.post<BatchStartResponse>('/api/content-optimizer/batch', payload)
  return data
}

export async function fetchBatchProgress(groupId: string) {
  const { data } = await http.get<BatchProgress>(`/api/content-optimizer/batch/progress/${groupId}`)
  return data
}

export async function cancelBatch(groupId: string) {
  await http.post(`/api/content-optimizer/batch/cancel/${groupId}`)
}

export interface HistoryRefreshResult {
  id?: number
  optimizationStatus?: ListingOptimizationStatus | null
  contentScore?: number | null
  [key: string]: unknown
}

/** 刷新单条优化历史的 Ozon 回读结果（不重提，只回读）。路径 A 历史行为，收敛到 api 层（v2 M5）。 */
export async function refreshHistoryOzonResult(historyId: number): Promise<HistoryRefreshResult> {
  const { data } = await http.post<HistoryRefreshResult>(`/api/content-optimizer/history/${historyId}/refresh`)
  return data ?? {}
}

/** 轻量轮询：按当前页商品 ID 读取最新 optimizationStatus / 官方 contentScore，不触发 Ozon 查询。 */
export async function fetchScoreSyncStatus(ids: number[], recordIds: number[] = []): Promise<ScoreSyncStatusResponse> {
  const params: Record<string, string> = { ids: ids.join(',') }
  if (recordIds.length) params.recordIds = recordIds.join(',')
  const { data } = await http.get<ScoreSyncStatusResponse>('/api/content-optimizer/score-sync/status', { params })
  return data ?? { items: [] }
}

/** 既有接口：全量同步 Ozon 内容评分（未评级商品走这里或 recheck）。 */
export async function syncContentScores() {
  const { data } = await http.post<{ updated: number; unrated: number; failed: number }>(
    '/api/online-products/sync-content-scores',
  )
  return data
}

/* ── 一键优化：AI 直接生成并提交，不需要人工勾选 ─────────────────── */

export interface AutoOptimizeItem {
  id: number
  sku: string
  offerId: string
  title: string
  before: number | null
  scoreSource: 'official' | 'unrated'
  plannedGain: number
  actions: string[]
  blocked: { code: string; reason: string }[]
  note?: string
}

export interface AutoOptimizeResponse {
  started: boolean
  total: number
  groupId?: string
  flags: BatchOptimizeFlags
  expectedGain: number
  items: AutoOptimizeItem[]
  reason?: string
  recheck?: { endpoint: string; ids: number[] }
  /** 后端完成就绪检查时回传（dryRun 预览放行真实提交的前提）。 */
  ready?: boolean
  checks?: PreflightCheck[]
  /** 真实执行前的逐件就绪检查结果（后端新契约；ready/checks 同时提升到顶层供 dryRun 预览读取）。 */
  readiness?: { ready?: boolean; checks?: PreflightCheck[] }
}

export interface AutoOptimizeRequest {
  ids?: number[]
  skus?: string[]
  modules?: ScoreModuleKey[]
  dryRun?: boolean
}

/**
 * 一键优化：后端按官方评分卡自动挑出可自动执行的缺口，映射成既有批量流水线的
 * flags 并直接启动，AI 生成后写入 Ozon。`dryRun=true` 只预览不落库。
 */
export async function autoOptimize(payload: AutoOptimizeRequest) {
  const { data } = await http.post<AutoOptimizeResponse>(
    '/api/content-optimizer/auto-optimize',
    payload,
  )
  return data
}

/* ── 资料自动填写：卖家给资料，系统按类目字典校验后直接写入 ───────── */

export interface MaterialAttributeInput {
  name: string
  values: string[]
}

/** 资料包：文案与「属性名: 值」事实。description/notes 里逐行写 "属性名: 值" 即可。 */
export interface MaterialsPayload {
  title?: string
  description?: string
  notes?: string
  attributes?: MaterialAttributeInput[]
}

export interface AutofillFieldReport {
  id: number
  name: string
  recommended?: boolean
  required?: boolean
  status: string
  reason?: string
  values?: { value: string; dictionary_value_id?: number }[]
  source?: string
  evidence?: string
}

export interface AutofillReport {
  status: string
  message?: string
  readyCount?: number
  readyRecommendedCount?: number
  fields?: AutofillFieldReport[]
  [key: string]: unknown
}

export interface AutofillPreview {
  sku: string
  offerId: string
  readyCount: number
  report: AutofillReport
  fields: { id: number; complex_id: number; values: { value: string }[]; kind: string }[]
  problems: string[]
  sourceLines: number
}

export interface AutofillApplyResult {
  recordId: number
  status: string
  submitted?: number
  attributes?: { status?: string; message?: string }
  report?: AutofillReport
  problems?: string[]
  error?: string
}

export async function previewAutofill(payload: { id: number; materials: MaterialsPayload }) {
  const { data } = await http.post<AutofillPreview>(
    '/api/content-optimizer/autofill/preview',
    payload,
  )
  return data
}

/** dryRun=true 只落一条预览记录，不写 Ozon。 */
export async function applyAutofill(payload: {
  id: number
  materials: MaterialsPayload
  dryRun?: boolean
}) {
  const { data } = await http.post<AutofillApplyResult>(
    '/api/content-optimizer/autofill/apply',
    payload,
  )
  return data
}

export async function applyAutofillBatch(payload: {
  items: { id: number; materials: MaterialsPayload; dryRun?: boolean }[]
}) {
  const { data } = await http.post<{ items: AutofillApplyResult[] }>(
    '/api/content-optimizer/autofill/batch',
    payload,
  )
  return data
}
