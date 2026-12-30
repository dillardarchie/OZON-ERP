import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  toast: vi.fn(),
  route: { query: {} as Record<string, string> },
  router: { push: vi.fn() },
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))
vi.mock('vue-router', () => ({ useRoute: () => mocks.route, useRouter: () => mocks.router }))
const legacyLoader = vi.hoisted(() => ({ loadLegacyCollect: vi.fn(() => Promise.resolve()) }))
vi.mock('@/legacy/collect/adapter', () => ({ installLegacyApi: () => undefined }))
vi.mock('@/legacy/collect/loader', () => legacyLoader)

import CollectView from '../src/modules/catalog/views/CollectView.vue'

interface Row {
  id: string; title: string; sku: string; status: string; group: string
  category: string; categoryPath?: string; price: number; currency: string
  store: string; sourcePrice: number | null; sourceId: string; sourceName: string; sourceLink: string
  assignee: string; claimedAt: string | null; createdAt: string; note: string
  publishStatus: string | null; images: string[]; videos?: string[]
}

function makeRow(id: string, overrides: Record<string, unknown> = {}): Row {
  return {
    id,
    title: `商品 ${id}`,
    sku: `SKU-${id}`,
    status: 'unpublished',
    group: '未分组',
    category: '玩具/减压玩具',
    categoryPath: '玩具 / 减压玩具',
    price: 59.9,
    currency: 'CNY',
    store: '店铺甲',
    sourcePrice: 18,
    sourceId: `1688-${id}`,
    sourceName: '货源',
    sourceLink: `https://detail.1688.com/offer/${id}.html`,
    assignee: '张三',
    claimedAt: null,
    createdAt: '2026-12-28 10:00:00',
    note: '',
    publishStatus: null,
    images: [`https://cdn.example/${id}.jpg`],
    videos: [],
    ...overrides,
  }
}

const STORES = [
  {
    id: 1,
    name: '莫斯科店',
    storeId: 'ozon-1001',
    currency: 'RUB',
    warehouses: [{ warehouseId: 101, name: '主仓' }],
    warehouseError: null,
    limits: { dailyRemain: 2, dailyLimit: 10, dailyUsage: 8, totalRemain: 100, totalLimit: 200, totalUsage: 100 },
    limitError: null,
  },
  {
    id: 2,
    name: '圣彼得堡店',
    storeId: 'ozon-2002',
    currency: 'CNY',
    warehouses: [{ warehouseId: 201, name: '北方仓' }],
    warehouseError: null,
    limits: { dailyRemain: 1, dailyLimit: 5, dailyUsage: 4, totalRemain: 50, totalLimit: 100, totalUsage: 50 },
    limitError: null,
  },
]

let rows: Row[] = []
let productCalls = 0
let statusSequence: Array<Record<string, any>> = []
let statusIndex = 0
let ensurePayload: Record<string, any> = {}
let ensureCalls = 0
let publishPostImpl: (body: Record<string, any>) => Promise<any> = async () => ({ data: {} })

function setupHttp(initialRows: Row[] = [makeRow('a'), makeRow('b'), makeRow('c')]) {
  rows = initialRows
  productCalls = 0
  statusSequence = []
  statusIndex = 0
  ensurePayload = {}
  ensureCalls = 0
  publishPostImpl = async () => ({ data: {} })
  mocks.http.get.mockImplementation(async (url: string) => {
    if (url === '/api/products') {
      productCalls += 1
      return { data: { list: rows, total: rows.length } }
    }
    if (url === '/api/products/stats') return { data: { stats: { unpublished: rows.length }, total: rows.length } }
    if (url === '/api/catalog/category-sync/status') {
      const payload = statusSequence[Math.min(statusIndex, statusSequence.length - 1)] || { syncing: false, counts: {} }
      statusIndex += 1
      return { data: payload }
    }
    if (url === '/api/publish/stores-publish-options') return { data: { stores: STORES } }
    return { data: {} }
  })
  mocks.http.post.mockImplementation(async (url: string, body: Record<string, any>) => {
    if (url === '/api/catalog/content-scores') return { data: { items: [] } }
    if (url === '/api/catalog/category-sync/ensure') {
      ensureCalls += 1
      if (ensureCalls > 1) {
        return { data: { created: false, started: false, status: { syncing: false, counts: { total: 0, needsSync: 0, failed: 0, needsReview: 0 } } } }
      }
      return { data: { created: false, started: false, status: null, ...ensurePayload } }
    }
    if (url === '/api/publish') return publishPostImpl(body)
    return { data: {} }
  })
  mocks.http.put.mockResolvedValue({ data: {} })
  mocks.http.delete.mockResolvedValue({ data: {} })
}

