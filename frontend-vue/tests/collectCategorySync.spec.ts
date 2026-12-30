import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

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
vi.mock('@/legacy/collect/adapter', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/legacy/collect/adapter')>()
  return { ...actual, installLegacyApi: () => undefined }
})
vi.mock('@/legacy/collect/loader', () => ({ loadLegacyCollect: () => Promise.resolve() }))

import { buildLegacyApi } from '../src/legacy/collect/adapter'
import CollectView from '../src/modules/catalog/views/CollectView.vue'

const AUKKA_PATH = 'Детские товары / Игрушки и игры / Игрушки-антистресс / Поп-ит, симпл-димпл и снаперс / AUKKA'
const LEGACY_COLLECT_PATH = resolve(__dirname, '../public/legacy/collect.js')
const LEGACY_COLLECT_MIRROR_PATH = resolve(__dirname, '../../frontend/js/pages/collect.js')

interface LegacyCollectApi {
  renderCategoryCell: (product: Record<string, any>) => string
  getCategoryDisplayInfo: (product: Record<string, any>) => {
    display: string; state: string; stateLabel: string; hint: string; source: string
  }
  aiMatchCategoryForProduct: () => Promise<void>
  markManualCategorySelection: (descId: number, typeId: number, label: string, extra?: Record<string, any>) => void
  updateEditCategoryUI: (label: string, state: string) => void
}

function loadLegacyCollect(): LegacyCollectApi {
  const code = readFileSync(LEGACY_COLLECT_PATH, 'utf8')
  const storeStub = { subscribe: () => () => undefined }
  const routerStub = { register: () => undefined }
  const factory = new Function(
    'window',
    'document',
    'Store',
    'Router',
    'console',
    `${code}\n;return { renderCategoryCell, getCategoryDisplayInfo, aiMatchCategoryForProduct, markManualCategorySelection, updateEditCategoryUI };`,
  )
  return factory(window, document, storeStub, routerStub, console) as LegacyCollectApi
}

describe('类目 API 适配层（P0-3）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.http.post.mockResolvedValue({ status: 200, data: { matched: true, description_category_id: 17028741, type_id: 92851, label: '电子 / 手机 / 智能手机', confidence: 'high' } })
  })

  it('matchCategory 调 /api/categories/match 并携带完整路径/标题/描述/平台/商品ID/图片', async () => {
    const api = buildLegacyApi()
    const res = await api.matchCategory(AUKKA_PATH, 'ozon', 'Поп-ит', {
      categoryPath: AUKKA_PATH,
      title: 'Поп-ит',
      description: '描述',
      productId: 'p_1',
      images: ['https://img.example/a.jpg'],
    })
    expect(mocks.http.post).toHaveBeenCalledWith(
      '/api/categories/match',
      {
        category: AUKKA_PATH,
        categoryPath: AUKKA_PATH,
        platform: 'ozon',
        title: 'Поп-ит',
        description: '描述',
        productId: 'p_1',
        images: ['https://img.example/a.jpg'],
      },
      expect.objectContaining({ timeout: 90000 }),
    )
    expect(res.code).toBe(200)
    expect(res.data.type_id).toBe(92851)
  })

  it('老 3 参数 matchCategory 保持兼容；aiMatchCategory 走 /api/categories/ai-match', async () => {
    const api = buildLegacyApi()
    await api.matchCategory('电子 > 手机 > 智能手机', 'ozon', '标题')
    expect(mocks.http.post.mock.calls[0][1]).toMatchObject({
      category: '电子 > 手机 > 智能手机',
      categoryPath: '电子 > 手机 > 智能手机',
      platform: 'ozon',
      title: '标题',
      description: '',
      productId: '',
      images: [],
    })
    await api.aiMatchCategory('电子 > 手机 > 智能手机', '标题', '描述')
    expect(mocks.http.post.mock.calls[1][0]).toBe('/api/categories/ai-match')
  })

  it('categorySyncEnsure/status/rematch 调用持久化任务接口', async () => {
    const api = buildLegacyApi()
    mocks.http.post.mockResolvedValue({ data: { created: false, jobId: null } })
    mocks.http.get.mockResolvedValue({ data: { syncing: false, counts: {} } })
    await api.categorySyncEnsure({ trigger: 'collect_page' })
    await api.categorySyncStatus()
    await api.categorySyncRematch({ scope: 'failed' })
    expect(mocks.http.post.mock.calls[0][0]).toBe('/api/catalog/category-sync/ensure')
    expect(mocks.http.get.mock.calls[0][0]).toBe('/api/catalog/category-sync/status')
    expect(mocks.http.post.mock.calls[1][0]).toBe('/api/catalog/category-sync/rematch')
    expect(mocks.http.post.mock.calls[1][1]).toEqual({ scope: 'failed', productIds: [] })
  })
})

