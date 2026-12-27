import { nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  toast: vi.fn(),
}))

vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))

import KickFollowDrawer from '../src/modules/patrol/components/KickFollowDrawer.vue'
import {
  buildKickExecuteConfirmMsg,
  DEFAULT_APPEAL_TEXT,
  kickConfigSummary,
  KICK_CONFIG_STORAGE_KEY,
  shortUrl,
  trimTxt,
} from '../src/modules/patrol/utils'

type AnyFn = (...args: any[]) => any

const SHOPS = [
  { id: 1, keyName: '店铺甲', currencyCode: 'RUB', cookieBound: true },
  { id: 2, keyName: '店铺乙', currencyCode: 'CNY', cookieBound: false },
]

const RATE = { rubPerCny: 0.08, cnyPerRub: 12.5 }

const PSD_ERROR_MSG = '生成超时：上游服务连续重试三次仍然返回 504 错误，请稍后重试'

const LIST_ROWS = [
  {
    id: 11,
    shopId: 1,
    shopName: '店铺甲',
    userShopId: 501,
    productId: 9001,
    sku: '111',
    offerId: 'OF-11',
    name: '商品A',
    image: 'https://img.example/a.jpg',
    price: 100,
    patrolNumber: 2,
  },
  {
    id: 12,
    shopId: 2,
    shopName: '店铺乙',
    userShopId: 502,
    productId: 9002,
    sku: null,
    offerId: 'OF-12',
    name: '商品B',
    image: '',
    price: null,
    patrolNumber: null,
    psdOssUrl: 'https://oss.example/b.psd',
  },
  {
    id: 13,
    shopId: 1,
    shopName: '店铺甲',
    userShopId: 503,
    productId: 9003,
    sku: '333',
    offerId: '',
    name: '',
    image: null,
    price: '50',
    patrolNumber: 0,
    psdStatus: 2,
    psdErrorMsg: PSD_ERROR_MSG,
  },
  {
    id: 14,
    shopId: 1,
    shopName: '店铺甲',
    userShopId: 504,
    productId: 9004,
    sku: '444',
    offerId: 'OF-14',
    name: '商品D',
    image: 'https://img.example/d.jpg',
    price: 80,
    patrolNumber: 1,
    psdOssUrl: 'https://oss.example/d.psd',
    psdDiskUrl: 'https://disk.example/d.psd',
  },
]

const LONG_PSD_URL = 'https://disk.yandex.ru/d/very-long-path-abcdefghijklmnopqrstuvwxyz0123456789'

const RECORDS = [
  {
    id: 1,
    shopId: 1,
    shopName: '店铺甲',
    mySku: '111',
    myPriceRub: 100,
    competitorSku: '222',
    priceRub: 90,
    reasonCode: 'price',
    taskConfig: '触发条件=比我便宜的、和我相同的；申诉=非我方商品',
    reasonMessage: '申诉说明A',
    psdUrl: LONG_PSD_URL,
    createTime: '2026-12-25 10:00:00',
    result: '成功',
  },
  {
    id: 2,
    shopName: '',
    mySku: '',
    myPriceRub: null,
    competitorSku: '',
    priceRub: null,
    reasonCode: 'not_my_product',
    taskConfig: '',
    reasonMessage: '',
    psdUrl: '',
    createTime: '',
    result: '失败',
  },
  {
    id: 3,
    shopName: '店铺乙',
    mySku: '333',
    myPriceRub: '50',
    competitorSku: '999',
    priceRub: '60',
    reasonCode: 'weird',
    taskConfig: 'cfg',
    reasonMessage: '说明C',
    psdUrl: 'https://disk.example/short',
    createTime: '2026-12-25 09:00:00',
    result: '其他',
  },
]

let listRows: any[]
let listTotal: number
let recordRows: any[]
let recordTotal: number
let wrappers: VueWrapper[] = []

async function flushMicro(times = 20) {
  for (let i = 0; i < times; i++) {
    await Promise.resolve()
    await nextTick()
  }
}

function defaultGet(url: string, _config?: any): Promise<any> {
  if (url === '/api/patrol/shops') return Promise.resolve({ data: SHOPS })
  if (url === '/api/patrol/exchange-rate') return Promise.resolve({ data: RATE })
  if (url === '/api/patrol/kick/list') return Promise.resolve({ data: { items: listRows, total: listTotal } })
  if (url === '/api/patrol/kick/records') {
    return Promise.resolve({ data: { items: recordRows, total: recordTotal } })
  }
  if (url === '/api/patrol/kick/execute/progress') return Promise.resolve({ data: { status: 'NONE' } })
  return Promise.reject(new Error(`unexpected GET ${url}`))
}

