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
    price: 59.9,
    currency: 'CNY',
    store: '店铺甲',
    sourcePrice: 18,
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

const API_ROWS: Row[] = [
  makeRow('complete', {
    attributeStatus: 'complete',
    attributeStatusLabel: '已补全',
    attributeStatusReasons: [],
    videos: ['https://cdn.example/v1.mp4', 'https://cdn.example/v2.mp4'],
  }),
  makeRow('supplement', {
    title: '待补充商品',
    attributeStatus: 'supplement',
    attributeStatusLabel: '待补充',
    attributeStatusReasons: [
      '材质 4975 未填入（来源特征：Материал）',
      '特征「Объем, мл」未匹配到类目属性',
    ],
    publishStatus: 'published',
  }),
  makeRow('action', {
    attributeStatus: 'action',
    attributeStatusLabel: '需处理',
    attributeStatusReasons: ['缺少商品图片', '未匹配类目：缺少类目 ID（descriptionCategoryId/typeId）'],
  }),
  makeRow('missing'),
  makeRow('label-fallback', { attributeStatus: 'supplement' }),
]

const listCalls: Array<Record<string, unknown>> = []

function setupHttp(rows: Row[] = API_ROWS) {
  listCalls.length = 0
  mocks.http.get.mockImplementation(async (url: string, config?: { params?: Record<string, unknown> }) => {
    if (url === '/api/products') {
      listCalls.push({ ...(config?.params || {}) })
      return { data: { list: rows, total: rows.length } }
    }
    if (url === '/api/products/stats') {
      return { data: { stats: { unpublished: 3, published: 1 }, total: 4 } }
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
      stubs: {
        Plus: true,
        RefreshCw: true,
        Search: true,
        Trash2: true,
      },
    },
  })
}

