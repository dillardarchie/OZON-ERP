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

const state: { rows: ReturnType<typeof makeOnlineItem>[]; total: number; stats: Record<string, number> } = {
  rows: [],
  total: 0,
  stats: {},
}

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
    state.stats = {}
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
