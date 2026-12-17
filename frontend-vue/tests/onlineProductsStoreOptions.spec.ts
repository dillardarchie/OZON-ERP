import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h } from 'vue'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn() },
  toast: vi.fn(),
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))

import OnlineProductsView from '../src/modules/online-products/views/OnlineProductsView.vue'

const NoopStub = defineComponent({ name: 'NoopStub', setup: () => () => h('div') })

function makeStoreOption(overrides: Record<string, unknown> = {}) {
  return {
    id: 28,
    ozonStoreId: '5894564',
    alias: 'AI-18',
    authType: 'api',
    authStatus: 'active',
    credentialStatus: 'ok',
    syncable: true,
    reason: '',
    productCount: 688,
    lastSyncedAt: '2026-12-17 10:00:00',
    ...overrides,
  }
}

const SIX_STORES = [
  makeStoreOption(),
  makeStoreOption({ id: 32, ozonStoreId: '5894373', alias: 'AI-13', productCount: 0, lastSyncedAt: null }),
  makeStoreOption({ id: 33, ozonStoreId: '5894426', alias: 'AI-14', productCount: 0, lastSyncedAt: null }),
  makeStoreOption({ id: 34, ozonStoreId: '5894492', alias: 'AI-15', productCount: 0, lastSyncedAt: null }),
  makeStoreOption({ id: 35, ozonStoreId: '5894509', alias: 'AI-16', productCount: 0, lastSyncedAt: null }),
  makeStoreOption({ id: 36, ozonStoreId: '5894537', alias: 'AI-17', productCount: 0, lastSyncedAt: null }),
]

function makeOnlineItem(id: number, overrides: Record<string, unknown> = {}) {
  return {
    id,
    ozonOfferId: `OFF-${id}`,
    sku: `SKU-${id}`,
    title: `在线商品 ${id}`,
    image: '',
    group: '',
    rating: '',
    contentScore: 60,
    status: 'onsale',
    price: 10,
    originalPrice: 12,
    sales: 0,
    stock: 5,
    category: '',
    store: 'AI-18',
    storeId: 28,
    publisher: '',
    time: '2026-12-17 10:00:00',
    note: '',
    sourceId: '',
    productId: '',
    mergeNo: '',
    skuId: '',
    ozonSkuId: '',
    platformSku: '',
    sourceLink: '',
    sourceName: '',
    ozonStatus: '',
    ...overrides,
  }
}

const state: {
  rows: ReturnType<typeof makeOnlineItem>[]
  total: number
  options: ReturnType<typeof makeStoreOption>[]
  unboundProductCount: number
} = { rows: [], total: 0, options: [], unboundProductCount: 0 }

function setupHttp() {
  mocks.http.get.mockImplementation(async (url: string) => {
    if (url === '/api/online-products/store-options') {
      return {
        data: {
          list: state.options,
          totalStores: state.options.length,
          syncableStores: state.options.filter(s => s.syncable).length,
          unboundProductCount: state.unboundProductCount,
        },
      }
    }
    if (url === '/api/online-products') {
      return { data: { list: state.rows, total: state.total } }
    }
    if (url.includes('/count-by-filter')) {
      return { data: { stats: {}, total: state.total, filteredTotal: state.total } }
    }
    if (url.includes('/stats')) return { data: { stats: {}, total: state.total } }
    if (url.includes('/overview')) return { data: {} }
    return { data: {} }
  })
  mocks.http.post.mockResolvedValue({ data: {} })
  mocks.http.put.mockResolvedValue({ data: {} })
}

function mountView() {
  return mount(OnlineProductsView, {
    attachTo: document.body,
    global: {
      stubs: {
        BatchOptimizeDialog: NoopStub,
        ProductOptimizationStatus: NoopStub,
        ContentRatingDialog: NoopStub,
        PriceDetailDialog: true,
        AttributeEditDialog: true,
        MaterialsAutofillDialog: true,
      },
    },
  })
}

function getCalls(url: string) {
  return mocks.http.get.mock.calls.filter(([called]) => called === url)
}

function storeSelect(wrapper: ReturnType<typeof mountView>) {
  return wrapper.find('select[aria-label="店铺筛选"]')
}