describe('legacy collect.js 类目展示/编辑匹配（P0-3 / P0-4 / P1-4）', () => {
  let legacy: LegacyCollectApi

  beforeEach(() => {
    document.body.innerHTML = ''
    vi.clearAllMocks()
    ;(window as any).Toast = { show: vi.fn() }
    ;(window as any)._editingProduct = undefined
    ;(window as any)._editSessionId = 'sess-1'
    legacy = loadLegacyCollect()
  })

  it('renderCategoryCell 使用后端中文展示字段，不展示 AUKKA/俄文', () => {
    const html = legacy.renderCategoryCell({
      categoryPath: AUKKA_PATH,
      category: 'AUKKA',
      categoryDisplay: '儿童用品 / 玩具 / 抗压玩具',
      categoryDisplayState: 'matched',
      categoryDisplayStateLabel: '已匹配',
      categoryDisplayHint: '已匹配',
      categoryDisplaySource: 'category_label',
    })
    expect(html).toContain('儿童用品 / 玩具 / 抗压玩具')
    expect(html).not.toContain('AUKKA')
    expect(html).not.toContain('Детские')

    // 后端字段缺失时按同一规则兜底：来源无中文 → 待匹配，不显示 AUKKA
    const fallback = legacy.renderCategoryCell({
      categoryPath: AUKKA_PATH,
      category: 'AUKKA',
      categoryMatch: { matched: false, syncState: 'failed', errorCode: 'rate_limited', reason: '限流冷却中' },
    })
    const wrap = document.createElement('div')
    wrap.innerHTML = fallback
    expect(wrap.querySelector('.cat-ozon-name')!.textContent).toBe('待匹配')
    expect(wrap.querySelector('.cat-state-badge')!.textContent).toBe('匹配失败')
    expect(wrap.querySelector('.cat-ozon-name')!.textContent).not.toContain('AUKKA')
    expect(wrap.querySelector('.cat-ozon-name')!.textContent).not.toContain('Детские')
    // tooltip 保留原始证据与原因，便于排查
    expect(wrap.querySelector('.category-unmatched')!.getAttribute('title')).toContain('限流冷却中')
  })

  it('getCategoryDisplayInfo 优先级：有效 ID 对中文标签 > 中文来源 > 待匹配', () => {
    const label = legacy.getCategoryDisplayInfo({
      descriptionCategoryId: 17028741,
      typeId: 92851,
      categoryMatch: { matched: true, label: '电子 / 手机 / 智能手机' },
    })
    expect(label.display).toBe('电子 / 手机 / 智能手机')
    expect(label.source).toBe('category_label')
    const russianOnly = legacy.getCategoryDisplayInfo({
      descriptionCategoryId: 17028741,
      typeId: 92851,
      categoryMatch: { matched: true, label: 'Электроника / Смартфоны' },
    })
    expect(russianOnly.display).not.toContain('Электроника')
    expect(russianOnly.source).toBe('fallback')

    const sourceZh = legacy.getCategoryDisplayInfo({
      categoryPath: AUKKA_PATH,
      category: '儿童用品/玩具',
      categorySourceRaw: AUKKA_PATH,
      categoryMatch: { matched: false, syncState: 'pending' },
    })
    expect(sourceZh.display).toContain('儿童用品')
    expect(sourceZh.display).toContain('玩具')
    expect(sourceZh.source).toBe('source_zh')
    expect(sourceZh.display).not.toContain('AUKKA')

    const fallback = legacy.getCategoryDisplayInfo({
      categoryPath: AUKKA_PATH,
      categoryMatch: { matched: false, errorCode: 'network', retryable: true, reason: '网络异常' },
    })
    expect(fallback.display).toBe('待匹配')
    expect(fallback.state).toBe('failed')
    expect(fallback.stateLabel).toBe('匹配失败')
    expect(fallback.hint).toContain('AUKKA')
  })

  it('编辑页匹配调用 /api/categories/match（传完整路径与商品信息），失败保留空类目并可重试', async () => {
    const matchCategory = vi.fn().mockResolvedValue({
      code: 200,
      msg: 'ok',
      data: {
        matched: false,
        confidence: 'low',
        candidates: [],
        reason: 'AI 限流冷却中',
        error_code: 'rate_limited',
        retryable: true,
      },
    })
    ;(window as any).Api = { matchCategory }
    const product: Record<string, any> = {
      id: 'p_edit_1',
      title: 'Поп-ит антистресс',
      description: '商品描述',
      platform: 'ozon',
      category: '儿童用品/玩具',
      categoryPath: AUKKA_PATH,
      images: ['https://img.example/1.jpg'],
      categorySourceRaw: AUKKA_PATH,
      categoryMatch: { matched: false },
    }
    ;(window as any)._editingProduct = product
    document.body.innerHTML = `
      <span id="editCategoryBreadcrumb">待匹配</span>
      <input id="editCategoryValue" value="" />
      <span id="editCategoryStateBadge"></span>
      <div id="aiMatchResult"></div>
    `

    await legacy.aiMatchCategoryForProduct()

    expect(matchCategory).toHaveBeenCalledWith(
      AUKKA_PATH,
      'ozon',
      'Поп-ит антистресс',
      {
        categoryPath: AUKKA_PATH,
        title: 'Поп-ит антистресс',
        description: '商品描述',
        productId: 'p_edit_1',
        images: ['https://img.example/1.jpg'],
      },
    )
    const resultHtml = document.getElementById('aiMatchResult')!.innerHTML
    expect(resultHtml).toContain('限流')
    expect(resultHtml).toContain('重试匹配')
    // 失败不静默写入类目
    expect(product.descriptionCategoryId).toBeUndefined()
    expect(product.typeId).toBeUndefined()
    expect(product.categoryMatch.matched).toBe(false)
    expect(document.getElementById('editCategoryValue')!.value).toBe('')

    // 低置信度候选：展示候选供人工确认，不自动写入
    matchCategory.mockResolvedValueOnce({
      code: 200,
      data: {
        matched: false,
        confidence: 'medium',
        error_code: 'low_confidence',
        needs_review: true,
        candidates: [{ description_category_id: 17028741, type_id: 92851, label: '电子 / 手机 / 智能手机', confidence: 'medium' }],
        reason: '置信度不足',
      },
    })
    await legacy.aiMatchCategoryForProduct()
    const candidateHtml = document.getElementById('aiMatchResult')!.innerHTML
    expect(candidateHtml).toContain('电子 / 手机 / 智能手机')
    expect(candidateHtml).toContain('selectAICandidate(0)')
    expect(product.descriptionCategoryId).toBeUndefined()
  })

  it('手动确认/选择写入 manualLocked 与 matchedBy=manual 并保留 sourceCategory 证据', () => {
    const product: Record<string, any> = {
      id: 'p_manual',
      category: '儿童用品/玩具',
      categorySourceRaw: AUKKA_PATH,
      categoryPath: AUKKA_PATH,
      categoryMatch: { matched: false, sourceCategory: AUKKA_PATH, reason: '待确认' },
    }
    ;(window as any)._editingProduct = product
    document.body.innerHTML = `
      <span id="editCategoryBreadcrumb"></span>
      <input id="editCategoryValue" value="" />
      <span id="editCategoryStateBadge"></span>
    `
    legacy.markManualCategorySelection(17028973, 92811, '儿童用品 / 玩具 / 抗压玩具', { reason: '人工确认候选类目' })
    legacy.updateEditCategoryUI('儿童用品 / 玩具 / 抗压玩具', 'manual')

    expect(product.descriptionCategoryId).toBe(17028973)
    expect(product.typeId).toBe(92811)
    expect(product.categoryMatch.manualLocked).toBe(true)
    expect(product.categoryMatch.matchedBy).toBe('manual')
    expect(product.categoryMatch.layer).toBe('manual')
    expect(product.categoryMatch.matched).toBe(true)
    expect(product.categoryMatch.sourceCategory).toBe(AUKKA_PATH)
    expect(product.categoryMatch.syncState).toBe('manual')
    expect(document.getElementById('editCategoryBreadcrumb')!.textContent).toBe('儿童用品 / 玩具 / 抗压玩具')
    expect(document.getElementById('editCategoryStateBadge')!.textContent).toBe('手动选择')
  })

  it('frontend/js/pages/collect.js 与 public/legacy/collect.js 保持一致', () => {
    expect(readFileSync(LEGACY_COLLECT_MIRROR_PATH, 'utf8')).toBe(
      readFileSync(LEGACY_COLLECT_PATH, 'utf8'),
    )
  })
})