function defaultPost(url: string, _body?: any): Promise<any> {
  if (url === '/api/patrol/kick/refresh-counts') return Promise.resolve({ data: { items: [] } })
  if (url === '/api/patrol/kick/batch-delete') return Promise.resolve({ data: {} })
  if (url === '/api/patrol/kick/upload-psd') {
    return Promise.resolve({
      data: {
        psdDiskUrl: 'https://disk.example/uploaded.psd',
        psdOssUrl: 'https://oss.example/uploaded.psd',
        status: 1,
      },
    })
  }
  if (url === '/api/patrol/kick/execute') {
    return Promise.resolve({ data: { accepted: true, running: false, stalled: false, total: 1, done: 0 } })
  }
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

function kickRows(wrapper: VueWrapper) {
  return wrapper.findAll('.pt-kick-table tbody tr')
}

function logLines(wrapper: VueWrapper) {
  return wrapper.findAll('.pt-kick-log__line')
}

function logTexts(wrapper: VueWrapper) {
  return wrapper.findAll('.pt-kick-log__text').map((t) => t.text())
}

function lastToast() {
  const calls = mocks.toast.mock.calls
  return calls[calls.length - 1]
}

async function switchTab(wrapper: VueWrapper, index: number) {
  await wrapper.findAll('.pt-drawer__tab')[index].trigger('click')
  await flushMicro()
}

async function mountDrawer(props: Record<string, unknown> = {}) {
  const wrapper = mount(KickFollowDrawer, {
    props: { visible: false, exchangeRate: RATE, ...props },
    attachTo: document.body,
  })
  wrappers.push(wrapper)
  await flushMicro(3)
  return wrapper
}

async function openDrawer(props: Record<string, unknown> = {}) {
  const wrapper = await mountDrawer(props)
  await wrapper.setProps({ visible: true })
  await flushMicro()
  return wrapper
}

async function selectRow(wrapper: VueWrapper, index: number) {
  await kickRows(wrapper)[index].find('input[type="checkbox"]').setValue(true)
}

async function confirmExecute(wrapper: VueWrapper) {
  await button(wrapper, '执行任务').trigger('click')
  await flushMicro()
  await button(wrapper.find('.pt-confirm') as unknown as VueWrapper, '确认提交').trigger('click')
  await flushMicro()
}

function setInputFiles(input: { element: Element }, files: any[]) {
  Object.defineProperty(input.element, 'files', { value: files, configurable: true })
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  listRows = LIST_ROWS.map((row) => ({ ...row }))
  listTotal = listRows.length
  recordRows = RECORDS.map((row) => ({ ...row }))
  recordTotal = recordRows.length
  mocks.http.get.mockImplementation(defaultGet)
  mocks.http.post.mockImplementation(defaultPost)
  mocks.http.delete.mockImplementation(async (url: string) => {
    if (/^\/api\/patrol\/kick\/[^/]+$/.test(url)) return { data: {} }
    throw new Error(`unexpected DELETE ${url}`)
  })
})

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount()
  wrappers = []
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('跟卖保护抽屉 · 打开与清单渲染', () => {
  it('打开时加载清单/记录/店铺，渲染头部、页签、工具栏与表头', async () => {
    const wrapper = await openDrawer()
    expect(getCalls('/api/patrol/kick/list').length).toBe(1)
    expect(getCalls('/api/patrol/kick/list')[0][1].params).toEqual({ page: 1, pageSize: 10 })
    expect(getCalls('/api/patrol/kick/records').length).toBe(1)
    expect(getCalls('/api/patrol/kick/records')[0][1].params).toEqual({ page: 1, pageSize: 10 })
    expect(getCalls('/api/patrol/shops').length).toBe(1)
    expect(getCalls('/api/patrol/exchange-rate').length).toBe(0)
    expect(getCalls('/api/patrol/kick/execute/progress').length).toBe(1)
    expect(lastGetParams('/api/patrol/kick/execute/progress')).toEqual({ since: 0 })

    expect(wrapper.find('.pt-drawer__title').text()).toBe('跟卖保护')
    expect(wrapper.find('.pt-drawer__sub').text()).toBe('对巡查到的在售商品发起申诉，保护本店售价与链接')
    expect(wrapper.findAll('.pt-drawer__tab').map((t) => t.text())).toEqual([
      '踢跟卖列表',
      '任务配置',
      '踢跟卖记录',
      '任务日志',
    ])
    expect(wrapper.findAll('.pt-drawer__tab')[0].classes()).toContain('is-active')

    const toolbar = wrapper.find('.pt-kick-toolbar')
    expect(toolbar.findAll('button').map((b) => b.text().replace(/\s+/g, ''))).toEqual([
      '执行任务',
      '批量删除',
      '刷新',
    ])
    expect(toolbar.find('.pt-kick-toolbar__sel').text().replace(/\s+/g, ' ')).toBe('已选 0 条')

    const headers = wrapper.findAll('.pt-kick-table thead th').map((th) => th.text())
    expect(headers).toEqual(['', '商品信息', '跟卖数量', '售价(¥/₽)', 'PSD证据', '操作'])
    expect(wrapper.find('.pt-kick-table thead input[type="checkbox"]').attributes('aria-label')).toBe('全选')
  })

  it('清单行渲染：商品信息/价格换算/跟卖数量/PSD 证据四种状态/操作按钮', async () => {
    const wrapper = await openDrawer()
    const rows = kickRows(wrapper)
    expect(rows.length).toBe(4)

    // 行 0：有图、有 Ozon 链接、价格换算、未生成
    const r0 = rows[0]
    expect(r0.find('input[type="checkbox"]').attributes('aria-label')).toBe('选择 111')
    const link0 = r0.find('.pt-kick-product__name.pt-link')
    expect(link0.text()).toBe('商品A')
    expect(link0.attributes('href')).toBe('https://www.ozon.ru/product/111')
    expect(link0.attributes('title')).toBe('商品A')
    expect(r0.find('.pt-kick-product__img img').attributes('src')).toBe('https://img.example/a.jpg')
    expect(r0.findAll('.pt-kick-product__meta').map((m) => m.text())).toEqual([
      'sku：111 · productId：9001',
      '货号：OF-11',
    ])
    expect(r0.find('.pt-kick-count').text()).toBe('2')
    expect(r0.find('.pt-kick-price').text()).toBe('¥100')
    expect(r0.find('.pt-kick-price-sub').text()).toBe('1250.00 ₽')
    expect(r0.find('.pt-kick-evidence .pt-muted').text()).toBe('未生成')
    expect(r0.findAll('.pt-kick-actions button').map((b) => b.text().replace(/\s+/g, ''))).toEqual([
      '上传PSD',
      '删除',
    ])

    // 行 1：无图、空 SKU、无价格、跟卖数量为空、仅 OSS 源文件
    const r1 = rows[1]
    expect(r1.find('.pt-kick-product__name.pt-link').exists()).toBe(false)
    expect(r1.find('.pt-kick-product__name').text()).toBe('商品B')
    expect(r1.find('.pt-kick-product__img span').text()).toBe('无图')
    expect(r1.findAll('.pt-kick-product__meta').map((m) => m.text())).toEqual([
      'sku：— · productId：9002',
      '货号：OF-12',
    ])
    expect(r1.find('.pt-kick-count').exists()).toBe(false)
    expect(r1.findAll('.pt-muted').length).toBeGreaterThanOrEqual(2)
    const r1Ev = r1.find('.pt-kick-evidence')
    expect(r1Ev.find('a.pt-link').text()).toBe('OSS 源文件')
    expect(r1Ev.find('a.pt-link').attributes('href')).toBe('https://oss.example/b.psd')
    expect(r1Ev.find('.pt-muted').text()).toBe('网盘待上传')

    // 行 2：跟卖数量 0 保留、生成失败 + 原因截断 20 字
    const r2 = rows[2]
    expect(r2.find('.pt-kick-product__name.pt-link').attributes('href')).toBe('https://www.ozon.ru/product/333')
    expect(r2.findAll('.pt-kick-product__meta').map((m) => m.text())).toEqual([
      'sku：333 · productId：9003',
      '货号：—',
    ])
    expect(r2.find('.pt-kick-count').text()).toBe('0')
    expect(r2.find('.pt-kick-price').text()).toBe('¥50')
    expect(r2.find('.pt-kick-price-sub').text()).toBe('625.00 ₽')
    expect(r2.find('.pt-kick-evidence .pt-tag--danger').text()).toBe('生成失败')
    const reason = r2.find('.pt-evidence-reason')
    expect(reason.text()).toBe(trimTxt(PSD_ERROR_MSG, 20))
    expect(reason.text().length).toBe(21)
    expect(reason.text().endsWith('…')).toBe(true)
    expect(reason.attributes('title')).toBe(PSD_ERROR_MSG)

    // 行 3：OSS 源文件 + 本地 PSD 下载双链接（psdDiskUrl 是本地下载地址，不得标注为 Yandex 网盘）
    const linkTexts = rows[3]
      .findAll('.pt-kick-evidence a.pt-link')
      .map((a) => ({ text: a.text(), href: a.attributes('href') }))
    expect(linkTexts).toEqual([
      { text: 'OSS 源文件', href: 'https://oss.example/d.psd' },
      { text: '下载 PSD', href: 'https://disk.example/d.psd' },
    ])
    expect(rows[3].find('.pt-kick-evidence .pt-muted').exists()).toBe(false)
    expect(rows[3].find('.pt-kick-evidence').text()).not.toContain('Yandex 网盘')
  })

  it('清单为空显示空态文案', async () => {
    listRows = []
    listTotal = 0
    const wrapper = await openDrawer()
    expect(wrapper.find('.pt-drawer-empty').text()).toBe('清单为空，可回到「巡查跟卖」页把销售中商品加入踢跟卖')
    expect(kickRows(wrapper).length).toBe(0)
    expect(wrapper.find('.pt-pagination').exists()).toBe(false)
  })

  it('清单分页：总数、条数选项与翻页', async () => {
    listTotal = 25
    const wrapper = await openDrawer()
    expect(wrapper.find('.pt-pagination__total').text()).toBe('共 25 条')
    expect(wrapper.findAll('.pt-pagination__size option').map((o) => o.text())).toEqual([
      '10条/页',
      '20条/页',
      '50条/页',
      '100条/页',
    ])
    await wrapper.findAll('.pt-pagination__page').find((p) => p.text() === '2')!.trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/kick/list')).toEqual({ page: 2, pageSize: 10 })
  })

  it('未传汇率时补取实时汇率；获取失败显示占位', async () => {
    const wrapper = await openDrawer({ exchangeRate: null })
    expect(getCalls('/api/patrol/exchange-rate').length).toBe(1)
    await switchTab(wrapper, 1)
    expect(wrapper.find('.pt-config-rate').text()).toBe('实时汇率：1人民币 = 12.5 ₽')

    const wrapper2 = await mountDrawer({ exchangeRate: null })
    setGet('/api/patrol/exchange-rate', () => {
      throw new Error('fail')
    })
    await wrapper2.setProps({ visible: true })
    await flushMicro()
    await switchTab(wrapper2, 1)
    expect(wrapper2.find('.pt-config-rate').text()).toBe('实时汇率：1人民币 = — ₽')
  })
})

