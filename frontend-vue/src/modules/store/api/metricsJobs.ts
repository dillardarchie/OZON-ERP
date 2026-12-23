/**
 * 店铺指标刷新后台任务 API。
 *
 * - POST /api/stores/metrics-refresh-jobs { storeId? } -> 202 Job
 * - GET  /api/stores/metrics-refresh-jobs/active -> { items: Job[] }
 * - GET  /api/stores/metrics-refresh-jobs/latest -> Job | null
 * - GET  /api/stores/metrics-refresh-jobs/{jobId} -> Job
 */
import { http } from '@/shared/api/http'

export type StoreMetricsRefreshJobStatus =
  | 'queued'
  | 'running'
  | 'succeeded'
  | 'partial'
  | 'failed'
  | 'interrupted'

export interface StoreMetricsRefreshResult {
  storePk?: number
  storeId: string
  alias: string
  ok: boolean
  error: string
  balanceOk?: boolean
  balanceError?: string
  balanceCurrency?: string | null
  balanceCnyAmount?: number | null
  balanceRateSource?: string | null
}

export interface StoreMetricsRefreshJob {
  jobId: string
  scope: 'all' | 'store'
  storePk: number | null
  status: StoreMetricsRefreshJobStatus
  total: number
  processed: number
  succeeded: number
  failed: number
  percent: number
  error: string
  result?: {
    targets?: { storePk?: number; storeId?: string; alias?: string }[]
    results?: StoreMetricsRefreshResult[]
  }
  createdAt: string
  startedAt: string
  finishedAt: string
  updatedAt: string
  heartbeatAt?: string
}

export const METRICS_JOB_POLL_MS = 1500

export function isActiveMetricsRefreshJob(job: StoreMetricsRefreshJob | null | undefined): boolean {
  return !!job && (job.status === 'queued' || job.status === 'running')
}

export async function createMetricsRefreshJob(storeId?: number | null): Promise<StoreMetricsRefreshJob> {
  const payload = storeId != null ? { storeId } : {}
  const { data } = await http.post<StoreMetricsRefreshJob>('/api/stores/metrics-refresh-jobs', payload)
  return data
}

export async function getMetricsRefreshJob(jobId: string): Promise<StoreMetricsRefreshJob> {
  const { data } = await http.get<StoreMetricsRefreshJob>(`/api/stores/metrics-refresh-jobs/${jobId}`)
  return data
}

export async function getActiveMetricsRefreshJobs(): Promise<StoreMetricsRefreshJob[]> {
  const { data } = await http.get<{ items?: StoreMetricsRefreshJob[] }>('/api/stores/metrics-refresh-jobs/active')
  return Array.isArray(data?.items) ? data.items : []
}

export async function getLatestMetricsRefreshJob(
  options?: { scope?: 'all' | 'store'; storeId?: number | string | null },
): Promise<StoreMetricsRefreshJob | null> {
  const params: Record<string, string | number> = {}
  if (options?.scope) params.scope = options.scope
  if (options?.storeId != null && options.storeId !== '') params.storeId = options.storeId
  const { data } = await http.get<StoreMetricsRefreshJob | null>('/api/stores/metrics-refresh-jobs/latest', { params })
  return data ?? null
}
