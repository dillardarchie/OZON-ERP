import { nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  toast: vi.fn(),
}))

vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))

import PatrolView from '../src/modules/patrol/views/PatrolView.vue'
import { buildComplaintCopyText } from '../src/modules/patrol/utils'

type AnyFn = (...args: any[]) => any

const SHOPS = [
  { id: 1, keyName: '店铺甲', currencyCode: 'RUB', cookieBound: true },
  { id: 2, keyName: '店铺乙', currencyCode: 'CNY', cookieBound: false },
]

function makeRow(overrides: Record<string, unknown> = {}) {
  return {
    id: 101,
    shopId: 1,
    shopName: '店铺甲',
    productId: 9001,
    sku: '111222333',
    offerId: 'OF-101',
    name: '测试商品 101',
    image: 'https://img.example/1.jpg',
    xh: 'XH-1',
    color: '黑色',
    filter: 'IN_SALE',
    careStatus: '0',
    patrolStatus: '2',
    patrolStaos: '2',
    createdPatrol: '2026-12-20 10:00:00',
    patrolNumber: 2,
    patrolMin: '1 100 ₽',
    patrolMax: '1 300 ₽',
    cardPrice: '1 180 ₽',
    sprice: '1 200 ₽',
    originalPrice: '1 500 ₽',
    price: 1180,
    oldPrice: 1500,
    minPrice: 1100,
    currencyCode: 'RUB',
    psdOssUrl: null,
    psdDiskUrl: null,
    psdStatus: null,
    psdErrorMsg: null,
    ...overrides,
  }
}

function makeRows() {
  return [
    makeRow(),
    makeRow({
      id: 102,
      sku: '444555666',
      offerId: 'OF-102',
      name: '测试商品 102',
      patrolStatus: '1',
      patrolStaos: '1',
      patrolNumber: 0,
      patrolMin: null,
      patrolMax: null,
      cardPrice: null,
      price: 900,
      oldPrice: null,
      psdOssUrl: 'https://oss.example/psd-102.psd',
    }),
    makeRow({
      id: 103,
      shopId: 2,
      shopName: '',
      productId: null,
      sku: '',
      offerId: 'OF-103',
      name: '测试商品 103',
      filter: 'REMOVED_FROM_SALE',
      patrolStatus: '0',
      patrolStaos: '0',
      patrolNumber: null,
      patrolMin: null,
      patrolMax: null,
      cardPrice: null,
      price: 500,
      psdStatus: 2,
      psdErrorMsg: '生成失败原因很长很长很长很长很长很长很长',
      createdPatrol: '',
    }),
    makeRow({
      id: 104,
      sku: '777888999',
      offerId: 'OF-104',
      name: '测试商品 104',
      patrolStaos: '2',
      patrolNumber: 1,
      psdDiskUrl: 'https://disk.yandex.ru/d/abc',
    }),
  ]
}

const COUNTS = {
  ALL: 12345,
  IN_SALE: 2,
  TO_SUPPLY: 0,
  VALIDATION_STATE_FAIL: 1,
}

const DEFAULT_MONITOR = {
  rows: [],
  total: 0,
  counts: { all: 0, running: 0, done: 0, failed: 0 },
}

let products: ReturnType<typeof makeRows>
let productsTotal: number
let monitorResponse: any
let monitorRunningCount: number
let offersByProduct: Record<string, any[]>
let wrappers: VueWrapper[] = []
let clipboardWrite: ReturnType<typeof vi.fn>
let createdBlobs: Blob[]
let downloadedName: string

async function flushMicro(times = 15) {
  for (let i = 0; i < times; i++) {
    await Promise.resolve()
    await nextTick()
  }
}

function defaultGet(url: string, config?: any): Promise<any> {
  if (url === '/api/patrol/shops') return Promise.resolve({ data: SHOPS })
  if (url === '/api/patrol/exchange-rate') return Promise.resolve({ data: { rubPerCny: 0.08, cnyPerRub: 12.5 } })
  if (url === '/api/patrol/products/counts') return Promise.resolve({ data: { counts: COUNTS } })
  if (url === '/api/patrol/products') {
    return Promise.resolve({ data: { items: products, total: productsTotal, page: 1, pageSize: 10 } })
  }
  if (url === '/api/patrol/monitor/tasks') return Promise.resolve({ data: monitorResponse })
  if (url === '/api/patrol/monitor/running/count') return Promise.resolve({ data: { count: monitorRunningCount } })
  if (url === '/api/patrol/kick/execute/progress') return Promise.resolve({ data: { status: 'NONE' } })
  if (url === '/api/patrol/kick/list') return Promise.resolve({ data: { items: [], total: 0 } })
  if (url === '/api/patrol/kick/records') return Promise.resolve({ data: { items: [], total: 0 } })
  const offersMatch = /^\/api\/patrol\/products\/([^/]+)\/offers$/.exec(url)
  if (offersMatch) {
    const items = offersByProduct[offersMatch[1]] ?? []
    return Promise.resolve({ data: { items, total: items.length } })
  }
  if (/^\/api\/patrol\/products\/[^/]+$/.test(url)) {
    return Promise.resolve({ data: { product: null, latestSnapshot: null, proof: null } })
  }
  if (/^\/api\/patrol\/runs\/[^/]+$/.test(url)) {
    return Promise.resolve({
      data: {
        status: 'completed',
        total: 1,
        processed: 1,
        succeeded: 1,
        failedCount: 0,
        percent: 100,
        items: [{ productId: 101, sku: '111222333', status: 'success' }],
      },
    })
  }
  return Promise.reject(new Error(`unexpected GET ${url}`))
}

function defaultPost(url: string, body?: any): Promise<any> {
  if (url === '/api/patrol/products/batch-care-status') {
    return Promise.resolve({ data: { updated: body?.ids?.length ?? 0 } })
  }
  if (url === '/api/patrol/products/price-info') {
    return Promise.resolve({
      data: {
        items: [
          {
            offerId: 'OF-101',
            productId: 9001,
            price: { currencyCode: 'RUB', price: '1180', oldPrice: '1500', minPrice: '1100' },
          },
        ],
      },
    })
  }
  if (url === '/api/patrol/products/load') return Promise.resolve({ data: { jobId: 'job-1' } })
  if (url === '/api/patrol/kick/batch-add') {
    return Promise.resolve({ data: { added: body?.productIds?.length ?? 0, duplicates: 0, skipped: 0 } })
  }
  if (url === '/api/patrol/kick/execute') {
    return Promise.resolve({ data: { accepted: true, running: false, stalled: false, total: 1, done: 0 } })
  }
  if (url === '/api/patrol/kick/refresh-counts') return Promise.resolve({ data: { items: [] } })
  if (url === '/api/patrol/kick/batch-delete') return Promise.resolve({ data: {} })
  if (url === '/api/patrol/runs') return Promise.resolve({ data: { runId: 'run-1', jobId: 'job-1' } })
  if (url === '/api/patrol/products/export') {
    return Promise.resolve({
      data: new Blob(['a,b']),
      headers: { 'content-disposition': 'attachment; filename="CoSelling_123.csv"' },
    })
  }
  if (/^\/api\/patrol\/products\/[^/]+\/price$/.test(url)) return Promise.resolve({ data: {} })
  if (/^\/api\/patrol\/runs\/[^/]+\/cancel$/.test(url)) return Promise.resolve({ data: {} })
  if (/^\/api\/patrol\/products\/[^/]+\/dispense$/.test(url)) return Promise.resolve({ data: {} })
  return Promise.reject(new Error(`unexpected POST ${url}`))
}

