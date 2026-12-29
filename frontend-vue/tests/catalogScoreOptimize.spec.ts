import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  toast: vi.fn(),
  route: { query: {} as Record<string, string> },
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))
vi.mock('vue-router', () => ({ useRoute: () => mocks.route }))
vi.mock('@/legacy/collect/adapter', () => ({ installLegacyApi: () => undefined }))
vi.mock('@/legacy/collect/loader', () => ({ loadLegacyCollect: () => Promise.resolve() }))

import CollectView from '../src/modules/catalog/views/CollectView.vue'

const rows = [
  {
    id: 'p1', title: '商品 p1', sku: 'SKU-1', status: 'unpublished', group: '未分组', category: '玩具/减压玩具',
    categoryPath: '玩具 / 减压玩具', price: 59.9, currency: 'CNY', store: '店铺甲', sourcePrice: 18,
    sourceId: '1688-1', sourceName: '货源', sourceLink: 'https://detail.1688.com/offer/1.html',
    assignee: '张三', claimedAt: null, createdAt: '2026-12-28 10:00:00', note: '', publishStatus: null,
    images: ['https://cdn.example/1.jpg'], videos: [],
  },
  {
    id: 'p2', title: '商品 p2', sku: 'SKU-2', status: 'unpublished', group: '未分组', category: '玩具/减压玩具',
    categoryPath: '玩具 / 减压玩具', price: 39.9, currency: 'CNY', store: '店铺甲', sourcePrice: 12,
    sourceId: '1688-2', sourceName: '货源', sourceLink: 'https://detail.1688.com/offer/2.html',
    assignee: '张三', claimedAt: null, createdAt: '2026-12-28 10:00:00', note: '', publishStatus: null,
    images: ['https://cdn.example/2.jpg'], videos: [],
  },
]

const planNote = '预计增益按采集箱内容评分规则本地估算（未上架预估，officialScoring=false，非 Ozon 官方评分）；生成后需人工审核并确认应用，不自动写回商品、不发布'

function dryPlan(runnable = 1) {
  return {
    dryRun: true,
    started: false,
    jobId: null,
    job: null,
    reason: runnable ? '' : '所选商品已达标或暂无可自动执行的评分缺口',
    total: 2,
    runnable,
    skippedCount: 2 - runnable,
    blockedCount: 2,
    expectedGain: runnable ? 7.5 : 0,
    officialScoring: false,
    note: planNote,
    items: [
      {
        productId: 'p1',
        title: '商品 p1',
        scoreBefore: 29.5,
        plannedGain: runnable ? 7.5 : 0,
        scoreAfterEstimate: runnable ? 37 : 29.5,
        actions: runnable ? ['fill_attributes'] : [],
        actionDetails: runnable ? [{ kind: 'fill_attributes', gapId: 'other_attributes.fill', deltaPoints: 7.5 }] : [],
        blocked: [{ id: 'media.images', label: '图片不足：当前 2 张', deltaPoints: runnable ? 40.5 : 0, reason: '图片/视频生成待接入影策' }],
        blockers: runnable ? [] : ['属性状态阻断：类目缺失'],
        skipped: !runnable,
        reason: runnable ? '' : '暂无可自动执行的评分缺口：图片/视频生成待接入影策',
        itemOptions: runnable ? { allowAi: true, optimizeAttributes: true } : null,
      },
      {
        productId: 'p2',
        title: '商品 p2',
        scoreBefore: 10,
        plannedGain: 0,
        scoreAfterEstimate: 10,
        actions: [],
        actionDetails: [],
        blocked: [{ id: 'media.video', label: '缺少视频', deltaPoints: 0, reason: '图片/视频生成待接入影策' }],
        blockers: [],
        skipped: true,
        reason: '暂无可自动执行的评分缺口：图片/视频生成待接入影策',
        itemOptions: null,
      },
    ],
    missingIds: [],
    previewVersion: 'collect-content-score/v1',
    recheck: null,
    modules: [],
  }
}

function baseJob(id: string, status: string, overrides: Record<string, unknown> = {}) {
  return {
    id,
    status,
    mode: 'score_optimize',
    createdAt: '2026-12-29 10:00:00',
    finishedAt: null,
    options: { allowAi: true, optimizeDescription: false, allowRichContent: false, optimizeAttributes: true },
    items: [],
    summary: { total: 2, pending: 0, running: 0, success: 0, failed: 0, skipped: 1, interrupted: 0 },
    persistence: 'db',
    note: planNote,
    ...overrides,
  }
}

function mountView() {
  return mount(CollectView, {
    attachTo: document.body,
    global: { stubs: { Plus: true, RefreshCw: true, Search: true, Trash2: true } },
  })
}

