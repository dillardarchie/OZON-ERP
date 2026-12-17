import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn() },
  toast: vi.fn(),
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))

import PromotionDetailDialog from '../src/modules/online-products/components/PromotionDetailDialog.vue'

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

function makePromo(overrides: Record<string, unknown> = {}) {
  return {
    actionId: '71342',
    title: '冬季大促',
    actionType: 'DISCOUNT',
    isVoucher: false,
    discountType: 'PERCENT',
    discountValue: 10,
    dateFrom: '2026-12-10T00:00:00Z',
    dateTo: '2026-12-20T23:59:59Z',
    freezeDate: '',
    status: 'active',
    addMode: 'SELLER',
    actionPrice: 1080,
    maxActionPrice: 1100,
    alertMaxActionPrice: 1150,
    alertMaxActionPriceFailed: false,
    minSellerPrice: 1000,
    basePrice: 1200,
    oldPrice: 1500,
    currency: 'RUB',
    stock: null,
    source: 'actions_products',
    exitMode: 'deactivate',
    exitable: true,
    exitDisabledReason: '',
    ...overrides,
  }
}

function makeDetail(overrides: Record<string, unknown> = {}) {
  return {
    itemId: 1,
    productId: '1001',
    offerId: 'offer-1',
    title: '测试商品',
    storeId: 1,
    currency: 'RUB',
    source: 'live',
    stale: false,
    degraded: false,
    message: '',
    syncedAt: '2026-12-17 13:20:00',
    participating: true,
    participatingCount: 1,
    promotions: [makePromo()],
    priceBreakdown: {
      currency: 'RUB',
      sale: 1200,
      old: 1500,
      promo: 1180,
      min: 1100,
      minValidUntil: '2026-12-18 12:59',
      priceIndexColor: 'SUPER',
      priceIndexLabel: '超有利',
      commissionPercent: 10,
      commissionAmount: 120,
      saleSchema: 'FBO',
    },
    ...overrides,
  }
}

const item = {
  id: 1,
  title: '测试商品',
  sku: 'offer-1',
  ozonOfferId: 'offer-1',
  ozonProductId: '1001',
  store: '测试店铺',
}

let wrapper: ReturnType<typeof mount> | null = null

function mountDialog(detail = makeDetail()) {
  mocks.http.get.mockResolvedValue({ data: detail })
  wrapper = mount(PromotionDetailDialog, {
    props: { item },
    attachTo: document.body,
  })
  return wrapper
}

