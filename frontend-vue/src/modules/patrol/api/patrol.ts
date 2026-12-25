/**
 * 巡查跟卖 API 封装。
 * 契约前缀 /api/patrol，JSON camelCase；写操作 body 必带 confirm:true。
 * 支持 blob 下载、multipart 上传、AbortSignal 取消与超时。
 */
import { http } from '@/shared/api/http'
import type {
  ExchangeRate,
  KickConfig,
  KickExecuteResponse,
  KickListResponse,
  KickProgress,
  KickRecordsResponse,
  KickRefreshCountsResponse,
  KickUploadPsdResponse,
  LoadProductsResponse,
  MonitorTasksResponse,
  OperationLogsResponse,
  PatrolId,
  PatrolOffersResponse,
  PatrolProductDetailResponse,
  PatrolProductsQuery,
  PatrolProductsResponse,
  PatrolRun,
  PatrolRunCreateResponse,
  PriceInfoResponse,
  ShopOption,
} from '../types'
import { extractErrorText, filenameFromDisposition } from '../utils'

const BASE = '/api/patrol'

type QueryParams = Record<string, string | number | boolean | null | undefined>

/** 前端排序字段（patrol_min / patrol_max）→ 后端契约字段（patrolMin / patrolMax） */
const SORT_BY_MAP: Record<string, string> = {
  patrol_min: 'patrolMin',
  patrol_max: 'patrolMax',
}

function normalizeProductQuery(params: PatrolProductsQuery): QueryParams {
  const out: QueryParams = { ...(params as QueryParams) }
  if (out.sortBy) {
    const mapped = SORT_BY_MAP[String(out.sortBy)]
    if (mapped) out.sortBy = mapped
  }
  return out
}

/** 去掉空字符串 / null / undefined 的查询参数 */
export function compactParams(params: QueryParams): Record<string, string | number | boolean> {
  const out: Record<string, string | number | boolean> = {}
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined) continue
    if (typeof value === 'string' && value.trim() === '') continue
    out[key] = typeof value === 'string' ? value : value
  }
  return out
}

function genericBlobError(err: unknown): never {
  const text = extractErrorText(err, '')
  if (!text || /status code \d+/i.test(text) || /request failed/i.test(text)) {
    throw new Error('导出失败，请稍后重试')
  }
  throw new Error(text)
}

/* ----------------------------- 基础数据 ----------------------------- */

export async function getShops(signal?: AbortSignal): Promise<ShopOption[]> {
  const { data } = await http.get(`${BASE}/shops`, { signal })
  if (Array.isArray(data)) return data
  return Array.isArray(data?.items) ? data.items : []
}

export async function getExchangeRate(signal?: AbortSignal): Promise<ExchangeRate> {
  const { data } = await http.get(`${BASE}/exchange-rate`, { signal })
  return {
    rubPerCny: data?.rubPerCny ?? data?.rub_per_cny ?? null,
    cnyPerRub: data?.cnyPerRub ?? data?.cny_per_rub ?? null,
  }
}

/* ----------------------------- 商品列表 ----------------------------- */

export async function getProducts(
  params: PatrolProductsQuery,
  signal?: AbortSignal,
): Promise<PatrolProductsResponse> {
  const { data } = await http.get(`${BASE}/products`, {
    params: compactParams(normalizeProductQuery(params)),
    signal,
  })
  return {
    items: Array.isArray(data?.items) ? data.items : [],
    total: Number(data?.total ?? 0),
    page: data?.page,
    pageSize: data?.pageSize,
  }
}

export async function getProductCounts(shopId?: PatrolId | null, signal?: AbortSignal): Promise<Record<string, number>> {
  const { data } = await http.get(`${BASE}/products/counts`, {
    params: compactParams({ shopId: shopId ?? undefined }),
    signal,
  })
  const counts = data?.counts ?? data ?? {}
  const out: Record<string, number> = {}
  if (counts && typeof counts === 'object') {
    for (const [key, value] of Object.entries(counts)) {
      const n = Number(value)
      if (Number.isFinite(n)) out[key] = n
    }
  }
  return out
}

export async function getProductDetail(id: PatrolId, signal?: AbortSignal): Promise<PatrolProductDetailResponse> {
  const { data } = await http.get(`${BASE}/products/${encodeURIComponent(String(id))}`, { signal })
  return data ?? {}
}

