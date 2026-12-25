import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  toast: vi.fn(),
  router: { push: vi.fn() },
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))
vi.mock('vue-router', () => ({ useRouter: () => mocks.router }))

import SelectionView from '../src/modules/selection/views/SelectionView.vue'
import {
  describeCatalogImportResult,
  isCompleteCatalogProduct,
  type CatalogImportResult,
} from '../src/modules/selection/importFeedback'

const ROW = {
  id: 'asset-338745587',
  title: 'Шарики Ньютона (9 х 9 х 7,5 см)',
  competitor_sku: '338745587',
  category: '玩具',
  task_id: 'task-1',
  product_url: 'https://www.ozon.ru/product/338745587/',
  image_url: 'https://cdn.example/cover.jpg',
  current_price_rub: 750,
  follow_min_price_rub: 800,
  purchase_price_cny: 5.25,
  domestic_freight_cny: 2,
  suggested_price_rub: 750,
  profit_cny: 20,
  commission_rate: 0.1,
  profit_rate: 0.2,
  cny_to_rub: 12.5,
  commission_fee_cny: 5,
  freight_cny: 3,
  last_mile_fee_cny: 2,
  ad_fee_cny: 1,
  other_fee_cny: 1,
  label_fee_cny: 0,
  follow_seller_count: 3,
  competitor_dimensions: {},
  supplier_package: {},
  selected_source: null,
  inquiry_status: '未询盘',
  reply_status: '未回盘',
  is_favorite: 0,
  listing_success_count: 0,
  listing_pending_count: 0,
  listing_total_count: 0,
  listing_fail_reason: null,
  catalog_status: null,
  version: 1,
  observed_at: '2026-12-25T00:00:00Z',
}

let jobResult: CatalogImportResult = {}

function immediateTimeout() {
  vi.spyOn(window, 'setTimeout').mockImplementation(((handler: TimerHandler) => {
    if (typeof handler === 'function') handler()
    return 0
  }) as unknown as typeof window.setTimeout)
}

async function runImport(result: CatalogImportResult) {
  jobResult = result
  mocks.http.get.mockImplementation(async (url: string) => {
    if (url === '/api/selection/assets') return { data: { list: [ROW], total: 1 } }
    if (url === '/api/selection/filter-options') return { data: { tasks: [], categories: [], connectors: [] } }
    if (url.startsWith('/api/jobs/')) return { data: { status: 'completed', result: jobResult } }
    return { data: {} }
  })
  mocks.http.post.mockResolvedValue({ data: { status: 'queued', jobId: 'job-1', total: 1 } })

  immediateTimeout()
  const wrapper = mount(SelectionView)
  await flushPromises()
  const checkbox = wrapper.find('input[type="checkbox"][aria-label="选择 338745587"]')
  expect(checkbox.exists()).toBe(true)
  await checkbox.trigger('change')
  const importButton = wrapper.findAll('button').find((item) => item.text().includes('导入采集箱'))
  expect(importButton).toBeTruthy()
  await importButton!.trigger('click')
  await flushPromises()
  await flushPromises()
  return wrapper
}

function lastResultToast() {
  const calls = mocks.toast.mock.calls
  expect(calls.length).toBeGreaterThan(0)
  return calls[calls.length - 1] as [string, string]
}

describe('describeCatalogImportResult 纯函数', () => {
  it('全部跳过时返回错误提示并带具体原因', () => {
    const feedback = describeCatalogImportResult({
      converted: 0,
      skipped: 1,
      products: [],
      skippedProducts: [
        { assetId: 'a1', sku: '338745587', status: 'blocked', reason: 'Ozon 反爬挑战页拦截（页面标题: Antibot Challenge Page）' },
      ],
    })
    expect(feedback.type).toBe('error')
    expect(feedback.message).toContain('导入失败')
    expect(feedback.message).toContain('已跳过 1 款')
    expect(feedback.message).toContain('Ozon 反爬挑战页拦截')
    expect(feedback.message).not.toContain('已自动补全')
    expect(feedback.message).not.toContain('已成功导入')
  })

  it('多个跳过原因去重并截断展示', () => {
    const longReason = '很长的原因'.repeat(30)
    const feedback = describeCatalogImportResult({
      converted: 0,
      skipped: 3,
      skippedProducts: [
        { sku: '1', reason: '原因A' },
        { sku: '2', reason: '原因A' },
        { sku: '3', reason: longReason },
        { sku: '4', reason: '原因C' },
      ],
    })
    expect(feedback.type).toBe('error')
    expect(feedback.message).toContain('原因A')
    expect(feedback.message).toContain('等 3 项原因')
    expect(feedback.message).toContain('…；')
    expect(feedback.message).not.toContain(longReason)
  })

  it('isCompleteCatalogProduct 仅多图且有描述为完整', () => {
    expect(isCompleteCatalogProduct({ imagesCount: 2, hasDescription: true })).toBe(true)
    expect(isCompleteCatalogProduct({ imagesCount: 1, hasDescription: true })).toBe(false)
    expect(isCompleteCatalogProduct({ imagesCount: 5, hasDescription: false })).toBe(false)
    expect(isCompleteCatalogProduct(null)).toBe(false)
  })
})