describe('跟卖保护抽屉 · 任务配置', () => {
  it('默认配置：触发条件/申诉单选/默认俄文模板/PSD 开关/帮助与说明', async () => {
    const wrapper = await openDrawer()
    await switchTab(wrapper, 1)

    expect(wrapper.findAll('.pt-config-title').map((t) => t.text())).toEqual(['踢跟卖触发条件', '汇率', '申诉'])
    const condLabels = wrapper.findAll('.pt-checkbox-label')
    expect(condLabels.map((l) => l.text())).toEqual(['比我贵的', '比我便宜的推荐', '和我相同的推荐'])
    const condInputs = wrapper.findAll('.pt-checkbox-label input')
    expect(condInputs.map((c) => (c.element as HTMLInputElement).checked)).toEqual([false, true, true])
    expect(wrapper.find('.pt-config-rate').text()).toBe('实时汇率：1人民币 = 12.5 ₽')

    const radioLabels = wrapper.findAll('.pt-radio-label')
    expect(radioLabels.map((l) => l.text())).toEqual(['价格异常', '非我方商品推荐'])
    const radios = wrapper.findAll('.pt-radio-label input')
    expect(radios.map((r) => r.attributes('value'))).toEqual(['price', 'notMine'])
    expect(radios.map((r) => (r.element as HTMLInputElement).checked)).toEqual([false, true])

    const textarea = wrapper.find('textarea[aria-label="申诉内容"]')
    expect((textarea.element as HTMLTextAreaElement).value).toBe(DEFAULT_APPEAL_TEXT)
    expect(textarea.attributes('rows')).toBe('5')
    expect(textarea.attributes('placeholder')).toBe('请输入申诉内容...')

    const sw = wrapper.find('.pt-switch')
    expect(sw.attributes('role')).toBe('switch')
    expect(sw.attributes('aria-checked')).toBe('true')
    expect(sw.classes()).toContain('is-on')
    expect(wrapper.find('.pt-config-switch-row__label').text()).toBe('上传证据文件(Yandex)')
    expect(wrapper.find('.pt-config-switch-row .pt-help').attributes('title')).toBe(
      '开启后执行时把已生成的商品PSD上传到Yandex网盘，公开链接会附进申诉文案与执行记录；PSD生成失败的商品不带证据上传；列表里手动上传过证据的商品直接用该链接，不再重新生成',
    )
    expect(wrapper.find('.pt-config-switch-row__tip').text()).toBe(
      '生成 PSD 需消耗积分，按图层数计费：35 积分/层，生成成功才扣费。图层数由 AI 拆解结果决定，每个商品的实际消耗会在执行日志里逐条列出。',
    )
  })

  it('填入默认申诉文案；保存写入 localStorage、提示并 1.2s 切回清单', async () => {
    vi.useFakeTimers()
    const wrapper = await openDrawer()
    await switchTab(wrapper, 1)

    const textarea = wrapper.find('textarea[aria-label="申诉内容"]')
    await textarea.setValue('')
    await button(wrapper, '填入默认申诉文案').trigger('click')
    expect((textarea.element as HTMLTextAreaElement).value).toBe(DEFAULT_APPEAL_TEXT)

    await wrapper.findAll('.pt-checkbox-label input')[0].setValue(true)
    await wrapper.findAll('.pt-radio-label input')[0].setValue(true)
    await wrapper.find('.pt-switch').trigger('click')
    expect(wrapper.find('.pt-switch').attributes('aria-checked')).toBe('false')
    await textarea.setValue('  custom 申诉  ')

    await button(wrapper, '保存配置').trigger('click')
    expect(lastToast()).toEqual(['配置保存成功', 'success'])
    expect(JSON.parse(localStorage.getItem(KICK_CONFIG_STORAGE_KEY) as string)).toEqual({
      cond1: true,
      cond2: true,
      cond3: true,
      appeal: 'price',
      text: 'custom 申诉',
      psd: false,
    })
    expect((textarea.element as HTMLTextAreaElement).value).toBe('custom 申诉')
    // 立刻仍停留在配置页签
    expect(wrapper.findAll('.pt-drawer__tab')[1].classes()).toContain('is-active')
    await vi.advanceTimersByTimeAsync(1200)
    await flushMicro()
    expect(wrapper.findAll('.pt-drawer__tab')[0].classes()).toContain('is-active')
    expect(wrapper.find('.pt-kick-panel').exists()).toBe(true)
  })

  it('申诉内容为空时保存回退默认模板', async () => {
    const wrapper = await openDrawer()
    await switchTab(wrapper, 1)
    await wrapper.find('textarea[aria-label="申诉内容"]').setValue('   ')
    await button(wrapper, '保存配置').trigger('click')
    expect(JSON.parse(localStorage.getItem(KICK_CONFIG_STORAGE_KEY) as string).text).toBe(DEFAULT_APPEAL_TEXT)
  })

  it('从 localStorage 读取已保存配置；损坏 JSON 回退默认', async () => {
    localStorage.setItem(
      KICK_CONFIG_STORAGE_KEY,
      JSON.stringify({ cond1: true, cond2: false, cond3: false, appeal: 'price', text: 'stored', psd: false }),
    )
    const wrapper = await openDrawer()
    // psd=false 时未生成的商品显示「未开启」占位标签
    const notEnabled = kickRows(wrapper)[0].find('.pt-tag--info')
    expect(notEnabled.text()).toBe('未开启')
    expect(notEnabled.attributes('title')).toBe(
      '任务配置里「上传证据文件(Yandex)」未开启，执行任务时不会生成 PSD 证据。如需生成，请到「任务配置」页签开启后重跑。',
    )
    await switchTab(wrapper, 1)
    expect(wrapper.findAll('.pt-checkbox-label input').map((c) => (c.element as HTMLInputElement).checked)).toEqual([
      true,
      false,
      false,
    ])
    expect((wrapper.findAll('.pt-radio-label input')[0].element as HTMLInputElement).checked).toBe(true)
    expect((wrapper.find('textarea[aria-label="申诉内容"]').element as HTMLTextAreaElement).value).toBe('stored')
    expect(wrapper.find('.pt-switch').attributes('aria-checked')).toBe('false')

    localStorage.setItem(KICK_CONFIG_STORAGE_KEY, '{bad json')
    const wrapper2 = await openDrawer()
    await switchTab(wrapper2, 1)
    expect(wrapper2.findAll('.pt-checkbox-label input').map((c) => (c.element as HTMLInputElement).checked)).toEqual([
      false,
      true,
      true,
    ])
    expect((wrapper2.find('textarea[aria-label="申诉内容"]').element as HTMLTextAreaElement).value).toBe(
      DEFAULT_APPEAL_TEXT,
    )
    expect(wrapper2.find('.pt-switch').attributes('aria-checked')).toBe('true')
  })
})