function mountView() {
  return mount(CollectView, {
    global: {
      stubs: { Teleport: true, Plus: true, RefreshCw: true, Search: true, Trash2: true },
    },
  })
}

function batchPublishButton(wrapper: ReturnType<typeof mount>) {
  return wrapper.findAll('.footer-left button').find(btn => btn.text() === '批量发布')!
}

function publishPostCalls() {
  return mocks.http.post.mock.calls.filter(call => call[0] === '/api/publish')
}

describe('CollectView 批量发布（Vue 原生 + 共享弹窗）', () => {
  let wrapper: ReturnType<typeof mount> | null = null

  beforeEach(() => {
    vi.clearAllMocks()
    mocks.route.query = {}
    ;(window as any).batchPublish = vi.fn()
    setupHttp()
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    vi.useRealTimers()
    delete (window as any).batchPublish
    document.body.innerHTML = ''
  })

  it('勾选商品后点击批量发布：不再误报「请先选择商品」、不调用 legacy DOM/接口、打开弹窗并实时拉取 options', async () => {
    wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.footer-left').text()).toContain('已选 0 个商品')
    expect(batchPublishButton(wrapper).attributes('disabled')).toBeDefined()

    await wrapper.find('input[aria-label="选择 SKU-a"]').trigger('change')
    await flushPromises()
    expect(wrapper.find('.footer-left').text()).toContain('已选 1 个商品')
    expect(batchPublishButton(wrapper).attributes('disabled')).toBeUndefined()

    await batchPublishButton(wrapper).trigger('click')
    await flushPromises()

    expect(mocks.toast).not.toHaveBeenCalledWith('请先选择商品', expect.anything())
    expect((window as any).batchPublish).not.toHaveBeenCalled()
    expect(legacyLoader.loadLegacyCollect).not.toHaveBeenCalled()
    expect(mocks.http.get).toHaveBeenCalledWith('/api/publish/stores-publish-options', { timeout: 120000 })
    expect(publishPostCalls()).toHaveLength(0)

    expect(wrapper.find('.publish-dialog-pro').exists()).toBe(true)
    expect(wrapper.find('.publish-dialog-pro').text()).toContain('莫斯科店')
    expect(wrapper.find('.publish-dialog-pro').text()).toContain('采集箱批量发布')
    expect(wrapper.find('.footer-left').text()).toContain('已选 1 个商品')
  })

  it('取消/关闭弹窗：不调用发布接口、不清空选择、不 toast', async () => {
    wrapper = mountView()
    await flushPromises()
    await wrapper.find('input[aria-label="选择 SKU-a"]').trigger('change')
    await batchPublishButton(wrapper).trigger('click')
    await flushPromises()
    expect(wrapper.find('.publish-dialog-pro').exists()).toBe(true)
    mocks.toast.mockClear()
    const productCallsBefore = productCalls

    const cancel = wrapper.findAll('.dialog-actions button').find(btn => btn.text() === '取消')!
    await cancel.trigger('click')
    await flushPromises()

    expect(wrapper.find('.publish-dialog-pro').exists()).toBe(false)
    expect(publishPostCalls()).toHaveLength(0)
    expect(wrapper.find('.footer-left').text()).toContain('已选 1 个商品')
    expect(mocks.toast).not.toHaveBeenCalled()
    expect(productCalls).toBe(productCallsBefore)
  })

  it('确认发布：按 target 调 POST /api/publish（切片/仓库/库存/platform/publishMode），汇总 toast、清空选择、刷新并跳转发布记录', async () => {
    wrapper = mountView()
    await flushPromises()
    await wrapper.find('input[aria-label="全选"]').trigger('change')
    expect(wrapper.find('.footer-left').text()).toContain('已选 3 个商品')

    publishPostImpl = async (body) => {
      if (body.storeId === 1) return { data: { taskIds: ['t1', 't2'], count: 2, tasks: [], failedCount: 0, errors: [] } }
      return { data: { taskIds: ['t3'], count: 1, tasks: [], failedCount: 0, errors: [] } }
    }
    await batchPublishButton(wrapper).trigger('click')
    await flushPromises()

    // 配额上满：莫斯科店剩 2 -> 2 款，圣彼得堡店剩 1 -> 1 款
    const stockInputs = wrapper.findAll('input[aria-label$="初始库存"]')
    await stockInputs[0].setValue('') // 留空 = 不设库存 -> null
    await stockInputs[1].setValue(0) // 0 = 明确设为 0
    expect(wrapper.find('.pub-submit-btn').text()).toContain('确定发布 (3 款 · 2 店)')

    await wrapper.find('.pub-submit-btn').trigger('click')
    await flushPromises()

    const calls = publishPostCalls()
    expect(calls).toHaveLength(2)
    expect(calls[0][1]).toEqual({
      productIds: ['a', 'b'],
      platform: 'ozon',
      storeId: 1,
      warehouseId: 101,
      stock: null,
      publishMode: 'split',
    })
    expect(calls[1][1]).toEqual({
      productIds: ['c'],
      platform: 'ozon',
      storeId: 2,
      warehouseId: 201,
      stock: 0,
      publishMode: 'split',
    })

    expect(mocks.toast).toHaveBeenCalledWith(
      expect.stringContaining('共创建 3 个发布任务'),
      'success',
    )
    const toastMessage = mocks.toast.mock.calls.find(call => String(call[0]).includes('共创建 3 个发布任务'))?.[0] as string
    expect(toastMessage).toContain('莫斯科店: 成功 2')
    expect(toastMessage).toContain('圣彼得堡店: 成功 1')
    expect(mocks.router.push).toHaveBeenCalledWith('/publish')
    expect(wrapper.find('.publish-dialog-pro').exists()).toBe(false)
    expect(wrapper.find('.footer-left').text()).toContain('已选 0 个商品')
    expect(productCalls).toBeGreaterThanOrEqual(2)
  })

  it('部分失败：一店 HTTP 400 不阻断其它店，仍提交并汇总错误、跳转；全部失败不跳转且保留弹窗/选择', async () => {
    wrapper = mountView()
    await flushPromises()
    await wrapper.find('input[aria-label="全选"]').trigger('change')
    await batchPublishButton(wrapper).trigger('click')
    await flushPromises()

    const http400 = Object.assign(new Error('400'), {
      status: 400,
      detail: {
        tasks: [],
        errors: [
          { productId: 'a', error: '缺少商品图片' },
          { productId: 'b', error: '未匹配类目' },
        ],
      },
    })
    publishPostImpl = async (body) => {
      if (body.storeId === 1) throw http400
      return { data: { taskIds: ['t3'], count: 1, tasks: [], failedCount: 0, errors: [] } }
    }
    await wrapper.find('.pub-submit-btn').trigger('click')
    await flushPromises()

    const calls = publishPostCalls()
    expect(calls.map(call => (call[1] as any).storeId)).toEqual([1, 2])
    expect(mocks.toast).toHaveBeenCalledWith(expect.stringContaining('失败 2 项'), 'warning')
    const message = mocks.toast.mock.calls.find(call => String(call[0]).includes('失败 2 项'))?.[0] as string
    expect(message).toContain('缺少商品图片')
    expect(message).toContain('未匹配类目')
    expect(message).toContain('莫斯科店: 成功 0，失败 2')
    expect(message).toContain('圣彼得堡店: 成功 1')
    expect(mocks.router.push).toHaveBeenCalledWith('/publish')
    expect(wrapper.find('.publish-dialog-pro').exists()).toBe(false)
    expect(wrapper.find('.footer-left').text()).toContain('已选 0 个商品')

    // 全失败场景：两店都 400 -> 不跳转、不清空选择、弹窗保留并展示可读错误
    vi.clearAllMocks()
    setupHttp()
    mocks.http.post.mockImplementation(async (url: string, body: Record<string, any>) => {
      if (url === '/api/catalog/content-scores') return { data: { items: [] } }
      if (url === '/api/catalog/category-sync/ensure') return { data: { status: { syncing: false, counts: {} } } }
      if (url === '/api/publish') {
        throw Object.assign(new Error('400'), {
          status: 400,
          detail: { tasks: [], errors: [{ productId: 'x', error: `店铺${body.storeId}发布失败：类目不完整` }] },
        })
      }
      return { data: {} }
    })
    wrapper.unmount()
    wrapper = mountView()
    await flushPromises()
    await wrapper.find('input[aria-label="全选"]').trigger('change')
    await batchPublishButton(wrapper).trigger('click')
    await flushPromises()
    await wrapper.find('.pub-submit-btn').trigger('click')
    await flushPromises()

    expect(publishPostCalls()).toHaveLength(2)
    expect(mocks.toast).toHaveBeenCalledWith(expect.stringContaining('类目不完整'), 'error')
    expect(mocks.router.push).not.toHaveBeenCalled()
    expect(wrapper.find('.publish-dialog-pro').exists()).toBe(true)
    expect(wrapper.find('.footer-left').text()).toContain('已选 3 个商品')
  })

  it('后台刷新保留选择：geekozon:collect-updated / 类目同步完成不清空勾选，且按新列表过滤仍存在的 id；切换 Tab 清空', async () => {
    wrapper = mountView()
    await flushPromises()
    await wrapper.find('input[aria-label="选择 SKU-a"]').trigger('change')
    await wrapper.find('input[aria-label="选择 SKU-b"]').trigger('change')
    expect(wrapper.find('.footer-left').text()).toContain('已选 2 个商品')

    // legacy 事件触发后台刷新：已勾选保留
    window.dispatchEvent(new CustomEvent('geekozon:collect-updated'))
    await flushPromises()
    expect(productCalls).toBeGreaterThanOrEqual(2)
    expect(wrapper.find('.footer-left').text()).toContain('已选 2 个商品')

    // 刷新后列表少了 b：选择保留交集，只保留仍然可见的 a
    rows = [makeRow('a'), makeRow('c')]
    window.dispatchEvent(new CustomEvent('geekozon:collect-updated'))
    await flushPromises()
    expect(wrapper.find('.footer-left').text()).toContain('已选 1 个商品')

    // 切换发布状态 Tab（筛选变化）清空选择
    const publishedTab = wrapper.findAll('.tab').find(tab => tab.text().includes('已发布'))!
    await publishedTab.trigger('click')
    await flushPromises()
    expect(wrapper.find('.footer-left').text()).toContain('已选 0 个商品')
  })

  it('类目同步轮询完成触发列表刷新时保留当前勾选', async () => {
    vi.useFakeTimers()
    setupHttp([makeRow('a', { categoryDisplay: '待匹配', categoryDisplayState: 'syncing', categoryDisplayStateLabel: '同步中' })])
    statusSequence = [
      { syncing: true, processed: 1, total: 1, counts: { total: 1, needsSync: 1, failed: 0, needsReview: 0 }, activeJob: { id: 'j', status: 'running', total: 1, processed: 0 } },
      { syncing: false, counts: { total: 1, needsSync: 0, failed: 0, needsReview: 0 } },
    ]
    ensurePayload = {
      created: true,
      started: true,
      status: {
        syncing: true,
        processed: 0,
        total: 1,
        counts: { total: 1, needsSync: 1, failed: 0, needsReview: 0 },
        activeJob: { id: 'j', status: 'pending', total: 1, processed: 0 },
      },
    }
    wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.sync-bar').exists()).toBe(true)
    await wrapper.find('input[aria-label="选择 SKU-a"]').trigger('change')
    expect(wrapper.find('.footer-left').text()).toContain('已选 1 个商品')

    // 第一次 tick：仍 syncing
    await vi.advanceTimersByTimeAsync(900)
    await flushPromises()
    // 第二次 tick：同步完成 -> 后台 load 保留选择
    await vi.advanceTimersByTimeAsync(1600)
    await flushPromises()
    await flushPromises()
    expect(productCalls).toBeGreaterThanOrEqual(2)
    expect(wrapper.find('.footer-left').text()).toContain('已选 1 个商品')
    expect(wrapper.find('.sync-bar').exists()).toBe(false)
  })
})
