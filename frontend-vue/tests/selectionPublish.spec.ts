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

function makeAsset(id: string, sku: string) {
  return {
    id,
    title: `商品 ${sku}`,
    competitor_sku: sku,
    category: '玩具',
    task_id: 'task-1',
    product_url: `https://www.ozon.ru/product/${sku}/`,
    image_url: `https://cdn.example/${sku}.jpg`,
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
}

const ASSETS = [makeAsset('asset-1', '111'), makeAsset('asset-2', '222')]

const STORES = [
  {
    id: 1,
    name: '莫斯科店',
    storeId: 'ozon-1001',
    currency: 'RUB',
    warehouses: [{ warehouseId: 101, name: '主仓' }],
    warehouseError: null,
    limits: { dailyRemain: 1, dailyLimit: 10, dailyUsage: 9, totalRemain: 100, totalLimit: 200, totalUsage: 100 },
    limitError: null,
  },
  {
    id: 2,
    name: '圣彼得堡店',
    storeId: 'ozon-2002',
    currency: 'CNY',
    warehouses: [{ warehouseId: 201, name: '北方仓' }],
    warehouseError: null,
    limits: { dailyRemain: 5, dailyLimit: 10, dailyUsage: 5, totalRemain: 100, totalLimit: 200, totalUsage: 100 },
    limitError: null,
  },
]

let imageEngineHint = ''

function setupHttp() {
  imageEngineHint = ''
  mocks.http.get.mockImplementation(async (url: string) => {
    if (url === '/api/selection/assets') return { data: { list: ASSETS, total: ASSETS.length } }
    if (url === '/api/selection/filter-options') return { data: { tasks: [], categories: [], connectors: [] } }
    if (url === '/api/media/image-engine/status') return { data: { hint: imageEngineHint } }
    if (url === '/api/publish/stores-publish-options') return { data: { stores: STORES } }
    return { data: {} }
  })
  mocks.http.post.mockImplementation(async (url: string) => {
    if (url === '/api/selection/assets/publish') {
      return {
        data: {
          converted: 2,
          skipped: 0,
          taskIds: ['t1', 't2'],
          storeSummary: [
            { storeId: 1, count: 1 },
            { storeId: 2, count: 1 },
          ],
          errors: [],
        },
      }
    }
    return { data: {} }
  })
}

function mountView() {
  return mount(SelectionView, { global: { stubs: { Teleport: true } } })
}

function publishButton(wrapper: ReturnType<typeof mount>) {
  return wrapper.findAll('button').find(btn => btn.text().includes('上架至 Ozon'))!
}

async function selectBothAndOpen(wrapper: ReturnType<typeof mount>) {
  await wrapper.find('input[aria-label="选择 111"]').trigger('change')
  await wrapper.find('input[aria-label="选择 222"]').trigger('change')
  expect(wrapper.find('.result-total').text()).toContain('已选 2 项')
  await publishButton(wrapper).trigger('click')
  await flushPromises()
}

describe('SelectionView 使用共享 BatchPublishDialog 回归', () => {
  let wrapper: ReturnType<typeof mount> | null = null

  beforeEach(() => {
    vi.clearAllMocks()
    setupHttp()
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    vi.restoreAllMocks()
    document.body.innerHTML = ''
  })

  it('打开共享弹窗并实时拉取 options；确认后提交 assets/publish（4 模式/切片/库存），成功 toast/清空/跳转', async () => {
    wrapper = mountView()
    await flushPromises()
    await selectBothAndOpen(wrapper)

    expect(mocks.http.get).toHaveBeenCalledWith('/api/media/image-engine/status')
    expect(mocks.http.get).toHaveBeenCalledWith('/api/publish/stores-publish-options', { timeout: 120000 })
    const dialog = wrapper.find('.publish-dialog-pro')
    expect(dialog.exists()).toBe(true)
    expect(dialog.text()).toContain('多店铺智能上架')
    expect(dialog.findAll('.mode-tab').map(b => b.text())).toEqual([
      expect.stringContaining('配额上满'),
      expect.stringContaining('平均分配'),
      expect.stringContaining('全量铺货'),
      expect.stringContaining('手动微调'),
    ])
    // 配额上满：莫斯科店剩 1、圣彼得堡店剩 5，2 款 -> 1 + 1
    const counts = wrapper.findAll('input[aria-label$="分配款数"]').map(i => (i.element as HTMLInputElement).value)
    expect(counts).toEqual(['1', '1'])
    expect(wrapper.find('.pub-submit-btn').text()).toContain('确定上架 (2 款 · 2 店)')

    // 第二家店库存设为 0，验证 0 透传为数字 0；第一家保持默认 5
    const stockInputs = wrapper.findAll('input[aria-label$="初始库存"]')
    await stockInputs[1].setValue(0)

    await wrapper.find('.pub-submit-btn').trigger('click')
    await flushPromises()

    const publishCall = mocks.http.post.mock.calls.find(call => call[0] === '/api/selection/assets/publish')
    expect(publishCall).toBeTruthy()
    expect(publishCall![1]).toEqual({
      ids: ['asset-1', 'asset-2'],
      mode: 'quota_fill',
      targets: [
        { storeId: 1, warehouseId: 101, stock: 5, count: 1, assetIds: ['asset-1'] },
        { storeId: 2, warehouseId: 201, stock: 0, count: 1, assetIds: ['asset-2'] },
      ],
    })
    expect(mocks.toast).toHaveBeenCalledWith(
      '成功创建 2 个发布任务 (莫斯科店: 1款 · 圣彼得堡店: 1款)',
      'success',
    )
    expect(mocks.router.push).toHaveBeenCalledWith('/publish')
    expect(wrapper.find('.publish-dialog-pro').exists()).toBe(false)
    expect(wrapper.find('.result-total').text()).not.toContain('已选')
    expect((wrapper.find('input[aria-label="选择 111"]').element as HTMLInputElement).checked).toBe(false)
  })

  it('平均分配/全量铺货模式在共享弹窗内生效并提交对应 targets', async () => {
    wrapper = mountView()
    await flushPromises()
    await selectBothAndOpen(wrapper)

    const avgTab = wrapper.findAll('.mode-tab').find(b => b.text().includes('平均分配'))!
    await avgTab.trigger('click')
    expect(wrapper.findAll('input[aria-label$="分配款数"]').map(i => (i.element as HTMLInputElement).value)).toEqual(['1', '1'])

    const fullTab = wrapper.findAll('.mode-tab').find(b => b.text().includes('全量铺货'))!
    await fullTab.trigger('click')
    expect(wrapper.findAll('input[aria-label$="分配款数"]').map(i => (i.element as HTMLInputElement).value)).toEqual(['2', '2'])

    await wrapper.find('.pub-submit-btn').trigger('click')
    await flushPromises()
    const publishCall = mocks.http.post.mock.calls.find(call => call[0] === '/api/selection/assets/publish')
    const body = publishCall![1] as any
    expect(body.mode).toBe('full_copy')
    expect(body.targets).toEqual([
      { storeId: 1, warehouseId: 101, stock: 5, count: 2, assetIds: ['asset-1', 'asset-2'] },
      { storeId: 2, warehouseId: 201, stock: 5, count: 2, assetIds: ['asset-1', 'asset-2'] },
    ])
  })

  it('取消弹窗不提交、不清空选择、不跳转', async () => {
    wrapper = mountView()
    await flushPromises()
    await selectBothAndOpen(wrapper)
    mocks.toast.mockClear()

    const cancel = wrapper.findAll('.dialog-actions button').find(btn => btn.text() === '取消')!
    await cancel.trigger('click')
    await flushPromises()

    expect(mocks.http.post.mock.calls.some(call => call[0] === '/api/selection/assets/publish')).toBe(false)
    expect(mocks.router.push).not.toHaveBeenCalled()
    expect(mocks.toast).not.toHaveBeenCalled()
    expect(wrapper.find('.publish-dialog-pro').exists()).toBe(false)
    expect(wrapper.find('.result-total').text()).toContain('已选 2 项')
  })

  it('image-engine hint 二次确认：取消不打开弹窗，确认后继续', async () => {
    imageEngineHint = '未配置图片引擎，将使用原图直发'
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValueOnce(false)
    wrapper = mountView()
    await flushPromises()
    await wrapper.find('input[aria-label="选择 111"]').trigger('change')
    await publishButton(wrapper).trigger('click')
    await flushPromises()

    expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining('未配置图片引擎'))
    expect(wrapper.find('.publish-dialog-pro').exists()).toBe(false)
    expect(mocks.http.get.mock.calls.some(call => call[0] === '/api/publish/stores-publish-options')).toBe(false)

    confirmSpy.mockReturnValueOnce(true)
    await publishButton(wrapper).trigger('click')
    await flushPromises()
    expect(wrapper.find('.publish-dialog-pro').exists()).toBe(true)
  })
})
