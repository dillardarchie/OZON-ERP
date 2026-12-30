/**
 * 多店铺智能发布共享逻辑（智选商品 / 采集箱复用）。
 *
 * - 实时拉取 `GET /api/publish/stores-publish-options`（无缓存，单店失败不阻断其它店）
 * - 4 种分配模式（配额上满 / 平均分配 / 全量铺货 / 手动微调）纯函数
 * - 初始库存语义：空 = 不设库存（null）；数字（含 0）= 明确设置为该库存
 * - 校验纯函数与 targets 构造，便于单测与两个入口共用
 */
import { http } from '@/shared/api/http'

export type AllocationMode = 'quota_fill' | 'average' | 'full_copy' | 'manual'

export const ALLOCATION_MODES: AllocationMode[] = ['quota_fill', 'average', 'full_copy', 'manual']

export interface PublishWarehouse {
  warehouseId: number
  name: string
  status?: string
  isRfbs?: boolean
}

export interface StorePublishLimits {
  dailyRemain: number
  dailyLimit: number
  dailyUsage?: number
  totalRemain?: number
  totalLimit?: number
  totalUsage?: number
}

export interface RawStorePublishOption {
  id: number
  name: string
  storeId: string
  currency?: string
  warehouses?: PublishWarehouse[]
  warehouseError?: string | null
  limits?: StorePublishLimits | null
  limitError?: string | null
}

export interface StorePublishOption {
  id: number
  name: string
  storeId: string
  currency: string
  warehouses: PublishWarehouse[]
  warehouseError: string | null
  limits: StorePublishLimits | null
  limitError: string | null
  // UI 交互状态
  checked: boolean
  warehouseId: number | ''
  stock: number | ''
  count: number
}

export interface PublishTarget {
  /** 店铺本地主键（来自 stores-publish-options 返回的 id） */
  storeId: number
  storeName: string
  warehouseId: number | null
  stock: number | null
  count: number
  itemIds: string[]
}

export interface BatchPublishPayload {
  mode: AllocationMode
  targets: PublishTarget[]
}

export interface BatchPublishOutcome {
  ok: boolean
  /** 是否关闭弹窗；缺省等于 ok */
  close?: boolean
  /** 由父组件生成并交给弹窗统一 toast 的汇总文案 */
  message?: string
  level?: 'success' | 'error' | 'warning' | 'info'
  partial?: boolean
  details?: string[]
  data?: unknown
}

export const PUBLISH_OPTIONS_TIMEOUT_MS = 120_000
export const DEFAULT_PUBLISH_STOCK = 5

export async function fetchPublishStoreOptions(): Promise<RawStorePublishOption[]> {
  // 后端逐店实时调用 Ozon 仓库/额度接口，店铺多时可能超过默认 30s 超时。
  const res = await http.get<{ stores?: RawStorePublishOption[] }>('/api/publish/stores-publish-options', {
    timeout: PUBLISH_OPTIONS_TIMEOUT_MS,
  })
  return Array.isArray(res.data?.stores) ? res.data.stores : []
}

export function mapStorePublishOptions(stores: RawStorePublishOption[]): StorePublishOption[] {
  return (stores || []).map((s) => {
    const warehouses = Array.isArray(s.warehouses) ? s.warehouses : []
    return {
      id: s.id,
      name: s.name,
      storeId: String(s.storeId ?? ''),
      currency: s.currency || 'RUB',
      warehouses,
      warehouseError: s.warehouseError || null,
      limits: s.limits || null,
      limitError: s.limitError || null,
      checked: true,
      warehouseId: warehouses.length ? warehouses[0].warehouseId : '',
      stock: DEFAULT_PUBLISH_STOCK,
      count: 0,
    }
  })
}

export function countCheckedStores(stores: StorePublishOption[]): number {
  return stores.filter((s) => s.checked).length
}

export function computeTotalPlanned(stores: StorePublishOption[], mode: AllocationMode, totalItems: number): number {
  if (mode === 'full_copy') {
    return countCheckedStores(stores) > 0 ? totalItems : 0
  }
  return stores
    .filter((s) => s.checked)
    .reduce((sum, s) => sum + (Number(s.count) || 0), 0)
}

export function computeUnallocatedRemaining(stores: StorePublishOption[], mode: AllocationMode, totalItems: number): number {
  if (mode === 'full_copy') return 0
  return Math.max(0, totalItems - computeTotalPlanned(stores, mode, totalItems))
}

export function isOverAllocated(stores: StorePublishOption[], mode: AllocationMode, totalItems: number): boolean {
  if (mode === 'full_copy') return false
  return computeTotalPlanned(stores, mode, totalItems) > totalItems
}

export function hasOverQuotaWarning(stores: StorePublishOption[]): boolean {
  return stores.some((s) => s.checked && s.limits && s.count > s.limits.dailyRemain)
}

