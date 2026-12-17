import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { computed, defineComponent, h, inject, nextTick, onMounted, provide, reactive, type ComputedRef } from 'vue'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn() },
  toast: vi.fn(),
  route: { query: {} as Record<string, string> },
  toggleCalls: [] as Array<{ id: number; selected: boolean }>,
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))
vi.mock('vue-router', () => ({ useRoute: () => mocks.route }))

import ProductOptimizationStatus from '../src/modules/online-products/components/ProductOptimizationStatus.vue'
import ContentRatingDialog from '../src/modules/online-products/components/ContentRatingDialog.vue'
import BatchOptimizeDialog from '../src/modules/online-products/components/BatchOptimizeDialog.vue'
import OnlineProductsView from '../src/modules/online-products/views/OnlineProductsView.vue'
import ContentOptimizerView from '../src/modules/online-products/views/ContentOptimizerView.vue'
import { __resetScoreOptimizeRuntimeForTests } from '../src/modules/online-products/composables/useScoreOptimizeFlow'
import { resetTaskRegistryForTests } from '../src/modules/online-products/composables/scoreTaskStore'
import { scoreSyncLabel, scoreSyncNote, scoreSyncStateOf } from '../src/modules/online-products/utils/scoreFormat'
import type { ListingOptimizationStatus } from '../src/modules/online-products/types'

const AT = '2026-12-17 12:00:00'

function pendingStatus(overrides: Partial<ListingOptimizationStatus> = {}): ListingOptimizationStatus {
  return {
    status: 'done', at: AT, recordId: 10, scoreBefore: 59.5, scoreExpected: 77.5,
    scoreSynced: false, scoreSyncState: 'pending', scoreSyncDueAt: '2026-12-17 12:05:00',
    scoreSyncLastAt: null, scoreSyncError: '', ...overrides,
  }
}

function syncedStatus(actual = 70, overrides: Partial<ListingOptimizationStatus> = {}): ListingOptimizationStatus {
  return {
    status: 'done', at: AT, recordId: 10, scoreBefore: 59.5, scoreExpected: null,
    scoreSynced: true, scoreActual: actual, scoreSyncState: 'synced', ...overrides,
  }
}

function unchangedStatus(before = 59.5, overrides: Partial<ListingOptimizationStatus> = {}): ListingOptimizationStatus {
  return {
    status: 'done', at: AT, recordId: 10, scoreBefore: before, scoreExpected: null,
    scoreSynced: true, scoreActual: before, scoreSyncState: 'unchanged', ...overrides,
  }
}

function failedStatus(overrides: Partial<ListingOptimizationStatus> = {}): ListingOptimizationStatus {
  return pendingStatus({
    scoreSyncState: 'failed', scoreSyncLastAt: '2026-12-17 12:06:00',
    scoreSyncError: 'Ozon 查询限流，稍后自动重试。', ...overrides,
  })
}

describe('scoreFormat 同步状态纯函数', () => {
  it('区分 pending/failed/synced/unchanged 与旧字段兼容', () => {
    expect(scoreSyncStateOf(pendingStatus())).toBe('pending')
    expect(scoreSyncStateOf({ scoreSyncState: 'checking', scoreExpected: 77.5 })).toBe('pending')
    expect(scoreSyncStateOf(failedStatus())).toBe('failed')
    expect(scoreSyncStateOf(syncedStatus())).toBe('synced')
    expect(scoreSyncStateOf(unchangedStatus())).toBe('unchanged')
    expect(scoreSyncStateOf({ scoreSynced: true, scoreExpected: 70 })).toBe('synced')
    expect(scoreSyncStateOf({ scoreSynced: false, scoreExpected: 77.5 })).toBe('pending')
    expect(scoreSyncLabel('pending')).toBe('预计')
    expect(scoreSyncLabel('failed')).toBe('同步失败')
    expect(scoreSyncLabel('unchanged')).toBe('官方未变化')
    expect(scoreSyncNote('unchanged')).toBe('官方未变化')
  })
})