interface Row {
  id: string; title: string; sku: string; status: string; group: string
  category: string; categoryPath?: string; price: number; currency: string
  store: string; sourcePrice: number | null; sourceId: string; sourceName: string; sourceLink: string
  assignee: string; claimedAt: string | null; createdAt: string; note: string
  publishStatus: string | null; images: string[]
  categoryDisplay?: string; categoryDisplayState?: string
  categoryDisplayStateLabel?: string; categoryDisplayHint?: string
  categoryMatch?: Record<string, any>
}

function makeRow(id: string, overrides: Record<string, unknown> = {}): Row {
  return {
    id,
    title: `商品 ${id}`,
    sku: `SKU-${id}`,
    status: 'unpublished',
    group: '未分组',
    category: 'AUKKA',
    categoryPath: AUKKA_PATH,
    price: 59.9,
    currency: 'CNY',
    store: '店铺甲',
    sourcePrice: 18,
    sourceId: `1688-${id}`,
    sourceName: '货源',
    sourceLink: `https://detail.1688.com/offer/${id}.html`,
    assignee: '',
    claimedAt: null,
    createdAt: '2026-12-24 10:00:00',
    note: '',
    publishStatus: null,
    images: [`https://cdn.example/${id}.jpg`],
    ...overrides,
  }
}

