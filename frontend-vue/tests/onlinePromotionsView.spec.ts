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
const StatusStub = defineComponent({
  name: 'ProductOptimizationStatus',
  props: { result: { type: Object, default: null }, retryDisabled: Boolean },
  emits: ['retry'],
  setup() { return () => h('div', { class: 'status-stub' }) },
})
const RatingStub = defineComponent({
  name: 'ContentRatingDialog',
  props: { item: { type: Object, required: true }, presentation: String, position: Object },
  emits: ['close', 'optimize', 'updated', 'enter', 'leave'],
  setup() { return () => h('div', { class: 'rating-stub' }) },
})
const PromotionDialogStub = defineComponent({
  name: 'PromotionDetailDialog',
  props: { item: { type: Object, required: true } },
  emits: ['close', 'exited'],
  setup(props) {
    return () => h('div', { class: 'promotion-dialog-stub', 'data-id': String((props.item as { id: number }).id) })
  },
})

function makeItem(id: number, overrides: Record<string, unknown> = {}) {
  return {
    id,
    ozonOfferId: `OFF-${id}`,
    ozonProductId: String(1000 + id),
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

const state: { rows: ReturnType<typeof makeItem>[]; total: number } = { rows: [], total: 0 }
let listGetCount = 0

function setupHttp() {
  listGetCount = 0
  mocks.http.get.mockImplementation(async (url: string) => {
    if (url === '/api/online-products') {
      listGetCount += 1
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
        BatchOptimizeDialog: BatchDialogStub,
        ProductOptimizationStatus: StatusStub,
        ContentRatingDialog: RatingStub,
        PriceDetailDialog: true,
        AttributeEditDialog: true,
        MaterialsAutofillDialog: true,
        PromotionDetailDialog: PromotionDialogStub,
      },
    },
  })
}

describe('OnlineProductsView 促销入口与价格口径', () => {
  let wrapper: ReturnType<typeof mountView> | null = null

  beforeEach(() => {
    sessionStorage.clear()
    vi.clearAllMocks()
    setupHttp()
    state.total = 2
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
  })

  it('状态列展示已参与促销活动入口（计数/title），退出后刷新列表并消失', async () => {
    state.rows = [
      makeItem(1, {
        ozonProductId: '1001',
        priceDetail: {
          currency: 'RUB',
          salePrice: 1200,
          oldPrice: 1500,
          promoPrice: null,
          minPrice: 1100,
          priceIndexColor: 'SUPER',
          marketingActions: [
            { title: '冬季大促', value: 10 },
            { title: '优惠码活动', value: 5 },
          ],
        },
      }),
      makeItem(2, {
        ozonProductId: '1002',
        priceDetail: {
          currency: 'CNY',
          salePrice: 500,
          oldPrice: 600,
          promoPrice: 480,
          autoActionEnabled: true,
          marketingActions: [],
        },
      }),
    ]
    wrapper = mountView()
    await flushPromises()
    const rows = wrapper.findAll('tbody tr')
    expect(rows).toHaveLength(2)

    const entry = rows[0].find('.promo-entry')
    expect(entry.exists()).toBe(true)
    expect(entry.text()).toContain('已参与促销活动')
    expect(entry.text()).toContain('（2）')
    expect(entry.text()).toContain('详情')
    expect(entry.attributes('title')).toContain('冬季大促')
    expect(entry.attributes('title')).toContain('优惠码活动')

    // 仅 auto_action_enabled 不冒充已参与促销活动
    expect(rows[1].find('.promo-entry').exists()).toBe(false)

    // 促销缺失不回落售价；SUPER 指数；币种按字段（RUB 而非 CNY）
    await rows[0].findAll('.bcs-price-foot button')[1].trigger('click')
    await flushPromises()
    const priceText = wrapper.findAll('tbody tr')[0].find('.price-col').text()
    expect(priceText).toContain('RUB')
    expect(priceText).not.toContain('CNY')
    expect(priceText).toContain('超有利')
    expect(priceText).toContain('--')

    // 点击入口打开促销弹窗
    await wrapper.findAll('tbody tr')[0].find('.promo-entry').trigger('click')
    await flushPromises()
    const dialog = wrapper.findComponent({ name: 'PromotionDetailDialog' })
    expect(dialog.exists()).toBe(true)
    expect(dialog.props('item').id).toBe(1)
    expect(dialog.find('.promotion-dialog-stub').attributes('data-id')).toBe('1')

    // 退出成功事件：用响应更新行 priceDetail 并刷新列表
    const updatedDetail = {
      currency: 'RUB',
      salePrice: 1200,
      oldPrice: 1500,
      promoPrice: null,
      minPrice: 1100,
      priceIndexColor: 'SUPER',
      marketingActions: [],
    }
    state.rows[0] = makeItem(1, { ozonProductId: '1001', priceDetail: updatedDetail })
    const beforeCount = listGetCount
    dialog.vm.$emit('exited', {
      requestId: 'req-1',
      status: 'succeeded',
      actionId: '71342',
      actionTitle: '冬季大促',
      exitMode: 'deactivate',
      message: '已退出促销活动：冬季大促',
      promotions: {
        itemId: 1,
        productId: '1001',
        offerId: 'OFF-1',
        title: '在线商品 1',
        currency: 'RUB',
        source: 'live',
        stale: false,
        degraded: false,
        message: '',
        syncedAt: '2026-12-17 13:20:00',
        participating: false,
        participatingCount: 0,
        promotions: [],
        priceBreakdown: {
          currency: 'RUB',
          sale: 1200,
          old: 1500,
          promo: null,
          min: 1100,
          minValidUntil: null,
          priceIndexColor: 'SUPER',
          priceIndexLabel: '超有利',
          commissionPercent: 0,
          commissionAmount: 0,
          saleSchema: '',
        },
      },
      priceDetail: updatedDetail,
    })
    await flushPromises()
    expect(listGetCount).toBeGreaterThan(beforeCount)
    expect(wrapper.findAll('tbody tr')[0].find('.promo-entry').exists()).toBe(false)
  })
})