describe('ProductOptimizationStatus 悬浮信息', () => {
  let wrapper: ReturnType<typeof mount> | null = null

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    document.body.innerHTML = ''
  })

  async function hover(result: ListingOptimizationStatus) {
    wrapper = mount(ProductOptimizationStatus, { props: { result }, attachTo: document.body })
    await wrapper.find('.optimization-status').trigger('mouseenter')
    await nextTick()
    return document.body.querySelector('.opt-status-pop') as HTMLElement
  }

  it('pending 显示预计第二行、时间与再次优化；落定后第二行整行不渲染', async () => {
    let pop = await hover(pendingStatus())
    expect(pop.textContent).toContain('优化前评分：59.5')
    expect(pop.textContent).toContain('预计优化后：77.5（约 5 分钟同步官方）')
    expect(pop.textContent).toContain(`时间：${AT}`)
    expect(pop.textContent).toContain('可再次优化本商品')

    await wrapper!.setProps({ result: syncedStatus(70) })
    await nextTick()
    pop = document.body.querySelector('.opt-status-pop') as HTMLElement
    expect(pop.textContent).toContain('优化前评分：59.5')
    expect(pop.textContent).toContain(`时间：${AT}`)
    expect(pop.textContent).toContain('可再次优化本商品')
    expect(pop.textContent).not.toContain('优化后')
    expect(pop.textContent).not.toContain('预计')

    await wrapper!.setProps({ result: unchangedStatus(59.5) })
    await nextTick()
    pop = document.body.querySelector('.opt-status-pop') as HTMLElement
    expect(pop.textContent).toContain('优化前评分：59.5')
    expect(pop.textContent).not.toContain('优化后')
    expect(pop.textContent).not.toContain('预计')
  })

  it('failed 显示同步失败提示并可点击刷新重试', async () => {
    const pop = await hover(failedStatus())
    expect(pop.textContent).toContain('预计优化后：77.5（约 5 分钟同步官方）')
    expect(pop.textContent).toContain('同步失败')
    expect(pop.textContent).toContain('可点击刷新重试')
    const button = wrapper!.find('.opt-status-refresh')
    expect(button.exists()).toBe(true)
    await button.trigger('click')
    expect(wrapper!.emitted('refresh')).toHaveLength(1)
  })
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
    contentScore: 59.5,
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

