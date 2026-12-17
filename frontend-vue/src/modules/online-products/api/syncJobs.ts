/**
 * 在线商品后台同步任务 API（DB 持久化任务 + 按钮内进度轮询）。
 *
 * 契约：
 * - POST /api/online-products/sync-jobs { kind: 'products'|'ratings', storeId?, ids? } -> 202 Job
 *   ids 为本地 online_products.id 列表：有值时只同步所选商品；未传时全量/单店全量。
 * - GET  /api/online-products/sync-jobs/{jobId} -> Job
 * - GET  /api/online-products/sync-jobs/latest?kind=... -> Job | null
 * - POST /api/online-products/sync-jobs/{jobId}/cancel -> Job
 */
import { http } from '@/shared/api/http'

export type SyncJobKind = 'products' | 'ratings'
export type SyncJobStatus =
  | 'queued'
  | 'running'
  | 'succeeded'
  | 'partial'
  | 'failed'
  | 'interrupted'
  | 'cancelled'

export interface SyncJob {
  jobId: string
  kind: SyncJobKind
  storeId: number | null
  status: SyncJobStatus
  total: number
  processed: number
  percent: number
  inserted: number
  updated: number
  unrated: number
  failed: number
  orphanDeleted: number
  cancelRequested?: boolean
  error: string
  result?: {
    request?: { ids?: number[] }
    stores?: Record<string, unknown>[]
    skippedStores?: { storeId?: number; alias?: string; reason?: string }[]
    storeErrors?: { storeId?: unknown; store?: string; reason?: string; count?: number }[]
    subErrors?: Record<string, number>
    errors?: string[]
    errorCount?: number
    retries?: number
    unratedBreakdown?: { noSku?: number; notReturned?: number }
    ratingsCheckpoint?: Record<string, unknown>
    ratingsSelection?: { storeId?: number | null; ids?: number[] | null; resumeFromJobId?: string | null }
    resumedFromJobId?: string | null
  }
  createdAt: string
  startedAt: string
  finishedAt: string
  updatedAt: string
  heartbeatAt?: string
  resumable?: boolean
}

export const SYNC_JOB_POLL_MS = 1500
export const SYNC_JOB_ACTIVE_STATUSES: SyncJobStatus[] = ['queued', 'running']

export function isActiveSyncJob(job: SyncJob | null | undefined): boolean {
  return !!job && SYNC_JOB_ACTIVE_STATUSES.includes(job.status)
}

export function isTerminalSyncJob(job: SyncJob | null | undefined): boolean {
  if (!job) return false
  return !isActiveSyncJob(job)
}

export async function createSyncJob(
  kind: SyncJobKind,
  storeId?: string | number | null,
  ids?: number[] | null,
): Promise<SyncJob> {
  const payload: { kind: SyncJobKind; storeId?: string | number; ids?: number[] } = { kind }
  if (storeId !== undefined && storeId !== null && storeId !== '') payload.storeId = storeId
  if (Array.isArray(ids) && ids.length > 0) payload.ids = [...ids]
  const { data } = await http.post<SyncJob>('/api/online-products/sync-jobs', payload)
  return data
}

export async function resumeSyncJob(jobId: string): Promise<SyncJob> {
  const { data } = await http.post<SyncJob>(`/api/online-products/sync-jobs/${jobId}/resume`)
  return data
}

export async function getSyncJob(jobId: string): Promise<SyncJob> {
  const { data } = await http.get<SyncJob>(`/api/online-products/sync-jobs/${jobId}`)
  return data
}

export async function getLatestSyncJob(kind: SyncJobKind): Promise<SyncJob | null> {
  const { data } = await http.get<SyncJob | null>('/api/online-products/sync-jobs/latest', { params: { kind } })
  return data ?? null
}

export async function cancelSyncJob(jobId: string): Promise<SyncJob> {
  const { data } = await http.post<SyncJob>(`/api/online-products/sync-jobs/${jobId}/cancel`)
  return data
}

export function syncJobElapsedSeconds(job: SyncJob | null | undefined): number {
  if (!job) return 0
  const startRaw = job.startedAt || job.createdAt
  const endRaw = job.finishedAt || job.updatedAt
  if (!startRaw || !endRaw) return 0
  const start = new Date(String(startRaw).replace(' ', 'T')).getTime()
  const end = new Date(String(endRaw).replace(' ', 'T')).getTime()
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return 0
  return Math.round((end - start) / 1000)
}

export function syncJobSummary(kind: SyncJobKind, job: SyncJob): string {
  const elapsed = syncJobElapsedSeconds(job)
  const suffix = elapsed >= 2 ? `（耗时约 ${elapsed} 秒）` : ''
  const processed = job.processed ?? 0
  const total = job.total ?? 0
  if (kind === 'products') {
    const orphan = job.orphanDeleted > 0 ? `，清理残留 ${job.orphanDeleted}` : ''
    return `处理 ${processed}/${total}，新增 ${job.inserted ?? 0}，更新 ${job.updated ?? 0}，未评分 ${job.unrated ?? 0}，失败 ${job.failed ?? 0}${orphan}${suffix}`
  }
  const base = `处理 ${processed}/${total}，更新 ${job.updated ?? 0}，未评分 ${job.unrated ?? 0}，失败 ${job.failed ?? 0}`
  const noSku = job.result?.unratedBreakdown?.noSku ?? 0
  const notReturned = job.result?.unratedBreakdown?.notReturned ?? 0
  const detail = noSku || notReturned
    ? `（未评分明细：无有效SKU ${noSku}，Ozon未返回评分 ${notReturned}）`
    : ''
  return `${base}${detail}${suffix}`
}