describe('跟卖保护抽屉 · 清单选择 / 删除 / 刷新', () => {
  it('全选/半选、已选数量、批量删除校验与确认/取消', async () => {
    const wrapper = await openDrawer()
    await button(wrapper, '批量删除').trigger('click')
    expect(lastToast()).toEqual(['请先勾选要删除的踢跟卖记录！', 'warning'])
    expect(wrapper.find('.pt-confirm').exists()).toBe(false)

    await selectRow(wrapper, 0)
    expect(wrapper.find('.pt-kick-toolbar__sel').text().replace(/\s+/g, ' ')).toBe('已选 1 条')
    const headCheckbox = wrapper.find('.pt-kick-table thead input[type="checkbox"]')
    expect((headCheckbox.element as HTMLInputElement).indeterminate).toBe(true)
    expect((headCheckbox.element as HTMLInputElement).checked).toBe(false)

    await button(wrapper, '批量删除').trigger('click')
    let confirm = wrapper.find('.pt-confirm')
    expect(confirm.find('.pt-confirm__body').text()).toBe('是否确认删除选中的 1 条踢跟卖记录？')
    await button(confirm as unknown as VueWrapper, '取消').trigger('click')
    expect(wrapper.find('.pt-confirm').exists()).toBe(false)
    expect(postCalls('/api/patrol/kick/batch-delete').length).toBe(0)

    await button(wrapper, '批量删除').trigger('click')
    confirm = wrapper.find('.pt-confirm')
    const listBefore = getCalls('/api/patrol/kick/list').length
    await button(confirm as unknown as VueWrapper, '确定').trigger('click')
    await flushMicro()
    expect(lastPostBody('/api/patrol/kick/batch-delete')).toEqual({ ids: [11], confirm: true })
    expect(lastToast()).toEqual(['删除成功', 'success'])
    expect(getCalls('/api/patrol/kick/list').length).toBe(listBefore + 1)
    expect(wrapper.find('.pt-kick-toolbar__sel').text().replace(/\s+/g, ' ')).toBe('已选 0 条')

    // 全选
    await wrapper.find('.pt-kick-table thead input[type="checkbox"]').setValue(true)
    expect(wrapper.find('.pt-kick-toolbar__sel').text().replace(/\s+/g, ' ')).toBe('已选 4 条')
    const head2 = wrapper.find('.pt-kick-table thead input[type="checkbox"]')
    expect((head2.element as HTMLInputElement).indeterminate).toBe(false)
    expect(kickRows(wrapper).every((r) => (r.find('input[type="checkbox"]').element as HTMLInputElement).checked)).toBe(true)

    // 取消全选
    await wrapper.find('.pt-kick-table thead input[type="checkbox"]').setValue(false)
    expect(wrapper.find('.pt-kick-toolbar__sel').text().replace(/\s+/g, ' ')).toBe('已选 0 条')
  })

  it('单行删除需确认，确认后调用 DELETE 并刷新', async () => {
    const wrapper = await openDrawer()
    const listBefore = getCalls('/api/patrol/kick/list').length
    await button(kickRows(wrapper)[1], '删除').trigger('click')
    const confirm = wrapper.find('.pt-confirm')
    expect(confirm.find('.pt-confirm__body').text()).toBe('是否确认删除该条踢跟卖记录？')
    expect(mocks.http.delete).not.toHaveBeenCalled()
    await button(confirm as unknown as VueWrapper, '确定').trigger('click')
    await flushMicro()
    expect(mocks.http.delete).toHaveBeenCalledWith('/api/patrol/kick/12')
    expect(lastToast()).toEqual(['删除成功', 'success'])
    expect(getCalls('/api/patrol/kick/list').length).toBe(listBefore + 1)
  })

  it('删除失败提示服务端消息或兜底文案', async () => {
    const wrapper = await openDrawer()
    mocks.http.delete.mockRejectedValueOnce(new Error('记录不存在'))
    await button(kickRows(wrapper)[0], '删除').trigger('click')
    await button(wrapper.find('.pt-confirm') as unknown as VueWrapper, '确定').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['记录不存在', 'error'])
  })

  it('刷新：重载清单并调用 refresh-counts 写回跟卖数量；失败给出提示', async () => {
    const wrapper = await openDrawer()
    const listBefore = getCalls('/api/patrol/kick/list').length
    setPost('/api/patrol/kick/refresh-counts', {
      items: [
        { id: 11, ok: true, patrolNumber: 5 },
        { id: 12, ok: false, msg: 'cookie 失效' },
      ],
    })
    await button(wrapper, '刷新').trigger('click')
    await flushMicro()
    expect(getCalls('/api/patrol/kick/list').length).toBe(listBefore + 1)
    expect(lastPostBody('/api/patrol/kick/refresh-counts')).toEqual({ ids: [11, 12, 13, 14] })
    expect(kickRows(wrapper)[0].find('.pt-kick-count').text()).toBe('5')

    // 全部失败
    setPost('/api/patrol/kick/refresh-counts', { items: [{ id: 11, ok: false }] })
    await button(wrapper, '刷新').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['跟卖数量统计失败，请检查对应店铺 Cookie 是否已配置/有效', 'warning'])

    // 请求异常
    setPost('/api/patrol/kick/refresh-counts', () => {
      throw new Error('统计服务不可用')
    })
    await button(wrapper, '刷新').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['统计服务不可用', 'warning'])
  })
})

describe('跟卖保护抽屉 · 上传 PSD', () => {
  it('校验非 .psd 与超过 100MB 的文件，不发请求', async () => {
    const wrapper = await openDrawer()
    const fileInput = wrapper.find('input.pt-hidden-file')
    expect(fileInput.attributes('accept')).toBe('.psd')

    await button(kickRows(wrapper)[0], '上传PSD').trigger('click')
    setInputFiles(fileInput, [new File(['x'], 'note.txt', { type: 'text/plain' })])
    await fileInput.trigger('change')
    await flushMicro()
    expect(lastToast()).toEqual(['仅支持 .psd 文件', 'error'])

    await button(kickRows(wrapper)[0], '上传PSD').trigger('click')
    setInputFiles(fileInput, [{ name: 'big.psd', size: 100 * 1024 * 1024 + 1 }])
    await fileInput.trigger('change')
    await flushMicro()
    expect(lastToast()).toEqual(['文件超过 100MB，请压缩后再上传', 'error'])

    expect(postCalls('/api/patrol/kick/upload-psd').length).toBe(0)
    expect(kickRows(wrapper)[0].find('.pt-kick-evidence .pt-muted').text()).toBe('未生成')
  })

  it('上传成功：multipart 字段、spinner、写回链接、提示与日志', async () => {
    const wrapper = await openDrawer()
    let resolveUpload: AnyFn = () => {}
    setPost('/api/patrol/kick/upload-psd', () => new Promise((resolve) => (resolveUpload = resolve)))
    const file = new File(['psd-bytes'], 'evidence.psd')
    const fileInput = wrapper.find('input.pt-hidden-file')

    await button(kickRows(wrapper)[0], '上传PSD').trigger('click')
    setInputFiles(fileInput, [file])
    fileInput.trigger('change')
    await flushMicro()

    // 请求中：按钮禁用并显示 spinner
    const uploadingBtn = kickRows(wrapper)[0].find('.pt-kick-actions button')
    expect(uploadingBtn.attributes('disabled')).toBeDefined()
    expect(uploadingBtn.find('.pt-spin').exists()).toBe(true)
    expect(postCalls('/api/patrol/kick/upload-psd').length).toBe(1)
    const body = postCalls('/api/patrol/kick/upload-psd')[0][1]
    expect(body instanceof FormData).toBe(true)
    expect((body as FormData).get('shopId')).toBe('1')
    expect((body as FormData).get('userShopId')).toBe('501')
    expect((body as FormData).get('productId')).toBe('9001')
    expect(((body as FormData).get('file') as File).name).toBe('evidence.psd')

    resolveUpload({
      psdDiskUrl: 'https://disk.example/uploaded.psd',
      psdOssUrl: 'https://oss.example/uploaded.psd',
      status: 1,
    })
    await flushMicro()
    expect(lastToast()).toEqual(['上传成功', 'success'])
    const links = kickRows(wrapper)[0]
      .findAll('.pt-kick-evidence a.pt-link')
      .map((a) => ({ text: a.text(), href: a.attributes('href') }))
    expect(links).toEqual([
      { text: 'OSS 源文件', href: 'https://oss.example/uploaded.psd' },
      { text: '下载 PSD', href: 'https://disk.example/uploaded.psd' },
    ])
    expect(kickRows(wrapper)[0].find('.pt-kick-evidence').text()).not.toContain('Yandex 网盘')
    expect(kickRows(wrapper)[0].find('.pt-kick-actions button').attributes('disabled')).toBeUndefined()

    await switchTab(wrapper, 3)
    const texts = logTexts(wrapper)
    expect(texts[texts.length - 1]).toBe(
      '[SKU 111] 手动上传 PSD 成功，执行时将直接作为证据: https://disk.example/uploaded.psd',
    )
    expect(logLines(wrapper)[logLines(wrapper).length - 1].classes()).toContain('is-success')
  })

  it('上传未返回网盘链接或失败时提示错误且不写回', async () => {
    const wrapper = await openDrawer()
    const fileInput = wrapper.find('input.pt-hidden-file')
    const file = new File(['psd-bytes'], 'evidence.PSD')

    setPost('/api/patrol/kick/upload-psd', { psdStatus: 1 })
    await button(kickRows(wrapper)[0], '上传PSD').trigger('click')
    setInputFiles(fileInput, [file])
    await fileInput.trigger('change')
    await flushMicro()
    expect(lastToast()).toEqual(['上传未返回网盘链接', 'error'])
    expect(kickRows(wrapper)[0].find('.pt-kick-evidence .pt-muted').text()).toBe('未生成')

    setPost('/api/patrol/kick/upload-psd', () => {
      throw Object.assign(new Error('Request failed'), { response: { data: { detail: 'PSD 文件损坏' } } })
    })
    await button(kickRows(wrapper)[0], '上传PSD').trigger('click')
    setInputFiles(fileInput, [file])
    await fileInput.trigger('change')
    await flushMicro()
    expect(lastToast()).toEqual(['PSD 文件损坏', 'error'])
    expect(kickRows(wrapper)[0].find('.pt-kick-actions button').attributes('disabled')).toBeUndefined()

    setPost('/api/patrol/kick/upload-psd', () => {
      throw new Error('')
    })
    await button(kickRows(wrapper)[0], '上传PSD').trigger('click')
    setInputFiles(fileInput, [file])
    await fileInput.trigger('change')
    await flushMicro()
    expect(lastToast()).toEqual(['上传失败', 'error'])
  })

  it('缺少店铺信息的行不可上传', async () => {
    listRows = [
      {
        id: 21,
        shopId: null,
        userShopId: null,
        productId: 9021,
        sku: '909',
        offerId: 'OF-21',
        name: '缺店铺',
        price: 10,
        patrolNumber: 1,
      },
    ]
    listTotal = 1
    const wrapper = await openDrawer()
    await button(kickRows(wrapper)[0], '上传PSD').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['该行缺少店铺信息，无法上传', 'warning'])
    expect(postCalls('/api/patrol/kick/upload-psd').length).toBe(0)
  })
})

