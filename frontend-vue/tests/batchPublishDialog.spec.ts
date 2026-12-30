import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { deferred } from './helpers'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  toast: vi.fn(),
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))

import BatchPublishDialog from '../src/modules/publish/components/BatchPublishDialog.vue'
import {
  buildPublishTargets,
  mapStorePublishOptions,
  normalizeStockValue,
  recalculateAllocation,
  validatePublishAllocation,
  type BatchPublishOutcome,
  type BatchPublishPayload,
  type StorePublishOption,
} from '../src/modules/publish/composables/usePublishStores'

const TWO_STORES = [
  {
    id: 1,
    name: '莫斯科店',
    storeId: 'ozon-1001',
    currency: 'RUB',
    warehouses: [
      { warehouseId: 101, name: '主仓' },
      { warehouseId: 102, name: '备仓' },
    ],
    warehouseError: null,
    limits: { dailyRemain: 2, dailyLimit: 10, dailyUsage: 8 },
    limitError: null,
  },
  {
    id: 2,
    name: '圣彼得堡店',
    storeId: 'ozon-2002',
    currency: 'CNY',
    warehouses: [{ warehouseId: 201, name: '北方仓' }],
    warehouseError: null,
    limits: { dailyRemain: 10, dailyLimit: 20, dailyUsage: 10 },
    limitError: null,
  },
]

const ERROR_STORES = [
  TWO_STORES[0],
  {
    id: 3,
    name: '异常店',
    storeId: 'ozon-3003',
    currency: 'RUB',
    warehouses: [],
    warehouseError: '仓库接口超时',
    limits: null,
    limitError: '额度接口失败：未授权',
  },
]

function storeOption(overrides: Record<string, unknown> = {}): StorePublishOption {
  return {
    id: 1,
    name: '店A',
    storeId: 'ozon-1',
    currency: 'RUB',
    warehouses: [{ warehouseId: 101, name: '主仓' }],
    warehouseError: null,
    limits: { dailyRemain: 10, dailyLimit: 20 },
    limitError: null,
    checked: true,
    warehouseId: 101,
    stock: 5,
    count: 0,
    ...overrides,
  }
}