export async function getProductOffers(id: PatrolId, signal?: AbortSignal): Promise<PatrolOffersResponse> {
  const { data } = await http.get(`${BASE}/products/${encodeURIComponent(String(id))}/offers`, { signal })
  return {
    items: Array.isArray(data?.items) ? data.items : [],
    total: Number(data?.total ?? (Array.isArray(data?.items) ? data.items.length : 0)),
  }
}

/* ----------------------------- 巡查任务 ----------------------------- */

export async function createPatrolRun(
  body: { productIds: PatrolId[]; scope: 'selected'; driver: 'browser_tab' },
  signal?: AbortSignal,
): Promise<PatrolRunCreateResponse> {
  const { data } = await http.post(`${BASE}/runs`, body, { signal, timeout: 30_000 })
  return { runId: data?.runId ?? data?.run_id ?? data?.id, jobId: data?.jobId ?? data?.job_id ?? null }
}

export async function getPatrolRun(runId: PatrolId, signal?: AbortSignal): Promise<PatrolRun> {
  const { data } = await http.get(`${BASE}/runs/${encodeURIComponent(String(runId))}`, {
    signal,
    timeout: 15_000,
  })
  return data
}

export async function cancelPatrolRun(runId: PatrolId): Promise<void> {
  await http.post(`${BASE}/runs/${encodeURIComponent(String(runId))}/cancel`, {}, { timeout: 15_000 })
}

/* ----------------------------- 商品写操作 ----------------------------- */

export async function updateCareStatus(id: PatrolId, careStatus: '0' | '1'): Promise<void> {
  await http.put(`${BASE}/products/${encodeURIComponent(String(id))}/care-status`, { careStatus })
}

export async function batchCareStatus(ids: PatrolId[], careStatus: '0' | '1'): Promise<{ updated?: number }> {
  const { data } = await http.post(`${BASE}/products/batch-care-status`, { ids, careStatus })
  return data ?? {}
}

export async function dispenseProduct(id: PatrolId): Promise<void> {
  await http.post(`${BASE}/products/${encodeURIComponent(String(id))}/dispense`, { confirm: true })
}

export async function getPriceInfo(shopId: PatrolId, offerId: string): Promise<PriceInfoResponse> {
  const { data } = await http.post(
    `${BASE}/products/price-info`,
    { shopId, offerId },
    { timeout: 30_000 },
  )
  return data ?? {}
}

export async function updateProductPrice(
  id: PatrolId,
  body: {
    price: string | number
    oldPrice: string | number
    minPrice: string | number
    currencyCode: string
    confirm: true
  },
): Promise<void> {
  await http.post(`${BASE}/products/${encodeURIComponent(String(id))}/price`, body)
}

export interface ExportResult {
  blob: Blob
  filename: string
}

export async function exportProducts(
  body: { scope: 'selected'; ids: PatrolId[] } | { scope: 'all'; query?: PatrolProductsQuery },
): Promise<ExportResult> {
  const payload =
    body.scope === 'all' && body.query ? { ...body, query: normalizeProductQuery(body.query) } : body
  try {
    const res = await http.post(`${BASE}/products/export`, payload, {
      responseType: 'blob',
      timeout: 300_000,
    })
    const fallback = `CoSelling_${Date.now()}.csv`
    const disposition =
      res.headers?.['content-disposition'] ?? res.headers?.['Content-Disposition'] ?? ''
    return {
      blob: res.data as Blob,
      filename: filenameFromDisposition(disposition, fallback),
    }
  } catch (err) {
    genericBlobError(err)
  }
}

export async function loadProducts(body: {
  shopIds: PatrolId[]
  filter: string
}): Promise<LoadProductsResponse> {
  const { data } = await http.post(`${BASE}/products/load`, body, { timeout: 30_000 })
  return { jobId: data?.jobId ?? data?.job_id ?? '' }
}

export async function getLoadJob(jobId: string | number, signal?: AbortSignal): Promise<Record<string, unknown>> {
  const { data } = await http.get(`${BASE}/load/${encodeURIComponent(String(jobId))}`, { signal })
  return data ?? {}
}

/* ----------------------------- 踢跟卖 ----------------------------- */

export async function getKickList(params: {
  page?: number
  pageSize?: number
  shopId?: PatrolId | null
}): Promise<KickListResponse> {
  const { data } = await http.get(`${BASE}/kick/list`, { params: compactParams(params as QueryParams) })
  return {
    items: Array.isArray(data?.items) ? data.items : [],
    total: Number(data?.total ?? 0),
    page: data?.page,
    pageSize: data?.pageSize,
  }
}