describe('跟卖保护抽屉 · 踢跟卖记录', () => {
  it('记录表头、帮助提示、行内容与标签映射', async () => {
    const wrapper = await openDrawer()
    await switchTab(wrapper, 2)
    const table = wrapper.find('.pt-kick-record-table')
    expect(table.findAll('thead th').map((th) => th.text())).toEqual([
      '店铺',
      '我方SKU',
      '我方售价(₽)',
      '竞品SKU',
      '竞品售价(₽)',
      '申诉类型',
      '任务配置',
      '申诉说明',
      '证据链接(Yandex)',
      '执行时间',
      '上传结果',
    ])
    expect(table.find('thead .pt-help').attributes('title')).toBe(
      '证据已提交至 Ozon 平台，等待官方审核处理。可稍后刷新页面，查看跟卖数量的更新结果。',
    )
    const rows = table.findAll('tbody tr')
    expect(rows.length).toBe(3)

    const r0 = rows[0]
    const cells0 = r0.findAll('.pt-cell').map((c) => c.text())
    expect(cells0[0]).toBe('店铺甲')
    expect(cells0[1]).toBe('111')
    expect(cells0[2]).toBe('100 ₽')
    expect(cells0[3]).toBe('222')
    expect(cells0[4]).toBe('90 ₽')
    expect(r0.find('.pt-tag--warning').text()).toBe('价格异常')
    expect(cells0[6]).toBe('触发条件=比我便宜的、和我相同的；申诉=非我方商品')
    expect(cells0[7]).toBe('申诉说明A')
    const link0 = r0.find('a.pt-link')
    expect(link0.text()).toBe(shortUrl(LONG_PSD_URL))
    expect(link0.attributes('title')).toBe(LONG_PSD_URL)
    expect(link0.attributes('href')).toBe(LONG_PSD_URL)
    expect(cells0[9]).toBe('2026-12-25 10:00:00')
    expect(r0.find('.pt-sticky-right .pt-tag--success').text()).toBe('成功')

    const r1 = rows[1]
    const cells1 = r1.findAll('.pt-cell').map((c) => c.text())
    expect(cells1[0]).toBe('—')
    expect(cells1[1]).toBe('—')
    expect(cells1[2]).toBe('—')
    expect(r1.find('.pt-tag--info').text()).toBe('非我方商品')
    expect(r1.find('a.pt-link').exists()).toBe(false)
    expect(r1.find('.pt-sticky-right .pt-tag--danger').text()).toBe('失败')

    const r2 = rows[2]
    expect(r2.findAll('.pt-cell').map((c) => c.text())[2]).toBe('50 ₽')
    expect(r2.findAll('.pt-cell').map((c) => c.text())[4]).toBe('60 ₽')
    expect(r2.findAll('.pt-tag--info')[0].text()).toBe('weird')
    expect(r2.find('a.pt-link').text()).toBe('https://disk.example/short')
    expect(r2.find('.pt-sticky-right .pt-tag--info').text()).toBe('其他')
  })

  it('记录筛选：我方SKU/竞品SKU/店铺/查询/重置', async () => {
    const wrapper = await openDrawer()
    await switchTab(wrapper, 2)
    const filter = wrapper.find('.pt-kick-record-filter')

    await filter.find('input[aria-label="我方SKU"]').setValue(' 111 ')
    await button(filter as unknown as VueWrapper, '查询').trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/kick/records')).toEqual({ page: 1, pageSize: 10, mySku: '111' })

    await filter.find('input[aria-label="竞品SKU"]').setValue('222')
    await filter.find('input[aria-label="竞品SKU"]').trigger('keyup.enter')
    await flushMicro()
    expect(lastGetParams('/api/patrol/kick/records')).toEqual({
      page: 1,
      pageSize: 10,
      mySku: '111',
      competitorSku: '222',
    })

    await filter.find('.pt-shop-select__control').trigger('click')
    const options = filter.findAll('.pt-shop-select__option')
    expect(options.map((o) => o.text())).toEqual(['店铺甲 RUB', '店铺乙 CNY'])
    await options[1].trigger('mousedown')
    await flushMicro()
    expect(lastGetParams('/api/patrol/kick/records')).toEqual({
      page: 1,
      pageSize: 10,
      shopId: 2,
      mySku: '111',
      competitorSku: '222',
    })

    await button(filter as unknown as VueWrapper, '重置').trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/kick/records')).toEqual({ page: 1, pageSize: 10 })
    expect((filter.find('input[aria-label="我方SKU"]').element as HTMLInputElement).value).toBe('')
    expect((filter.find('input[aria-label="竞品SKU"]').element as HTMLInputElement).value).toBe('')
  })

  it('记录分页与空态', async () => {
    recordTotal = 25
    const wrapper = await openDrawer()
    await switchTab(wrapper, 2)
    expect(wrapper.find('.pt-pagination__total').text()).toBe('共 25 条')
    await wrapper.findAll('.pt-pagination__page').find((p) => p.text() === '2')!.trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/kick/records')).toEqual({ page: 2, pageSize: 10 })

    recordRows = []
    recordTotal = 0
    const wrapper2 = await openDrawer()
    await switchTab(wrapper2, 2)
    expect(wrapper2.find('.pt-drawer-empty').text()).toBe('暂无执行记录，点击「执行任务」后生成')
  })
})