describe('usePublishStores 纯函数', () => {
  it('mapStorePublishOptions 默认全选、默认第一个仓库、库存 5、无仓库为空串', () => {
    const mapped = mapStorePublishOptions([
      { id: 1, name: '店A', storeId: 1001, warehouses: [{ warehouseId: 101, name: '主仓' }] },
      { id: 2, name: '店B', storeId: '2002', warehouseError: '失败' },
    ])
    expect(mapped[0]).toMatchObject({
      id: 1, name: '店A', storeId: '1001', currency: 'RUB',
      checked: true, warehouseId: 101, stock: 5, count: 0, warehouseError: null,
    })
    expect(mapped[1]).toMatchObject({
      id: 2, name: '店B', storeId: '2002', checked: true, warehouseId: '', stock: 5, count: 0,
      warehouseError: '失败', limits: null, limitError: null,
    })
  })

  it('库存语义：空=null，0=0，数字字符串转数字', () => {
    expect(normalizeStockValue('')).toBeNull()
    expect(normalizeStockValue(null)).toBeNull()
    expect(normalizeStockValue(undefined)).toBeNull()
    expect(normalizeStockValue(0)).toBe(0)
    expect(normalizeStockValue('0')).toBe(0)
    expect(normalizeStockValue('7')).toBe(7)
  })

  it('分配算法：quota_fill/average/full_copy/manual', () => {
    const stores = [
      storeOption({ id: 1, limits: { dailyRemain: 2, dailyLimit: 10 } }),
      storeOption({ id: 2, limits: { dailyRemain: 10, dailyLimit: 20 } }),
    ]
    recalculateAllocation(stores, 'quota_fill', 5)
    expect(stores.map(s => s.count)).toEqual([2, 3])
    expect(stores[0].count + stores[1].count).toBe(5)

    recalculateAllocation(stores, 'average', 5)
    expect(stores.map(s => s.count)).toEqual([3, 2])

    recalculateAllocation(stores, 'full_copy', 5)
    expect(stores.map(s => s.count)).toEqual([5, 5])

    stores[0].count = 4
    stores[1].count = 1
    recalculateAllocation(stores, 'manual', 5)
    expect(stores.map(s => s.count)).toEqual([4, 1])

    // 取消勾选后该店归零，其余店重算；全不选全部归零
    stores[1].checked = false
    recalculateAllocation(stores, 'quota_fill', 5)
    expect(stores.map(s => s.count)).toEqual([2, 0])
    stores[0].checked = false
    recalculateAllocation(stores, 'quota_fill', 5)
    expect(stores.map(s => s.count)).toEqual([0, 0])
  })

  it('buildPublishTargets：切片不重复 / full_copy 全量 / 库存空->null / 0->0', () => {
    const stores = [
      storeOption({ id: 1, name: '店A', count: 2, stock: 5, warehouseId: 101 }),
      storeOption({ id: 2, name: '店B', count: 2, stock: '', warehouseId: '' }),
    ]
    const ids = ['p1', 'p2', 'p3', 'p4']
    const slicing = buildPublishTargets(stores, 'manual', ids)
    expect(slicing).toEqual([
      { storeId: 1, storeName: '店A', warehouseId: 101, stock: 5, count: 2, itemIds: ['p1', 'p2'] },
      { storeId: 2, storeName: '店B', warehouseId: null, stock: null, count: 2, itemIds: ['p3', 'p4'] },
    ])

    const full = buildPublishTargets(stores, 'full_copy', ids)
    expect(full.map(t => t.itemIds)).toEqual([ids, ids])

    const zeroStock = buildPublishTargets([storeOption({ count: 1, stock: 0 })], 'manual', ['p1'])
    expect(zeroStock[0].stock).toBe(0)
  })

  it('validatePublishAllocation 拦截：未分配 / 超额 / 非法库存 / 有库存无仓库', () => {
    const base = [storeOption({ count: 5, stock: 5, warehouseId: 101 })]
    expect(validatePublishAllocation([storeOption({ count: 0 })], 'quota_fill', ['p1', 'p2'])).toContain('至少勾选一家店铺')
    expect(validatePublishAllocation([storeOption({ count: 3 })], 'manual', ['p1', 'p2'])).toContain('超出了已勾选商品数')
    expect(validatePublishAllocation([storeOption({ count: 2, stock: -1 })], 'manual', ['p1', 'p2'])).toContain('非负整数')
    expect(validatePublishAllocation([storeOption({ count: 2, stock: 1.5 })], 'manual', ['p1', 'p2'])).toContain('非负整数')
    const noWarehouse = [storeOption({ count: 2, stock: 5, warehouseId: '' })]
    expect(validatePublishAllocation(noWarehouse, 'manual', ['p1', 'p2'])).toContain('请先选择发货仓库')
    const zeroNoWarehouse = [storeOption({ count: 2, stock: 0, warehouseId: '' })]
    expect(validatePublishAllocation(zeroNoWarehouse, 'manual', ['p1', 'p2'])).toContain('请先选择发货仓库')
    // 清空库存 -> 不设库存，允许无仓库
    const emptyStock = [storeOption({ count: 2, stock: '', warehouseId: '' })]
    expect(validatePublishAllocation(emptyStock, 'manual', ['p1', 'p2'])).toBeNull()
    // full_copy 不按商品数判超额
    expect(validatePublishAllocation(base, 'full_copy', ['p1', 'p2'])).toBeNull()
  })
})