describe('OnlineProductsView 预计分同步展示、轮询与刷新一致性', () => {
  const state: { rows: ReturnType<typeof makeOnlineItem>[]; total: number } = { rows: [], total: 0 }
  let statusItems: Array<{ id: number; contentScore?: number | null; optimizationStatus?: ListingOptimizationStatus | null }>
  let refreshResponse: Record<string, unknown>
  let wrapper: ReturnType<typeof mount> | null = null

  const BatchStub = defineComponent({
    name: 'BatchOptimizeDialog',
    props: { ids: Array, items: Array, retry: Boolean, taskId: String, source: String },
    emits: ['close', 'finished', 'refreshed'],
    setup() { return () => h('div', { class: 'batch-stub' }) },
  })
  const DialogStub = defineComponent({
    name: 'ContentRatingDialog',
    props: { item: Object, presentation: String, position: Object },
    emits: ['close', 'optimize', 'updated', 'enter', 'leave'],
    setup() { return () => h('div', { class: 'rating-dialog-stub' }) },
  })

  function setupHttp() {
    mocks.http.get.mockImplementation(async (url: string, config?: { params?: Record<string, string> }) => {
      if (url === '/api/online-products') {
        return { data: { list: state.rows, total: state.total } }
      }
      if (url.includes('/count-by-filter')) return { data: { stats: {}, total: state.total, filteredTotal: state.total } }
      if (url.includes('/stats')) return { data: { stats: {}, total: state.total } }
      if (url.includes('/overview')) return { data: {} }
      if (url === '/api/content-optimizer/score-sync/status') {
        const ids = String(config?.params?.ids || '').split(',').filter(Boolean).map(Number)
        return { data: { items: statusItems.filter(item => ids.includes(item.id)) } }
      }
      if (url.includes('/content-rating')) {
        if (config?.params?.refresh) return { data: refreshResponse }
        const row = state.rows.find(item => url.includes(`/online-products/${item.id}/content-rating`))
        return { data: row?.contentGroups ?? { rating: row?.contentScore ?? 0, groups: [], syncedAt: AT } }
      }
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
          BatchOptimizeDialog: BatchStub,
          ContentRatingDialog: DialogStub,
          PriceDetailDialog: true,
          AttributeEditDialog: true,
          MaterialsAutofillDialog: true,
        },
      },
    })
  }

  beforeEach(() => {
    vi.useFakeTimers()
    sessionStorage.clear()
    vi.clearAllMocks()
    statusItems = []
    refreshResponse = {}
    state.rows = []
    state.total = 0
    setupHttp()
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    vi.useRealTimers()
    document.body.innerHTML = ''
  })

  it('pending 环显示预计+标签；轮询落定后环切实际分、无预计标签，选择与筛选保持且无 pending 后停止轮询', async () => {
    state.rows = [makeOnlineItem(1, { contentScore: 59.5, optimizationStatus: pendingStatus() })]
    state.total = 1
    statusItems = [{ id: 1, contentScore: 70, optimizationStatus: syncedStatus(70) }]
    wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.ring-num').text()).toBe('77.5')
    expect(wrapper.find('.ring-expect').text()).toBe('预计')
    await wrapper.find('tbody input[type="checkbox"]').setValue(true)
    await flushPromises()
    expect(wrapper.find('.footer').text()).toContain('本页已选 1 条')

    const statusUrl = '/api/content-optimizer/score-sync/status'
    expect(mocks.http.get.mock.calls.filter(([url]) => url === statusUrl)).toHaveLength(0)
    await vi.advanceTimersByTimeAsync(30_000)
    await flushPromises()
    await flushPromises()

    const polls = mocks.http.get.mock.calls.filter(([url]) => url === statusUrl)
    expect(polls).toHaveLength(1)
    expect(polls[0][1]?.params?.ids).toBe('1')
    expect(wrapper.find('.ring-num').text()).toBe('70')
    expect(wrapper.find('.ring-expect').exists()).toBe(false)
    expect((wrapper.find('tbody input[type="checkbox"]').element as HTMLInputElement).checked).toBe(true)
    expect(wrapper.find('.footer').text()).toContain('本页已选 1 条')

    await vi.advanceTimersByTimeAsync(90_000)
    await flushPromises()
    expect(mocks.http.get.mock.calls.filter(([url]) => url === statusUrl)).toHaveLength(1)
  })

  it('unchanged 回读后环显示官方原分且不显示预计', async () => {
    state.rows = [makeOnlineItem(1, { contentScore: 59.5, optimizationStatus: unchangedStatus(59.5) })]
    state.total = 1
    wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.ring-num').text()).toBe('59.5')
    expect(wrapper.find('.ring-expect').exists()).toBe(false)
    expect(wrapper.find('.ring-level').exists()).toBe(true)
  })

  it('页面隐藏暂停轮询，恢复可见立即拉取状态', async () => {
    const original = Object.getOwnPropertyDescriptor(document, 'hidden')
    state.rows = [makeOnlineItem(1, { contentScore: 59.5, optimizationStatus: pendingStatus() })]
    state.total = 1
    statusItems = [{ id: 1, contentScore: 70, optimizationStatus: syncedStatus(70) }]
    wrapper = mountView()
    await flushPromises()
    const statusUrl = '/api/content-optimizer/score-sync/status'
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(90_000)
    await flushPromises()
    expect(mocks.http.get.mock.calls.filter(([url]) => url === statusUrl)).toHaveLength(0)
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    await flushPromises()
    expect(mocks.http.get.mock.calls.filter(([url]) => url === statusUrl)).toHaveLength(1)
    expect(wrapper.find('.ring-num').text()).toBe('70')
    if (original) Object.defineProperty(document, 'hidden', original)
  })

  it('failed 行显示同步失败与预计，点击刷新后落定并同步更新 contentScore/optimizationStatus', async () => {
    state.rows = [makeOnlineItem(1, { contentScore: 59.5, optimizationStatus: failedStatus() })]
    state.total = 1
    refreshResponse = {
      rating: 70,
      groups: [],
      syncedAt: AT,
      optimizationStatus: syncedStatus(70),
    }
    wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.ring-num').text()).toBe('77.5')
    expect(wrapper.find('.ring-expect').text()).toBe('同步失败')
    await wrapper.find('.opt-status-refresh').trigger('click')
    await flushPromises()
    expect(mocks.http.get).toHaveBeenCalledWith('/api/online-products/1/content-rating', { params: { refresh: true } })
    expect(wrapper.find('.ring-num').text()).toBe('70')
    expect(wrapper.find('.ring-expect').exists()).toBe(false)
    expect(state.rows[0].contentScore).toBe(70)
    expect(state.rows[0].optimizationStatus?.scoreSyncState).toBe('synced')
  })

  it('行内刷新在等待窗口保持预计并提示继续同步，落定后不再回落旧分或仍显示预计', async () => {
    state.rows = [makeOnlineItem(1, { contentScore: 59.5, optimizationStatus: pendingStatus() })]
    state.total = 1
    refreshResponse = {
      rating: 59.5, groups: [], syncedAt: AT,
      optimizationStatus: pendingStatus({ scoreSyncLastAt: '2026-12-17 12:01:00' }),
    }
    wrapper = mountView()
    await flushPromises()
    await wrapper.find('.ring-refresh').trigger('click')
    await flushPromises()
    expect(wrapper.find('.ring-num').text()).toBe('77.5')
    expect(mocks.toast.mock.calls.some(([text]) => String(text).includes('系统将继续自动同步'))).toBe(true)

    refreshResponse = {
      rating: 70, groups: [], syncedAt: AT,
      optimizationStatus: syncedStatus(70),
    }
    await wrapper.find('.ring-refresh').trigger('click')
    await flushPromises()
    expect(wrapper.find('.ring-num').text()).toBe('70')
    expect(wrapper.find('.ring-expect').exists()).toBe(false)
    expect(state.rows[0].contentScore).toBe(70)
    expect(state.rows[0].optimizationStatus?.scoreExpected).toBeNull()
  })

  it('多次优化后新记录状态立即替换旧预计，旧状态不再驱动列表', async () => {
    state.rows = [makeOnlineItem(1, { contentScore: 59.5, optimizationStatus: pendingStatus({ recordId: 1, scoreExpected: 77.5 }) })]
    state.total = 1
    wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('.ring-num').text()).toBe('77.5')
    state.rows = [makeOnlineItem(1, {
      contentScore: 59.5,
      optimizationStatus: pendingStatus({ recordId: 2, scoreExpected: 84 }),
    })]
    window.dispatchEvent(new Event('online-products:refresh'))
    await flushPromises()
    expect(wrapper.find('.ring-num').text()).toBe('84')
    expect(wrapper.find('.ring-expect').text()).toBe('预计')
  })

  it('卸载后清理轮询定时器', async () => {
    state.rows = [makeOnlineItem(1, { contentScore: 59.5, optimizationStatus: pendingStatus() })]
    state.total = 1
    wrapper = mountView()
    await flushPromises()
    const statusUrl = '/api/content-optimizer/score-sync/status'
    wrapper.unmount()
    wrapper = null
    await vi.advanceTimersByTimeAsync(120_000)
    await flushPromises()
    expect(mocks.http.get.mock.calls.filter(([url]) => url === statusUrl)).toHaveLength(0)
  })
})