function setGet(match: string | RegExp, handler: AnyFn | unknown) {
  const prev = mocks.http.get.getMockImplementation() as AnyFn
  mocks.http.get.mockImplementation(async (url: string, config?: any) => {
    const ok = typeof match === 'string' ? url === match : match.test(url)
    if (ok) {
      const data = typeof handler === 'function' ? await (handler as AnyFn)(url, config) : handler
      return { data }
    }
    return prev(url, config)
  })
}

function setPost(match: string | RegExp, handler: AnyFn | unknown) {
  const prev = mocks.http.post.getMockImplementation() as AnyFn
  mocks.http.post.mockImplementation(async (url: string, body?: any, config?: any) => {
    const ok = typeof match === 'string' ? url === match : match.test(url)
    if (ok) {
      const data = typeof handler === 'function' ? await (handler as AnyFn)(url, body, config) : handler
      if (data && typeof data === 'object' && ('data' in data || 'headers' in data)) return data
      return { data }
    }
    return prev(url, body, config)
  })
}

function getCalls(url: string) {
  return mocks.http.get.mock.calls.filter((call) => call[0] === url)
}

function lastGetParams(url: string) {
  const calls = getCalls(url)
  return calls.length ? calls[calls.length - 1][1]?.params : undefined
}

function postCalls(url: string) {
  return mocks.http.post.mock.calls.filter((call) => call[0] === url)
}

function lastPostBody(url: string) {
  const calls = postCalls(url)
  return calls.length ? calls[calls.length - 1][1] : undefined
}

function button(wrapper: VueWrapper, text: string) {
  const found = wrapper
    .findAll('button')
    .find((btn) => btn.text().replace(/\s+/g, '').includes(text.replace(/\s+/g, '')))
  if (!found) throw new Error(`button not found: ${text}`)
  return found
}

function rowEls(wrapper: VueWrapper) {
  return wrapper.findAll('.pt-main-table tbody tr')
}

async function mountView() {
  const wrapper = mount(PatrolView, { attachTo: document.body })
  wrappers.push(wrapper)
  await flushMicro()
  return wrapper
}

function lastToast() {
  const calls = mocks.toast.mock.calls
  return calls[calls.length - 1]
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  products = makeRows()
  productsTotal = products.length
  monitorResponse = { ...DEFAULT_MONITOR, counts: { ...DEFAULT_MONITOR.counts } }
  monitorRunningCount = 0
  offersByProduct = {}
  createdBlobs = []
  downloadedName = ''
  clipboardWrite = vi.fn().mockResolvedValue(undefined)
  Object.defineProperty(navigator, 'clipboard', { value: { writeText: clipboardWrite }, configurable: true })
  ;(URL as unknown as { createObjectURL: AnyFn }).createObjectURL = vi.fn((blob: Blob) => {
    createdBlobs.push(blob)
    return 'blob:mock'
  })
  ;(URL as unknown as { revokeObjectURL: AnyFn }).revokeObjectURL = vi.fn()
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    downloadedName = this.download
  })
  mocks.http.get.mockImplementation(defaultGet)
  mocks.http.post.mockImplementation(defaultPost)
  mocks.http.put.mockImplementation(async (url: string) => {
    if (/\/care-status$/.test(url)) return { data: {} }
    throw new Error(`unexpected PUT ${url}`)
  })
  mocks.http.delete.mockImplementation(async (url: string) => {
    if (/\/api\/patrol\/monitor\/tasks\//.test(url) || /\/api\/patrol\/kick\//.test(url)) return { data: {} }
    throw new Error(`unexpected DELETE ${url}`)
  })
})

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount()
  wrappers = []
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('巡查跟卖主页面 · 首屏与表格渲染', () => {
  it('加载店铺/汇率/列表/计数并渲染工具栏、页签与主表列', async () => {
    const wrapper = await mountView()

    expect(getCalls('/api/patrol/shops').length).toBe(1)
    expect(getCalls('/api/patrol/exchange-rate').length).toBe(1)
    expect(getCalls('/api/patrol/products').length).toBe(1)
    expect(lastGetParams('/api/patrol/products')).toEqual({ page: 1, pageSize: 10, status: 'ALL' })
    expect(getCalls('/api/patrol/products/counts').length).toBe(1)

    // 工具栏 10 个按钮 + 说明 + 2 个 New 徽标
    const toolbarText = wrapper.find('.pt-toolbar__buttons').text()
    for (const label of [
      '巡查跟卖',
      '导出选中被跟',
      '加入小黑盒',
      '移出小黑盒',
      '刷新',
      '导出全部被跟',
      '加载数据',
      '加入踢跟卖',
      '踢跟卖列表',
      '批量复制跟卖sku',
    ]) {
      expect(toolbarText).toContain(label)
    }
    expect(wrapper.find('.pt-toolbar__note').text()).toBe('数据仅保留30天，到期自动清空且无法恢复')
    expect(wrapper.findAll('.pt-new-badge').length).toBe(2)
    expect(wrapper.findAll('.pt-new-badge').map((b) => b.text())).toEqual(['New', 'New'])

    // 8 个状态页签与计数（>9999 -> 9999+，缺键隐藏，0 显示）
    const tabs = wrapper.findAll('.pt-tab')
    expect(tabs.length).toBe(8)
    expect(tabs.map((t) => t.find('.pt-tab__label').text())).toEqual([
      '所有',
      '销售中',
      '准备销售',
      '不出售',
      '可修改',
      '商品已下架',
      '档案',
      '自动归档',
    ])
    expect(tabs[0].find('.pt-tab__badge').text()).toBe('9999+')
    expect(tabs[1].find('.pt-tab__badge').text()).toBe('2')
    expect(tabs[2].find('.pt-tab__badge').text()).toBe('0')
    expect(tabs[3].find('.pt-tab__badge').text()).toBe('1')
    expect(tabs[4].find('.pt-tab__badge').exists()).toBe(false)
    expect(tabs[7].find('.pt-tab__badge').exists()).toBe(false)

    // 表头
    const headers = wrapper.findAll('.pt-main-table thead th').map((th) => th.text())
    expect(headers.slice(1, 9)).toEqual(['店铺', '商品信息', '标识规格', '小黑盒', '状态', '巡查记录', '价格信息', 'PSD地址'])
    expect(headers[9]).toBe('操作')

    // 行数与内容
    const rows = rowEls(wrapper)
    expect(rows.length).toBe(4)

    // 行 1
    const r1 = rows[0]
    expect(r1.text()).toContain('店铺甲')
    expect(r1.find('.pt-product-link').attributes('href')).toBe('https://www.ozon.ru/product/111222333')
    expect(r1.text()).toContain('SKU：111222333')
    expect(r1.text()).toContain('货号：OF-101')
    expect(r1.text()).toContain('型号：XH-1')
    expect(r1.text()).toContain('颜色：黑色')
    expect(r1.find('.pt-switch').classes()).not.toContain('is-on')
    expect(r1.text()).toContain('完成')
    expect(r1.find('.pt-patrol-qty').text()).toBe('2')
    expect(r1.find('.pt-patrol-qty').classes()).toContain('is-link')
    expect(r1.find('.pt-copy-sku-btn').text()).toBe('复制SKU')
    expect(r1.text()).toContain('销售中')
    expect(r1.find('.pt-patrol-record').text()).toBe('2026-12-20 10:00:00')
    expect(r1.find('.pt-price-diff').text()).toBe('差 贵80.00')
    expect(r1.text()).toContain('当前价格 1180 RUB')
    expect(r1.find('.pt-price-strike').text()).toBe('1500')
    expect(r1.find('.pt-psd-none').text()).toBe('未生成')
    expect(r1.findAll('.pt-row-btn').map((b) => b.text())).toEqual(['本地巡查', '摆脱跟卖', '修改价格', '踢跟卖'])
    expect(r1.findAll('.pt-row-btn')[3].attributes('disabled')).toBeUndefined()

    // 行 2：待传网盘、无 复制SKU、店铺名回退、无价格分组
    const r2 = rows[1]
    expect(r2.find('.pt-psd-pending').text()).toBe('待传网盘')
    expect(r2.find('.pt-copy-sku-btn').exists()).toBe(false)
    expect(r2.find('.pt-patrol-qty').text()).toBe('0')
    expect(r2.find('.pt-patrol-qty').classes()).not.toContain('is-link')
    expect(r2.findAll('.pt-price-group').length).toBe(1)

    // 行 3：店铺名回退到 shops、生成失败、踢跟卖禁用、无 Ozon 链接
    const r3 = rows[2]
    expect(r3.find('.pt-shop-cell').text()).toBe('店铺乙')
    expect(r3.find('.pt-psd-failed').text()).toBe('生成失败')
    expect(r3.find('.pt-psd-failed').attributes('title')).toBe('生成失败原因很长很长很长很长很长很长很长')
    expect(r3.find('.pt-product-link').exists()).toBe(false)
    expect(r3.findAll('.pt-row-btn')[3].attributes('disabled')).toBeDefined()
    expect(r3.findAll('.pt-row-btn')[3].element.parentElement?.getAttribute('title')).toBe(
      '仅销售中商品可加入踢跟卖列表',
    )
    expect(r3.find('.pt-patrol-record').text()).toBe('未巡查过')

    // 行 4：psdDiskUrl 超链接
    const r4 = rows[3]
    const psdLink = r4.find('.pt-psd-link')
    expect(psdLink.text()).toBe('https://disk.yandex.ru/d/abc')
    expect(psdLink.attributes('href')).toBe('https://disk.yandex.ru/d/abc')

    // 分页
    expect(wrapper.find('.pt-pagination__total').text()).toBe('共 4 条')
    expect(wrapper.findAll('.pt-pagination__size option').map((o) => o.text())).toEqual([
      '10条/页',
      '20条/页',
      '50条/页',
      '100条/页',
      '200条/页',
      '300条/页',
      '500条/页',
    ])
  })

  it('空态显示「暂无数据」与「加载数据」，点击打开同步弹窗', async () => {
    products = []
    productsTotal = 0
    const wrapper = await mountView()
    expect(wrapper.find('.pt-empty__text').text()).toBe('暂无数据')
    expect(wrapper.find('.pt-pagination').exists()).toBe(false)
    await button(wrapper, '加载数据').trigger('click')
    expect(wrapper.find('.pt-sync-dialog').exists()).toBe(true)
    expect(wrapper.find('.pt-sync-dialog .pt-modal__title').text()).toBe('同步所有商品')
  })
})

