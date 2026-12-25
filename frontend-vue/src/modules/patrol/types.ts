/**
 * 巡查跟卖模块类型定义。
 * 字段以 patrol-api-contract.md 为准（JSON camelCase）。
 */

export type PatrolId = string | number

export interface ShopOption {
  id: PatrolId
  keyName: string
  currencyCode?: string | null
  shopUsername?: string | null
  cookieBound?: boolean
}

export interface ExchangeRate {
  rubPerCny: number | null
  cnyPerRub: number | null
}

export interface PatrolProductRow {
  id: PatrolId
  shopId: PatrolId | null
  shopName?: string | null
  productId?: PatrolId | null
  sku?: string | number | null
  offerId?: string | null
  name?: string | null
  image?: string | null
  xh?: string | null
  color?: string | null
  filter?: string | null
  careStatus?: string | null
  patrolStatus?: string | number | null
  patrolStaos?: string | number | null
  createdPatrol?: string | null
  patrolNumber?: number | null
  patrolMin?: string | number | null
  patrolMax?: string | number | null
  cardPrice?: string | number | null
  sprice?: string | number | null
  originalPrice?: string | number | null
  price?: string | number | null
  oldPrice?: string | number | null
  minPrice?: string | number | null
  currencyCode?: string | null
  psdOssUrl?: string | null
  psdDiskUrl?: string | null
  psdStatus?: number | null
  psdErrorMsg?: string | null
  createdAt?: string | null
}

export interface PatrolProductsResponse {
  items: PatrolProductRow[]
  total: number
  page?: number
  pageSize?: number
}

export interface PatrolProductsQuery {
  page?: number
  pageSize?: number
  status?: string
  shopId?: PatrolId | null
  offerId?: string | null
  skus?: string | null
  name?: string | null
  patrolStatus?: string | null
  patrolStaos?: string | null
  pas?: string | null
  careStatus?: string | null
  sortBy?: string | null
  sortDir?: string | null
}

export interface PatrolCountsResponse {
  counts: Record<string, number>
}

export interface PatrolOffer {
  name?: string | null
  logoImageUrl?: string | null
  price?: string | number | null
  priceCny?: number | string | null
  sku?: string | number | null
  content?: string | null
  reviewsCount?: number | null
  totalScore?: number | null
  productLink?: string | null
}

export interface PatrolOffersResponse {
  items: PatrolOffer[]
  total: number
}

export interface PatrolProof {
  psdOssUrl?: string | null
  psdDiskUrl?: string | null
  status?: number | null
  errorMsg?: string | null
}

export interface PatrolProductDetailResponse {
  product?: PatrolProductRow | null
  latestSnapshot?: Record<string, unknown> | null
  proof?: PatrolProof | null
}

export interface PriceInfoItem {
  offerId?: string | null
  productId?: string | number | null
  price?: {
    currencyCode?: string | null
    price?: string | number | null
    oldPrice?: string | number | null
    minPrice?: string | number | null
  } | null
}

export interface PriceInfoResponse {
  items?: PriceInfoItem[]
}

export interface PatrolRunCreateResponse {
  runId: PatrolId
  jobId?: PatrolId | string | null
}

export type PatrolRunStatus =
  | 'queued'
  | 'running'
  | 'waiting_verification'
  | 'completed'
  | 'partial'
  | 'failed'
  | 'cancelled'
  | 'interrupted'

export interface PatrolRunItem {
  productId?: PatrolId | null
  sku?: string | null
  status?: string | null
  error?: string | null
}

export interface PatrolRunVerification {
  needHuman?: boolean
  reason?: string | null
  message?: string | null
  sku?: string | null
  tabUrl?: string | null
}

export interface PatrolRun {
  id?: PatrolId
  status: PatrolRunStatus | string
  total?: number
  processed?: number
  succeeded?: number
  failedCount?: number
  hijackedCount?: number
  percent?: number
  stage?: string | null
  verification?: PatrolRunVerification | null
  message?: string | null
  error?: string | null
  items?: PatrolRunItem[]
}

/** 进度弹窗内的 SKU 行 */
export interface PatrolProgressItem {
  productId?: PatrolId | null
  sku: string
  status: string
  error: string
}