describe('ContentRatingDialog 与最新行官方分同步', () => {
  it('行内缓存更新后弹窗总分随之更新', async () => {
    const base = {
      sku: 'SKU-1', rating: 59.5, syncedAt: AT,
      groups: [{ key: 'media', name: '图片和视频', rawName: '', weight: 45, rating: 50, score: 22.5,
        conditions: [], improveAttributes: [], improveAtLeast: 1 }],
    }
    const item = reactive({
      id: 1, sku: 'SKU-1', title: '商品一', contentScore: 59.5 as number | null,
      contentGroups: { ...base } as unknown,
    })
    mocks.http.get.mockResolvedValue({ data: {} })
    const wrapper = mount(ContentRatingDialog, { props: { item }, global: { stubs: { Teleport: true } } })
    await flushPromises()
    await nextTick()
    expect(wrapper.find('.ring-text').text()).toContain('59.5')
    item.contentScore = 70
    item.contentGroups = { ...base, rating: 70, syncedAt: '2026-12-17 12:05:00' }
    await nextTick()
    expect(wrapper.find('.ring-text').text()).toContain('70')
    expect(wrapper.find('.ring-text').text()).not.toContain('59.5')
    wrapper.unmount()
  })
})

describe('BatchOptimizeDialog 进度评分按同步状态展示', () => {
  const scopeItems = [1, 2, 3, 4].map(id => ({
    id, storeId: 's1', store: '店铺甲', sku: `SKU-${id}`, title: `商品${id}`, offerId: `OFF-${id}`,
  }))

  beforeEach(() => {
    sessionStorage.clear()
    resetTaskRegistryForTests()
    __resetScoreOptimizeRuntimeForTests()
    vi.clearAllMocks()
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/media/watermark/templates') return { data: { list: [] } }
      if (url === '/api/ai/models/purposes') return { data: { text: { model: 'm' }, image: { model: 'i' } } }
      if (url.startsWith('/api/content-optimizer/batch/progress/')) {
        return {
          data: {
            groupId: 'g1', status: 'finished', total: 4, done: 4, running: 0, skipped: 0, failed: 0,
            partial: 0, cancelled: 0, pending_submission: 0, items: [
              { id: 1, status: 'done', title: '商品1', ratingBefore: 59.5, scoreBefore: 59.5,
                scoreExpected: 77.5, scoreSynced: false, scoreSyncState: 'pending' },
              { id: 2, status: 'done', title: '商品2', ratingBefore: 59.5, ratingAfter: 70,
                scoreSynced: true, scoreActual: 70, scoreSyncState: 'synced' },
              { id: 3, status: 'done', title: '商品3', ratingBefore: 59.5, ratingAfter: null,
                scoreSynced: true, scoreActual: 59.5, scoreSyncState: 'unchanged' },
              { id: 4, status: 'done', title: '商品4', ratingBefore: 59.5, scoreBefore: 59.5,
                scoreExpected: 77.5, scoreSynced: false, scoreSyncState: 'failed', scoreSyncError: '同步失败原因' },
            ],
          },
        }
      }
      return { data: {} }
    })
    mocks.http.post.mockImplementation(async (url: string) => {
      if (url === '/api/content-optimizer/preflight') {
        return { data: { ready: true, checks: [], resolvedIds: [1, 2, 3, 4] } }
      }
      if (url === '/api/content-optimizer/batch') return { data: { groupId: 'g1', total: 4 } }
      return { data: {} }
    })
  })

  it('pending 显示预计，synced 显示实际分，unchanged 标官方未变化，failed 标预计+同步失败', async () => {
    const wrapper = mount(BatchOptimizeDialog, {
      props: { ids: [1, 2, 3, 4], items: scopeItems },
      global: { stubs: { AttributeCompletionDetails: true, AttributeGroupRating: true, MediaOptimizationDetails: true } },
    })
    await flushPromises()
    const start = wrapper.findAll('button').find(item => item.text().includes('确认并提交 Ozon'))
    expect(start).toBeTruthy()
    await start!.trigger('click')
    await flushPromises()
    await nextTick()
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('预计 77.5')
    expect(text).toContain('70')
    expect(text).toContain('官方未变化')
    expect(text).toContain('同步失败')
    const rows = wrapper.findAll('tbody tr').filter(row => row.find('.score').exists())
    expect(rows[0].find('.score').text()).toContain('预计 77.5')
    expect(rows[1].find('.score').text()).not.toContain('预计')
    expect(rows[2].find('.score').text()).toContain('官方未变化')
    expect(rows[3].find('.score').text()).toContain('同步失败')
    wrapper.unmount()
  })
})