describe('CollectView 类目列中文展示与自动同步（P0-4 / P1-3 / P1-4）', () => {
  let wrapper: ReturnType<typeof mount> | null = null
  let productCalls = 0
  let ensureCalls = 0

  function setup(rows: Row[], statusSequence: Array<Record<string, any>> = [], ensurePayload: Record<string, any> = {}) {
    productCalls = 0
    ensureCalls = 0
    let statusIndex = 0
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/products') {
        productCalls += 1
        return { data: { list: rows, total: rows.length } }
      }
      if (url === '/api/products/stats') return { data: { stats: {}, total: rows.length } }
      if (url === '/api/catalog/category-sync/status') {
        const payload = statusSequence[Math.min(statusIndex, statusSequence.length - 1)] || { syncing: false, counts: {} }
        statusIndex += 1
        return { data: payload }
      }
      return { data: {} }
    })
    mocks.http.post.mockImplementation(async (url: string) => {
      if (url === '/api/catalog/content-scores') return { data: { items: [] } }
      if (url === '/api/catalog/category-sync/ensure') {
        ensureCalls += 1
        if (ensureCalls > 1) {
          return { data: { created: false, started: false, status: { syncing: false, counts: { total: 0, needsSync: 0, failed: 0, needsReview: 0 } } } }
        }
        return { data: { created: false, started: false, status: null, ...ensurePayload } }
      }
      if (url === '/api/catalog/category-sync/rematch') {
        return { data: { created: true, started: true, jobId: 'ccs_test', status: { syncing: true, counts: { total: 1, needsSync: 0, failed: 1, needsReview: 0 }, activeJob: { id: 'ccs_test', status: 'pending', total: 1, processed: 0 } } } }
      }
      return { data: {} }
    })
    mocks.http.put.mockResolvedValue({ data: {} })
    mocks.http.delete.mockResolvedValue({ data: {} })
  }

  function mountView() {
    return mount(CollectView, {
      attachTo: document.body,
      global: { stubs: { Plus: true, RefreshCw: true, Search: true, Trash2: true } },
    })
  }

  beforeEach(() => {
    vi.clearAllMocks()
    mocks.route.query = {}
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    vi.useRealTimers()
    document.body.innerHTML = ''
  })

  it('类目列展示后端中文 categoryDisplay 与状态徽章，不泄漏 AUKKA/俄文；失败可重新匹配', async () => {
    const rows = [
      makeRow('matched', {
        categoryDisplay: '儿童用品 / 玩具 / 抗压玩具',
        categoryDisplayState: 'matched',
        categoryDisplayStateLabel: '已匹配',
        categoryDisplayHint: '已匹配',
      }),
      makeRow('failed', {
        categoryDisplay: '待匹配',
        categoryDisplayState: 'failed',
        categoryDisplayStateLabel: '匹配失败',
        categoryDisplayHint: '限流冷却中；原始类目: Детские товары / AUKKA',
      }),
      makeRow('manual', {
        categoryDisplay: '儿童用品 / 玩具 / -choice',
        categoryDisplayState: 'manual',
        categoryDisplayStateLabel: '手动选择',
      }),
    ]
    setup(rows)
    wrapper = mountView()
    await flushPromises()

    const trs = wrapper.findAll('tbody tr')
    expect(trs).toHaveLength(3)
    const matchedCell = trs[0].findAll('td')[3]
    expect(matchedCell.text()).toContain('儿童用品 / 玩具 / 抗压玩具')
    expect(matchedCell.text()).not.toContain('AUKKA')
    expect(matchedCell.find('.cat-state').exists()).toBe(false)

    const failedCell = trs[1].findAll('td')[3]
    expect(failedCell.text()).toContain('待匹配')
    expect(failedCell.text()).toContain('匹配失败')
    expect(failedCell.text()).not.toContain('AUKKA')
    expect(failedCell.text()).not.toContain('Детские')
    expect(failedCell.find('.cat-rematch').exists()).toBe(true)
    expect(failedCell.find('.cat-cell').attributes('title')).toContain('限流冷却中')

    const manualCell = trs[2].findAll('td')[3]
    expect(manualCell.text()).toContain('手动选择')

    // 单行“重新匹配”调用手动入口 API
    await failedCell.find('.cat-rematch').trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledWith('/api/catalog/category-sync/rematch', {
      scope: 'all', productIds: ['failed'],
    })
  })

  it('进入采集箱调用 ensure 并展示“类目同步中 x/y”，完成后自动刷新列表', async () => {
    vi.useFakeTimers()
    const rows = [makeRow('p1', {
      categoryDisplay: '待匹配',
      categoryDisplayState: 'syncing',
      categoryDisplayStateLabel: '同步中',
    })]
    setup(rows, [
      { syncing: true, processed: 1, total: 2, counts: { total: 2, needsSync: 1, failed: 0, needsReview: 0 }, activeJob: { id: 'ccs_1', status: 'running', total: 2, processed: 1 } },
      { syncing: true, processed: 2, total: 2, counts: { total: 2, needsSync: 1, failed: 0, needsReview: 0 }, activeJob: { id: 'ccs_1', status: 'running', total: 2, processed: 2 } },
      { syncing: false, counts: { total: 2, needsSync: 0, failed: 0, needsReview: 0 } },
    ], {
      created: true,
      started: true,
      status: {
        syncing: true,
        processed: 1,
        total: 2,
        counts: { total: 2, needsSync: 1, failed: 0, needsReview: 0 },
        activeJob: { id: 'ccs_1', status: 'pending', total: 2, processed: 1 },
      },
    })
    wrapper = mountView()
    await flushPromises()

    expect(mocks.http.post).toHaveBeenCalledWith('/api/catalog/category-sync/ensure', { trigger: 'collect_page' })
    expect(wrapper.find('.sync-bar').exists()).toBe(true)
    expect(wrapper.find('.sync-bar').text()).toContain('类目同步中 1/2')
    expect(productCalls).toBe(1)

    await vi.advanceTimersByTimeAsync(900)
    await flushPromises()
    expect(mocks.http.get).toHaveBeenCalledWith('/api/catalog/category-sync/status')

    await vi.advanceTimersByTimeAsync(1600)
    await flushPromises()
    expect(wrapper.find('.sync-bar').text()).toContain('类目同步中 2/2')

    await vi.advanceTimersByTimeAsync(1600)
    await flushPromises()
    await flushPromises()
    // 任务结束后自动重新加载商品列表
    expect(productCalls).toBeGreaterThanOrEqual(2)
    expect(wrapper.find('.sync-bar').exists()).toBe(false)
  })

  it('待同步/失败状态展示轻量状态栏与“重新匹配失败/待确认”入口', async () => {
    vi.useFakeTimers()
    setup(
      [makeRow('p2', { categoryDisplay: '待匹配', categoryDisplayState: 'failed', categoryDisplayStateLabel: '匹配失败' })],
      [{ syncing: false, counts: { total: 3, needsSync: 1, failed: 2, needsReview: 1 } }],
      {
        created: false,
        started: false,
        status: { syncing: false, counts: { total: 3, needsSync: 1, failed: 2, needsReview: 1 } },
      },
    )
    wrapper = mountView()
    await flushPromises()

    const bar = wrapper.find('.sync-bar')
    expect(bar.exists()).toBe(true)
    expect(bar.text()).toContain('类目待同步 1')
    expect(bar.text()).toContain('待确认 1')
    expect(bar.text()).toContain('失败 2')
    const rematchBtn = bar.findAll('button').find(btn => btn.text().includes('重新匹配失败'))
    expect(rematchBtn).toBeTruthy()
    await rematchBtn!.trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledWith('/api/catalog/category-sync/rematch', { scope: 'failed' })
  })
})