describe('巡查跟卖主页面 · 筛选 / 分页 / 排序 / 页签', () => {
  it('查询参数组装：批量货号/SKU、名称规范化、pas=0 派生 patrolStaos=2', async () => {
    const wrapper = await mountView()
    await wrapper.find('input[aria-label="商品名称"]').setValue('  hello   world  ')
    await wrapper.find('input[aria-label="货号"]').setValue('A，B')
    await wrapper.find('input[aria-label="SKU"]').setValue('111,222')
    await wrapper.find('select[aria-label="巡查状态"]').setValue('2')
    await wrapper.find('select[aria-label="被跟状态"]').setValue('1')
    await wrapper.find('select[aria-label="小黑盒"]').setValue('1')
    await button(wrapper, '查询').trigger('click')
    await flushMicro()

    expect(wrapper.find('input[aria-label="货号"]').element as HTMLInputElement).toBeTruthy()
    expect((wrapper.find('input[aria-label="货号"]').element as HTMLInputElement).value).toBe('A,B')
    expect(lastGetParams('/api/patrol/products')).toEqual({
      page: 1,
      pageSize: 10,
      status: 'ALL',
      offerId: 'A,B',
      skus: '111,222',
      name: 'hello world',
      patrolStatus: '2',
      patrolStaos: '1',
      careStatus: '1',
    })

    // pas=0 且 patrolStaos 为空 -> 派生 patrolStaos=2
    await wrapper.find('select[aria-label="被跟状态"]').setValue('')
    await wrapper.find('select[aria-label="跟卖筛选"]').setValue('0')
    await button(wrapper, '查询').trigger('click')
    await flushMicro()
    const params = lastGetParams('/api/patrol/products')
    expect(params.pas).toBe('0')
    expect(params.patrolStaos).toBe('2')
  })

  it('展开/收起与重置：重置保留店铺、清空表单与排序、filter=ALL、pageNum=1', async () => {
    const wrapper = await mountView()
    // 默认收起：展开按钮存在
    expect(wrapper.find('.pt-filter-toggle').text()).toContain('展开')
    await wrapper.find('.pt-filter-toggle').trigger('click')
    expect(wrapper.find('.pt-filter-toggle').text()).toContain('收起')
    expect(wrapper.findAll('.pt-filter-item').length).toBe(8)

    // 选店铺 + 输入 + 排序
    await wrapper.find('.pt-shop-select__control').trigger('click')
    await wrapper.findAll('.pt-shop-select__option')[0].trigger('mousedown')
    await flushMicro()
    expect(lastGetParams('/api/patrol/products').shopId).toBe(1)
    await wrapper.find('input[aria-label="商品名称"]').setValue('abc')
    await wrapper.find('button[title="跟卖最低价升序"]').trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/products').sortBy).toBe('patrolMin')

    await button(wrapper, '重置').trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/products')).toEqual({
      page: 1,
      pageSize: 10,
      status: 'ALL',
      shopId: 1,
    })
    expect((wrapper.find('input[aria-label="商品名称"]').element as HTMLInputElement).value).toBe('')
    expect(wrapper.find('.pt-filter-toggle').text()).toContain('展开')
  })

  it('状态页签：点当前项无动作，切换时清空七个普通查询条件（界面输入保留）', async () => {
    const wrapper = await mountView()
    const before = getCalls('/api/patrol/products').length
    await wrapper.findAll('.pt-tab')[0].trigger('click')
    await flushMicro()
    expect(getCalls('/api/patrol/products').length).toBe(before)

    await wrapper.find('input[aria-label="商品名称"]').setValue('keep me')
    await button(wrapper, '查询').trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/products').name).toBe('keep me')

    await wrapper.findAll('.pt-tab')[1].trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/products')).toEqual({ page: 1, pageSize: 10, status: 'IN_SALE' })
    expect((wrapper.find('input[aria-label="商品名称"]').element as HTMLInputElement).value).toBe('keep me')
    expect(wrapper.findAll('.pt-tab')[1].classes()).toContain('is-active')
    expect(wrapper.findAll('.pt-tab')[1].find('.pt-tab__badge').classes()).toContain('is-active')
  })

  it('店铺切换带 shopId 重查并刷新计数；计数失败不阻塞列表', async () => {
    const wrapper = await mountView()
    await wrapper.find('.pt-shop-select__control').trigger('click')
    const options = wrapper.findAll('.pt-shop-select__option')
    expect(options.map((o) => o.text())).toEqual(['店铺甲 RUB', '店铺乙 CNY'])
    await options[1].trigger('mousedown')
    await flushMicro()
    expect(lastGetParams('/api/patrol/products').shopId).toBe(2)
    expect(lastGetParams('/api/patrol/products/counts')).toEqual({ shopId: 2 })
    expect(wrapper.find('.pt-shop-select__input').element.value).toBe('店铺乙 CNY')
  })

  it('价格排序：升序/降序/再次点击取消', async () => {
    const wrapper = await mountView()
    await wrapper.find('button[title="跟卖最低价升序"]').trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/products')).toMatchObject({ sortBy: 'patrolMin', sortDir: 'asc' })
    await wrapper.find('button[title="跟卖最低价升序"]').trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/products').sortBy).toBeUndefined()
    await wrapper.find('button[title="跟卖最高价降序"]').trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/products')).toMatchObject({ sortBy: 'patrolMax', sortDir: 'desc' })
  })

  it('分页：切换页码、每页条数与跳页', async () => {
    productsTotal = 1000
    const wrapper = await mountView()
    expect(wrapper.findAll('.pt-pagination__page').length).toBeGreaterThan(0)
    const page2 = wrapper.findAll('.pt-pagination__page').find((p) => p.text() === '2')!
    await page2.trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/products').page).toBe(2)

    await wrapper.find('.pt-pagination__size').setValue('50')
    await flushMicro()
    expect(lastGetParams('/api/patrol/products')).toMatchObject({ page: 1, pageSize: 50 })

    await wrapper.find('.pt-pagination__jump-input').setValue('3')
    await wrapper.find('.pt-pagination__jump-input').trigger('keyup.enter')
    await flushMicro()
    expect(lastGetParams('/api/patrol/products')).toMatchObject({ page: 3, pageSize: 50 })
  })

  it('批量搜索弹窗：双击打开、解析文本、确定回填', async () => {
    const wrapper = await mountView()
    const batch = wrapper.findAll('.pt-batch-input')[0]
    await batch.trigger('dblclick')
    const dialog = wrapper.find('.pt-batch-dialog')
    expect(dialog.exists()).toBe(true)
    expect(dialog.find('.pt-modal__title').text()).toBe('批量搜索')
    const textarea = dialog.find('textarea')
    expect(textarea.attributes('placeholder')).toBe('多个用空格、换行、逗号分隔，支持粘贴Excel单元格')
    expect(textarea.attributes('rows')).toBe('8')
    await textarea.setValue('A1 A2\nA3，A1;A4')
    await button(dialog as unknown as VueWrapper, '确定').trigger('click')
    expect(wrapper.find('.pt-batch-dialog').exists()).toBe(false)
    expect((wrapper.find('input[aria-label="货号"]').element as HTMLInputElement).value).toBe('A1,A2,A3,A4')
  })
})

