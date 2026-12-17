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

const BatchDialogStub = defineComponent({
  name: 'BatchOptimizeDialog',
  props: { ids: { type: Array, default: () => [] }, items: { type: Array, default: () => [] }, retry: Boolean, taskId: String, source: String },
  emits: ['close', 'finished'],
  setup() { return () => h('div', { class: 'batch-stub' }) },
})
const ProductStatusStub = defineComponent({
  name: 'ProductOptimizationStatus',
  props: { result: { type: Object, default: null }, retryDisabled: Boolean },
  setup() { return () => h('div', { class: 'status-stub' }) },
})
const RatingDialogStub = defineComponent({
  name: 'ContentRatingDialog',
  props: { item: { type: Object, required: true }, presentation: String, position: Object },
  emits: ['close', 'optimize', 'updated', 'enter', 'leave'],
  setup() { return () => h('div', { class: 'rating-dialog-stub' }) },
})

interface RowShape {
  [key: string]: unknown
}

function makeOnlineItem(id: number, overrides: RowShape = {}): RowShape {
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
    store: '店铺甲',
    storeId: 's1',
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

function makeSyncJob(overrides: RowShape = {}) {
  return {
    jobId: 'job-1',
    kind: 'ratings',
    storeId: null,
    status: 'queued',
    total: 0,
    processed: 0,
    percent: 0,
    inserted: 0,
    updated: 0,
    unrated: 0,
    failed: 0,
    orphanDeleted: 0,
    cancelRequested: false,
    error: '',
    result: {},
    createdAt: '2026-12-17 10:00:00',
    startedAt: '2026-12-17 10:00:00',
    finishedAt: '',
    updatedAt: '2026-12-17 10:00:00',
    heartbeatAt: '2026-12-17 10:00:00',
    ...overrides,
  }
}

const state: { rows: RowShape[]; total: number; stats: Record<string, number> } = {
  rows: [],
  total: 0,
  stats: {},
}

function mountView() {
  return mount(OnlineProductsView, {
    attachTo: document.body,
    global: {
      stubs: {
        BatchOptimizeDialog: BatchDialogStub,
        ProductOptimizationStatus: ProductStatusStub,
        ContentRatingDialog: RatingDialogStub,
        PriceDetailDialog: true,
        AttributeEditDialog: true,
        MaterialsAutofillDialog: true,
      },
    },
  })
}

function installBaseHttp(syncGet?: (url: string, config?: { params?: Record<string, unknown> }) => Promise<{ data: unknown }>) {
  mocks.http.get.mockImplementation(async (url: string, config?: { params?: Record<string, unknown> }) => {
    if (url === '/api/online-products') return { data: { list: state.rows, total: state.total } }
    if (url.includes('/count-by-filter')) {
      return { data: { stats: state.stats, total: state.total, filteredTotal: state.total } }
    }
    if (url.includes('/stats')) return { data: { stats: state.stats, total: state.total } }
    if (url.includes('/overview')) return { data: { onsale: 1, lowScore: 0, pendingOptimize: 0 } }
    if (url === '/api/online-products/store-options') return { data: { list: [], totalStores: 0, syncableStores: 0, unboundProductCount: 0 } }
    if (syncGet) return syncGet(url, config)
    return { data: {} }
  })
}

describe('OnlineProductsView 内容评级同步/筛选/导出/轮询', () => {
  let wrapper: ReturnType<typeof mountView> | null = null

  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
    vi.clearAllMocks()
    state.rows = []
    state.total = 0
    state.stats = {}
    mocks.http.post.mockResolvedValue({ data: {} })
    mocks.http.put.mockResolvedValue({ data: {} })
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    vi.useRealTimers()
    vi.restoreAllMocks()
    document.body.innerHTML = ''
  })

  it('勾选行后同步评级只提交 ids，并在终态后单次刷新列表/计数/概览并展示回填评分', async () => {
    vi.useFakeTimers()
    state.rows = [
      makeOnlineItem(1, { contentScore: null }),
      makeOnlineItem(2, { contentScore: 50 }),
      makeOnlineItem(3, { contentScore: null }),
    ]
    state.total = 3
    let jobPolls = 0
    let listCalls = 0
    let countCalls = 0
    let overviewCalls = 0
    mocks.http.post.mockImplementation(async (url: string) => {
      if (url === '/api/online-products/sync-jobs') {
        return { data: makeSyncJob({ jobId: 'job-r', kind: 'ratings', status: 'queued' }) }
      }
      return { data: {} }
    })
    installBaseHttp(async (url) => {
      if (url === '/api/online-products/sync-jobs/latest') return { data: null }
      if (url === '/api/online-products/sync-jobs/job-r') {
        jobPolls += 1
        if (jobPolls === 1) {
          return { data: makeSyncJob({ jobId: 'job-r', kind: 'ratings', status: 'running', total: 2, processed: 1, percent: 50 }) }
        }
        state.rows[0].contentScore = 88
        state.rows[2].contentScore = 72
        return {
          data: makeSyncJob({
            jobId: 'job-r', kind: 'ratings', status: 'succeeded', total: 2, processed: 2, percent: 100,
            updated: 2, unrated: 0, failed: 0, finishedAt: '2026-12-17 10:00:12',
            result: { request: { ids: [1, 2] } },
          }),
        }
      }
      return { data: null }
    })
    // 统计各刷新接口调用次数
    const baseGet = mocks.http.get.getMockImplementation()!
    mocks.http.get.mockImplementation(async (url: string, config?: { params?: Record<string, unknown> }) => {
      if (url === '/api/online-products') listCalls += 1
      if (url.includes('/count-by-filter')) countCalls += 1
      if (url.includes('/overview')) overviewCalls += 1
      return baseGet(url, config)
    })

    wrapper = mountView()
    await flushPromises()
    const boxes = wrapper.findAll('tbody tr').map((row) => row.find('td input[type="checkbox"]'))
    await boxes[0].setValue(true)
    await boxes[1].setValue(true)
    await flushPromises()
    const ratingsBtn = wrapper.findAll('.sync-btn')[1]
    expect(ratingsBtn.text()).toContain('同步所选评级（2）')

    const listBefore = listCalls
    const countBefore = countCalls
    const overviewBefore = overviewCalls
    await ratingsBtn.trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledWith('/api/online-products/sync-jobs', { kind: 'ratings', ids: [1, 2] })

    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(listCalls - listBefore).toBe(1)
    expect(countCalls - countBefore).toBe(1)
    expect(overviewCalls - overviewBefore).toBe(1)
    expect(wrapper.text()).toContain('88')
    expect(wrapper.text()).toContain('72')
    expect(mocks.toast.mock.calls.some(([text, level]) => String(text).includes('同步所选评级（2 件）完成') && String(text).includes('更新 2') && level === 'success')).toBe(true)
  })

  it('未评级单元格显示未评级占位；评分筛选与导出透传 rating 且 CSV 输出未评级', async () => {
    state.rows = [
      makeOnlineItem(1, { contentScore: 30 }),
      makeOnlineItem(2, { contentScore: null }),
    ]
    state.total = 2
    installBaseHttp(async (url) => {
      if (url === '/api/online-products/sync-jobs/latest') return { data: null }
      return { data: null }
    })
    const captured: string[] = []
    class CaptureBlob {
      constructor(parts: unknown[]) { captured.push(parts.map((part) => String(part)).join('')) }
    }
    vi.stubGlobal('Blob', CaptureBlob as unknown as typeof Blob)
    const createUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:test')
    const revokeUrl = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined)
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined)
    try {
      wrapper = mountView()
      await flushPromises()
      expect(wrapper.find('tbody').text()).toContain('未评级')

      const advancedBtn = wrapper.findAll('button').find((item) => item.text().includes('高级筛选'))
      await advancedBtn!.trigger('click')
      await wrapper.find('.advanced-filters select').setValue('low')
      await flushPromises()
      const listCall = mocks.http.get.mock.calls.filter(([url]) => url === '/api/online-products').at(-1)
      expect((listCall?.[1] as { params?: Record<string, unknown> })?.params?.rating).toBe('low')
      const countCall = mocks.http.get.mock.calls.filter(([url]) => String(url).includes('/count-by-filter')).at(-1)
      expect((countCall?.[1] as { params?: Record<string, unknown> })?.params?.rating).toBe('low')

      const batchBtn = wrapper.findAll('button').find((b) => b.text().includes('批量操作'))
      await batchBtn!.trigger('click')
      const exportBtn = wrapper.findAll('button').find((b) => b.text().includes('导出 CSV'))
      await exportBtn!.trigger('click')
      await flushPromises()
      const exportCall = mocks.http.get.mock.calls.filter(([url]) => url === '/api/online-products').at(-1)
      const exportParams = (exportCall?.[1] as { params?: Record<string, unknown> })?.params
      expect(exportParams?.rating).toBe('low')
      expect(captured.length).toBe(1)
      expect(captured[0]).toContain('未评级')
      expect(captured[0]).toContain(',30,')
      expect(createUrl).toHaveBeenCalled()
      expect(revokeUrl).toHaveBeenCalled()
      expect(clickSpy).toHaveBeenCalled()
    } finally {
      vi.unstubAllGlobals()
      createUrl.mockRestore()
      revokeUrl.mockRestore()
      clickSpy.mockRestore()
    }
  })

  it('历史评级任务 partial/failed 时点击重试调用 resume 接口并恢复轮询刷新', async () => {
    state.rows = [makeOnlineItem(1, { contentScore: null })]
    state.total = 1
    let resumedPolls = 0
    mocks.http.post.mockImplementation(async (url: string) => {
      if (url === '/api/online-products/sync-jobs/job-fail/resume') {
        return { data: makeSyncJob({ jobId: 'job-resumed', kind: 'ratings', status: 'queued' }) }
      }
      return { data: {} }
    })
    installBaseHttp(async (url, config) => {
      if (url === '/api/online-products/sync-jobs/latest') {
        if (config?.params?.kind === 'ratings') {
          return {
            data: makeSyncJob({
              jobId: 'job-fail', kind: 'ratings', status: 'partial', total: 10, processed: 10, percent: 100,
              updated: 6, unrated: 2, failed: 2, error: '第 5-10 批内容评级获取失败', resumable: true,
            }),
          }
        }
        return { data: null }
      }
      if (url === '/api/online-products/sync-jobs/job-resumed') {
        resumedPolls += 1
        if (resumedPolls === 1) {
          return { data: makeSyncJob({ jobId: 'job-resumed', kind: 'ratings', status: 'running', total: 2, processed: 1, percent: 50 }) }
        }
        return {
          data: makeSyncJob({
            jobId: 'job-resumed', kind: 'ratings', status: 'succeeded', total: 2, processed: 2, percent: 100,
            updated: 2, unrated: 0, failed: 0, finishedAt: '2026-12-17 10:05:00',
            result: { resumedFromJobId: 'job-fail' },
          }),
        }
      }
      return { data: null }
    })
    wrapper = mountView()
    await flushPromises()
    const retryBtn = wrapper.findAll('button').find((item) => item.text().includes('重试同步内容评级'))
    expect(retryBtn).toBeTruthy()
    await retryBtn!.trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledWith('/api/online-products/sync-jobs/job-fail/resume')
    expect(mocks.http.post.mock.calls.some(([url]) => url === '/api/online-products/sync-jobs')).toBe(false)
    expect(mocks.http.get.mock.calls.some(([url]) => url === '/api/online-products/sync-jobs/job-resumed')).toBe(true)
  })

  it('轮询瞬时失败后继续退避轮询且不停止，最终完成刷新', async () => {
    vi.useFakeTimers()
    state.rows = [makeOnlineItem(1, { contentScore: null })]
    state.total = 1
    let polls = 0
    mocks.http.post.mockImplementation(async (url: string) => {
      if (url === '/api/online-products/sync-jobs') {
        return { data: makeSyncJob({ jobId: 'job-retry', kind: 'ratings', status: 'queued' }) }
      }
      return { data: {} }
    })
    installBaseHttp(async (url) => {
      if (url === '/api/online-products/sync-jobs/latest') return { data: null }
      if (url === '/api/online-products/sync-jobs/job-retry') {
        polls += 1
        if (polls === 1) return { data: makeSyncJob({ jobId: 'job-retry', kind: 'ratings', status: 'running', total: 1, processed: 0, percent: 0 }) }
        if (polls === 2) throw new Error('network down')
        return {
          data: makeSyncJob({
            jobId: 'job-retry', kind: 'ratings', status: 'succeeded', total: 1, processed: 1, percent: 100,
            updated: 1, finishedAt: '2026-12-17 10:00:05',
          }),
        }
      }
      return { data: null }
    })
    wrapper = mountView()
    await flushPromises()
    await wrapper.findAll('.sync-btn')[1].trigger('click')
    await flushPromises()
    expect(polls).toBe(1)
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(polls).toBe(2)
    // 第一次失败后按 3000ms 退避继续轮询，而不是停止
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(polls).toBe(2)
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(polls).toBe(3)
    expect(mocks.toast.mock.calls.some(([text, level]) => String(text).includes('同步内容评级完成') && level === 'success')).toBe(true)
  })
})
