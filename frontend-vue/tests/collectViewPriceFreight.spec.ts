import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  toast: vi.fn(),
  route: { query: {} as Record<string, string> },
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))
vi.mock('vue-router', () => ({ useRoute: () => mocks.route, useRouter: () => ({ push: () => undefined }) }))
vi.mock('@/legacy/collect/adapter', () => ({ installLegacyApi: () => undefined }))
vi.mock('@/legacy/collect/loader', () => ({ loadLegacyCollect: () => Promise.resolve() }))

import CollectView from '../src/modules/catalog/views/CollectView.vue'

interface Row {
  id: string
  title: string
  sku: string
  status: string
  group: string
  category: string
  categoryPath?: string
  price: number
  currency: string
  store: string
  sourcePrice: number | null
  domesticFreight?: number | null
  internationalFreight?: number | null
  sourceId: string
  sourceName: string
  sourceLink: string
  assignee: string
  claimedAt: string | null
  createdAt: string
  note: string
  publishStatus: string | null
  images: string[]
  videos?: string[]
  coverVideoUrl?: string
  attributeStatus?: string
  attributeStatusLabel?: string
  attributeStatusReasons?: string[]
}

function makeRow(id: string, overrides: Record<string, unknown> = {}): Row {
  return {
    id,
    title: `商品 ${id}`,
    sku: `SKU-${id}`,
    status: 'unpublished',
    group: '重点',
    category: '玩具/减压玩具',
    categoryPath: '玩具 / 减压玩具',
    price: 59.06,
    currency: 'CNY',
    store: '店铺甲',
    sourcePrice: 15.8,
    sourceId: `1688-${id}`,
    sourceName: '货源',
    sourceLink: `https://detail.1688.com/offer/${id}.html`,
    assignee: '张三',
    claimedAt: null,
    createdAt: '2026-12-24 10:00:00',
    note: '',
    publishStatus: null,
    images: [`https://cdn.example/${id}.jpg`],
    videos: [],
    ...overrides,
  }
}

const ROWS: Row[] = [
  makeRow('with-freight', {
    title: 'Набор скейтборда для пальцев с пандусом и аксессуарами',
    sku: '3437046037',
    price: 59.06,
    sourcePrice: 15.8,
    domesticFreight: 5,
    internationalFreight: 7.023,
  }),
  makeRow('free-freight', {
    sourcePrice: 12,
    domesticFreight: 0,
    internationalFreight: 0,
  }),
  makeRow('missing-freight', {
    sourcePrice: 0,
    domesticFreight: null,
    internationalFreight: undefined,
  }),
  makeRow('invalid-freight', {
    sourcePrice: 10,
    domesticFreight: '' as unknown as number,
    internationalFreight: 'abc' as unknown as number,
  }),
]

function setupHttp(rows: Row[] = ROWS) {
  mocks.http.get.mockImplementation(async (url: string) => {
    if (url === '/api/products') {
      return { data: { list: rows, total: rows.length } }
    }
    if (url === '/api/products/stats') {
      return { data: { stats: { unpublished: rows.length }, total: rows.length } }
    }
    return { data: {} }
  })
  mocks.http.post.mockResolvedValue({ data: {} })
  mocks.http.delete.mockResolvedValue({ data: {} })
}

function mountView() {
  return mount(CollectView, {
    attachTo: document.body,
    global: {
      stubs: { Plus: true, RefreshCw: true, Search: true, Trash2: true },
    },
  })
}

function freightValues(wrapper: ReturnType<typeof mountView>, rowIndex: number) {
  const cell = wrapper.findAll('tbody tr')[rowIndex].findAll('td')[6]
  return {
    cell,
    labels: cell.findAll('.price-label').map(node => node.text()),
    values: cell.findAll('.price-value').map(node => node.text()),
  }
}

describe('CollectView 货源价格列三行运费展示', () => {
  let wrapper: ReturnType<typeof mountView> | null = null

  beforeEach(() => {
    vi.clearAllMocks()
    mocks.route.query = {}
    setupHttp()
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    document.body.innerHTML = ''
  })

  it('在同一单元格展示货源价格、国内运费、国际运费三行并保持其他列结构', async () => {
    wrapper = mountView()
    await flushPromises()

    const headers = wrapper.findAll('thead th').map(th => th.text())
    expect(headers).toHaveLength(11)
    expect(headers[6]).toBe('货源价格')
    // 货源列加宽以容纳三行标签，其他列宽不变
    const cols = wrapper.findAll('colgroup col')
    expect(cols).toHaveLength(11)
    expect(cols[1].attributes('style')).toContain('320px')
    expect(cols[5].attributes('style')).toContain('85px')
    expect(cols[6].attributes('style')).toContain('132px')
    expect(cols[7].attributes('style')).toContain('80px')

    const rows = wrapper.findAll('tbody tr')
    expect(rows).toHaveLength(4)
    expect(rows[0].findAll('td')).toHaveLength(11)

    const reported = freightValues(wrapper, 0)
    expect(reported.labels).toEqual(['货源价格', '国内运费', '国际运费'])
    expect(reported.values).toEqual(['¥15.8', '¥5', '¥7.02'])
    expect(reported.cell.findAll('.price-line')).toHaveLength(3)
    expect(reported.cell.findAll('.price-value')[0].attributes('title')).toBe('货源')
    expect(reported.cell.findAll('.price-value')[1].attributes('title')).toContain('国内运费')
    expect(reported.cell.findAll('.price-value')[2].attributes('title')).toContain('国际运费')
    // 售价列不受影响
    expect(rows[0].findAll('td')[4].text()).toBe('¥59.06')
  })

  it('0 运费按金额显示，缺失/空串/非法金额统一用占位符', async () => {
    wrapper = mountView()
    await flushPromises()

    const free = freightValues(wrapper, 1)
    expect(free.values).toEqual(['¥12', '¥0', '¥0'])
    expect(free.cell.findAll('.price-value.dim')).toHaveLength(0)

    for (const index of [2, 3]) {
      const missing = freightValues(wrapper, index)
      expect(missing.labels).toEqual(['货源价格', '国内运费', '国际运费'])
      expect(missing.values).toEqual(index === 2 ? ['—', '—', '—'] : ['¥10', '—', '—'])
      expect(missing.cell.findAll('.price-value.dim')).toHaveLength(index === 2 ? 3 : 2)
    }
    // 仅非法运费时不得回退到 ¥ 金额；缺失货源价同样占位
    expect(freightValues(wrapper, 2).cell.text()).not.toContain('¥')
    expect(freightValues(wrapper, 3).cell.findAll('.price-value')[1].text()).toBe('—')
    expect(freightValues(wrapper, 3).cell.findAll('.price-value')[2].text()).toBe('—')
  })
})