function baseGet() {
  return async (url: string) => {
    if (url === '/api/products') return { data: { list: rows, total: rows.length } }
    if (url === '/api/products/stats') return { data: { stats: { unpublished: rows.length }, total: rows.length } }
    if (url === '/api/catalog/content-scores') {
      return { data: { items: [{ productId: 'p1', score: 29.5 }, { productId: 'p2', score: 10 }], missingIds: [] } }
    }
    return { data: {} }
  }
}

describe('采集箱评分缺口一键优化', () => {
  let wrapper: ReturnType<typeof mountView> | null = null

  beforeEach(() => {
    vi.clearAllMocks()
    mocks.route.query = {}
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    document.body.innerHTML = ''
  })

  it('工具栏批量入口：dryRun 预计增益与阻断展示、中断状态可见、重试后审核应用', async () => {
    const scoreBodies: unknown[] = []
    let retryBody: unknown = null
    let applyBody: unknown = null
    let jobGets = 0

    const pending = baseJob('enr_s', 'pending', {
      summary: { total: 2, pending: 1, running: 0, success: 0, failed: 0, skipped: 1, interrupted: 0 },
      items: [
        { productId: 'p1', title: '商品 p1', status: 'pending', suggestions: [], notes: [], actions: ['fill_attributes'] },
        { productId: 'p2', title: '商品 p2', status: 'skipped', reason: '暂无可自动执行的评分缺口', suggestions: [], notes: [], actions: [] },
      ],
    })
    const interrupted = baseJob('enr_s', 'interrupted', {
      summary: { total: 2, pending: 0, running: 0, success: 0, failed: 0, skipped: 1, interrupted: 1 },
      items: [
        {
          productId: 'p1', title: '商品 p1', status: 'interrupted',
          reason: '服务重启时任务未完成，已标记为中断；可点击重试继续',
          suggestions: [], notes: [], actions: ['fill_attributes'],
        },
        { productId: 'p2', title: '商品 p2', status: 'skipped', reason: '暂无可自动执行的评分缺口', suggestions: [], notes: [], actions: [] },
      ],
    })
    const completed = baseJob('enr_s', 'completed', {
      summary: { total: 2, pending: 0, running: 0, success: 1, failed: 0, skipped: 1, interrupted: 0 },
      items: [
        {
          productId: 'p1', title: '商品 p1', status: 'success', baseHash: 'base-s1',
          scoreBefore: 29.5, scoreAfterEstimate: 37, estimatedGain: 7.5,
          actions: ['fill_attributes'],
          suggestions: [{
            key: 'attribute:4975', field: 'attribute', label: '材料', before: '', after: 'Металл',
            value: [{ dictionary_value_id: 61936, value: 'Металл' }], source: 'dictionary',
            reason: '按原文特征精确命中本地字典值', safe: true,
          }],
          notes: [],
        },
        { productId: 'p2', title: '商品 p2', status: 'skipped', reason: '暂无可自动执行的评分缺口', suggestions: [], notes: [], actions: [] },
      ],
    })

    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/catalog/enrichment/jobs/enr_s') {
        jobGets += 1
        return { data: jobGets === 1 ? interrupted : completed }
      }
      return baseGet()(url)
    })
    mocks.http.post.mockImplementation(async (url: string, body: any) => {
      if (url === '/api/catalog/content-scores') {
        return { data: { items: [{ productId: 'p1', score: 29.5 }, { productId: 'p2', score: 10 }], missingIds: [] } }
      }
      if (url === '/api/catalog/score-optimize') {
        scoreBodies.push(body)
        if (body.dryRun) return { data: dryPlan(1) }
        return {
          data: {
            ...dryPlan(1),
            dryRun: false,
            started: true,
            jobId: 'enr_s',
            job: pending,
            recheck: { endpoint: '/api/catalog/enrichment/jobs/enr_s/recheck', productIds: ['p1'] },
          },
        }
      }
      if (url === '/api/catalog/enrichment/jobs/enr_s/retry') {
        retryBody = body
        return { data: { jobId: 'enr_s', job: pending } }
      }
      if (url === '/api/catalog/enrichment/apply') {
        applyBody = body
        return {
          data: {
            applied: 1,
            failed: 0,
            results: [{
              productId: 'p1', ok: true, appliedKeys: ['attribute:4975'],
              scoreBefore: 29.5, scoreAfter: 37, baseHash: 'base-s2',
            }],
          },
        }
      }
      return { data: {} }
    })

    wrapper = mountView()
    await flushPromises()

    const scoreButton = () => wrapper!.findAll('.footer button').find(btn => btn.text() === '一键优化评分缺口')!
    expect(scoreButton().attributes('disabled')).toBeDefined()
    const rowChecks = wrapper.findAll('tbody tr input[type="checkbox"]')
    await rowChecks[0].setValue(true)
    await rowChecks[1].setValue(true)
    await flushPromises()
    expect(scoreButton().attributes('disabled')).toBeUndefined()
    await scoreButton().trigger('click')
    await flushPromises()

    expect(scoreBodies[0]).toEqual({ productIds: ['p1', 'p2'], dryRun: true, options: { richTemplateId: 'builtin_main_first' } })
    const dialog = wrapper.find('.enrichment-dialog')
    expect(dialog.exists()).toBe(true)
    expect(dialog.find('h2').text()).toBe('一键优化评分缺口')
    expect(dialog.find('.enrich-options').exists()).toBe(false)
    expect(dialog.text()).toContain(`预计总增益 +7.5 分`)
    expect(dialog.text()).toContain('可优化 1 / 2 个商品')
    expect(dialog.text()).toContain('officialScoring: false')
    expect(dialog.text()).toContain(planNote)
    const p1Plan = dialog.find('.plan-item[data-product-id="p1"]')
    expect(p1Plan.text()).toContain('预估分 29.5 → 37')
    expect(p1Plan.text()).toContain('+7.5')
    expect(p1Plan.text()).toContain('补全属性（fill_attributes）')
    expect(p1Plan.find('.plan-blocked').text()).toContain('图片/视频生成待接入影策')
    const p2Plan = dialog.find('.plan-item[data-product-id="p2"]')
    expect(p2Plan.attributes('data-skipped')).toBe('true')
    expect(p2Plan.text()).toContain('已跳过：')
    expect(dialog.find('.enrich-start').text()).toContain('开始生成（+7.5 分预估）')

    // 开始生成：创建持久化任务；首次轮询即返回 interrupted
    await dialog.find('.enrich-start').trigger('click')
    await flushPromises()
    expect(scoreBodies[1]).toEqual({ productIds: ['p1', 'p2'], dryRun: false, options: { richTemplateId: 'builtin_main_first' } })
    expect(dialog.text()).toContain('已中断（可重试）')
    expect(dialog.text()).toContain('共 2 项：成功 0 · 跳过 1 · 失败 0 · 中断 1')
    expect(dialog.text()).toContain('任务与建议草稿已持久化到数据库')
    expect(dialog.text()).not.toContain('当前服务进程内存')
    const interruptedItem = dialog.find('.enrich-item[data-product-id="p1"]')
    expect(interruptedItem.attributes('data-status')).toBe('interrupted')
    expect(interruptedItem.text()).toContain('已中断：')
    const retryBtn = dialog.find('.enrich-retry')
    expect(retryBtn.exists()).toBe(true)
    expect(retryBtn.text()).toBe('重试失败/中断项')

    // 重试中断项 → 完成进入评审
    await retryBtn.trigger('click')
    await flushPromises()
    expect(retryBody).toEqual({ includeSkipped: true })
    expect(dialog.text()).toContain('生成完成')
    expect(dialog.text()).toContain('共 2 项：成功 1 · 跳过 1 · 失败 0')
    expect(dialog.find('.enrich-retry').exists()).toBe(false)
    const doneItem = dialog.find('.enrich-item[data-product-id="p1"]')
    expect(doneItem.text()).toContain('补全属性（fill_attributes）')
    expect(doneItem.text()).toContain('预估分 29.5 → 37')
    expect(doneItem.text()).toContain('本地字典')
    expect(dialog.find('.enrich-apply').text()).toBe('一键应用全部（1 个商品）')

    await dialog.find('.enrich-apply').trigger('click')
    await flushPromises()
    expect(applyBody).toBeNull()
    expect(dialog.find('.apply-confirm').exists()).toBe(true)
    await dialog.find('.enrich-apply-confirm').trigger('click')
    await flushPromises()
    expect(applyBody).toEqual({
      items: [{
        productId: 'p1',
        baseHash: 'base-s1',
        selections: [{ key: 'attribute:4975', value: [{ dictionary_value_id: 61936, value: 'Металл' }] }],
      }],
    })
    expect(dialog.find('.apply-results').text()).toContain('已应用 1 项')
  })

  it('空缺口/全阻断明确提示且禁用开始生成；无执行缺口时不创建任务', async () => {
    let startCalls = 0
    mocks.http.post.mockImplementation(async (url: string) => {
      if (url === '/api/catalog/content-scores') {
        return { data: { items: [{ productId: 'p1', score: 29.5 }, { productId: 'p2', score: 10 }], missingIds: [] } }
      }
      if (url === '/api/catalog/score-optimize') {
        startCalls += 1
        return { data: dryPlan(0) }
      }
      return { data: {} }
    })
    mocks.http.get.mockImplementation(baseGet())

    wrapper = mountView()
    await flushPromises()
    await wrapper.findAll('tbody tr input[type="checkbox"]')[0].setValue(true)
    await flushPromises()
    await wrapper.findAll('.footer button').find(btn => btn.text() === '一键优化评分缺口')!.trigger('click')
    await flushPromises()

    expect(startCalls).toBe(1)
    const dialog = wrapper.find('.enrichment-dialog')
    const empty = dialog.find('.plan-empty')
    expect(empty.exists()).toBe(true)
    expect(empty.text()).toContain('所选商品已达标或暂无可自动执行的评分缺口')
    expect(empty.text()).toContain('不会调用 AI、不会写库')
    const p1 = dialog.find('.plan-item[data-product-id="p1"]')
    expect(p1.attributes('data-skipped')).toBe('true')
    expect(p1.text()).toContain('暂无可自动执行的评分缺口')
    expect(p1.find('.plan-blocked').text()).toContain('图片/视频生成待接入影策')
    expect(p1.find('.plan-blocked').text()).toContain('属性状态阻断：类目缺失')
    expect(dialog.find('.enrich-start').attributes('disabled')).toBeDefined()
    expect(dialog.text()).toContain('预计总增益 +0 分')
  })

  it('开始生成时若已无执行缺口则留在预估页并明确提示原因', async () => {
    let startCalls = 0
    mocks.http.post.mockImplementation(async (url: string, body: any) => {
      if (url === '/api/catalog/content-scores') {
        return { data: { items: [{ productId: 'p1', score: 29.5 }, { productId: 'p2', score: 10 }], missingIds: [] } }
      }
      if (url === '/api/catalog/score-optimize') {
        if (body.dryRun) return { data: dryPlan(1) }
        startCalls += 1
        return {
          data: {
            ...dryPlan(0),
            dryRun: false,
            started: false,
            jobId: null,
            job: null,
            reason: '所选商品已达标或暂无可自动执行的评分缺口',
          },
        }
      }
      return { data: {} }
    })
    mocks.http.get.mockImplementation(baseGet())

    wrapper = mountView()
    await flushPromises()
    await wrapper.findAll('tbody tr input[type="checkbox"]')[0].setValue(true)
    await flushPromises()
    await wrapper.findAll('.footer button').find(btn => btn.text() === '一键优化评分缺口')!.trigger('click')
    await flushPromises()
    await wrapper.find('.enrichment-dialog .enrich-start').trigger('click')
    await flushPromises()

    expect(startCalls).toBe(1)
    const dialog = wrapper.find('.enrichment-dialog')
    expect(dialog.find('.progress-bar').exists()).toBe(false)
    expect(dialog.find('.plan-notice').text()).toContain('所选商品已达标或暂无可自动执行的评分缺口')
    expect(dialog.find('.plan-empty').exists()).toBe(true)
    expect(dialog.find('.enrich-start').attributes('disabled')).toBeDefined()
  })

  it('评分详情弹窗入口：关闭评分详情并打开评分缺口优化（不新增页面）', async () => {
    const bodies: unknown[] = []
    mocks.http.post.mockImplementation(async (url: string, body: any) => {
      if (url === '/api/catalog/content-scores') {
        return { data: { items: [{ productId: 'p1', score: 29.5 }, { productId: 'p2', score: 10 }], missingIds: [] } }
      }
      if (url === '/api/catalog/score-optimize') {
        bodies.push(body)
        return { data: dryPlan(1) }
      }
      return { data: {} }
    })
    mocks.http.get.mockImplementation(baseGet())

    wrapper = mountView()
    await flushPromises()
    await wrapper.findAll('tbody tr')[0].find('.score-ring').trigger('click')
    await flushPromises()
    expect(wrapper.find('.content-score-dialog').exists()).toBe(true)
    const optimizeBtn = wrapper.find('.content-score-dialog .score-optimize-btn')
    expect(optimizeBtn.exists()).toBe(true)
    expect(optimizeBtn.text()).toBe('一键优化评分缺口')
    await optimizeBtn.trigger('click')
    await flushPromises()

    expect(wrapper.find('.content-score-dialog').exists()).toBe(false)
    const dialog = wrapper.find('.enrichment-dialog')
    expect(dialog.exists()).toBe(true)
    expect(dialog.find('h2').text()).toBe('一键优化评分缺口')
    expect(bodies[0]).toEqual({ productIds: ['p1'], dryRun: true, options: { richTemplateId: 'builtin_main_first' } })
    expect(dialog.text()).toContain('已选 1 个采集箱商品')
  })
})