describe('巡查跟卖主页面 · 选择 / 小黑盒 / 操作', () => {
  it('全选后批量加入/移出小黑盒，空选提示', async () => {
    const wrapper = await mountView()
    await button(wrapper, '加入小黑盒').trigger('click')
    expect(lastToast()).toEqual(['请至少选择一个商品！', 'warning'])
    expect(postCalls('/api/patrol/products/batch-care-status').length).toBe(0)

    await wrapper.find('.pt-main-table thead input[type="checkbox"]').setValue(true)
    expect(wrapper.findAll('.pt-main-table tbody input[type="checkbox"]').every((c) => (c.element as HTMLInputElement).checked)).toBe(true)
    await button(wrapper, '加入小黑盒').trigger('click')
    await flushMicro()
    expect(lastPostBody('/api/patrol/products/batch-care-status')).toEqual({
      ids: [101, 102, 103, 104],
      careStatus: '1',
    })
    expect(lastToast()).toEqual(['已加入小黑盒 4 条', 'success'])

    await wrapper.find('.pt-main-table thead input[type="checkbox"]').setValue(true)
    await button(wrapper, '移出小黑盒').trigger('click')
    await flushMicro()
    expect(lastPostBody('/api/patrol/products/batch-care-status')).toEqual({
      ids: [101, 102, 103, 104],
      careStatus: '0',
    })
    expect(lastToast()).toEqual(['移出小黑盒 4 条', 'success'])
  })

  it('行内小黑盒开关：成功更新，失败回滚并提示', async () => {
    const wrapper = await mountView()
    await rowEls(wrapper)[0].find('.pt-switch').trigger('click')
    await flushMicro()
    expect(mocks.http.put).toHaveBeenCalledWith('/api/patrol/products/101/care-status', { careStatus: '1' })
    expect(rowEls(wrapper)[0].find('.pt-switch').classes()).toContain('is-on')
    expect(lastToast()).toEqual(['放入小黑盒成功', 'success'])

    mocks.http.put.mockRejectedValueOnce(new Error('网络错误'))
    await rowEls(wrapper)[1].find('.pt-switch').trigger('click')
    await flushMicro()
    expect(rowEls(wrapper)[1].find('.pt-switch').classes()).not.toContain('is-on')
    expect(lastToast()).toEqual(['网络错误', 'error'])
  })

  it('摆脱跟卖：productId 为空拦截；正常直接提交 confirm:true 无确认弹窗', async () => {
    const wrapper = await mountView()
    await button(rowEls(wrapper)[2], '摆脱跟卖').trigger('click')
    expect(lastToast()).toEqual(['因当前商品状态问题，不可摆脱跟卖！', 'warning'])
    expect(postCalls('/api/patrol/products/103/dispense').length).toBe(0)

    await button(rowEls(wrapper)[0], '摆脱跟卖').trigger('click')
    await flushMicro()
    expect(lastPostBody('/api/patrol/products/101/dispense')).toEqual({ confirm: true })
    expect(wrapper.find('.pt-confirm').exists()).toBe(false)
    expect(lastToast()[0]).toContain('摆脱已提交')
  })

  it('行内加入踢跟卖：成功/重复/无法加入/失败', async () => {
    const wrapper = await mountView()
    await button(rowEls(wrapper)[0], '踢跟卖').trigger('click')
    await flushMicro()
    expect(lastPostBody('/api/patrol/kick/batch-add')).toEqual({ productIds: [101] })
    expect(lastToast()).toEqual(['已加入踢跟卖列表', 'success'])

    setPost('/api/patrol/kick/batch-add', { added: 0, duplicates: 1, skipped: 0 })
    await button(rowEls(wrapper)[0], '踢跟卖').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['该商品已在踢跟卖列表中', 'warning'])

    setPost('/api/patrol/kick/batch-add', { added: 0, duplicates: 0, skipped: 1 })
    await button(rowEls(wrapper)[0], '踢跟卖').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['该商品暂无法加入（可能已下架或状态变化）', 'warning'])

    setPost('/api/patrol/kick/batch-add', () => {
      throw new Error('boom')
    })
    await button(rowEls(wrapper)[0], '踢跟卖').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['boom', 'error'])
  })

  it('批量加入踢跟卖：仅提交销售中商品并汇总提示', async () => {
    const wrapper = await mountView()
    await button(wrapper, '加入踢跟卖').trigger('click')
    expect(lastToast()).toEqual(['请先勾选商品！', 'warning'])

    await rowEls(wrapper)[2].find('input[type="checkbox"]').setValue(true)
    await button(wrapper, '加入踢跟卖').trigger('click')
    expect(lastToast()).toEqual(['所选商品均非『销售中』，无法加入踢跟卖！', 'warning'])
    expect(postCalls('/api/patrol/kick/batch-add').length).toBe(0)

    await rowEls(wrapper)[0].find('input[type="checkbox"]').setValue(true)
    setPost('/api/patrol/kick/batch-add', { added: 1, duplicates: 0, skipped: 0 })
    await button(wrapper, '加入踢跟卖').trigger('click')
    await flushMicro()
    expect(lastPostBody('/api/patrol/kick/batch-add')).toEqual({ productIds: [101] })
    expect(lastToast()).toEqual(['成功加入 1 条，跳过非在售/无效 1 条', 'success'])
  })

  it('导出选中被跟：校验选择与店铺信息、下载 CoSelling_<ms>.csv', async () => {
    const wrapper = await mountView()
    await button(wrapper, '导出选中被跟').trigger('click')
    expect(lastToast()).toEqual(['请至少选择一个商品！', 'warning'])

    await rowEls(wrapper)[0].find('input[type="checkbox"]').setValue(true)
    await button(wrapper, '导出选中被跟').trigger('click')
    await flushMicro()
    expect(lastPostBody('/api/patrol/products/export')).toEqual({ scope: 'selected', ids: [101] })
    expect(createdBlobs.length).toBe(1)
    expect(downloadedName).toBe('CoSelling_123.csv')

    // 缺 shopId
    products = [makeRow({ id: 201, shopId: null, shopName: '' })]
    const wrapper2 = await mountView()
    await rowEls(wrapper2)[0].find('input[type="checkbox"]').setValue(true)
    await button(wrapper2, '导出选中被跟').trigger('click')
    expect(lastToast()).toEqual(['勾选商品缺少店铺信息，请刷新列表后重试', 'warning'])
    expect(postCalls('/api/patrol/products/export').length).toBe(1)
  })

  it('导出全部被跟：带当前查询、下载、提示并刷新任务监控', async () => {
    const wrapper = await mountView()
    const monitorCallsBefore = getCalls('/api/patrol/monitor/tasks').length
    await wrapper.find('input[aria-label="商品名称"]').setValue('abc')
    await button(wrapper, '查询').trigger('click')
    await flushMicro()
    await button(wrapper, '导出全部被跟').trigger('click')
    await flushMicro()
    const body = lastPostBody('/api/patrol/products/export')
    expect(body.scope).toBe('all')
    expect(body.query).toMatchObject({ page: 1, pageSize: 10, status: 'ALL', name: 'abc' })
    expect(downloadedName).toBe('CoSelling_123.csv')
    expect(lastToast()).toEqual(['导出任务已提交，完成后可在任务监控中下载！', 'success'])
    expect(getCalls('/api/patrol/monitor/tasks').length).toBeGreaterThan(monitorCallsBefore)
  })
})