describe('SelectionView 导入采集箱结果提示', () => {
  beforeEach(() => {
    mocks.toast.mockReset()
    mocks.http.get.mockReset()
    mocks.http.post.mockReset()
    jobResult = {}
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('全部补全失败：错误样式提示跳过数量与原因，不再提示已自动补全', async () => {
    await runImport({
      converted: 0,
      skipped: 1,
      products: [],
      skippedProducts: [
        { assetId: 'asset-338745587', sku: '338745587', status: 'blocked', reason: 'Ozon 反爬挑战页拦截（页面标题: Antibot Challenge Page）' },
      ],
    })
    const [message, type] = lastResultToast()
    expect(type).toBe('error')
    expect(message).toContain('导入失败')
    expect(message).toContain('已跳过 1 款')
    expect(message).toContain('Ozon 反爬挑战页拦截')
    expect(message).not.toContain('已自动补全')
  })

  it('部分成功且商品补全完整：如实展示成功数、跳过数及原因', async () => {
    await runImport({
      converted: 1,
      skipped: 1,
      products: [{ assetId: 'a1', productId: 'p1', imagesCount: 5, hasDescription: true }],
      skippedProducts: [{ assetId: 'a2', sku: '2', status: 'blocked', reason: 'Ozon 反爬挑战页拦截' }],
    })
    const [message, type] = lastResultToast()
    expect(type).toBe('warning')
    expect(message).toContain('已成功导入 1 款商品至采集箱')
    expect(message).toContain('已自动补全买家前台高清图、长描述与标签')
    expect(message).toContain('跳过 1 款')
    expect(message).toContain('Ozon 反爬挑战页拦截')
  })

  it('成功但商品补全不完整：提示补全不完整可稍后重试，不宣称已自动补全', async () => {
    await runImport({
      converted: 1,
      skipped: 0,
      products: [{ assetId: 'a1', productId: 'p1', imagesCount: 1, hasDescription: false }],
      skippedProducts: [],
    })
    const [message, type] = lastResultToast()
    expect(type).toBe('warning')
    expect(message).toContain('补全不完整，可稍后重试导入')
    expect(message).not.toContain('已自动补全')
  })

  it('部分成功但商品补全不完整：同时展示跳过数与原因，不宣称已自动补全', async () => {
    await runImport({
      converted: 1,
      skipped: 1,
      products: [{ assetId: 'a1', productId: 'p1', imagesCount: 1, hasDescription: false }],
      skippedProducts: [{ assetId: 'a2', sku: '2', status: 'partial', reason: '补全不完整，缺少：图片' }],
    })
    const [message, type] = lastResultToast()
    expect(type).toBe('warning')
    expect(message).toContain('补全不完整，可稍后重试导入')
    expect(message).toContain('跳过 1 款')
    expect(message).toContain('补全不完整，缺少：图片')
    expect(message).not.toContain('已自动补全')
  })

  it('全部成功且补全完整：保留原成功提示', async () => {
    await runImport({
      converted: 1,
      skipped: 0,
      products: [{ assetId: 'a1', productId: 'p1', imagesCount: 10, hasDescription: true }],
      skippedProducts: [],
    })
    const [message, type] = lastResultToast()
    expect(type).toBe('success')
    expect(message).toBe('已成功导入 1 款商品至采集箱（已自动补全买家前台高清图、长描述与标签）')
  })
})