describe('OnlineProductsView 店铺选项与多店同步', () => {
  let wrapper: ReturnType<typeof mountView> | null = null

  beforeEach(() => {
    sessionStorage.clear()
    vi.clearAllMocks()
    state.rows = [makeOnlineItem(1)]
    state.total = 1
    state.options = SIX_STORES.map(option => ({ ...option }))
    state.unboundProductCount = 0
    setupHttp()
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
  })

  it('从 store-options 加载 6 家店铺下拉（不由商品行反推），标签含店铺 ID/商品数/待同步', async () => {
    wrapper = mountView()
    await flushPromises()
    expect(getCalls('/api/online-products/store-options').length).toBeGreaterThanOrEqual(1)
    const options = storeSelect(wrapper).findAll('option')
    expect(options).toHaveLength(7)
    expect(options[0].text()).toContain('全部店铺')
    const texts = options.slice(1).map(o => o.text())
    expect(texts[0]).toContain('AI-18（5894564）· 688 件')
    expect(texts[0]).not.toContain('待同步')
    expect(texts[5]).toContain('AI-17（5894537）· 0 件 · 待同步')
    expect((options[1].element as HTMLOptionElement).value).toBe('28')
    expect((options[2].element as HTMLOptionElement).value).toBe('32')

    // 孤儿商品计数 > 0 时展示未关联选项
    state.unboundProductCount = 3
    window.dispatchEvent(new CustomEvent('stores:changed'))
    await flushPromises()
    const refreshed = storeSelect(wrapper).findAll('option')
    expect(refreshed).toHaveLength(8)
    expect(refreshed[7].text()).toContain('未关联/已删除店铺')
    expect(refreshed[7].text()).toContain('3 件')
  })

  it('选中店铺后列表与页签计数按 storeId 查询，重置清空 storeId', async () => {
    wrapper = mountView()
    await flushPromises()
    await storeSelect(wrapper).setValue('32')
    await flushPromises()

    const listCalls = getCalls('/api/online-products')
    const lastList = listCalls[listCalls.length - 1][1].params
    expect(lastList.storeId).toBe('32')
    expect(lastList.store).toBeUndefined()
    const countCalls = getCalls('/api/online-products/count-by-filter')
    expect(countCalls[countCalls.length - 1][1].params.storeId).toBe('32')

    const resetBtn = wrapper.findAll('button').find(b => b.text().trim() === '重置')
    await resetBtn!.trigger('click')
    await flushPromises()
    const afterReset = getCalls('/api/online-products')
    const resetParams = afterReset[afterReset.length - 1][1].params
    expect(resetParams.storeId).toBeUndefined()
    expect((storeSelect(wrapper).element as HTMLSelectElement).value).toBe('')
  })

  it('零商品已授权店铺显示中文提示条，点击「同步该店」只同步该店并刷新列表与选项', async () => {
    wrapper = mountView()
    await flushPromises()
    await storeSelect(wrapper).setValue('32')
    await flushPromises()
    let notice = wrapper.find('.store-notice')
    expect(notice.exists()).toBe(true)
    expect(notice.text()).toContain('店铺「AI-13」已授权，但尚未同步商品')
    const syncBtn = notice.findAll('button').find(b => b.text().includes('同步该店'))
    expect(syncBtn).toBeTruthy()

    const optionCallsBefore = getCalls('/api/online-products/store-options').length
    const listCallsBefore = getCalls('/api/online-products').length
    mocks.http.post.mockResolvedValueOnce({
      data: {
        jobId: 'job-store-32', kind: 'products', storeId: 32, status: 'succeeded',
        total: 3, processed: 3, percent: 100, inserted: 3, updated: 0, failed: 0, orphanDeleted: 0,
        cancelRequested: false, error: '', result: { stores: [{ storeId: 32, store: 'AI-13', total: 3 }] },
        createdAt: '2026-12-17 10:00:00', startedAt: '2026-12-17 10:00:00',
        finishedAt: '2026-12-17 10:00:02', updatedAt: '2026-12-17 10:00:02',
      },
    })
    await syncBtn!.trigger('click')
    await flushPromises()
    // 「同步该店」走统一后台任务，只传该店 storeId（不再走阻塞旧接口）
    expect(mocks.http.post).toHaveBeenCalledWith('/api/online-products/sync-jobs', { kind: 'products', storeId: 32 })
    expect(mocks.http.post).not.toHaveBeenCalledWith('/api/online-products/sync', expect.anything())
    expect(getCalls('/api/online-products/store-options').length).toBeGreaterThan(optionCallsBefore)
    expect(getCalls('/api/online-products').length).toBeGreaterThan(listCallsBefore)
    expect(mocks.toast.mock.calls.some(([text]) => String(text).includes('同步店铺「AI-13」完成') && String(text).includes('新增 3'))).toBe(true)
    notice = wrapper.find('.store-notice')
    expect(notice.exists()).toBe(true)
  })

  it('未授权 / CK 失效 / 无 API 凭证店铺展示中文提示且不提供同步按钮', async () => {
    state.options = [
      makeStoreOption({
        id: 40, ozonStoreId: '5894000', alias: 'AI-19', credentialStatus: 'unauthorized',
        syncable: false, reason: '未授权：缺少 API 凭证或店铺未激活', productCount: 0,
      }),
      makeStoreOption({
        id: 41, ozonStoreId: '5894001', alias: 'AI-20', credentialStatus: 'ck_expired',
        syncable: false, reason: 'Cookie 授权已失效，请在店铺管理重新绑定 CK', authType: 'cookie', productCount: 0,
      }),
      makeStoreOption({
        id: 42, ozonStoreId: '5894002', alias: 'AI-21', credentialStatus: 'no_api_credential',
        syncable: false, reason: '仅 Cookie 授权，未配置 API 凭证，无法同步商品', authType: 'cookie', productCount: 0,
      }),
    ]
    wrapper = mountView()
    await flushPromises()
    const texts = storeSelect(wrapper).findAll('option').slice(1).map(o => o.text())
    expect(texts[0]).toContain('未授权')
    expect(texts[1]).toContain('CK 已失效')
    expect(texts[2]).toContain('无 API 凭证')

    await storeSelect(wrapper).setValue('40')
    await flushPromises()
    expect(wrapper.find('.store-notice').text()).toContain('未授权：缺少 API Key 或店铺未激活')
    expect(wrapper.find('.store-notice').findAll('button').length).toBe(0)

    await storeSelect(wrapper).setValue('41')
    await flushPromises()
    expect(wrapper.find('.store-notice').text()).toContain('Cookie 授权已失效')

    await storeSelect(wrapper).setValue('42')
    await flushPromises()
    expect(wrapper.find('.store-notice').text()).toContain('为 Cookie 授权，未配置 API 凭证')
  })

  it('同步产品创建后台同步任务，终态按多店汇总刷新列表、计数和店铺选项', async () => {
    wrapper = mountView()
    await flushPromises()
    const optionCallsBefore = getCalls('/api/online-products/store-options').length
    const listCallsBefore = getCalls('/api/online-products').length
    mocks.http.post.mockResolvedValueOnce({
      data: {
        jobId: 'job-multi', kind: 'products', storeId: null, status: 'succeeded',
        total: 5, processed: 5, percent: 100, inserted: 5, updated: 0, failed: 0, orphanDeleted: 0,
        cancelRequested: false, error: '',
        result: {
          stores: [
            { storeId: 28, store: 'AI-18', total: 2, inserted: 0, updated: 2, failed: 0, orphanDeleted: 0 },
            { storeId: 33, store: 'AI-14', total: 3, inserted: 3, updated: 0, failed: 0, orphanDeleted: 0 },
          ],
          skippedStores: [
            { storeId: 40, alias: 'AI-19', reason: '未授权：缺少 API 凭证或店铺未激活' },
          ],
        },
        createdAt: '2026-12-17 10:00:00', startedAt: '2026-12-17 10:00:00',
        finishedAt: '2026-12-17 10:00:05', updatedAt: '2026-12-17 10:00:05',
      },
    })
    const syncAllBtn = wrapper.findAll('button').find(b => b.text().includes('同步产品'))
    await syncAllBtn!.trigger('click')
    await flushPromises()

    expect(mocks.http.post).toHaveBeenCalledWith('/api/online-products/sync-jobs', { kind: 'products' })
    expect(mocks.toast.mock.calls.some(([text, level]) =>
      String(text).includes('同步产品完成') && String(text).includes('新增 5') && level === 'success')).toBe(true)
    expect(getCalls('/api/online-products/store-options').length).toBeGreaterThan(optionCallsBefore)
    expect(getCalls('/api/online-products').length).toBeGreaterThan(listCallsBefore)
  })

  it('监听 stores:changed / online-products:refresh / 页面可见性变化时重拉店铺选项', async () => {
    wrapper = mountView()
    await flushPromises()
    const base = getCalls('/api/online-products/store-options').length

    window.dispatchEvent(new CustomEvent('stores:changed'))
    await flushPromises()
    expect(getCalls('/api/online-products/store-options').length).toBe(base + 1)

    window.dispatchEvent(new CustomEvent('online-products:refresh'))
    await flushPromises()
    expect(getCalls('/api/online-products/store-options').length).toBe(base + 2)

    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true })
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(getCalls('/api/online-products/store-options').length).toBe(base + 3)
  })
})