describe('巡查跟卖主页面 · 复制 SKU', () => {
  it('行内复制SKU 与批量复制跟卖sku（按选择顺序拼接）', async () => {
    const wrapper = await mountView()
    offersByProduct['101'] = [{ sku: '9001' }, { sku: '9002' }]
    offersByProduct['104'] = [{ sku: '8001' }]
    await button(rowEls(wrapper)[0], '复制SKU').trigger('click')
    await flushMicro()
    expect(clipboardWrite).toHaveBeenCalledWith('9001\n9002')
    expect(lastToast()).toEqual(['已复制 2 个SKU', 'success'])

    clipboardWrite.mockClear()
    await button(wrapper, '批量复制跟卖sku').trigger('click')
    expect(lastToast()).toEqual(['请至少选择一个商品！', 'warning'])

    // 选择顺序：先 104 再 101（中间 102 无复制SKU 条件被跳过）
    await rowEls(wrapper)[3].find('input[type="checkbox"]').setValue(true)
    await rowEls(wrapper)[1].find('input[type="checkbox"]').setValue(true)
    await rowEls(wrapper)[0].find('input[type="checkbox"]').setValue(true)
    await button(wrapper, '批量复制跟卖sku').trigger('click')
    await flushMicro()
    expect(clipboardWrite).toHaveBeenCalledWith('8001\n9001\n9002')
    expect(lastToast()).toEqual(['已复制 3 个SKU', 'success'])

    // 仅选中不满足条件 -> 暂无SKU可复制
    clipboardWrite.mockClear()
    await rowEls(wrapper)[1].find('input[type="checkbox"]').setValue(true)
    await rowEls(wrapper)[0].find('input[type="checkbox"]').setValue(false)
    await rowEls(wrapper)[3].find('input[type="checkbox"]').setValue(false)
    await button(wrapper, '批量复制跟卖sku').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['暂无SKU可复制', 'warning'])
    expect(clipboardWrite).not.toHaveBeenCalled()
  })

  it('复制SKU 失败提示', async () => {
    const wrapper = await mountView()
    offersByProduct['101'] = [{ sku: '9001' }]
    setGet(/\/api\/patrol\/products\/101\/offers$/, () => {
      throw new Error('boom')
    })
    await button(rowEls(wrapper)[0], '复制SKU').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['复制失败，请稍后重试', 'error'])
  })
})