describe('CollectView 属性状态列与筛选', () => {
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

  it('移除分组列并展示属性状态徽章、tooltip 原因与安全回退', async () => {
    wrapper = mountView()
    await flushPromises()

    const headers = wrapper.findAll('thead th').map(th => th.text())
    expect(headers).toContain('属性评分')
    expect(headers).not.toContain('分组')
    expect(headers).toHaveLength(11)
    const statusHeader = wrapper.findAll('thead th')[2]
    expect(statusHeader.text()).toBe('属性评分')
    expect(statusHeader.attributes('title')).toContain('属性评分')
    expect(statusHeader.attributes('title')).toContain('已补全')
    expect(statusHeader.attributes('title')).toContain('待补充')
    expect(statusHeader.attributes('title')).toContain('需处理')
    expect(wrapper.findAll('colgroup col')[2].attributes('style')).toContain('100px')

    const rows = wrapper.findAll('tbody tr')
    expect(rows).toHaveLength(API_ROWS.length)

    const completeBadge = rows[0].find('.attr-badge')
    expect(completeBadge.text()).toBe('已补全')
    expect(completeBadge.classes()).toContain('attr-complete')
    expect(completeBadge.attributes('title')).toContain('已补全：必填项齐全')

    const supplementBadge = rows[1].find('.attr-badge')
    expect(supplementBadge.text()).toBe('待补充')
    expect(supplementBadge.classes()).toContain('attr-supplement')
    const supplementTitle = supplementBadge.attributes('title') || ''
    expect(supplementTitle).toContain('待补充：必填项齐全')
    expect(supplementTitle).toContain('材质 4975 未填入（来源特征：Материал）')
    expect(supplementTitle).toContain('特征「Объем, мл」未匹配到类目属性')
    expect(supplementTitle.split('\n')).toHaveLength(3)

    const actionBadge = rows[2].find('.attr-badge')
    expect(actionBadge.text()).toBe('需处理')
    expect(actionBadge.classes()).toContain('attr-action')
    const actionTitle = actionBadge.attributes('title') || ''
    expect(actionTitle).toContain('需处理：存在阻断项')
    expect(actionTitle).toContain('缺少商品图片')

    // 字段缺失时安全回退为 '-'，不白屏
    const missingCell = rows[3].findAll('td')[2]
    expect(missingCell.find('.attr-badge').exists()).toBe(false)
    expect(missingCell.text()).toBe('-')
    // 只有状态码没有 label 时使用内置中文映射
    expect(rows[4].find('.attr-badge').text()).toBe('待补充')

    // 原有视频角标、1688 货源徽标、搜同款与操作列保持
    expect(rows[0].find('.video-badge').text()).toContain('▶ 视频')
    expect(rows[0].find('.source-tag-badge').attributes('href')).toBe('https://detail.1688.com/offer/complete.html')
    expect(rows[0].find('.source-tag-badge').text()).toContain('1688: 1688-complete')
    expect(rows[0].find('.link-search1688').text()).toBe('搜同款')
    const actionCell = rows[0].find('td.actions-col')
    expect(actionCell.exists()).toBe(true)
    expect(actionCell.find('.actions').exists()).toBe(true)
    expect(actionCell.text()).toContain('AI丰富信息')
    expect(actionCell.text()).not.toContain('AI优化')
    expect(actionCell.text()).toContain('发布')
  })

  it('属性状态筛选与状态 tab、搜索、刷新、重置组合正确', async () => {
    wrapper = mountView()
    await flushPromises()
    expect(listCalls).toHaveLength(1)
    expect(listCalls[0].attributeStatus).toBeUndefined()
    expect(listCalls[0]).toMatchObject({ page: 1, pageSize: 200 })

    const select = wrapper.find('select[aria-label="按属性状态筛选"]')
    expect(select.findAll('option').map(option => option.text())).toEqual([
      '全部', '已补全', '待补充', '需处理',
    ])
    const optionValues = select.findAll('option').map(option => option.attributes('value'))
    expect(optionValues).toEqual(['', 'complete', 'supplement', 'action'])

    // 选择待补充 → 请求带 attributeStatus=supplement
    await select.setValue('supplement')
    await flushPromises()
    expect(listCalls[listCalls.length - 1]).toMatchObject({
      page: 1,
      pageSize: 200,
      attributeStatus: 'supplement',
    })

    // 与发布状态 tab 叠加
    const publishedTab = wrapper.findAll('.tab').find(tab => tab.text().includes('已发布'))
    expect(publishedTab).toBeTruthy()
    await publishedTab!.trigger('click')
    await flushPromises()
    expect(listCalls[listCalls.length - 1]).toMatchObject({
      status: 'published',
      attributeStatus: 'supplement',
    })

    // 与 keyword 搜索叠加
    const input = wrapper.find('.search input')
    await input.setValue('待补充商品')
    const searchButton = wrapper.findAll('.toolbar button').find(btn => btn.text() === '搜索')
    expect(searchButton).toBeTruthy()
    await searchButton!.trigger('click')
    await flushPromises()
    expect(listCalls[listCalls.length - 1]).toMatchObject({
      status: 'published',
      attributeStatus: 'supplement',
      keyword: '待补充商品',
    })

    // 刷新保留当前所有筛选条件
    const refreshButton = wrapper.findAll('.toolbar button').find(btn => btn.text().includes('刷新'))
    expect(refreshButton).toBeTruthy()
    await refreshButton!.trigger('click')
    await flushPromises()
    expect(listCalls[listCalls.length - 1]).toMatchObject({
      status: 'published',
      attributeStatus: 'supplement',
      keyword: '待补充商品',
    })

    // 重置清空关键字、发布状态 tab 与属性状态筛选
    const resetButton = wrapper.findAll('.toolbar button').find(btn => btn.text() === '重置')
    expect(resetButton).toBeTruthy()
    await resetButton!.trigger('click')
    await flushPromises()
    const lastCall = listCalls[listCalls.length - 1]
    expect(lastCall.attributeStatus).toBeUndefined()
    expect(lastCall.status).toBeUndefined()
    expect(lastCall.keyword).toBeUndefined()
    expect(listCalls).toHaveLength(6)
    expect((wrapper.find('select[aria-label="按属性状态筛选"]').element as HTMLSelectElement).value).toBe('')
    expect((wrapper.find('.search input').element as HTMLInputElement).value).toBe('')
  })
})