export async function addKickBatch(productIds: PatrolId[]): Promise<{
  added: number
  duplicates: number
  skipped: number
}> {
  const { data } = await http.post(`${BASE}/kick/batch-add`, { productIds })
  return {
    added: Number(data?.added ?? 0),
    duplicates: Number(data?.duplicates ?? 0),
    skipped: Number(data?.skipped ?? 0),
  }
}

export async function deleteKick(id: PatrolId): Promise<void> {
  await http.delete(`${BASE}/kick/${encodeURIComponent(String(id))}`)
}

export async function batchDeleteKick(ids: PatrolId[]): Promise<void> {
  await http.post(`${BASE}/kick/batch-delete`, { ids, confirm: true })
}

export async function refreshKickCounts(ids: PatrolId[]): Promise<KickRefreshCountsResponse> {
  const { data } = await http.post(`${BASE}/kick/refresh-counts`, { ids }, { timeout: 60_000 })
  return data ?? {}
}

export async function uploadKickPsd(formData: FormData): Promise<KickUploadPsdResponse> {
  const { data } = await http.post(`${BASE}/kick/upload-psd`, formData, { timeout: 300_000 })
  return data ?? {}
}

export async function getKickConfig(): Promise<Partial<KickConfig> | null> {
  const { data } = await http.get(`${BASE}/kick/config`)
  return data?.config ?? data ?? null
}

export async function saveKickConfig(config: KickConfig): Promise<void> {
  await http.put(`${BASE}/kick/config`, { config, confirm: true })
}

export async function executeKick(body: {
  ids: PatrolId[]
  config: KickConfig
  confirm: true
}): Promise<KickExecuteResponse> {
  const { data } = await http.post(`${BASE}/kick/execute`, body, { timeout: 30_000 })
  return data ?? {}
}

export async function getKickProgress(since: number, signal?: AbortSignal): Promise<KickProgress> {
  const { data } = await http.get(`${BASE}/kick/execute/progress`, {
    params: { since },
    signal,
    timeout: 15_000,
  })
  return data ?? { status: 'NONE' }
}

export async function getKickRecords(params: {
  page?: number
  pageSize?: number
  shopId?: PatrolId | null
  mySku?: string | null
  competitorSku?: string | null
}): Promise<KickRecordsResponse> {
  const { data } = await http.get(`${BASE}/kick/records`, {
    params: compactParams(params as QueryParams),
  })
  return {
    items: Array.isArray(data?.items) ? data.items : [],
    total: Number(data?.total ?? 0),
    page: data?.page,
    pageSize: data?.pageSize,
  }
}

export async function getOperationLogs(params: {
  page?: number
  pageSize?: number
  action?: string | null
}): Promise<OperationLogsResponse> {
  const { data } = await http.get(`${BASE}/operation-logs`, {
    params: compactParams(params as QueryParams),
  })
  return {
    items: Array.isArray(data?.items) ? data.items : [],
    total: Number(data?.total ?? 0),
  }
}

/* ----------------------------- 任务监控 ----------------------------- */

export async function getMonitorTasks(params: {
  pageNum: number
  pageSize: number
  taskTypes: string
  status?: number | null
}): Promise<MonitorTasksResponse> {
  const { data } = await http.get(`${BASE}/monitor/tasks`, {
    params: compactParams({
      pageNum: params.pageNum,
      pageSize: params.pageSize,
      taskTypes: params.taskTypes,
      status: params.status ?? undefined,
    }),
  })
  const counts = data?.counts ?? {}
  return {
    rows: Array.isArray(data?.rows) ? data.rows : [],
    total: Number(data?.total ?? 0),
    counts: {
      all: Number(counts.all ?? 0),
      running: Number(counts.running ?? 0),
      done: Number(counts.done ?? 0),
      failed: Number(counts.failed ?? 0),
    },
  }
}

export async function getMonitorRunningCount(taskTypes: string): Promise<number> {
  const { data } = await http.get(`${BASE}/monitor/running/count`, {
    params: { taskTypes },
    timeout: 15_000,
  })
  const n = Number(data?.count ?? data?.running ?? 0)
  return Number.isFinite(n) ? n : 0
}

export async function deleteMonitorTask(id: PatrolId): Promise<void> {
  await http.delete(`${BASE}/monitor/tasks/${encodeURIComponent(String(id))}`)
}