/** 按当前分配模式重新计算各店分配款数（就地更新；`manual` 不改动用户输入）。 */
export function recalculateAllocation(stores: StorePublishOption[], mode: AllocationMode, totalItems: number): void {
  const total = Math.max(0, Number(totalItems) || 0)
  const checked = stores.filter((s) => s.checked)
  if (!checked.length) {
    stores.forEach((s) => { s.count = 0 })
    return
  }

  if (mode === 'quota_fill') {
    // 配额上满：根据各店铺今日剩余额度依次分流，商品互不重复
    let remaining = total
    for (const store of stores) {
      if (!store.checked) {
        store.count = 0
        continue
      }
      const remainQuota = store.limits?.dailyRemain ?? 100
      const alloc = Math.min(Math.max(0, remainQuota), remaining)
      store.count = alloc
      remaining -= alloc
    }
  } else if (mode === 'average') {
    // 平均分配：勾选店铺平分商品数，余数逐个分派
    const count = checked.length
    const base = Math.floor(total / count)
    let extra = total % count
    for (const store of stores) {
      if (!store.checked) {
        store.count = 0
        continue
      }
      store.count = base + (extra > 0 ? 1 : 0)
      if (extra > 0) extra--
    }
  } else if (mode === 'full_copy') {
    // 全量铺货：每家勾选店铺都获得全部商品
    for (const store of stores) {
      store.count = store.checked ? total : 0
    }
  }
}

/** 初始库存输入解析：空字符串 / null / undefined → null（不设库存）；数字 → number。 */
export function normalizeStockValue(value: number | string | null | undefined): number | null {
  if (value === '' || value === null || value === undefined) return null
  const num = Number(value)
  return Number.isFinite(num) ? num : null
}

/** 非空库存必须是 ≥0 的整数；空值合法。 */
export function isValidStockInput(value: number | string | null | undefined): boolean {
  if (value === '' || value === null || value === undefined) return true
  const num = Number(value)
  return Number.isInteger(num) && num >= 0
}

/** 非空分配款数必须是 ≥0 的整数；空值视为 0。 */
export function normalizeCountValue(value: number | string | null | undefined): number {
  if (value === '' || value === null || value === undefined) return 0
  const num = Number(value)
  return Number.isFinite(num) ? num : 0
}

export function isValidCountInput(value: number | string | null | undefined): boolean {
  if (value === '' || value === null || value === undefined) return true
  const num = Number(value)
  return Number.isInteger(num) && num >= 0
}

/**
 * 构造按店铺分片的发布 targets：
 * - full_copy：每家店铺都拿到全部 itemIds
 * - 其它模式：按当前 count 顺序不重复切片
 */
export function buildPublishTargets(
  stores: StorePublishOption[],
  mode: AllocationMode,
  itemIds: string[],
): PublishTarget[] {
  const ids = (itemIds || []).filter(Boolean)
  const checked = stores.filter((s) => s.checked && Number(s.count) > 0)
  const targets: PublishTarget[] = []
  let offset = 0
  for (const store of checked) {
    const cnt = Math.max(0, Math.floor(Number(store.count) || 0))
    let sliceIds: string[]
    if (mode === 'full_copy') {
      sliceIds = [...ids]
    } else {
      sliceIds = ids.slice(offset, offset + cnt)
      offset += cnt
    }
    targets.push({
      storeId: store.id,
      storeName: store.name,
      warehouseId: store.warehouseId === '' || store.warehouseId === null || store.warehouseId === undefined
        ? null
        : Number(store.warehouseId),
      stock: normalizeStockValue(store.stock),
      count: sliceIds.length,
      itemIds: sliceIds,
    })
  }
  return targets
}

/**
 * 提交前校验（返回可读错误文案；null 表示通过）。
 * 校验顺序：店铺/分配数 → 超出商品数 → 款数/库存格式 → 有库存但无仓库。
 */
export function validatePublishAllocation(
  stores: StorePublishOption[],
  mode: AllocationMode,
  itemIds: string[],
): string | null {
  const ids = (itemIds || []).filter(Boolean)
  const checked = stores.filter((s) => s.checked)
  const active = checked.filter((s) => normalizeCountValue(s.count) > 0)
  if (!active.length) return '请至少勾选一家店铺并分配大于 0 的商品数量'

  const totalPlanned = computeTotalPlanned(stores, mode, ids.length)
  if (mode !== 'full_copy' && totalPlanned > ids.length) {
    return `分配总数 (${totalPlanned}) 超出了已勾选商品数 (${ids.length})`
  }
  if (totalPlanned <= 0) return '请至少勾选一家店铺并分配大于 0 的商品数量'

  for (const store of active) {
    if (!isValidCountInput(store.count)) {
      return `店铺「${store.name}」的分配款数必须是非负整数`
    }
    if (!isValidStockInput(store.stock)) {
      return `店铺「${store.name}」的初始库存必须是非负整数`
    }
    const stock = normalizeStockValue(store.stock)
    const hasWarehouse = store.warehouseId !== '' && store.warehouseId !== null && store.warehouseId !== undefined
    if (stock !== null && !hasWarehouse) {
      return `店铺「${store.name}」填写了初始库存，请先选择发货仓库（未选仓库时请清空库存以不设库存）`
    }
  }
  return null
}
