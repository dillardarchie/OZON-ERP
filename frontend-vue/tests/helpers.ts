import type { ScoreItem } from '../src/modules/online-products/types'

/** 构造一个评分响应条目（官方分 / 三模块为空时组件会补占位）。 */
export function makeScoreItem(id: number, overrides: Partial<ScoreItem> = {}): ScoreItem {
  return {
    id,
    sku: `SKU-${id}`,
    offerId: `OFF-${id}`,
    title: `测试商品 ${id}`,
    image: '',
    score: {
      total: 68,
      grade: { level: 'basic', label: '基础', color: '#e6a23c' },
      ready: true,
      source: 'official',
      syncedAt: '2026-12-17 10:00:00',
      officialTotal: 68,
      estimatedTotal: null,
      formulaTotal: null,
      isEstimated: false,
      scoreSource: 'official',
    },
    modules: [],
    gaps: [],
    potentialGain: 10,
    ...overrides,
  }
}

export function deferred<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}