const TableStub = defineComponent({
  name: 'ElTable',
  props: { data: { type: Array, default: () => [] } },
  emits: ['selection-change', 'row-click'],
  setup(props, { slots, expose }) {
    expose({
      toggleRowSelection: (row: { id: number }, selected: boolean) => {
        mocks.toggleCalls.push({ id: row.id, selected })
      },
    })
    provide('tableData', computed(() => props.data as any[]))
    return () => h('div', { class: 'el-table-stub' }, slots.default?.())
  },
})

const ColumnStub = defineComponent({
  name: 'ElTableColumn',
  props: { label: String, prop: String, width: [String, Number], minWidth: [String, Number] },
  setup(props, { slots }) {
    const data = inject<ComputedRef<any[]>>('tableData', computed(() => []))
    return () => h('div', { class: 'el-col-stub', 'data-label': props.label }, data.value.map((row, index) => h(
      'div',
      { class: 'el-cell-stub', key: index },
      slots.default ? slots.default({ row, $index: index }) : String(row?.[props.prop || ''] ?? ''),
    )))
  },
})

const CollapseStub = defineComponent({
  name: 'ElCollapse',
  props: { modelValue: { type: Array, default: () => [] } },
  emits: ['update:modelValue', 'change'],
  setup(_props, { emit, slots }) {
    onMounted(() => {
      emit('update:modelValue', ['history'])
      emit('change', ['history'])
    })
    return () => h('div', { class: 'el-collapse-stub' }, slots.default?.())
  },
})