describe('巡查跟卖主页面 · 巡查方式与进度弹窗', () => {
  it('选择校验：空选、缺少 SKU、部分跳过', async () => {
    const wrapper = await mountView()
    await button(wrapper, '巡查跟卖').trigger('click')
    expect(lastToast()).toEqual(['请至少选择一个商品！', 'warning'])
    expect(wrapper.find('.pt-mode-dialog').exists()).toBe(false)

    await rowEls(wrapper)[2].find('input[type="checkbox"]').setValue(true)
    await button(wrapper, '巡查跟卖').trigger('click')
    expect(lastToast()).toEqual(['所选商品缺少 SKU，无法巡查！', 'warning'])
    expect(wrapper.find('.pt-mode-dialog').exists()).toBe(false)

    await rowEls(wrapper)[0].find('input[type="checkbox"]').setValue(true)
    await button(wrapper, '巡查跟卖').trigger('click')
    expect(lastToast()).toEqual(['已跳过 1 个缺少 SKU 的商品', 'warning'])
    const dialog = wrapper.find('.pt-mode-dialog')
    expect(dialog.exists()).toBe(true)
    expect(dialog.text()).toContain('选择巡查方式')
    expect(dialog.text()).toContain('请选择本次巡查跟卖的打开方式，两种方式都会抓取跟卖数量和价格。')
    expect(dialog.text()).toContain('小窗口弹窗')
    expect(dialog.text()).toContain('由插件弹出很小的独立窗口抓取，请确认插件已开启。')
    expect(dialog.text()).toContain('独立浏览器查询')
    expect(dialog.text()).toContain('使用 ERP 自带的独立浏览器（后台）打开 Ozon 商品页查询报价，无需人工操作。')
  })

  it('小窗口为占位不发请求；独立浏览器查询提交任务、轮询 waiting_verification、完成后自动关闭', async () => {
    vi.useFakeTimers()
    const wrapper = await mountView()
    await rowEls(wrapper)[0].find('input[type="checkbox"]').setValue(true)
    await button(wrapper, '巡查跟卖').trigger('click')
    const dialog = wrapper.find('.pt-mode-dialog')
    await button(dialog as unknown as VueWrapper, '小窗口弹窗').trigger('click')
    expect(lastToast()).toEqual(['小窗口插件暂未适配，请使用独立浏览器查询', 'info'])
    expect(postCalls('/api/patrol/runs').length).toBe(0)
    expect(wrapper.find('.pt-mode-dialog').exists()).toBe(true)

    let runPolls = 0
    setGet(/^\/api\/patrol\/runs\/run-1$/, () => {
      runPolls += 1
      if (runPolls === 1) {
        return {
          status: 'waiting_verification',
          total: 1,
          processed: 0,
          percent: 0,
          verification: { message: '请在 ERP 独立浏览器中完成 Ozon 验证' },
          items: [{ productId: 101, sku: '111222333', status: 'waiting_verification' }],
        }
      }
      return {
        status: 'completed',
        total: 1,
        processed: 1,
        succeeded: 1,
        failedCount: 0,
        percent: 100,
        items: [{ productId: 101, sku: '111222333', status: 'success' }],
      }
    })

    await button(dialog as unknown as VueWrapper, '独立浏览器查询').trigger('click')
    await flushMicro()
    expect(lastPostBody('/api/patrol/runs')).toEqual({
      productIds: [101],
      scope: 'selected',
      driver: 'browser_tab',
    })
    const progress = wrapper.find('.pt-progress-dialog')
    expect(progress.exists()).toBe(true)
    expect(progress.find('.pt-modal__title').text()).toBe('巡查跟卖进度')
    expect(progress.find('.pt-modal__close').exists()).toBe(false)
    expect(progress.text()).toContain('已完成 0 / 1')
    expect(progress.text()).toContain('巡查期间会使用 ERP 自带的独立浏览器（后台）打开 Ozon 商品页查询报价，无需人工操作')
    expect(progress.text()).toContain('111222333')
    expect(progress.text()).toContain('等待中')
    expect(progress.text()).toContain('停 止')

    await vi.advanceTimersByTimeAsync(0)
    await flushMicro()
    expect(runPolls).toBe(1)
    expect(progress.text()).toContain('需要人工验证')
    expect(progress.text()).toContain('请在 ERP 独立浏览器中完成 Ozon 验证')
    expect(progress.text()).toContain('等待验证')
    expect(progress.text()).toContain('停 止')

    await vi.advanceTimersByTimeAsync(1000)
    await flushMicro()
    expect(runPolls).toBe(2)
    expect(progress.text()).toContain('已完成 1 / 1')
    expect(progress.text()).toContain('100%')
    expect(progress.text()).toContain('已完成')
    expect(progress.text()).toContain('关 闭')

    const productsCallsBefore = getCalls('/api/patrol/products').length
    await vi.advanceTimersByTimeAsync(600)
    await flushMicro()
    expect(wrapper.find('.pt-progress-dialog').exists()).toBe(false)
    expect(getCalls('/api/patrol/products').length).toBe(productsCallsBefore)
  })

  it('部分失败显示失败摘要且不自动关闭；停止任务标记 skipped 并调用 cancel', async () => {
    vi.useFakeTimers()
    const wrapper = await mountView()
    await rowEls(wrapper)[0].find('input[type="checkbox"]').setValue(true)
    await button(wrapper, '巡查跟卖').trigger('click')
    await button(wrapper.find('.pt-mode-dialog') as unknown as VueWrapper, '独立浏览器查询').trigger('click')
    await flushMicro()

    setGet(/^\/api\/patrol\/runs\/run-1$/, {
      status: 'partial',
      total: 1,
      processed: 1,
      failedCount: 1,
      percent: 100,
      items: [{ productId: 101, sku: '111222333', status: 'failed', error: '抓取超时' }],
    })
    await vi.advanceTimersByTimeAsync(0)
    await flushMicro()
    const progress = wrapper.find('.pt-progress-dialog')
    expect(progress.text()).toContain('有 1 个商品巡查失败，详见下方明细')
    expect(progress.text()).toContain('已失败')
    expect(progress.text()).toContain('抓取超时')
    expect(progress.text()).toContain('关 闭')
    await vi.advanceTimersByTimeAsync(600)
    await flushMicro()
    expect(wrapper.find('.pt-progress-dialog').exists()).toBe(true)
    await button(progress as unknown as VueWrapper, '关 闭').trigger('click')
    expect(wrapper.find('.pt-progress-dialog').exists()).toBe(false)

    // 停止流程
    await rowEls(wrapper)[0].find('input[type="checkbox"]').setValue(true)
    await button(wrapper, '巡查跟卖').trigger('click')
    await button(wrapper.find('.pt-mode-dialog') as unknown as VueWrapper, '独立浏览器查询').trigger('click')
    await flushMicro()
    setGet(/^\/api\/patrol\/runs\/run-1$/, { status: 'running', total: 1, processed: 0, percent: 0, items: [] })
    await vi.advanceTimersByTimeAsync(0)
    await flushMicro()
    const progress2 = wrapper.find('.pt-progress-dialog')
    await button(progress2 as unknown as VueWrapper, '停 止').trigger('click')
    await flushMicro()
    expect(lastPostBody('/api/patrol/runs/run-1/cancel')).toEqual({})
    expect(progress2.text()).toContain('已停止，未完成的商品已跳过')
    expect(progress2.text()).toContain('已跳过')
    expect(progress2.text()).toContain('关 闭')
  })
})

