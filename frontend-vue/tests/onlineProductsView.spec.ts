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
import {
  createOptimizeTask,
  resetTaskRegistryForTests,
  updateTask,
} from '../src/modules/online-products/composables/scoreTaskStore'

const BatchDialogStub = defineComponent({
  name: 'BatchOptimizeDialog',
  props: { ids: { type: Array, default: () => [] }, items: { type: Array, default: () => [] }, retry: Boolean, taskId: String, source: String },
  emits: ['close', 'finished'],
  setup(props) {
    return () => h('div', {
      class: 'batch-stub',
      'data-ids': (props.ids as number[]).join(','),
      'data-retry': String(!!props.retry),
      'data-count': String((props.items as unknown[]).length),
    })
  },
})

const ProductStatusStub = defineComponent({
  name: 'ProductOptimizationStatus',
  props: { result: { type: Object, default: null }, retryDisabled: Boolean },
  emits: ['retry'],
  setup(_props, { emit }) {
    return () => h('button', { class: 'status-retry-btn', type: 'button', onClick: () => emit('retry') }, '优化本商品')
  },
})

const RatingDialogStub = defineComponent({
  name: 'ContentRatingDialog',
  props: { item: { type: Object, required: true }, presentation: String, position: Object },
  emits: ['close', 'optimize', 'updated', 'enter', 'leave'],
  setup(props, { emit }) {
    return () => h('div', { class: 'rating-dialog-stub' }, [
      h('button', { class: 'rating-optimize-btn', type: 'button', onClick: () => emit('optimize', (props.item as { id: number }).id) }, '优化本商品'),
    ])
  },
})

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

const state: { rows: ReturnType<typeof makeOnlineItem>[]; total: number } = { rows: [], total: 0 }