describe('跟卖保护抽屉 · 执行任务校验与 CK 检查', () => {
  it('未勾选提示；跟卖数量全空跳过并提示；数字 0 保留', async () => {
    const wrapper = await openDrawer()
    await button(wrapper, '执行任务').trigger('click')
    expect(lastToast()).toEqual(['请先勾选要执行踢跟卖的商品！', 'warning'])
    expect(wrapper.find('.pt-confirm').exists()).toBe(false)

    await selectRow(wrapper, 1) // patrolNumber = null
    await button(wrapper, '执行任务').trigger('click')
    expect(lastToast()).toEqual([
      '勾选的商品跟卖数量均为空，已自动跳过执行。请先点『刷新』统计跟卖数量后再执行。',
      'warning',
    ])
    expect(wrapper.find('.pt-confirm').exists()).toBe(false)

    // 数字 0 保留：勾选 row1（空）与 row2（0）
    await selectRow(wrapper, 2)
    await button(wrapper, '执行任务').trigger('click')
    await flushMicro()
    const confirm = wrapper.find('.pt-confirm')
    expect(confirm.exists()).toBe(true)
    expect(confirm.find('.pt-confirm__title').text()).toBe('警告')
    expect(confirm.find('.pt-confirm__body').text()).toBe(buildKickExecuteConfirmMsg(true))
    expect(confirm.find('.pt-confirm__body').text()).toContain('每图层 35 积分')
    expect(confirm.find('.pt-confirm__body').text()).toContain('提交后无法撤回')
    const btns = confirm.findAll('.pt-modal__footer button')
    expect(btns.map((b) => b.text())).toEqual(['取消', '确认提交'])
    await btns[0].trigger('click')
    expect(wrapper.find('.pt-confirm').exists()).toBe(false)
    expect(postCalls('/api/patrol/kick/execute').length).toBe(0)
  })

  it('PSD 关闭时确认文案不含积分说明', async () => {
    localStorage.setItem(
      KICK_CONFIG_STORAGE_KEY,
      JSON.stringify({ cond1: false, cond2: true, cond3: true, appeal: 'notMine', text: 't', psd: false }),
    )
    const wrapper = await openDrawer()
    await selectRow(wrapper, 2)
    await button(wrapper, '执行任务').trigger('click')
    await flushMicro()
    const body = wrapper.find('.pt-confirm__body').text()
    expect(body).toBe(buildKickExecuteConfirmMsg(false))
    expect(body).not.toContain('35 积分')
    expect(body).toContain('无法撤回')
  })

  it('CK 检查：存在 cookieBound=false 的店铺时提示并阻止提交', async () => {
    listRows = listRows.map((r) => (r.id === 12 ? { ...r, patrolNumber: 3 } : r))
    const wrapper = await openDrawer()
    await selectRow(wrapper, 0) // 店铺甲 cookieBound=true
    await selectRow(wrapper, 1) // 店铺乙 cookieBound=false
    await button(wrapper, '执行任务').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['店铺Cookie不可用，请重新绑定后重试（涉及店铺：店铺乙）', 'error'])
    expect(wrapper.find('.pt-confirm').exists()).toBe(false)
    expect(postCalls('/api/patrol/kick/execute').length).toBe(0)
  })

  it('店铺列表获取失败时跳过 CK 检查并继续确认流程', async () => {
    setGet('/api/patrol/shops', [])
    const wrapper = await openDrawer()
    await selectRow(wrapper, 2)
    await button(wrapper, '执行任务').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['店铺列表获取失败，未能校验 Cookie 状态，已跳过该校验', 'warning'])
    expect(wrapper.find('.pt-confirm').exists()).toBe(true)
    expect(getCalls('/api/patrol/shops').length).toBe(2)
  })
})

describe('跟卖保护抽屉 · 执行确认与轮询', () => {
  it('确认提交 POST execute（含 confirm:true 与 config）、切日志、轮询进度、DONE 后刷新并停止', async () => {
    vi.useFakeTimers()
    const wrapper = await openDrawer()
    await selectRow(wrapper, 2) // row 13：patrolNumber=0 保留

    const pollSince: any[] = []
    let progressResp: any = {
      status: 'RUNNING',
      done: 0,
      total: 1,
      items: [
        {
          sku: '333',
          offerId: '',
          userShopId: 503,
          ok: true,
          total: 3,
          matched: 2,
          skipped: 1,
          complaints: [
            { competitorSku: 'C1', priceRub: 90, result: '成功' },
            { competitorSku: 'C2', priceRub: 80, result: '失败', msg: '商品不存在'.repeat(20) },
            { competitorSku: 'C3', result: '其他' },
            { competitorSku: 'C4', matched: true, result: '其他' },
          ],
        },
      ],
    }
    setGet('/api/patrol/kick/execute/progress', (_url: string, config: any) => {
      pollSince.push(config?.params?.since)
      return progressResp
    })

    await confirmExecute(wrapper)

    expect(lastPostBody('/api/patrol/kick/execute')).toEqual({
      ids: [13],
      config: {
        cond1: false,
        cond2: true,
        cond3: true,
        appeal: 'notMine',
        text: DEFAULT_APPEAL_TEXT,
        psd: true,
      },
      confirm: true,
    })
    // 切到任务日志
    expect(wrapper.findAll('.pt-drawer__tab')[3].classes()).toContain('is-active')
    // 关掉确认框
    expect(wrapper.find('.pt-confirm').exists()).toBe(false)

    await vi.advanceTimersByTimeAsync(0)
    await flushMicro()
    expect(pollSince).toEqual([0])
    let texts = logTexts(wrapper)
    expect(texts).toContain('任务开始运行')
    expect(texts).toContain('成功读取商品：1 条')
    expect(texts).toContain(
      `任务配置：${kickConfigSummary({
        cond1: false,
        cond2: true,
        cond3: true,
        appeal: 'notMine',
        text: DEFAULT_APPEAL_TEXT,
        psd: true,
      })}`,
    )
    expect(texts).toContain('「上传证据文件(Yandex)」已开启：执行时将上传商品主图到 Yandex 网盘，并附进申诉文案')
    expect(texts).toContain('任务已受理（共 1 个商品），正在后台执行…')
    expect(texts).toContain('[SKU 333] 竞品共 3 条，命中 2 条，未命中/跳过 1 条')
    expect(texts).toContain('[成功] SKU C1 价90₽')
    expect(texts).toContain(`[失败] SKU C2 ${trimTxt('商品不存在'.repeat(20), 40)}`)
    expect(texts).toContain('[未命中] SKU C3')
    expect(texts).toContain('[命中·未提交] SKU C4')
    const lines = logLines(wrapper)
    expect(lines.find((l) => l.text().includes('[成功] SKU C1'))!.classes()).toContain('is-success')
    expect(lines.find((l) => l.text().includes('[失败] SKU C2'))!.classes()).toContain('is-error')
    expect(lines.find((l) => l.text().includes('[未命中] SKU C3'))!.classes()).toContain('is-info')

    // 2s 后下一次轮询，since 递增为已消费条数 1；返回 DONE
    const listBefore = getCalls('/api/patrol/kick/list').length
    const recBefore = getCalls('/api/patrol/kick/records').length
    progressResp = { status: 'DONE', matchedCount: 2, okCount: 1, failCount: 1, otherCount: 0 }
    await vi.advanceTimersByTimeAsync(2000)
    await flushMicro()
    expect(pollSince).toEqual([0, 1])
    texts = logTexts(wrapper)
    expect(texts).toContain('任务执行完成：命中 2 条（提交成功 1，失败 1，未命中/其他 0 条）')
    expect(lastToast()).toEqual(['任务执行完成', 'success'])
    expect(getCalls('/api/patrol/kick/records').length).toBe(recBefore + 1)
    expect(getCalls('/api/patrol/kick/list').length).toBe(listBefore + 1)

    // DONE 后不再轮询
    await vi.advanceTimersByTimeAsync(6000)
    await flushMicro()
    expect(pollSince.length).toBe(2)
  })

  it('执行时跳过跟卖数量为空的商品并写入日志', async () => {
    vi.useFakeTimers()
    setGet('/api/patrol/shops', SHOPS.map((s) => ({ ...s, cookieBound: true })))
    listRows = listRows.map((r) =>
      r.id === 11 ? { ...r, patrolNumber: null } : r.id === 12 ? { ...r, patrolNumber: 0 } : r,
    )
    const wrapper = await openDrawer()
    await selectRow(wrapper, 0) // 11: 空 -> 跳过
    await selectRow(wrapper, 1) // 12: 0 保留
    await selectRow(wrapper, 2) // 13: 0 保留

    await confirmExecute(wrapper)
    expect(lastPostBody('/api/patrol/kick/execute').ids).toEqual([12, 13])
    await flushMicro()
    const texts = logTexts(wrapper)
    expect(texts).toContain('成功读取商品：2 条')
    expect(texts).toContain('已自动跳过跟卖数量为空的商品 1 条：SKU 111')
  })

  it('DONE 带 msg：异常日志、警告 toast', async () => {
    vi.useFakeTimers()
    const wrapper = await openDrawer()
    await selectRow(wrapper, 2)
    setGet('/api/patrol/kick/execute/progress', {
      status: 'DONE',
      msg: '部分竞品处理异常',
      matchedCount: 0,
      okCount: 0,
      failCount: 0,
      otherCount: 0,
    })
    await confirmExecute(wrapper)
    await vi.advanceTimersByTimeAsync(0)
    await flushMicro()
    const texts = logTexts(wrapper)
    expect(texts).toContain('任务异常结束：部分竞品处理异常')
    expect(texts).toContain('任务执行完成：命中 0 条（提交成功 0，失败 0，未命中/其他 0 条）')
    expect(lastToast()).toEqual(['任务执行结束（有异常）', 'warning'])
  })

  it('execute 响应分支：stalled / running 接续 / 拒绝 / 网络异常', async () => {
    vi.useFakeTimers()
    // stalled
    let wrapper = await openDrawer()
    await selectRow(wrapper, 2)
    setPost('/api/patrol/kick/execute', { accepted: false, stalled: true, done: 0, total: 2 })
    await confirmExecute(wrapper)
    expect(logTexts(wrapper)).toContain(
      '上一次执行任务已停止更新（0/2），可能因服务重启而中断。点「执行任务」可重置后重新执行。',
    )
    // 非运行中，关闭无需确认
    await wrapper.find('.pt-drawer__close').trigger('click')
    expect(wrapper.emitted('update:visible')).toEqual([[false]])

    // running：接续已有任务
    wrapper = await openDrawer()
    await selectRow(wrapper, 2)
    const pollSince: any[] = []
    let progressResp: any = { status: 'RUNNING', done: 2, total: 2, items: [] }
    setGet('/api/patrol/kick/execute/progress', (_url: string, config: any) => {
      pollSince.push(config?.params?.since)
      return progressResp
    })
    setPost('/api/patrol/kick/execute', { accepted: false, running: true, done: 1, total: 2 })
    await confirmExecute(wrapper)
    expect(logTexts(wrapper)).toContain('已有执行任务在后台运行中（1/2），已切换到该任务进度。')
    await vi.advanceTimersByTimeAsync(0)
    await flushMicro()
    expect(pollSince).toEqual([1])
    progressResp = { status: 'DONE', matchedCount: 1, okCount: 1, failCount: 0, otherCount: 0 }
    await vi.advanceTimersByTimeAsync(2000)
    await flushMicro()
    expect(logTexts(wrapper)).toContain('任务执行完成：命中 1 条（提交成功 1，失败 0，未命中/其他 0 条）')

    // rejected
    wrapper = await openDrawer()
    await selectRow(wrapper, 2)
    setPost('/api/patrol/kick/execute', { accepted: false, msg: '已有任务运行中' })
    await confirmExecute(wrapper)
    expect(logTexts(wrapper)).toContain('任务受理被拒绝：已有任务运行中')

    // 异常
    wrapper = await openDrawer()
    await selectRow(wrapper, 2)
    setPost('/api/patrol/kick/execute', () => {
      throw new Error('网络错误')
    })
    await confirmExecute(wrapper)
    expect(logTexts(wrapper)).toContain('执行受理失败：网络错误')
  })
})