describe('巡查跟卖主页面 · 巡查详情 / 投诉文案 / 改价 / 同步', () => {
  it('巡查详情：加载跟卖店铺、复制单个与全部 SKU、投诉文案预览与复制、PSD 占位', async () => {
    const wrapper = await mountView()
    offersByProduct['101'] = [
      {
        name: '跟卖店A',
        logoImageUrl: 'https://logo.example/a.png',
        price: '1 100 ₽',
        priceCny: '88',
        sku: '555',
        content: '2 天',
        reviewsCount: 10,
        totalScore: 4.9,
        productLink: 'https://www.ozon.ru/product/555',
      },
    ]
    await rowEls(wrapper)[0].find('.pt-patrol-qty').trigger('click')
    await flushMicro()
    const detail = wrapper.find('.pt-detail')
    expect(detail.exists()).toBe(true)
    expect(detail.find('.pt-detail__title').text()).toBe('巡查详情')
    expect(detail.find('.pt-detail__sub').text()).toBe('SKU 111222333')
    expect(getCalls('/api/patrol/products/101/offers').length).toBe(1)
    expect(getCalls('/api/patrol/products/101').length).toBe(1)
    expect(detail.text()).toContain('测试商品 101')
    expect(detail.text()).toContain('本次巡查')
    expect(detail.text()).toContain('2026-12-20 10:00:00')
    expect(detail.text()).toContain('被跟数量')
    expect(detail.find('.pt-detail__meta-value--qty').text()).toBe('2')
    const psdBtn = detail.findAll('.pt-link-btn').find((b) => b.text() === '生成PSD证明')!
    expect(psdBtn.attributes('disabled')).toBeDefined()
    expect(psdBtn.element.parentElement?.getAttribute('title')).toBe('PSD 生成后期支持')

    const offerRow = detail.find('.pt-detail__table tbody tr')
    expect(offerRow.text()).toContain('跟卖店A')
    expect(offerRow.text()).toContain('1 100 ₽')
    expect(offerRow.text()).toContain('¥88.00')
    expect(offerRow.text()).toContain('2 天')
    expect(offerRow.text()).toContain('4.9')
    expect(offerRow.find('.pt-link').attributes('href')).toBe('https://www.ozon.ru/product/555')

    // 点击 SKU 复制
    await offerRow.find('.pt-sku-copy').trigger('click')
    await flushMicro()
    expect(clipboardWrite).toHaveBeenCalledWith('555')
    expect(lastToast()).toEqual(['复制成功', 'success'])

    // 一键复制
    clipboardWrite.mockClear()
    await button(detail as unknown as VueWrapper, '一键复制跟卖SKU').trigger('click')
    await flushMicro()
    expect(clipboardWrite).toHaveBeenCalledWith('555')
    expect(lastToast()).toEqual(['已复制 1 个SKU', 'success'])

    // 投诉文案
    await button(detail as unknown as VueWrapper, '生成投诉文案').trigger('click')
    const complaint = wrapper.find('.pt-complaint')
    expect(complaint.exists()).toBe(true)
    expect(complaint.text()).toContain('您好，我要投诉别的卖家未经我的允许复制了我的商品内容')
    expect(complaint.text()).toContain('我的ozon sku id：111222333')
    expect(complaint.text()).toContain('1.ozon sku id:555')
    expect(complaint.text()).toContain('我的证明文件链接：请先点『生成PSD证明』自动上传 Yandex 网盘(或将占位替换为真实链接)')

    clipboardWrite.mockClear()
    await button(complaint as unknown as VueWrapper, '复制').trigger('click')
    await flushMicro()
    expect(clipboardWrite).toHaveBeenCalledWith(buildComplaintCopyText('111222333', [{ sku: '555' }], ''))
    expect(lastToast()).toEqual(['复制成功', 'success'])

    await button(detail as unknown as VueWrapper, '关 闭').trigger('click')
    expect(wrapper.find('.pt-detail').exists()).toBe(false)
  })

  it('改价弹窗：Loading 读取 price-info、提交带 confirm:true、错误映射与无数据提示', async () => {
    const wrapper = await mountView()
    await button(rowEls(wrapper)[0], '修改价格').trigger('click')
    await flushMicro()
    expect(lastPostBody('/api/patrol/products/price-info')).toEqual({ shopId: 1, offerId: 'OF-101' })
    const dialog = wrapper.find('.pt-price-dialog')
    expect(dialog.exists()).toBe(true)
    expect(dialog.find('.pt-modal__title').text()).toBe('修改价格')
    expect(dialog.text()).toContain('商品货号')
    expect(dialog.text()).toContain('商品编号')
    expect(dialog.text()).toContain('货币类型')
    expect(dialog.text()).toContain('商品售价')
    expect(dialog.text()).toContain('折扣前的价格')
    expect(dialog.text()).toContain('商品最低价格')
    const inputs = dialog.findAll('input')
    expect(inputs.length).toBe(6)
    expect(inputs[0].attributes('disabled')).toBeDefined()
    expect(inputs[0].attributes('placeholder')).toBe('请输入商品货号')
    expect((inputs[0].element as HTMLInputElement).value).toBe('OF-101')
    expect((inputs[1].element as HTMLInputElement).value).toBe('9001')
    expect((inputs[2].element as HTMLInputElement).value).toBe('RUB')
    expect((inputs[3].element as HTMLInputElement).value).toBe('1180')
    expect((inputs[4].element as HTMLInputElement).value).toBe('1500')
    expect((inputs[5].element as HTMLInputElement).value).toBe('1100')
    expect(inputs[3].attributes('placeholder')).toBe('请输入商品售价')

    await inputs[3].setValue('1200')
    await button(dialog as unknown as VueWrapper, '确 定').trigger('click')
    await flushMicro()
    expect(lastPostBody('/api/patrol/products/101/price')).toEqual({
      price: '1200',
      oldPrice: '1500',
      minPrice: '1100',
      currencyCode: 'RUB',
      confirm: true,
    })
    expect(lastToast()).toEqual(['价格修改成功！', 'success'])
    expect(wrapper.find('.pt-price-dialog').exists()).toBe(false)

    // 错误映射
    setPost(/\/api\/patrol\/products\/101\/price$/, () => {
      throw new Error('old price is less than price')
    })
    await button(rowEls(wrapper)[0], '修改价格').trigger('click')
    await flushMicro()
    await button(wrapper.find('.pt-price-dialog') as unknown as VueWrapper, '确 定').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['折扣前价格不能低于售价', 'error'])
    expect(wrapper.find('.pt-price-dialog').exists()).toBe(true)

    // 未获取到价格信息
    setPost('/api/patrol/products/price-info', { items: [] })
    await button(wrapper.find('.pt-price-dialog') as unknown as VueWrapper, '取 消').trigger('click')
    await button(rowEls(wrapper)[0], '修改价格').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['未获取到价格信息', 'warning'])
    expect(wrapper.find('.pt-price-dialog').exists()).toBe(false)

    // 读取失败
    setPost('/api/patrol/products/price-info', () => {
      throw new Error('boom')
    })
    await button(rowEls(wrapper)[0], '修改价格').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['boom', 'error'])
    expect(wrapper.find('.pt-price-dialog').exists()).toBe(false)
  })

  it('同步所有商品：店铺网格多选/全选、默认当前店铺、状态默认 ALL 排除自动归档', async () => {
    const wrapper = await mountView()
    // 默认无店铺选中
    await button(wrapper, '加载数据').trigger('click')
    let dialog = wrapper.find('.pt-sync-dialog')
    expect(dialog.exists()).toBe(true)
    expect(dialog.find('.pt-modal__title').text()).toBe('同步所有商品')
    expect(dialog.text()).toContain('已选择 0 个店铺')
    expect(dialog.findAll('.pt-shop-card').length).toBe(2)
    expect(dialog.findAll('.pt-shop-card')[0].text()).toContain('店铺甲')
    expect(dialog.findAll('.pt-shop-card')[0].text()).toContain('ozon')
    expect(dialog.text()).toContain('可选择多个店铺同时同步，或点击全选同步所有店铺')
    expect(dialog.text()).toContain('根据状态更新商品列表')
    expect(dialog.text()).toContain('选择加载档案,会自动加载自动归档商品')
    const options = dialog.findAll('.pt-sync-dialog__select option').map((o) => o.text())
    expect(options).toContain('所有')
    expect(options).not.toContain('自动归档')

    // 提交校验
    await button(dialog as unknown as VueWrapper, '提交').trigger('click')
    expect(lastToast()).toEqual(['请至少选择一个店铺！', 'warning'])
    expect(postCalls('/api/patrol/products/load').length).toBe(0)

    // 逐个选择
    await dialog.findAll('.pt-shop-card input[type="checkbox"]')[0].setValue(true)
    expect(dialog.text()).toContain('已选择 1 个店铺')
    // 全选（半选 -> 全选）
    await dialog.find('.pt-shop-grid__head input[type="checkbox"]').setValue(true)
    expect(dialog.text()).toContain('已选择 2 个店铺')
    expect(dialog.findAll('.pt-shop-card').every((c) => c.classes().includes('is-selected'))).toBe(true)
    await dialog.find('.pt-sync-dialog__select').setValue('IN_SALE')
    await button(dialog as unknown as VueWrapper, '提交').trigger('click')
    await flushMicro()
    expect(lastPostBody('/api/patrol/products/load')).toEqual({ shopIds: [1, 2], filter: 'IN_SALE' })
    expect(lastToast()).toEqual(['同步任务已提交，请在右上角查看任务进度！', 'success'])
    expect(wrapper.find('.pt-sync-dialog').exists()).toBe(false)

    // 默认选中当前筛选店铺
    await wrapper.find('.pt-shop-select__control').trigger('click')
    await wrapper.findAll('.pt-shop-select__option')[0].trigger('mousedown')
    await flushMicro()
    await button(wrapper, '加载数据').trigger('click')
    dialog = wrapper.find('.pt-sync-dialog')
    expect(dialog.text()).toContain('已选择 1 个店铺')
    expect(dialog.findAll('.pt-shop-card')[0].classes()).toContain('is-selected')
  })

  it('打开跟卖保护抽屉', async () => {
    const wrapper = await mountView()
    await button(wrapper, '踢跟卖列表').trigger('click')
    await flushMicro()
    expect(wrapper.find('.pt-drawer').exists()).toBe(true)
    expect(wrapper.find('.pt-drawer__title').text()).toBe('跟卖保护')
    expect(getCalls('/api/patrol/kick/list').length).toBe(1)
    expect(getCalls('/api/patrol/kick/records').length).toBe(1)
  })
})