describe('PromotionDetailDialog 促销活动详情与退出', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.http.post.mockReset()
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
  })

  it('加载中显示提示，完成后渲染价格明细、活动卡片与 SUPER 指数', async () => {
    const pending = deferred<{ data: ReturnType<typeof makeDetail> }>()
    mocks.http.get.mockReturnValue(pending.promise)
    wrapper = mount(PromotionDetailDialog, { props: { item }, attachTo: document.body })
    expect(wrapper.text()).toContain('正在读取 Ozon 促销信息')
    expect(mocks.http.get).toHaveBeenCalledWith('/api/online-products/1/promotions', { params: { refresh: true } })
    pending.resolve({ data: makeDetail() })
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('促销活动详情')
    expect(text).toContain('测试商品')
    expect(text).toContain('1,200.00')
    expect(text).toContain('1,500.00')
    expect(text).toContain('1,180.00')
    expect(text).toContain('1,100.00')
    expect(text).toContain('RUB')
    expect(text).not.toContain('CNY')
    expect(wrapper.find('.index-badge.idx-super').text()).toBe('超有利')
    expect(text).toContain('冬季大促')
    expect(text).toContain('进行中')
    expect(text).toContain('折扣')
    expect(text).toContain('10%')
    expect(text).toContain('1,080.00 RUB')
    expect(wrapper.find('.exit-btn').attributes('disabled')).toBeUndefined()
  })

  it('币种按字段展示：缺失时标注币种未知，不默认 CNY；促销缺失显示 -- 不回落售价', async () => {
    const detail = makeDetail({
      currency: '',
      priceBreakdown: {
        currency: '',
        sale: 1200,
        old: null,
        promo: null,
        min: null,
        minValidUntil: null,
        priceIndexColor: 'COLOR_INDEX_RED',
        priceIndexLabel: '不利',
        commissionPercent: 0,
        commissionAmount: 0,
        saleSchema: '',
      },
    })
    wrapper = mountDialog(detail)
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('1,200.00（币种未知）')
    expect(text).not.toContain('CNY')
    expect(wrapper.findAll('.p-card')[2].text()).toContain('--')
    expect(wrapper.findAll('.p-card')[3].text()).toContain('--')
    expect(wrapper.find('.index-badge.idx-red').text()).toBe('不利')
  })

  it('缓存降级显示 stale 黄条与缓存时间，重试重新拉取', async () => {
    const stale = makeDetail({
      source: 'cache',
      stale: true,
      syncedAt: '2026-12-17 12:00:00',
      message: '实时获取失败，当前为 2026-12-17 12:00:00 的缓存数据',
    })
    wrapper = mountDialog(stale)
    await flushPromises()
    expect(wrapper.find('.stale-bar').exists()).toBe(true)
    expect(wrapper.find('.stale-bar').text()).toContain('2026-12-17 12:00:00')
    expect(wrapper.find('.stale-bar').text()).toContain('缓存')
    await wrapper.find('.stale-bar button').trigger('click')
    await flushPromises()
    expect(mocks.http.get).toHaveBeenCalledTimes(2)
  })

  it('无活动时显示暂无促销信息且保留价格明细', async () => {
    wrapper = mountDialog(makeDetail({ promotions: [], participating: false, participatingCount: 0 }))
    await flushPromises()
    expect(wrapper.text()).toContain('暂无促销信息')
    expect(wrapper.text()).toContain('销售价')
    expect(wrapper.text()).toContain('1,200.00')
  })

  it('详情失败（403）显示中文无权限原因并可重试', async () => {
    const err = Object.assign(new Error('forbidden'), { status: 403 })
    mocks.http.get.mockRejectedValueOnce(err).mockResolvedValueOnce({ data: makeDetail() })
    wrapper = mount(PromotionDetailDialog, { props: { item }, attachTo: document.body })
    await flushPromises()
    expect(wrapper.text()).toContain('获取失败')
    expect(wrapper.text()).toContain('无促销管理权限')
    await wrapper.find('.state.err button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('冬季大促')
  })

  it('退出二次确认：取消不发请求；boost 活动展示调价说明；cannot exit 禁用并显示原因', async () => {
    wrapper = mountDialog()
    await flushPromises()
    await wrapper.find('.exit-btn').trigger('click')
    expect(wrapper.find('.confirm-box').exists()).toBe(true)
    expect(wrapper.find('.confirm-box').text()).toContain('确认退出促销活动？')
    expect(wrapper.find('.confirm-box').text()).toContain('测试商品')
    expect(wrapper.find('.confirm-box').text()).toContain('冬季大促')
    expect(wrapper.find('.confirm-box').text()).toContain('Ozon 前台可能恢复为销售价/划线价展示')
    const cancelBtn = wrapper.findAll('.confirm-foot button').find((b) => b.text() === '取消')
    await cancelBtn!.trigger('click')
    expect(wrapper.find('.confirm-box').exists()).toBe(false)
    expect(mocks.http.post).not.toHaveBeenCalled()

    wrapper.unmount()
    const boost = makePromo({ title: '弹性加速', actionType: 'ELASTIC_BOOSTING', exitMode: 'price_raise', maxActionPrice: 1100 })
    wrapper = mountDialog(makeDetail({ promotions: [boost] }))
    await flushPromises()
    await wrapper.find('.exit-btn').trigger('click')
    expect(wrapper.find('.confirm-box').text()).toContain('≥ 1,100.00 RUB')
    expect(wrapper.find('.confirm-box').text()).toContain('将同步修改商品价格设置')
    wrapper.unmount()

    const frozen = makePromo({
      actionId: '888',
      title: '冻结活动',
      status: 'frozen',
      exitMode: 'unsupported',
      exitable: false,
      exitDisabledReason: '活动冻结中，暂不可退出',
    })
    wrapper = mountDialog(makeDetail({ promotions: [frozen] }))
    await flushPromises()
    const exitBtn = wrapper.find('.exit-btn')
    expect(exitBtn.attributes('disabled')).toBeDefined()
    expect(wrapper.find('.disabled-reason').text()).toContain('活动冻结中，暂不可退出')
    await exitBtn.trigger('click')
    expect(wrapper.find('.confirm-box').exists()).toBe(false)
  })

  it('确认退出调用 exitPromotion 正确参数、双击防重，成功后更新弹窗并 emit exited', async () => {
    wrapper = mountDialog()
    await flushPromises()
    await wrapper.find('.exit-btn').trigger('click')
    const pending = deferred<{ data: Record<string, unknown> }>()
    mocks.http.post.mockReturnValue(pending.promise)
    const confirmBtn = wrapper.find('.danger-solid')
    await confirmBtn.trigger('click')
    expect(wrapper.find('.danger-solid').text()).toContain('正在退出')
    await wrapper.find('.danger-solid').trigger('click')
    expect(mocks.http.post).toHaveBeenCalledTimes(1)
    const [url, payload] = mocks.http.post.mock.calls[0]
    expect(url).toBe('/api/online-products/1/promotions/exit')
    expect(typeof payload.requestId).toBe('string')
    expect(payload.requestId.length).toBeGreaterThan(0)
    expect(payload.actionId).toBe('71342')
    expect(payload.expectProductId).toBe('1001')
    expect(payload.expectActionTitle).toBe('冬季大促')
    expect(payload.confirmed).toBe(true)

    const exitResponse = {
      requestId: payload.requestId,
      status: 'succeeded',
      actionId: '71342',
      actionTitle: '冬季大促',
      exitMode: 'deactivate',
      message: '已退出促销活动：冬季大促',
      alreadyExited: false,
      promotions: makeDetail({ promotions: [], participating: false, participatingCount: 0 }),
      priceDetail: { currency: 'RUB', salePrice: 1200, marketingActions: [] },
    }
    pending.resolve({ data: exitResponse })
    await flushPromises()
    expect(mocks.toast).toHaveBeenCalledWith('已退出促销活动：冬季大促', 'success')
    expect(wrapper.text()).toContain('暂无促销信息')
    const emitted = wrapper.emitted('exited')
    expect(emitted).toBeTruthy()
    expect((emitted![0][0] as { requestId: string }).requestId).toBe(payload.requestId)
  })

  it('退出明确失败显示中文原因且状态不变、可再次操作', async () => {
    wrapper = mountDialog()
    await flushPromises()
    await wrapper.find('.exit-btn').trigger('click')
    mocks.http.post.mockRejectedValue(
      Object.assign(new Error('Ozon 未移除该商品（响应未包含该 product_id），退出失败'), { status: 502 }),
    )
    await wrapper.find('.danger-solid').trigger('click')
    await flushPromises()
    expect(wrapper.find('.exit-error').text()).toContain('未移除该商品')
    expect(wrapper.find('.promo-card').exists()).toBe(true)
    expect(wrapper.text()).toContain('冬季大促')
    expect(wrapper.emitted('exited')).toBeFalsy()
    expect(mocks.toast).toHaveBeenCalledWith(expect.stringContaining('退出失败'), 'error')
  })

  it('429 显示稍后重试，不自动重发写请求', async () => {
    wrapper = mountDialog()
    await flushPromises()
    await wrapper.find('.exit-btn').trigger('click')
    mocks.http.post.mockRejectedValue(Object.assign(new Error('rate limited'), { status: 429 }))
    await wrapper.find('.danger-solid').trigger('click')
    await flushPromises()
    expect(wrapper.find('.exit-error').text()).toContain('稍后重试')
    expect(mocks.http.post).toHaveBeenCalledTimes(1)
    expect(wrapper.find('.promo-card').exists()).toBe(true)
  })

  it('504 结果未知时回读确认：已退出按成功处理，未确认则提示稍后刷新且不自动重发', async () => {
    const stillPresent = makeDetail()
    const removed = makeDetail({ promotions: [], participating: false, participatingCount: 0 })
    mocks.http.get
      .mockResolvedValueOnce({ data: stillPresent })
      .mockResolvedValueOnce({ data: removed })
    wrapper = mount(PromotionDetailDialog, { props: { item }, attachTo: document.body })
    await flushPromises()
    await wrapper.find('.exit-btn').trigger('click')
    mocks.http.post.mockRejectedValue(Object.assign(new Error('退出结果未知'), { status: 504 }))
    await wrapper.find('.danger-solid').trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledTimes(1)
    expect(mocks.http.get).toHaveBeenCalledTimes(2)
    expect(mocks.toast).toHaveBeenCalledWith('已确认退出促销活动：冬季大促', 'success')
    expect(wrapper.emitted('exited')).toBeTruthy()
    expect(wrapper.text()).toContain('暂无促销信息')
    wrapper.unmount()

    // 回读仍显示活动：提示暂未确认，不自动重发
    mocks.http.get
      .mockResolvedValueOnce({ data: stillPresent })
      .mockResolvedValueOnce({ data: stillPresent })
    wrapper = mount(PromotionDetailDialog, { props: { item }, attachTo: document.body })
    await flushPromises()
    await wrapper.find('.exit-btn').trigger('click')
    mocks.http.post.mockClear()
    mocks.http.post.mockRejectedValue(Object.assign(new Error('退出结果未知'), { status: 504 }))
    await wrapper.find('.danger-solid').trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledTimes(1)
    expect(wrapper.find('.exit-error').text()).toContain('暂未确认退出，请稍后刷新')
    expect(wrapper.find('.promo-card').exists()).toBe(true)
    expect(wrapper.emitted('exited')).toBeFalsy()
  })

  it('平台分期/不可管理促销展示明确中文指引且不伪装成可退出折扣', async () => {
    const platform = makePromo({
      actionId: null,
      title: 'РК. Рассрочка 0-0-4',
      actionType: '',
      discountType: '',
      source: 'price_detail',
      exitMode: 'unsupported',
      exitable: false,
      exitDisabledReason: '该活动为 Ozon 平台分期（Рассрочка）促销，Seller API 未提供退出入口，不支持在 ERP 退出，请到 Ozon 卖家后台操作',
    })
    wrapper = mountDialog(makeDetail({ promotions: [platform], participatingCount: 1 }))
    await flushPromises()
    expect(wrapper.find('.promo-title').text()).toContain('Рассрочка')
    expect(wrapper.find('.promo-meta').text()).toContain('促销活动')
    expect(wrapper.find('.disabled-reason').text()).toContain('Ozon 卖家后台')
    expect(wrapper.find('.exit-btn').attributes('disabled')).toBeDefined()
    await wrapper.find('.exit-btn').trigger('click')
    expect(wrapper.find('.confirm-box').exists()).toBe(false)
  })
})