const Passthrough = (name: string) => defineComponent({
  name,
  setup(_props, { slots }) { return () => h('div', slots.default?.()) },
})

describe('ContentOptimizerView 历史行同步状态口径', () => {
  beforeEach(() => {
    sessionStorage.clear()
    resetTaskRegistryForTests()
    __resetScoreOptimizeRuntimeForTests()
    vi.clearAllMocks()
    mocks.route.query = {}
    mocks.toggleCalls.length = 0
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/online-products') return { data: { list: [], total: 0 } }
      if (url === '/api/content-optimizer/history') {
        return {
          data: {
            items: [
              { id: 1, sku: 'P', title: '待同步', status: 'done', createdAt: AT, ratingBefore: 59.5,
                scoreBefore: 59.5, scoreExpected: 77.5, scoreSynced: false, scoreSyncState: 'pending' },
              { id: 2, sku: 'S', title: '已同步', status: 'done', createdAt: AT, ratingBefore: 59.5,
                ratingAfter: 70, scoreSynced: true, scoreActual: 70, scoreSyncState: 'synced' },
              { id: 3, sku: 'U', title: '未变化', status: 'done', createdAt: AT, ratingBefore: 59.5,
                ratingAfter: null, scoreSynced: true, scoreActual: 59.5, scoreSyncState: 'unchanged' },
              { id: 4, sku: 'F', title: '失败', status: 'done', createdAt: AT, ratingBefore: 59.5,
                scoreBefore: 59.5, scoreExpected: 77.5, scoreSynced: false, scoreSyncState: 'failed',
                scoreSyncError: 'Ozon 查询限流' },
            ],
          },
        }
      }
      return { data: {} }
    })
    mocks.http.post.mockResolvedValue({ data: {} })
  })

  it('历史表区分预计/已同步/官方未变化/同步失败', async () => {
    const wrapper = mount(ContentOptimizerView, {
      global: {
        stubs: {
          ElTable: TableStub,
          ElTableColumn: ColumnStub,
          ElCollapse: CollapseStub,
          ElCollapseItem: Passthrough('ElCollapseItem'),
          ElButton: Passthrough('ElButton'),
          ElSelect: Passthrough('ElSelect'),
          ElOption: true,
          ElTag: Passthrough('ElTag'),
          ElProgress: true,
          ElAlert: true,
          ElEmpty: true,
          ElSkeleton: true,
          ElDrawer: true,
          ElCheckbox: true,
          ScoreModuleCard: true,
          GapActionList: true,
          ScorePlanDrawer: true,
          BatchOptimizeDialog: true,
        },
        directives: { loading: () => undefined },
      },
    })
    await flushPromises()
    await flushPromises()
    const block = wrapper.find('.history-block').text()
    expect(block).toContain('预计 77.5')
    expect(block).toContain('已同步')
    expect(block).toContain('官方未变化')
    expect(block).toContain('同步失败')
    expect(wrapper.find('.history-rating[data-sync-state="unchanged"]').text()).toContain('官方未变化')
    expect(wrapper.find('.history-rating[data-sync-state="unchanged"]').text()).not.toContain('预计')
    expect(wrapper.find('.history-rating[data-sync-state="failed"]').text()).toContain('同步失败')
    wrapper.unmount()
  })
})