describe('跟卖保护抽屉 · 轮询异常处理', () => {
  it('进度查询连续异常 3 次后停止轮询', async () => {
    vi.useFakeTimers()
    const wrapper = await openDrawer()
    await selectRow(wrapper, 2)
    let failCount = 0
    setGet('/api/patrol/kick/execute/progress', () => {
      failCount += 1
      throw new Error('boom')
    })
    await confirmExecute(wrapper)
    await vi.advanceTimersByTimeAsync(0)
    await flushMicro()
    expect(failCount).toBe(1)
    await vi.advanceTimersByTimeAsync(2000)
    await flushMicro()
    expect(failCount).toBe(2)
    // 两次失败尚未停止
    expect(logTexts(wrapper)).not.toContain('进度查询连续失败，已停止轮询。任务可能仍在后台执行，请到「踢跟卖记录」查看结果。')
    await vi.advanceTimersByTimeAsync(2000)
    await flushMicro()
    expect(failCount).toBe(3)
    expect(logTexts(wrapper)).toContain(
      '进度查询连续失败，已停止轮询。任务可能仍在后台执行，请到「踢跟卖记录」查看结果。',
    )
    await vi.advanceTimersByTimeAsync(6000)
    await flushMicro()
    expect(failCount).toBe(3)

    // 运行状态已结束 → 关闭不再弹确认
    await wrapper.find('.pt-drawer__close').trigger('click')
    expect(wrapper.emitted('update:visible')).toEqual([[false]])
  })

  it('后台任务 NONE 连续 3 次停止轮询', async () => {
    vi.useFakeTimers()
    const wrapper = await openDrawer()
    await selectRow(wrapper, 2)
    let noneCount = 0
    setGet('/api/patrol/kick/execute/progress', () => {
      noneCount += 1
      return { status: 'NONE' }
    })
    await confirmExecute(wrapper)
    await vi.advanceTimersByTimeAsync(0)
    await flushMicro()
    await vi.advanceTimersByTimeAsync(2000)
    await flushMicro()
    expect(noneCount).toBe(2)
    await vi.advanceTimersByTimeAsync(2000)
    await flushMicro()
    expect(noneCount).toBe(3)
    expect(logTexts(wrapper)).toContain(
      '后台任务已不存在，已停止轮询。请到「踢跟卖记录」查看已提交的结果。',
    )
    await vi.advanceTimersByTimeAsync(6000)
    await flushMicro()
    expect(noneCount).toBe(3)
  })

  it('RUNNING 且 stalled 立即停止轮询并提示', async () => {
    vi.useFakeTimers()
    const wrapper = await openDrawer()
    await selectRow(wrapper, 2)
    let polls = 0
    setGet('/api/patrol/kick/execute/progress', () => {
      polls += 1
      return { status: 'RUNNING', stalled: true, done: 1, total: 2, items: [] }
    })
    await confirmExecute(wrapper)
    await vi.advanceTimersByTimeAsync(0)
    await flushMicro()
    expect(polls).toBe(1)
    expect(logTexts(wrapper)).toContain(
      '执行任务已停止更新超过 30 分钟（1/2），可能已中断。点「执行任务」可重置后重新执行。',
    )
    await vi.advanceTimersByTimeAsync(6000)
    await flushMicro()
    expect(polls).toBe(1)
  })
})