describe('BatchPublishDialog 共享弹窗', () => {
  const wrappers: Array<ReturnType<typeof mount>> = []

  function mountDialog(props: Record<string, unknown> = {}) {
    const wrapper = mount(BatchPublishDialog, {
      props: {
        visible: true,
        itemIds: ['p1', 'p2', 'p3'],
        submitHandler: vi.fn(async () => ({ ok: true })),
        ...props,
      },
      global: { stubs: { Teleport: true } },
    })
    wrappers.push(wrapper)
    return wrapper
  }

  beforeEach(() => {
    vi.clearAllMocks()
    mocks.http.get.mockResolvedValue({ data: { stores: TWO_STORES } })
  })

  afterEach(() => {
    wrappers.splice(0).forEach(w => w.unmount())
  })

  it('打开时实时请求 stores-publish-options（120s 超时），加载中提示后渲染两店仓库/额度/默认库存 5', async () => {
    const pending = deferred<{ data: { stores: unknown[] } }>()
    mocks.http.get.mockReturnValueOnce(pending.promise)
    const wrapper = mountDialog()
    await flushPromises()

    expect(mocks.http.get).toHaveBeenCalledWith('/api/publish/stores-publish-options', { timeout: 120000 })
    expect(wrapper.find('.pub-table').text()).toContain('正在拉取各店铺实时仓库与上品配额…')

    pending.resolve({ data: { stores: TWO_STORES } })
    await flushPromises()

    const tableText = wrapper.find('.pub-table').text()
    expect(tableText).toContain('莫斯科店')
    expect(tableText).toContain('ozon-1001')
    expect(tableText).toContain('RUB')
    expect(tableText).toContain('圣彼得堡店')
    expect(tableText).toContain('ozon-2002')
    expect(tableText).toContain('CNY')
    expect(tableText).toContain('今日剩')
    expect(tableText).toContain('/ 上限 10')

    const mskSelect = wrapper.find('select[aria-label="莫斯科店 发货仓库"]')
    expect((mskSelect.element as HTMLSelectElement).value).toBe('101')
    expect(mskSelect.findAll('option').map(o => o.text())).toEqual(['主仓', '备仓'])
    const mskStock = wrapper.find('input[aria-label="莫斯科店 初始库存"]')
    expect((mskStock.element as HTMLInputElement).value).toBe('5')
    const spbStock = wrapper.find('input[aria-label="圣彼得堡店 初始库存"]')
    expect((spbStock.element as HTMLInputElement).value).toBe('5')

    // 配额上满默认：店1剩 2，店2剩 10 -> 店1分 2，店2分 1
    const counts = wrapper.findAll('input[aria-label$="分配款数"]').map(i => (i.element as HTMLInputElement).value)
    expect(counts).toEqual(['2', '1'])
    expect(wrapper.find('.pub-summary-banner').text()).toContain('已勾选商品3')
  })

  it('展示 warehouseError / limitError 标签与无可用仓库选项', async () => {
    mocks.http.get.mockResolvedValue({ data: { stores: ERROR_STORES } })
    const wrapper = mountDialog({ itemIds: ['p1'] })
    await flushPromises()

    const text = wrapper.find('.pub-table').text()
    expect(text).toContain('暂无可用仓库')
    expect(text).toContain('仓库接口超时')
    expect(text).toContain('无法读取额度')
    expect(text).toContain('额度接口失败：未授权')
  })

  it('无店铺显示空态且确认按钮禁用；刷新按钮重新请求 options', async () => {
    mocks.http.get.mockResolvedValueOnce({ data: { stores: [] } })
    const wrapper = mountDialog()
    await flushPromises()
    expect(wrapper.find('.pub-table').text()).toContain('暂无可用店铺')
    const submitBtn = wrapper.find('.pub-submit-btn')
    expect(submitBtn.attributes('disabled')).toBeDefined()

    mocks.http.get.mockResolvedValueOnce({ data: { stores: TWO_STORES } })
    await wrapper.find('.pub-refresh-btn').trigger('click')
    await flushPromises()
    expect(mocks.http.get).toHaveBeenCalledTimes(2)
    expect(wrapper.find('.pub-table').text()).toContain('莫斯科店')
    expect(wrapper.find('.pub-submit-btn').attributes('disabled')).toBeUndefined()
  })

  it('4 种分配模式与手动超额/超额度告警及按钮禁用', async () => {
    const wrapper = mountDialog({ itemIds: ['p1', 'p2', 'p3', 'p4', 'p5'] })
    await flushPromises()
    const counts = () => wrapper.findAll('input[aria-label$="分配款数"]').map(i => Number((i.element as HTMLInputElement).value))
    const modeBtn = (label: string) => wrapper.findAll('.mode-tab').find(b => b.text().includes(label))!

    // 默认 quota_fill: 店A 剩 2 -> 2，店B 剩 10 -> 3
    expect(counts()).toEqual([2, 3])

    await modeBtn('平均分配').trigger('click')
    expect(counts()).toEqual([3, 2])
    expect(wrapper.find('.pub-summary-banner').text()).toContain('剩余未分0')

    await modeBtn('全量铺货').trigger('click')
    expect(counts()).toEqual([5, 5])
    expect(wrapper.find('input[aria-label="莫斯科店 分配款数"]').attributes('disabled')).toBeDefined()
    expect(wrapper.find('.pub-summary-banner').text()).not.toContain('剩余未分')
    expect(wrapper.find('.pub-submit-btn').attributes('disabled')).toBeUndefined()

    await modeBtn('手动微调').trigger('click')
    const countInputs = wrapper.findAll('input[aria-label$="分配款数"]')
    await countInputs[0].setValue(6)
    await countInputs[1].setValue(0)
    expect(wrapper.find('.alert-strip.danger').text()).toContain('超过了已勾选商品数')
    expect(wrapper.find('.pub-submit-btn').attributes('disabled')).toBeDefined()

    await countInputs[0].setValue(3)
    // 店A 今日剩余 2，分 3 -> 超额度 warning
    expect(wrapper.find('.alert-strip.warning').text()).toContain('今日剩余额度')
    expect(countInputs[0].classes()).toContain('over-quota')
    expect(wrapper.find('.pub-submit-btn').attributes('disabled')).toBeUndefined()

    await countInputs[0].setValue(2)
    expect(wrapper.find('.alert-strip.warning').exists()).toBe(false)
  })

  it('初始库存留空=null、0=0；非空无仓库或负数被前端拦截并提示', async () => {
    const submitHandler = vi.fn(async () => ({ ok: true, close: true, message: '已发布' }))
    mocks.http.get.mockResolvedValue({ data: { stores: ERROR_STORES } })
    const wrapper = mountDialog({ itemIds: ['p1', 'p2', 'p3'], submitHandler })
    await flushPromises()

    // 初始库存默认 5；异常店无仓库 -> 校验拦截
    await wrapper.find('.pub-submit-btn').trigger('click')
    expect(submitHandler).not.toHaveBeenCalled()
    expect(mocks.toast).toHaveBeenCalledWith(expect.stringContaining('发货仓库'), 'error')

    // 清空异常店库存（不设库存）后允许提交，stock 应为 null；有仓库的店填 0 应为 0
    mocks.toast.mockClear()
    const stockInputs = () => wrapper.findAll('input[aria-label$="初始库存"]')
    await stockInputs()[1].setValue('')
    await stockInputs()[0].setValue(0)
    await wrapper.find('.pub-submit-btn').trigger('click')
    await flushPromises()
    expect(submitHandler).toHaveBeenCalledTimes(1)
    const payload = submitHandler.mock.calls[0][0] as BatchPublishPayload
    expect(payload.targets[0]).toMatchObject({ storeId: 1, warehouseId: 101, stock: 0, count: 2 })
    expect(payload.targets[1]).toMatchObject({ storeId: 3, warehouseId: null, stock: null, count: 1 })

    // 无仓库的店填 0 同样需要仓库
    submitHandler.mockClear()
    await stockInputs()[1].setValue(0)
    await wrapper.find('.pub-submit-btn').trigger('click')
    expect(submitHandler).not.toHaveBeenCalled()
    expect(mocks.toast).toHaveBeenCalledWith(expect.stringContaining('发货仓库'), 'error')

    // 负数/小数库存拦截
    mocks.toast.mockClear()
    await stockInputs()[1].setValue('')
    await stockInputs()[0].setValue(-1)
    await wrapper.find('.pub-submit-btn').trigger('click')
    expect(submitHandler).not.toHaveBeenCalled()
    expect(mocks.toast).toHaveBeenCalledWith(expect.stringContaining('非负整数'), 'error')
  })

  it('提交中禁用防重复：重复点击只调用一次 submitHandler，结果交回后 toast 并关闭', async () => {
    const pending = deferred<BatchPublishOutcome>()
    const submitHandler = vi.fn(() => pending.promise)
    const wrapper = mountDialog({ itemIds: ['p1', 'p2'], submitHandler })
    await flushPromises()

    await wrapper.find('.pub-submit-btn').trigger('click')
    await wrapper.find('.pub-submit-btn').trigger('click')
    expect(submitHandler).toHaveBeenCalledTimes(1)
    expect(wrapper.find('.pub-submit-btn').attributes('disabled')).toBeDefined()
    expect(wrapper.find('.pub-submit-btn').text()).toContain('提交任务中…')

    pending.resolve({ ok: true, close: true, message: '成功创建 2 个发布任务', level: 'success' })
    await flushPromises()
    expect(mocks.toast).toHaveBeenCalledWith('成功创建 2 个发布任务', 'success')
    expect(wrapper.emitted('submitted')).toHaveLength(1)
    expect(wrapper.emitted('update:visible')?.at(-1)).toEqual([false])
  })

  it('取消/关闭不调用提交、不 toast，emit update:visible 与 close', async () => {
    const submitHandler = vi.fn(async () => ({ ok: true }))
    const wrapper = mountDialog({ submitHandler })
    await flushPromises()

    const cancel = wrapper.findAll('.dialog-actions button').find(b => b.text() === '取消')!
    await cancel.trigger('click')
    expect(submitHandler).not.toHaveBeenCalled()
    expect(mocks.toast).not.toHaveBeenCalled()
    expect(wrapper.emitted('update:visible')?.at(-1)).toEqual([false])
    expect(wrapper.emitted('close')).toHaveLength(1)
  })

  it('支持标题/提交文案 props 与提交失败（handler 抛错）保留弹窗并提示错误', async () => {
    const submitHandler = vi.fn(async () => { throw new Error('网络异常') })
    const wrapper = mountDialog({
      itemIds: ['p1'],
      submitHandler,
      title: '批量发布至 Ozon',
      badge: '采集箱批量发布',
      submitText: '确定发布',
    })
    await flushPromises()
    expect(wrapper.find('.pub-header h2').text()).toBe('批量发布至 Ozon')
    expect(wrapper.find('.pub-badge').text()).toBe('采集箱批量发布')
    expect(wrapper.find('.pub-submit-btn').text()).toContain('确定发布 (1 款 · 2 店)')

    await wrapper.find('.pub-submit-btn').trigger('click')
    await flushPromises()
    expect(mocks.toast).toHaveBeenCalledWith('网络异常', 'error')
    expect(wrapper.emitted('submit-error')).toHaveLength(1)
    expect(wrapper.emitted('update:visible')).toBeUndefined()
  })
})