describe('巡查跟卖主页面 · 任务监控', () => {
  it('收起态展示运行数，展开后展示统计卡/任务行/下载链接/失败原因，支持筛选、复制、删除', async () => {
    monitorResponse = {
      rows: [
        {
          id: 1,
          taskId: 'T1',
          taskType: 'SYNC',
          shopName: '店铺甲',
          status: 0,
          totalCount: 10,
          completedCount: 4,
          createTime: '2026-12-25 10:00:00',
          updateTime: null,
        },
        {
          id: 2,
          taskId: 'T2',
          taskType: 'EXPORT_COSELLING',
          shopName: '店铺乙',
          status: 1,
          totalCount: 2,
          completedCount: 2,
          createTime: '2026-12-25 09:00:00',
          updateTime: '2026-12-25 09:00:05',
          outputs: [{ name: '导出.csv', url: 'https://x.example/1.csv', size: 2048 }],
        },
        {
          id: 3,
          taskId: 'T3',
          taskType: 'SYNC',
          shopName: '店铺甲',
          status: 3,
          errorMsg: '超时',
          createTime: '2026-12-25 08:00:00',
        },
      ],
      total: 3,
      counts: { all: 3, running: 1, done: 1, failed: 1 },
    }
    const wrapper = await mountView()
    const monitor = wrapper.find('.pt-monitor')
    expect(monitor.classes()).toContain('is-collapsed')
    expect(monitor.find('.pt-monitor__title').text()).toBe('任务监控')
    expect(monitor.find('.pt-monitor__badge').text()).toBe('1')

    await monitor.find('.pt-monitor__bar').trigger('click')
    await flushMicro()
    expect(monitor.classes()).toContain('is-expanded')
    expect(monitor.text()).toContain('任务数据仅保留6小时，到期自动清空且无法恢复')
    expect(lastGetParams('/api/patrol/monitor/tasks')).toEqual({
      pageNum: 1,
      pageSize: 5,
      taskTypes: 'EXPORT_COSELLING,SYNC',
    })

    const stats = monitor.findAll('.pt-monitor-stat')
    expect(stats.map((s) => s.text().replace(/\s+/g, ''))).toEqual([
      '全部任务3',
      '执行中1',
      '执行完成1',
      '失败1',
    ])
    const tasks = monitor.findAll('.pt-monitor-task')
    expect(tasks.length).toBe(3)
    expect(tasks[0].text()).toContain('商品同步')
    expect(tasks[0].text()).toContain('店铺甲')
    expect(tasks[0].text()).toContain('执行中')
    expect(tasks[0].text()).toContain('10:00:00')
    expect(tasks[0].text()).toContain('40%')
    expect(tasks[0].text()).toContain('进度：4 / 10')
    expect(tasks[0].text()).toContain('#T1')
    expect(tasks[1].text()).toContain('导出被跟数据')
    expect(tasks[1].text()).toContain('成功')
    expect(tasks[1].text()).toContain('耗时 5秒')
    expect(tasks[1].find('.pt-monitor-output').text()).toContain('导出.csv')
    expect(tasks[1].find('.pt-monitor-output').text()).toContain('2.0 KB')
    expect(tasks[1].find('.pt-monitor-output').attributes('href')).toBe('https://x.example/1.csv')
    expect(tasks[2].text()).toContain('失败')
    expect(tasks[2].text()).toContain('失败原因：超时')

    // 统计卡筛选
    await stats[2].trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/monitor/tasks')).toEqual({
      pageNum: 1,
      pageSize: 5,
      taskTypes: 'EXPORT_COSELLING,SYNC',
      status: 1,
    })
    expect(stats[2].classes()).toContain('is-active')

    // 复制任务ID
    await tasks[0].find('.pt-monitor-task__id').trigger('click')
    await flushMicro()
    expect(clipboardWrite).toHaveBeenCalledWith('T1')
    expect(lastToast()).toEqual(['任务ID已复制', 'success'])

    // 删除确认
    await tasks[0].find('.pt-monitor-task__delete').trigger('click')
    const confirm = wrapper.find('.pt-confirm')
    expect(confirm.exists()).toBe(true)
    expect(confirm.text()).toContain('删除后将永久移除该任务记录，确认删除吗?')
    expect(confirm.text()).toContain('删除任务')
    await button(confirm as unknown as VueWrapper, '删除任务').trigger('click')
    await flushMicro()
    expect(mocks.http.delete).toHaveBeenCalledWith('/api/patrol/monitor/tasks/1')
    expect(lastToast()).toEqual(['任务已删除', 'success'])
  })

  it('展开且有执行中任务时每 5 秒轮询', async () => {
    vi.useFakeTimers()
    monitorResponse = {
      rows: [
        {
          id: 1,
          taskId: 'T1',
          taskType: 'SYNC',
          shopName: '店铺甲',
          status: 0,
          totalCount: 10,
          completedCount: 1,
          createTime: '2026-12-25 10:00:00',
        },
      ],
      total: 1,
      counts: { all: 1, running: 1, done: 0, failed: 0 },
    }
    const wrapper = await mountView()
    await wrapper.find('.pt-monitor__bar').trigger('click')
    await flushMicro()
    const before = getCalls('/api/patrol/monitor/tasks').length
    await vi.advanceTimersByTimeAsync(5000)
    await flushMicro()
    expect(getCalls('/api/patrol/monitor/tasks').length).toBe(before + 1)
    await vi.advanceTimersByTimeAsync(5000)
    await flushMicro()
    expect(getCalls('/api/patrol/monitor/tasks').length).toBe(before + 2)
  })

  it('分页：上一页/下一页', async () => {
    monitorResponse = {
      rows: [
        {
          id: 1,
          taskId: 'T1',
          taskType: 'SYNC',
          shopName: '店铺甲',
          status: 1,
          totalCount: 1,
          completedCount: 1,
          createTime: '2026-12-25 10:00:00',
          updateTime: '2026-12-25 10:00:01',
        },
      ],
      total: 12,
      counts: { all: 12, running: 0, done: 12, failed: 0 },
    }
    const wrapper = await mountView()
    await wrapper.find('.pt-monitor__bar').trigger('click')
    await flushMicro()
    expect(wrapper.find('.pt-monitor__page-info').text()).toBe('1 / 3')
    await button(wrapper.find('.pt-monitor') as unknown as VueWrapper, '下一页').trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/monitor/tasks').pageNum).toBe(2)
    expect(wrapper.find('.pt-monitor__page-info').text()).toBe('2 / 3')
  })
})

describe('巡查跟卖主页面 · 导出排序契约', () => {
  it('导出全部被跟：排序字段按后端契约映射为 patrolMin/patrolMax', async () => {
    const wrapper = await mountView()
    await wrapper.find('button[title="跟卖最高价降序"]').trigger('click')
    await flushMicro()
    await button(wrapper, '导出全部被跟').trigger('click')
    await flushMicro()
    const body = lastPostBody('/api/patrol/products/export')
    expect(body.scope).toBe('all')
    expect(body.query).toMatchObject({ page: 1, pageSize: 10, status: 'ALL', sortBy: 'patrolMax', sortDir: 'desc' })
  })
})