export interface LoadProductsResponse {
  jobId: PatrolId | string
}

export interface KickRow {
  id: PatrolId
  shopId: PatrolId | null
  shopName?: string | null
  userShopId?: PatrolId | null
  productId?: PatrolId | null
  sku?: string | number | null
  offerId?: string | null
  xh?: string | null
  name?: string | null
  image?: string | null
  price?: string | number | null
  currencyCode?: string | null
  patrolNumber?: number | null
  psdStatus?: number | null
  psdErrorMsg?: string | null
  psdOssUrl?: string | null
  psdDiskUrl?: string | null
}

export interface KickListResponse {
  items: KickRow[]
  total: number
  page?: number
  pageSize?: number
}

export interface KickConfig {
  cond1: boolean
  cond2: boolean
  cond3: boolean
  appeal: string
  text: string
  psd: boolean
}

export interface KickUploadPsdResponse {
  psdDiskUrl?: string | null
  psdOssUrl?: string | null
  status?: number | null
  message?: string | null
}

export interface KickExecuteResponse {
  accepted?: boolean
  running?: boolean
  stalled?: boolean
  total?: number
  done?: number
  msg?: string | null
}

export interface KickProgressComplaint {
  competitorSku?: string | null
  priceRub?: number | string | null
  matched?: boolean
  result?: string | null
  msg?: string | null
}

export interface KickProgressItem {
  shopId?: PatrolId | null
  userShopId?: PatrolId | null
  sku?: string | number | null
  offerId?: string | null
  ok?: boolean
  total?: number
  matched?: number
  skipped?: number
  msg?: string | null
  complaints?: KickProgressComplaint[]
}

export interface KickProgress {
  status: 'NONE' | 'RUNNING' | 'DONE' | string
  stalled?: boolean
  done?: number
  total?: number
  matchedCount?: number
  okCount?: number
  failCount?: number
  otherCount?: number
  msg?: string | null
  items?: KickProgressItem[]
}

export interface KickRecord {
  id: PatrolId
  shopId?: PatrolId | null
  shopName?: string | null
  mySku?: string | null
  myPriceRub?: number | string | null
  competitorSku?: string | null
  competitorUrl?: string | null
  priceRub?: number | string | null
  reasonCode?: string | null
  taskConfig?: string | null
  reasonMessage?: string | null
  psdUrl?: string | null
  createTime?: string | null
  result?: string | null
}

export interface KickRecordsResponse {
  items: KickRecord[]
  total: number
  page?: number
  pageSize?: number
}

export interface KickRefreshCountsItem {
  id: PatrolId
  ok?: boolean
  patrolNumber?: number | null
  msg?: string | null
}

export interface KickRefreshCountsResponse {
  items?: KickRefreshCountsItem[]
}

export interface MonitorOutput {
  name?: string | null
  url?: string | null
  size?: number | string | null
  type?: string | null
}

export interface MonitorTask {
  id: PatrolId
  taskId?: string | null
  taskType: string
  shopId?: PatrolId | null
  shopName?: string | null
  status: number | string
  totalCount?: number | null
  completedCount?: number | null
  createTime?: string | null
  updateTime?: string | null
  errorMsg?: string | null
  outputs?: MonitorOutput[] | string | null
}

export interface MonitorCounts {
  all: number
  running: number
  done: number
  failed: number
}

export interface MonitorTasksResponse {
  rows: MonitorTask[]
  total: number
  counts: MonitorCounts
}

export interface MonitorRunningCountResponse {
  count: number
}

export interface OperationLogItem {
  id: PatrolId
  action?: string | null
  status?: string | null
  message?: string | null
  createdAt?: string | null
  payload?: unknown
  result?: unknown
}

export interface OperationLogsResponse {
  items: OperationLogItem[]
  total: number
}

export type ToastType = 'success' | 'error' | 'warning' | 'info'

export interface SelectOption {
  value: string
  label: string
  tag?: string
}

export type PriceSortField = 'patrol_min' | 'patrol_max'
export type SortDir = 'asc' | 'desc'