describe('跟卖保护抽屉 · 关闭确认与打开接续进度', () => {
  it('执行中关闭需确认：继续运行不关闭；仍要关闭发出事件并停止轮询', async () => {
    vi.useFakeTimers()
    const wrapper = await openDrawer()
    await selectRow(wrapper, 2)
    let polls = 0
    setGet('/api/patrol/kick/execute/progress', () => {
      polls += 1
      return { status: 'RUNNING', done: 0, total: 1, items: [] }
    })
    await confirmExecute(wrapper)
    await vi.advanceTimersByTimeAsync(0)
    await flushMicro()
    expect(polls).toBe(1)

    await wrapper.find('.pt-drawer__close').trigger('click')
    let confirm = wrapper.find('.pt-confirm')
    expect(confirm.exists()).toBe(true)
    expect(confirm.find('.pt-confirm__body').text()).toBe(
      '踢跟卖任务正在后台执行中：关闭抽屉不会取消它，重开会自动接续进度显示，但请不要在关闭期间重复执行。确定关闭吗？',
    )
    const btns = confirm.findAll('.pt-modal__footer button')
    expect(btns.map((b) => b.text())).toEqual(['继续运行', '仍要关闭'])
    await btns[0].trigger('click')
    expect(wrapper.find('.pt-confirm').exists()).toBe(false)
    expect(wrapper.emitted('update:visible')).toBeUndefined()
    // 仍在轮询
    await vi.advanceTimersByTimeAsync(2000)
    await flushMicro()
    expect(polls).toBe(2)

    await wrapper.find('.pt-drawer__close').trigger('click')
    confirm = wrapper.find('.pt-confirm')
    await btns[1].trigger('click')
    expect(wrapper.emitted('update:visible')).toEqual([[false]])
    expect(wrapper.find('.pt-confirm').exists()).toBe(false)
    await wrapper.setProps({ visible: false })
    await vi.advanceTimersByTimeAsync(6000)
    await flushMicro()
    expect(polls).toBe(2)
  })

  it('打开时接续 RUNNING 任务并轮询至 DONE', async () => {
    vi.useFakeTimers()
    const pollSince: any[] = []
    let progressResp: any = { status: 'RUNNING', done: 2, total: 3, items: [] }
    setGet('/api/patrol/kick/execute/progress', (_url: string, config: any) => {
      pollSince.push(config?.params?.since)
      return progressResp
    })
    const wrapper = await openDrawer()
    expect(pollSince).toEqual([0])
    await switchTab(wrapper, 3)
    expect(logTexts(wrapper)).toContain('检测到执行中的任务（2/3），已接续进度显示。')

    progressResp = { status: 'DONE', matchedCount: 1, okCount: 1, failCount: 0, otherCount: 0 }
    await vi.advanceTimersByTimeAsync(0)
    await flushMicro()
    expect(pollSince).toEqual([0, 2])
    expect(logTexts(wrapper)).toContain('任务执行完成：命中 1 条（提交成功 1，失败 0，未命中/其他 0 条）')
    expect(lastToast()).toEqual(['任务执行完成', 'success'])
    await vi.advanceTimersByTimeAsync(6000)
    await flushMicro()
    expect(pollSince.length).toBe(2)
  })

  it('打开时已有 DONE 提示已完成', async () => {
    setGet('/api/patrol/kick/execute/progress', { status: 'DONE' })
    let wrapper = await openDrawer()
    await switchTab(wrapper, 3)
    expect(logTexts(wrapper)).toContain('上一次执行任务已完成，可到「踢跟卖记录」查看结果。')
    expect(wrapper.find('.pt-kick-log__line').exists()).toBe(true)
  })

  it('打开时 DONE 带 msg 显示异常日志', async () => {
    setGet('/api/patrol/kick/execute/progress', { status: 'DONE', msg: '任务超时' })
    const wrapper = await openDrawer()
    await switchTab(wrapper, 3)
    expect(logTexts(wrapper)).toContain('上一次执行任务异常结束：任务超时')
  })

  it('打开时 RUNNING 且 stalled 不接续并提示', async () => {
    let calls = 0
    setGet('/api/patrol/kick/execute/progress', () => {
      calls += 1
      return { status: 'RUNNING', stalled: true, done: 1, total: 3 }
    })
    const wrapper = await openDrawer()
    await switchTab(wrapper, 3)
    expect(logTexts(wrapper)).toContain(
      '执行任务已停止更新超过 30 分钟（1/3），可能已中断。点「执行任务」可重置后重新执行。',
    )
    expect(calls).toBe(1)
    await wrapper.find('.pt-drawer__close').trigger('click')
    expect(wrapper.emitted('update:visible')).toEqual([[false]])
  })

  it('关闭后重开：重置页签、勾选、日志与记录筛选', async () => {
    const wrapper = await openDrawer()
    await selectRow(wrapper, 0)
    expect(wrapper.find('.pt-kick-toolbar__sel').text().replace(/\s+/g, ' ')).toBe('已选 1 条')

    // 产生一条日志（上传 PSD 成功）
    const fileInput = wrapper.find('input.pt-hidden-file')
    await button(kickRows(wrapper)[0], '上传PSD').trigger('click')
    setInputFiles(fileInput, [new File(['x'], 'a.psd')])
    await fileInput.trigger('change')
    await flushMicro()

    await switchTab(wrapper, 2)
    await wrapper.find('.pt-kick-record-filter input[aria-label="我方SKU"]').setValue('abc')
    await button(wrapper.find('.pt-kick-record-filter') as unknown as VueWrapper, '查询').trigger('click')
    await flushMicro()
    expect(lastGetParams('/api/patrol/kick/records')).toMatchObject({ mySku: 'abc' })

    await wrapper.setProps({ visible: false })
    await flushMicro(3)
    await wrapper.setProps({ visible: true })
    await flushMicro()

    expect(wrapper.findAll('.pt-drawer__tab')[0].classes()).toContain('is-active')
    expect(wrapper.find('.pt-kick-toolbar__sel').text().replace(/\s+/g, ' ')).toBe('已选 0 条')
    expect(lastGetParams('/api/patrol/kick/list')).toEqual({ page: 1, pageSize: 10 })
    expect(lastGetParams('/api/patrol/kick/records')).toEqual({ page: 1, pageSize: 10 })
    await switchTab(wrapper, 2)
    expect((wrapper.find('input[aria-label="我方SKU"]').element as HTMLInputElement).value).toBe('')
    await switchTab(wrapper, 3)
    expect(wrapper.find('.pt-kick-log__empty').text()).toBe('暂无日志')
    expect(logLines(wrapper).length).toBe(0)
  })
})

describe('跟卖保护抽屉 · 售价币种换算与刷新边界', () => {
  it('按行 currencyCode 展示：RUB 行主值 ₽、副值按 rubPerCny 换算人民币', async () => {
    listRows = [
      { ...LIST_ROWS[0], id: 31, price: 100, currencyCode: 'RUB' },
      { ...LIST_ROWS[0], id: 32, price: 100, currencyCode: 'CNY' },
      { ...LIST_ROWS[0], id: 33, price: 100, currencyCode: null },
    ]
    listTotal = listRows.length
    const wrapper = await openDrawer()
    const rows = kickRows(wrapper)
    expect(rows[0].find('.pt-kick-price').text()).toBe('₽100')
    expect(rows[0].find('.pt-kick-price-sub').text()).toBe('¥8.00')
    expect(rows[1].find('.pt-kick-price').text()).toBe('¥100')
    expect(rows[1].find('.pt-kick-price-sub').text()).toBe('1250.00 ₽')
    expect(rows[2].find('.pt-kick-price').text()).toBe('¥100')
    expect(rows[2].find('.pt-kick-price-sub').text()).toBe('1250.00 ₽')
  })

  it('RUB 行缺少 rubPerCny 时副值显示 — ¥，不误按人民币乘汇率', async () => {
    listRows = [{ ...LIST_ROWS[0], id: 31, price: 100, currencyCode: 'RUB' }]
    listTotal = 1
    const wrapper = await openDrawer({ exchangeRate: { rubPerCny: null, cnyPerRub: 12.5 } })
    const row = kickRows(wrapper)[0]
    expect(row.find('.pt-kick-price').text()).toBe('₽100')
    expect(row.find('.pt-kick-price-sub').text()).toBe('— ¥')
  })

  it('刷新：ok 但 patrolNumber 为 null 时清空旧数量，不保留陈旧值', async () => {
    listRows = [{ ...LIST_ROWS[0], id: 11, patrolNumber: 2 }]
    listTotal = 1
    const wrapper = await openDrawer()
    expect(kickRows(wrapper)[0].find('.pt-kick-count').text()).toBe('2')
    setPost('/api/patrol/kick/refresh-counts', { items: [{ id: 11, ok: true, patrolNumber: null }] })
    await button(wrapper, '刷新').trigger('click')
    await flushMicro()
    expect(kickRows(wrapper)[0].find('.pt-kick-count').exists()).toBe(false)
    expect(kickRows(wrapper)[0].find('.pt-muted').text()).toBe('—')
  })
})