function setupHttp() {
  mocks.http.get.mockImplementation(async (url: string) => {
    if (url === '/api/online-products') {
      return { data: { list: state.rows, total: state.total } }
    }
    if (url.includes('/count-by-filter')) {
      return {
        data: {
          stats: state.stats,
          total: state.total,
          filteredTotal: state.total,
          staleCount: state.stats.stale ?? 0,
        },
      }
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

function rowCheckboxes(wrapper: ReturnType<typeof mountView>) {
  return wrapper.findAll('tbody tr').map((row) => row.find('td input[type="checkbox"]'))
}

describe('OnlineProductsView 选择范围与入口', () => {
  let wrapper: ReturnType<typeof mountView> | null = null

  beforeEach(() => {
    sessionStorage.clear()
    vi.clearAllMocks()
    setupHttp()
    state.rows = [
      makeOnlineItem(1, { contentScore: 20, store: '店铺甲', storeId: 's1' }),
      makeOnlineItem(2, { contentScore: 40, store: '店铺甲', storeId: 's1' }),
      makeOnlineItem(3, { contentScore: 68, store: '店铺乙', storeId: 's2' }),
      makeOnlineItem(4, { contentScore: 82, store: '店铺乙', storeId: 's2' }),
      makeOnlineItem(5, { contentScore: 95, store: '店铺丙', storeId: 's3' }),
    ]
    state.total = 5
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
  })

  it('可见行全选：低分筛选后只选 2 条，表头支持 indeterminate', async () => {
    wrapper = mountView()
    await flushPromises()
    expect(wrapper.findAll('tbody tr')).toHaveLength(5)

    const advancedBtn = wrapper.findAll('button').find((item) => item.text().includes('高级筛选'))
    expect(advancedBtn).toBeTruthy()
    await advancedBtn!.trigger('click')
    const ratingSelect = wrapper.find('.advanced-filters select')
    await ratingSelect.setValue('low')
    await flushPromises()
    // 20、40 两条可见，68/82/95 被筛选隐藏
    expect(wrapper.findAll('tbody tr')).toHaveLength(2)

    const header = wrapper.find('thead input[type="checkbox"]')
    await header.setValue(true)
    await flushPromises()
    const boxes = rowCheckboxes(wrapper)
    expect(boxes).toHaveLength(2)
    expect(boxes.filter((box) => (box.element as HTMLInputElement).checked)).toHaveLength(2)
    expect((header.element as HTMLInputElement).checked).toBe(true)
    expect((header.element as HTMLInputElement).indeterminate).toBe(false)
    expect(wrapper.find('.footer').text()).toContain('本页已选 2 条')
    expect(wrapper.findAll('button').some((item) => item.text().includes('评分优化（2）'))).toBe(true)

    // 取消其中一行：表头 indeterminate
    await boxes[0].setValue(false)
    await flushPromises()
    expect((header.element as HTMLInputElement).indeterminate).toBe(true)
    expect((header.element as HTMLInputElement).checked).toBe(false)
    expect(wrapper.find('.footer').text()).toContain('本页已选 1 条')
  })

  it('翻页/筛选变化清空选择并明确提示重置', async () => {
    state.total = 120
    wrapper = mountView()
    await flushPromises()
    let boxes = rowCheckboxes(wrapper)
    await boxes[0].setValue(true)
    await flushPromises()
    expect(wrapper.find('.footer').text()).toContain('本页已选 1 条')

    await wrapper.find('button[title="下一页"]').trigger('click')
    await flushPromises()
    expect(mocks.toast.mock.calls.some(([text]) => String(text).includes('翻页') && String(text).includes('清空'))).toBe(true)
    expect(wrapper.find('.footer').text()).toContain('本页已选 0 条')
    boxes = rowCheckboxes(wrapper)
    expect(boxes.filter((box) => (box.element as HTMLInputElement).checked)).toHaveLength(0)

    await boxes[0].setValue(true)
    await flushPromises()
    const searchInput = wrapper.find('.search input')
    await searchInput.setValue('标题')
    const searchBtn = wrapper.findAll('.toolbar-right button').find((item) => item.text().trim() === '搜索')
    await searchBtn!.trigger('click')
    await flushPromises()
    expect(mocks.toast.mock.calls.some(([text]) => String(text).includes('筛选/分页/店铺变化') && String(text).includes('清空'))).toBe(true)
    expect(wrapper.find('.footer').text()).toContain('本页已选 0 条')
  })

  it('行内重试/详情「优化本商品」只作用于目标商品，不覆盖原有选择', async () => {
    state.rows[2] = makeOnlineItem(3, {
      contentScore: 68,
      optimizationStatus: { status: 'done', at: '2026-12-17 10:00:00', recordId: 99, scoreBefore: 60, scoreExpected: 70, scoreSynced: false },
    })
    wrapper = mountView()
    await flushPromises()
    const boxes = rowCheckboxes(wrapper)
    await boxes[0].setValue(true)
    await boxes[1].setValue(true)
    await flushPromises()
    expect(wrapper.find('.footer').text()).toContain('本页已选 2 条')

    // 状态列重试第 3 行
    const rows = wrapper.findAll('tbody tr')
    await rows[2].find('.status-retry-btn').trigger('click')
    await flushPromises()
    let dialog = wrapper.findComponent({ name: 'BatchOptimizeDialog' })
    expect(dialog.exists()).toBe(true)
    expect(dialog.props('ids')).toEqual([3])
    expect(dialog.props('retry')).toBe(true)
    expect(dialog.props('items')).toHaveLength(1)
    let currentBoxes = rowCheckboxes(wrapper)
    expect((currentBoxes[0].element as HTMLInputElement).checked).toBe(true)
    expect((currentBoxes[1].element as HTMLInputElement).checked).toBe(true)
    expect(wrapper.find('.footer').text()).toContain('本页已选 2 条')

    // 关闭弹窗后原勾选保持
    dialog.vm.$emit('close')
    await flushPromises()
    currentBoxes = rowCheckboxes(wrapper)
    expect((currentBoxes[0].element as HTMLInputElement).checked).toBe(true)
    expect((currentBoxes[1].element as HTMLInputElement).checked).toBe(true)

    // 详情弹窗「优化本商品」第 4 行
    await rows[3].find('.ring-btn').trigger('click')
    await flushPromises()
    const optimizeBtn = wrapper.find('.rating-optimize-btn')
    expect(optimizeBtn.exists()).toBe(true)
    await optimizeBtn.trigger('click')
    await flushPromises()
    dialog = wrapper.findComponent({ name: 'BatchOptimizeDialog' })
    expect(dialog.props('ids')).toEqual([4])
    expect(dialog.props('retry')).toBe(false)
    currentBoxes = rowCheckboxes(wrapper)
    expect((currentBoxes[0].element as HTMLInputElement).checked).toBe(true)
    expect((currentBoxes[1].element as HTMLInputElement).checked).toBe(true)
  })

  it('工具栏评分优化（N）原地打开弹窗；空选提示且不发请求；打开不调用 /score', async () => {
    wrapper = mountView()
    await flushPromises()
    expect(mocks.http.post).not.toHaveBeenCalled()
    const emptyButton = wrapper.findAll('.toolbar-left button').find((item) => item.text().includes('评分优化（0）'))
    expect(emptyButton).toBeTruthy()
    await emptyButton!.trigger('click')
    await flushPromises()
    expect(mocks.toast.mock.calls.some(([text]) => String(text).includes('请先勾选'))).toBe(true)
    expect(wrapper.find('.batch-stub').exists()).toBe(false)
    expect(mocks.http.post).not.toHaveBeenCalled()

    const boxes = rowCheckboxes(wrapper)
    await boxes[0].setValue(true)
    await flushPromises()
    expect(wrapper.find('.footer').text()).toContain('店铺：店铺甲 1 件')
    const batchButton = wrapper.findAll('.toolbar-left button').find((item) => item.text().includes('评分优化（1）'))
    expect(batchButton).toBeTruthy()
    await batchButton!.trigger('click')
    await flushPromises()
    const stub = wrapper.find('.batch-stub')
    expect(stub.exists()).toBe(true)
    expect(stub.attributes('data-ids')).toBe('1')
    expect(stub.attributes('data-count')).toBe('1')
    expect(mocks.http.post).not.toHaveBeenCalled()
    // 次入口仍可见
    expect(wrapper.findAll('button').some((item) => item.text().includes('分析已选 1 件 → 评分优化中心'))).toBe(true)
  })
})

function makeSyncJob(overrides: Record<string, unknown> = {}) {
  return {
    jobId: 'job-1',
    kind: 'products',
    storeId: null,
    status: 'running',
    total: 10,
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
    ...overrides,
  }
}

function findButton(wrapper: ReturnType<typeof mountView>, text: string) {
  return wrapper.findAll('button').find((item) => item.text().includes(text))
}

function installHttpWithSync(syncGet: (url: string, config?: { params?: Record<string, unknown> }) => Promise<{ data: unknown }>) {
  mocks.http.get.mockImplementation(async (url: string, config?: { params?: Record<string, unknown> }) => {
    if (url === '/api/online-products') {
      return { data: { list: state.rows, total: state.total } }
    }
    if (url.includes('/count-by-filter')) {
      return { data: { stats: {}, total: state.total, filteredTotal: state.total } }
    }
    if (url.includes('/stats')) return { data: { stats: {}, total: state.total } }
    if (url.includes('/overview')) return { data: { onsale: 1 } }
    return syncGet(url, config)
  })
}

describe('OnlineProductsView 按钮清理/文案与后台同步任务', () => {
  let wrapper: ReturnType<typeof mountView> | null = null

  beforeEach(() => {
    sessionStorage.clear()
    resetTaskRegistryForTests()
    vi.clearAllMocks()
    setupHttp()
    state.rows = [makeOnlineItem(1), makeOnlineItem(2)]
    state.total = 2
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    vi.useRealTimers()
    vi.restoreAllMocks()
    document.body.innerHTML = ''
  })

  it('更多菜单只剩 7 项且无改价格库存/价格明细；行内改价与价格列明细仍在', async () => {
    wrapper = mountView()
    await flushPromises()
    await wrapper.find('tbody tr .more-btn').trigger('click')
    await flushPromises()
    const items = Array.from(document.body.querySelectorAll('.more-menu a')).map((node) => node.textContent?.trim())
    expect(items).toHaveLength(7)
    expect(items).toEqual(['改属性', '同步', '监控', '复制草稿（到采集箱）', '归档', '查看详情', '删除商品（仅本地）'])
    expect(items).not.toContain('改价格库存')
    expect(items).not.toContain('价格明细')

    const priceBtn = wrapper.findAll('tbody tr')[0].findAll('.actions button').find((btn) => btn.text().trim() === '改价')
    expect(priceBtn).toBeTruthy()
    await priceBtn!.trigger('click')
    await flushPromises()
    expect(wrapper.find('.dialog').text()).toContain('快速修改价格与库存')
    await wrapper.findAll('.dialog-foot button').find((btn) => btn.text().includes('取消'))!.trigger('click')
    await flushPromises()

    const detailBtn = wrapper.findAll('tbody tr')[0].findAll('.detail-entry').find((btn) => btn.text().trim() === '明细')
    expect(detailBtn).toBeTruthy()
    await detailBtn!.trigger('click')
    await flushPromises()
    expect(wrapper.findComponent({ name: 'PriceDetailDialog' }).exists()).toBe(true)
  })

  it('批量编辑文案标明本地状态/覆盖备注，批量删除确认说明仅删本地', async () => {
    wrapper = mountView()
    await flushPromises()
    await rowCheckboxes(wrapper)[0].setValue(true)
    await flushPromises()
    await findButton(wrapper, '批量操作')!.trigger('click')
    await flushPromises()
    await wrapper.findAll('.batch-menu .batch-item').find((btn) => btn.text().includes('批量编辑'))!.trigger('click')
    await flushPromises()
    const batchDialog = wrapper.find('.dialog')
    expect(batchDialog.text()).toContain('仅本地状态，不推 Ozon')
    expect(batchDialog.text()).toContain('覆盖')
    expect(batchDialog.text()).not.toContain('追加备注内容')
    expect(batchDialog.find('textarea').attributes('placeholder')).toContain('覆盖')
    await wrapper.findAll('.dialog-foot button').find((btn) => btn.text().includes('取消'))!.trigger('click')
    await flushPromises()

    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    await findButton(wrapper, '批量操作')!.trigger('click')
    await flushPromises()
    await wrapper.findAll('.batch-menu .batch-item').find((btn) => btn.text().includes('批量删除'))!.trigger('click')
    await flushPromises()
    expect(confirmSpy).toHaveBeenCalledTimes(1)
    const message = String(confirmSpy.mock.calls[0][0])
    expect(message).toContain('仅删除本地记录')
    expect(message).toContain('Ozon 商品不受影响')
    expect(message).toContain('同步后会重新出现')
  })

  it('改价弹窗只改备注/分组不调用价格库存接口与 /sync', async () => {
    wrapper = mountView()
    await flushPromises()
    const priceBtn = wrapper.findAll('tbody tr')[0].findAll('.actions button').find((btn) => btn.text().trim() === '改价')
    await priceBtn!.trigger('click')
    await flushPromises()
    const note = wrapper.findAll('.dialog textarea').find((el) => !(el.element as HTMLTextAreaElement).disabled)
    await note!.setValue('只改备注')
    await wrapper.findAll('.dialog-foot button').find((btn) => btn.text().includes('保存修改'))!.trigger('click')
    await flushPromises()
    expect(mocks.http.put).toHaveBeenCalledWith('/api/online-products/1', expect.objectContaining({ note: '只改备注' }))
    expect(mocks.http.put.mock.calls.some(([url]) => String(url).includes('/price') || String(url).includes('/stock'))).toBe(false)
    expect(mocks.http.post.mock.calls.some(([url]) => String(url).includes('/sync'))).toBe(false)
  })

  it('两个同步按钮独立 job 状态：进度轮询、互不干扰、完成自动刷新与 toast 汇总', async () => {
    vi.useFakeTimers()
    let pollCount = 0
    let postCalls = 0
    mocks.http.post.mockImplementation(async (url: string) => {
      if (url === '/api/online-products/sync-jobs') {
        postCalls += 1
        return { data: makeSyncJob({ jobId: `job-${postCalls}`, kind: postCalls === 1 ? 'products' : 'ratings' }) }
      }
      return { data: {} }
    })
    installHttpWithSync(async (url) => {
      if (url === '/api/online-products/sync-jobs/latest') return { data: null }
      if (url === '/api/online-products/sync-jobs/job-1') {
        pollCount += 1
        if (pollCount === 1) {
          return { data: makeSyncJob({ jobId: 'job-1', kind: 'products', status: 'running', total: 10, processed: 3, percent: 30 }) }
        }
        return {
          data: makeSyncJob({
            jobId: 'job-1', kind: 'products', status: 'succeeded', total: 10, processed: 10, percent: 100,
            inserted: 4, updated: 6, failed: 0, finishedAt: '2026-12-17 10:00:12',
          }),
        }
      }
      if (url === '/api/online-products/sync-jobs/job-2') {
        return { data: makeSyncJob({ jobId: 'job-2', kind: 'ratings', status: 'running', total: 4, processed: 1, percent: 25 }) }
      }
      return { data: null }
    })
    wrapper = mountView()
    await flushPromises()

    const productsBtn = findButton(wrapper, '同步产品')!
    const ratingsBtn = findButton(wrapper, '同步内容评级')!
    expect(productsBtn.attributes('disabled')).toBeUndefined()
    await productsBtn.trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledWith('/api/online-products/sync-jobs', { kind: 'products' })
    expect(findButton(wrapper, '同步中 3/10（30%）')).toBeTruthy()
    expect(wrapper.findAll('.sync-btn')[0].attributes('disabled')).toBeDefined()
    // 另一按钮独立状态：不禁用、不显示同步中
    expect(wrapper.findAll('.sync-btn')[1].attributes('disabled')).toBeUndefined()
    expect(wrapper.findAll('.sync-btn')[1].text()).toContain('同步内容评级')

    const listCallsBefore = mocks.http.get.mock.calls.filter(([url]) => url === '/api/online-products').length
    const countCallsBefore = mocks.http.get.mock.calls.filter(([url]) => String(url).includes('/count-by-filter')).length
    const overviewCallsBefore = mocks.http.get.mock.calls.filter(([url]) => String(url).includes('/overview')).length

    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(mocks.http.get.mock.calls.some(([url]) => url === '/api/online-products/sync-jobs/job-1')).toBe(true)
    expect(mocks.http.get.mock.calls.filter(([url]) => url === '/api/online-products').length).toBeGreaterThan(listCallsBefore)
    expect(mocks.http.get.mock.calls.filter(([url]) => String(url).includes('/count-by-filter')).length).toBeGreaterThan(countCallsBefore)
    expect(mocks.http.get.mock.calls.filter(([url]) => String(url).includes('/overview')).length).toBeGreaterThan(overviewCallsBefore)
    expect(mocks.toast.mock.calls.some(([text, level]) => String(text).includes('处理 10/10')
      && String(text).includes('新增 4') && String(text).includes('更新 6') && String(text).includes('失败 0')
      && level === 'success')).toBe(true)
    expect(findButton(wrapper, '同步产品')).toBeTruthy()

    // 另一个按钮可独立启动自己的 job 并轮询
    await findButton(wrapper, '同步内容评级')!.trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledWith('/api/online-products/sync-jobs', { kind: 'ratings' })
    expect(findButton(wrapper, '同步中 1/4（25%）')).toBeTruthy()
    expect(mocks.http.get.mock.calls.some(([url]) => url === '/api/online-products/sync-jobs/job-2')).toBe(true)
  })

  it('partial/failed 终态用 warning/error 提示原因并支持手动重试新任务', async () => {
    mocks.http.post
      .mockResolvedValueOnce({ data: makeSyncJob({ jobId: 'job-p', kind: 'products', status: 'running' }) })
      .mockResolvedValueOnce({ data: makeSyncJob({ jobId: 'job-f', kind: 'products', status: 'running' }) })
    installHttpWithSync(async (url) => {
      if (url === '/api/online-products/sync-jobs/latest') return { data: null }
      if (url === '/api/online-products/sync-jobs/job-p') {
        return {
          data: makeSyncJob({
            jobId: 'job-p', kind: 'products', status: 'partial', total: 5, processed: 5, percent: 100,
            inserted: 2, updated: 1, failed: 2, error: '第 2 批详情获取失败',
          }),
        }
      }
      if (url === '/api/online-products/sync-jobs/job-f') {
        return {
          data: makeSyncJob({
            jobId: 'job-f', kind: 'products', status: 'failed', total: 5, processed: 5, percent: 100,
            failed: 5, error: 'Ozon 认证失败',
          }),
        }
      }
      return { data: null }
    })
    wrapper = mountView()
    await flushPromises()
    await findButton(wrapper, '同步产品')!.trigger('click')
    await flushPromises()
    expect(mocks.toast.mock.calls.some(([text, level]) => String(text).includes('部分完成')
      && String(text).includes('第 2 批详情获取失败') && level === 'warning')).toBe(true)
    expect(findButton(wrapper, '重试同步产品')).toBeTruthy()

    await findButton(wrapper, '重试同步产品')!.trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledTimes(2)
    expect(mocks.http.post.mock.calls[1]).toEqual(['/api/online-products/sync-jobs', { kind: 'products' }])
    expect(mocks.http.get.mock.calls.some(([url]) => url === '/api/online-products/sync-jobs/job-f')).toBe(true)
    expect(mocks.toast.mock.calls.some(([text, level]) => String(text).includes('同步产品失败')
      && String(text).includes('Ozon 认证失败') && level === 'error')).toBe(true)
  })

  it('onMounted 读取 latest：运行中任务恢复轮询与按钮进度，终态只展示摘要不轮询', async () => {
    const getUrls: string[] = []
    mocks.http.get.mockImplementation(async (url: string, config?: { params?: Record<string, unknown> }) => {
      getUrls.push(url)
      if (url === '/api/online-products') return { data: { list: state.rows, total: state.total } }
      if (url.includes('/count-by-filter')) return { data: { stats: {}, total: state.total, filteredTotal: state.total } }
      if (url.includes('/stats')) return { data: { stats: {}, total: state.total } }
      if (url.includes('/overview')) return { data: { onsale: 1 } }
      if (url === '/api/online-products/sync-jobs/latest') {
        const kind = config?.params?.kind
        if (kind === 'products') {
          return {
            data: makeSyncJob({
              jobId: 'job-restored', kind: 'products', status: 'running', total: 20, processed: 5, percent: 25,
            }),
          }
        }
        return {
          data: makeSyncJob({
            jobId: 'job-old', kind: 'ratings', status: 'succeeded', total: 10, processed: 10, percent: 100,
            updated: 9, unrated: 1, failed: 0, finishedAt: '2026-12-17 10:00:10',
          }),
        }
      }
      if (url === '/api/online-products/sync-jobs/job-restored') {
        return { data: makeSyncJob({ jobId: 'job-restored', kind: 'products', status: 'running', total: 20, processed: 5, percent: 25 }) }
      }
      return { data: null }
    })
    wrapper = mountView()
    await flushPromises()
    expect(mocks.http.get.mock.calls.some(([url, config]) => url === '/api/online-products/sync-jobs/latest'
      && config?.params?.kind === 'products')).toBe(true)
    expect(mocks.http.get.mock.calls.some(([url, config]) => url === '/api/online-products/sync-jobs/latest'
      && config?.params?.kind === 'ratings')).toBe(true)
    expect(getUrls).toContain('/api/online-products/sync-jobs/job-restored')
    expect(getUrls).not.toContain('/api/online-products/sync-jobs/job-old')
    expect(findButton(wrapper, '同步中 5/20（25%）')).toBeTruthy()
    expect(findButton(wrapper, '同步中 5/20（25%）')!.attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('同步评级上次：成功')
  })

  it('任务面板把 interrupted 显示为已中断/待核对', async () => {
    const task = createOptimizeTask({
      source: 'list', ids: [1], items: [{ id: 1 }], actions: [{ id: 1, flags: {} }], flags: {},
    })
    updateTask(task.taskId, { status: 'interrupted', groups: [], total: 1 })
    wrapper = mountView()
    await flushPromises()
    await findButton(wrapper, '进行中任务')!.trigger('click')
    await flushPromises()
    expect(wrapper.find('.task-panel').text()).toContain('已中断/待核对')
  })

  it('勾选后点同步产品只传所选 ids（跨店保留），按钮文案/提示显示所选数量', async () => {
    state.rows = [
      makeOnlineItem(1, { store: '店铺甲', storeId: 's1' }),
      makeOnlineItem(2, { store: '店铺甲', storeId: 's1' }),
      makeOnlineItem(3, { store: '店铺乙', storeId: 's2' }),
    ]
    state.total = 3
    installHttpWithSync(async (url, config) => {
      if (url === '/api/online-products/sync-jobs/latest') return { data: null }
      if (url === '/api/online-products/store-options') return { data: { list: [], totalStores: 0, syncableStores: 0, unboundProductCount: 0 } }
      return { data: null }
    })
    mocks.http.post.mockImplementation(async (url: string) => {
      if (url === '/api/online-products/sync-jobs') {
        return {
          data: makeSyncJob({
            jobId: 'job-selected', kind: 'products', status: 'succeeded', total: 2, processed: 2, percent: 100,
            updated: 2, inserted: 0, failed: 0, finishedAt: '2026-12-17 10:00:03',
            result: { request: { ids: [1, 3] }, stores: [] },
          }),
        }
      }
      return { data: {} }
    })
    wrapper = mountView()
    await flushPromises()
    const boxes = rowCheckboxes(wrapper)
    await boxes[0].setValue(true)
    await boxes[2].setValue(true)
    await flushPromises()
    const selectedBtn = findButton(wrapper, '同步所选（2）')!
    expect(selectedBtn).toBeTruthy()
    expect(selectedBtn.attributes('title')).toContain('仅后台同步所选 2 件商品')
    expect(selectedBtn.attributes('title')).toContain('不做孤儿清理')
    // 同步内容评级同样显示所选语义，避免误触全量
    expect(findButton(wrapper, '同步所选评级（2）')).toBeTruthy()

    await selectedBtn.trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledWith('/api/online-products/sync-jobs', { kind: 'products', ids: [1, 3] })
    expect(mocks.toast.mock.calls.some(([text]) => String(text).includes('同步所选（2 件）完成') && String(text).includes('更新 2'))).toBe(true)
    // 完成后刷新保留当前页勾选
    expect(wrapper.find('.footer').text()).toContain('本页已选 2 条')
  })

  it('勾选后点同步内容评级只传所选 ids；未勾选时保持全量参数', async () => {
    state.rows = [makeOnlineItem(1), makeOnlineItem(2)]
    state.total = 2
    installHttpWithSync(async (url) => {
      if (url === '/api/online-products/sync-jobs/latest') return { data: null }
      if (url === '/api/online-products/store-options') return { data: { list: [], totalStores: 0, syncableStores: 0, unboundProductCount: 0 } }
      return { data: null }
    })
    mocks.http.post.mockImplementation(async (url: string, payload?: Record<string, unknown>) => {
      if (url === '/api/online-products/sync-jobs') {
        const ids = Array.isArray(payload?.ids) ? payload!.ids as number[] : []
        return {
          data: makeSyncJob({
            jobId: ids.length ? 'job-ratings-selected' : 'job-ratings-full',
            kind: 'ratings', status: 'succeeded', total: ids.length || 2, processed: ids.length || 2, percent: 100,
            updated: ids.length || 2, failed: 0, finishedAt: '2026-12-17 10:00:02',
            result: ids.length ? { request: { ids } } : {},
          }),
        }
      }
      return { data: {} }
    })
    wrapper = mountView()
    await flushPromises()
    await rowCheckboxes(wrapper)[1].setValue(true)
    await flushPromises()
    await findButton(wrapper, '同步所选评级（1）')!.trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledWith('/api/online-products/sync-jobs', { kind: 'ratings', ids: [2] })
  })

  it('任务终态只刷新一次计数（不重复 loadCounts），详情弹窗不再重复展示旧状态字段', async () => {
    state.rows = [makeOnlineItem(1, { status: 'onsale', statusLabel: '在售中' })]
    state.total = 1
    installHttpWithSync(async (url) => {
      if (url === '/api/online-products/sync-jobs/latest') return { data: null }
      if (url === '/api/online-products/store-options') return { data: { list: [], totalStores: 0, syncableStores: 0, unboundProductCount: 0 } }
      return { data: null }
    })
    mocks.http.post.mockResolvedValueOnce({
      data: makeSyncJob({
        jobId: 'job-refresh-once', kind: 'products', status: 'succeeded', total: 1, processed: 1, percent: 100,
        updated: 1, failed: 0, finishedAt: '2026-12-17 10:00:02',
      }),
    })
    wrapper = mountView()
    await flushPromises()
    mocks.http.get.mockClear()
    await findButton(wrapper, '同步产品')!.trigger('click')
    await flushPromises()
    expect(mocks.http.get.mock.calls.filter(([url]) => url === '/api/online-products').length).toBe(1)
    expect(mocks.http.get.mock.calls.filter(([url]) => String(url).includes('/count-by-filter')).length).toBe(1)
    expect(mocks.http.get.mock.calls.filter(([url]) => String(url).includes('/overview')).length).toBe(1)
    expect(mocks.http.get.mock.calls.filter(([url]) => String(url).includes('/store-options')).length).toBe(1)

    await wrapper.find('tbody tr .more-btn').trigger('click')
    await flushPromises()
    const detailLink = Array.from(document.querySelectorAll('.more-menu a')).find((a) => a.textContent?.includes('查看详情')) as HTMLElement
    detailLink.click()
    await flushPromises()
    const labels = wrapper.findAll('.detail-grid > div > span').map((node) => node.text().trim())
    expect(labels.filter((text) => text === '状态')).toHaveLength(0)
    expect(labels).toContain('状态与问题')
    expect(wrapper.find('.detail-status-block .product-status-cell.inline-mode').exists()).toBe(true)
  })
})

describe('OnlineProductsView 状态页签、同步商品状态、CSV 与详情内联', () => {
  let wrapper: ReturnType<typeof mountView> | null = null

  beforeEach(() => {
    sessionStorage.clear()
    vi.clearAllMocks()
    state.stats = {}
    setupHttp()
    state.rows = [
      makeOnlineItem(1, { status: 'onsale', statusLabel: '在售中' }),
      makeOnlineItem(2, {
        status: 'error',
        statusLabel: '错误',
        issueLevel: 'error',
        issueCount: 1,
        issues: [{
          level: 'error',
          levelLabel: '错误',
          code: 'UNKNOWN',
          field: 'images',
          titleZh: '图片',
          descriptionZh: null,
          suggestionZh: '核对主图/轮播图是否清晰、与商品一致且符合 Ozon 图片规范；修改后重新提交并同步状态',
          localized: false,
          original: { message: 'Ошибка изображения', description: '', params: [] },
        }],
        statusCheckedAt: '2026-12-17 10:05:00',
        statusStale: false,
        statusDetail: {
          rawStatus: 'failed',
          statusUpdatedAt: '2026-12-16T12:45:00Z',
          checkedAt: '2026-12-17 10:05:00',
          stale: false,
          availabilities: [],
          visibility: { hasPrice: true, hasStock: true },
        },
      }),
      makeOnlineItem(3, { status: 'not_updated', statusLabel: '未更新', statusCheckedAt: null, statusStale: true, staleReason: '尚未同步商品状态' }),
    ]
    state.total = 3
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    document.body.innerHTML = ''
  })

  it('新页签显示新桶计数；待修改按 status=needs_fix 筛选、错误按 status=error 筛选', async () => {
    state.stats = {
      onsale: 1, reviewing: 1, error: 1, rejected: 0, offline: 1, archived: 1,
      not_updated: 1, needs_fix: 1, stale: 2, ready: 0,
    }
    wrapper = mountView()
    await flushPromises()
    const tabTexts = wrapper.findAll('.tabs .tab').map((t) => t.text())
    for (const label of ['全部', '在售中', '审核中', '错误', '待修改', '已下架', '已归档', '未更新']) {
      expect(tabTexts.some((text) => text.includes(label))).toBe(true)
    }
    expect(tabTexts.find((text) => text.includes('待修改'))).toContain('(1)')

    mocks.http.get.mockClear()
    const needsFixTab = wrapper.findAll('.tabs .tab').find((t) => t.text().includes('待修改'))
    await needsFixTab!.trigger('click')
    await flushPromises()
    let listCall = mocks.http.get.mock.calls.filter(([url]) => url === '/api/online-products').pop()
    expect(listCall).toBeTruthy()
    expect(listCall![1].params.status).toBe('needs_fix')

    mocks.http.get.mockClear()
    const errorTab = wrapper.findAll('.tabs .tab').find((t) => t.text().trim().startsWith('错误'))
    await errorTab!.trigger('click')
    await flushPromises()
    listCall = mocks.http.get.mock.calls.filter(([url]) => url === '/api/online-products').pop()
    expect(listCall![1].params.status).toBe('error')
  })

  it('工具栏「同步商品状态」防重复并 toast 汇总检查/更新/失败/跳过与店铺中文原因，随后刷新列表与计数', async () => {
    let resolvePost: ((value: unknown) => void) | null = null
    mocks.http.post.mockImplementation((url: string) => {
      if (url === '/api/online-products/sync-status') {
        return new Promise((resolve) => { resolvePost = resolve })
      }
      return Promise.resolve({ data: {} })
    })
    wrapper = mountView()
    await flushPromises()
    const getCallsBefore = mocks.http.get.mock.calls.length
    const button = wrapper.findAll('.toolbar-left button').find((b) => b.text().includes('同步商品状态'))
    expect(button).toBeTruthy()
    await button!.trigger('click')
    await button!.trigger('click')
    expect(mocks.http.post).toHaveBeenCalledTimes(1)
    expect(mocks.http.post).toHaveBeenCalledWith('/api/online-products/sync-status', {})
    expect(button!.attributes('disabled')).toBeDefined()

    resolvePost!({
      data: {
        checked: 3,
        updated: 2,
        failed: 1,
        skipped: 1,
        finishedAt: '2026-12-17 10:10:00',
        storeSummary: [
          {
            storeId: 's1', storeName: '店铺甲', status: 'failed',
            checked: 1, updated: 0, failed: 1, skipped: 0,
            message: 'Ozon 凭证无效或未授权（HTTP 401），请在店铺管理检查 Client ID 与 API Key',
          },
        ],
      },
    })
    await flushPromises()
    const toastText = mocks.toast.mock.calls.map(([text]) => String(text)).join('\n')
    expect(toastText).toContain('检查 3')
    expect(toastText).toContain('更新 2')
    expect(toastText).toContain('失败 1')
    expect(toastText).toContain('跳过 1')
    expect(toastText).toContain('店铺甲')
    expect(toastText).toContain('Ozon 凭证无效')
    const urls = mocks.http.get.mock.calls.map(([url]) => String(url))
    expect(urls.slice(getCallsBefore)).toContain('/api/online-products')
    expect(urls.slice(getCallsBefore)).toContain('/api/online-products/count-by-filter')
    expect(urls.slice(getCallsBefore)).toContain('/api/online-products/overview')
    expect(wrapper.findAll('.toolbar-left button').find((b) => b.text().includes('同步商品状态'))!.attributes('disabled')).toBeUndefined()
  })

  it('导出 CSV 状态列输出中文标签并新增问题摘要列', async () => {
    const captured: string[] = []
    const OriginalBlob = globalThis.Blob
    class CaptureBlob {
      constructor(parts: unknown[]) {
        captured.push(parts.map((part) => String(part)).join(''))
      }
    }
    vi.stubGlobal('Blob', CaptureBlob as unknown as typeof Blob)
    const createUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:test')
    const revokeUrl = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined)
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined)
    try {
      wrapper = mountView()
      await flushPromises()
      const batchBtn = wrapper.findAll('button').find((b) => b.text().includes('批量操作'))
      await batchBtn!.trigger('click')
      const exportBtn = wrapper.findAll('button').find((b) => b.text().includes('导出 CSV'))
      await exportBtn!.trigger('click')
      await flushPromises()
      expect(captured.length).toBe(1)
      const csv = captured[0]
      expect(csv).toContain('问题摘要')
      expect(csv).toContain('错误1: 图片')
      expect(csv).toContain('错误')
      expect(csv).toContain('未更新')
      expect(csv).not.toContain(',error,')
      expect(createUrl).toHaveBeenCalled()
      expect(revokeUrl).toHaveBeenCalled()
      expect(clickSpy).toHaveBeenCalled()
    } finally {
      vi.unstubAllGlobals()
      createUrl.mockRestore()
      revokeUrl.mockRestore()
      clickSpy.mockRestore()
      void OriginalBlob
    }
  })

  it('详情弹窗展示“状态与问题”内联组件（中文徽章/标题/建议/原文）且不产生 Teleport 气泡', async () => {
    wrapper = mountView()
    await flushPromises()
    const moreBtn = wrapper.findAll('tbody tr')[1].find('.more-btn')
    await moreBtn.trigger('click')
    await flushPromises()
    const detailLink = Array.from(document.querySelectorAll('.more-menu a')).find((a) => a.textContent?.includes('查看详情')) as HTMLElement
    expect(detailLink).toBeTruthy()
    detailLink.click()
    await flushPromises()
    const dialog = wrapper.find('.dialog')
    expect(dialog.exists()).toBe(true)
    const text = dialog.text()
    expect(text).toContain('状态与问题')
    expect(text).toContain('错误')
    expect(text).toContain('图片')
    expect(text).toContain('核对主图/轮播图')
    expect(text).toContain('Ошибка изображения')
    expect(dialog.find('.detail-status-block .product-status-cell.inline-mode').exists()).toBe(true)
    expect(document.querySelector('.status-issue-pop')).toBeNull()
  })
})
