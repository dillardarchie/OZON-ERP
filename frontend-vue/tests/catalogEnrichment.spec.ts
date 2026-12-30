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
import EnrichmentDialog from '../src/modules/catalog/components/EnrichmentDialog.vue'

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

function scoreItems(p1Score: number) {
  return [
    { productId: 'p1', score: p1Score },
    { productId: 'p2', score: 29.5 },
  ]
}

const suggestionSafe = {
  key: 'attribute:4975',
  field: 'attribute',
  label: '材料',
  before: '',
  after: 'Металл',
  value: [{ dictionary_value_id: 61936, value: 'Металл' }],
  source: 'dictionary',
  reason: '按原文特征精确命中本地字典值',
  evidence: [{ source: 'characteristics', quote: 'Материал: Металл' }],
  safe: true,
}

const suggestionAi = {
  key: 'title',
  field: 'title',
  label: '标题',
  before: '',
  after: 'Антистресс игрушка EDC для взрослых',
  value: 'Антистресс игрушка EDC для взрослых',
  source: 'ai',
  reason: 'AI 补全缺失标题',
  evidence: [{ source: 'ai', quote: '基于原文事实生成' }],
  safe: false,
}

function pendingJob(id: string, productIds: string[]) {
  return {
    id,
    status: 'pending',
    createdAt: '2026-12-28 10:00:00',
    updatedAt: '2026-12-28 10:00:00',
    startedAt: null,
    finishedAt: null,
    options: { allowRewriteTitle: false, allowRewriteDescription: false },
    items: productIds.map(pid => ({
      productId: pid,
      status: 'pending',
      suggestions: [],
      notes: [],
      baseHash: '',
    })),
    summary: {
      total: productIds.length,
      pending: productIds.length,
      running: 0,
      success: 0,
      failed: 0,
      skipped: 0,
    },
    enrichVersion: 'collect-enrich/v1',
    previewVersion: 'collect-content-score/v1+ozon-content-rating/§7',
    persistence: 'memory',
    note: '任务与草稿仅保存在当前服务进程内存',
  }
}

function completedJob1() {
  return {
    ...pendingJob('enr_1', ['p1', 'p2']),
    status: 'completed',
    summary: { total: 2, pending: 0, running: 0, success: 1, failed: 0, skipped: 1 },
    items: [
      {
        productId: 'p1',
        title: '商品 p1',
        status: 'success',
        baseHash: 'base-hash-1',
        scoreBefore: 29.5,
        scoreAfterEstimate: 37,
        estimatedGain: 7.5,
        suggestions: [suggestionSafe, suggestionAi],
        notes: [{ scope: 'attribute:85', reason: '受保护字段，不自动补全' }],
      },
      {
        productId: 'p2',
        title: '商品 p2',
        status: 'skipped',
        reason: '未发现可安全补全的内容',
        baseHash: '',
        suggestions: [],
        notes: [{ scope: 'attributes', reason: '待补类目：本地缺少类目属性定义' }],
      },
    ],
  }
}

function mountView() {
  return mount(CollectView, {
    attachTo: document.body,
    global: { stubs: { Plus: true, RefreshCw: true, Search: true, Trash2: true } },
  })
}

function baseGetMock() {
  return async (url: string) => {
    if (url === '/api/products') return { data: { list: rows, total: rows.length } }
    if (url === '/api/products/stats') return { data: { stats: { unpublished: rows.length }, total: rows.length } }
    return { data: {} }
  }
}

describe('采集箱 AI 丰富信息流程', () => {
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

  it('行入口生成建议、默认仅勾选安全项、应用选中项后写回并刷新评分环', async () => {
    let scoreCall = 0
    let jobCreatePayload: unknown = null
    let applyPayload: unknown = null

    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/catalog/enrichment/jobs/enr_1') return { data: completedJob1() }
      return baseGetMock()(url)
    })
    mocks.http.post.mockImplementation(async (url: string, body: unknown) => {
      if (url === '/api/catalog/content-scores') {
        scoreCall += 1
        return { data: { items: scoreItems(scoreCall === 1 ? 29.5 : 37), missingIds: [] } }
      }
      if (url === '/api/catalog/enrichment/jobs') {
        jobCreatePayload = body
        return {
          data: {
            jobId: 'enr_1',
            job: pendingJob('enr_1', ['p1']),
          },
        }
      }
      if (url === '/api/catalog/enrichment/apply') {
        applyPayload = body
        return {
          data: {
            applied: 1,
            failed: 0,
            results: [
              {
                productId: 'p1',
                ok: true,
                appliedKeys: ['attribute:4975'],
                scoreBefore: 29.5,
                scoreAfter: 37,
                baseHash: 'base-hash-after',
              },
            ],
          },
        }
      }
      return { data: {} }
    })

    wrapper = mountView()
    await flushPromises()
    expect(wrapper.findAll('tbody tr')[0].find('.ring-num').text()).toBe('29.5')

    // 行操作入口为 AI丰富信息，不再有旧 AI优化 假入口
    const rowActions = wrapper.findAll('tbody tr')[0].find('td.actions-col')
    expect(rowActions.text()).toContain('AI丰富信息')
    expect(rowActions.text()).not.toContain('AI优化')
    await rowActions.findAll('button').find(btn => btn.text() === 'AI丰富信息')!.trigger('click')
    await flushPromises()

    const dialog = wrapper.find('.enrichment-dialog')
    expect(dialog.exists()).toBe(true)
    expect(dialog.text()).toContain('已选 1 个采集箱商品')
    expect(dialog.text()).toContain('默认仅补全缺失项')
    expect((dialog.find('.rewrite-title-toggle').element as HTMLInputElement).checked).toBe(false)
    expect((dialog.find('.rewrite-desc-toggle').element as HTMLInputElement).checked).toBe(false)
    const richToggle = dialog.find('.allow-rich-toggle')
    expect(richToggle.exists()).toBe(true)
    expect((richToggle.element as HTMLInputElement).checked).toBe(true)
    const replaceToggle = dialog.find('.replace-rich-toggle')
    expect(replaceToggle.exists()).toBe(true)
    expect((replaceToggle.element as HTMLInputElement).checked).toBe(false)
    expect(dialog.text()).toContain('生成富内容（图文描述）')
    expect(dialog.text()).toContain('无富内容时用商品原图与俄语卖点生成 Ozon V03 图文；已有有效富内容不覆盖。')
    expect(dialog.text()).toContain('已有副内容也替换')
    expect(dialog.text()).not.toContain('富内容（richContent）本期不自动生成')

    await dialog.find('.enrich-start').trigger('click')
    await flushPromises()

    expect(jobCreatePayload).toEqual({
      productIds: ['p1'],
      options: {
        allowRewriteTitle: false,
        allowRewriteDescription: false,
        allowRichContent: true,
        allowReplaceRichContent: false,
        richTemplateId: 'builtin_main_first',
      },
    })
    expect(mocks.http.get).toHaveBeenCalledWith('/api/catalog/enrichment/jobs/enr_1')

    // 评审阶段：展示进度、来源、证据、前后 diff，跳过项原因可见
    expect(dialog.text()).toContain('生成完成')
    expect(dialog.text()).toContain('共 2 项：成功 1 · 跳过 1 · 失败 0')
    expect(dialog.text()).toContain('任务与草稿保存在当前服务进程内存')
    const p1Item = dialog.find('.enrich-item[data-product-id="p1"]')
    expect(p1Item.text()).toContain('本地字典')
    expect(p1Item.text()).toContain('AI 生成')
    expect(p1Item.text()).toContain('Материал: Металл')
    expect(p1Item.text()).toContain('预估分 29.5 → 37')
    const p2Item = dialog.find('.enrich-item[data-product-id="p2"]')
    expect(p2Item.attributes('data-status')).toBe('skipped')
    expect(p2Item.text()).toContain('已跳过：未发现可安全补全的内容')

    // 默认仅勾选安全项；AI 改写需人工复核默认不勾选
    const safeCheck = p1Item.find('.suggestion-item[data-key="attribute:4975"] input[type="checkbox"]')
    const aiCheck = p1Item.find('.suggestion-item[data-key="title"] input[type="checkbox"]')
    expect((safeCheck.element as HTMLInputElement).checked).toBe(true)
    expect((aiCheck.element as HTMLInputElement).checked).toBe(false)
    expect(dialog.find('.enrich-apply').text()).toBe('应用选中项（1 项）')

    // 取消勾选安全项 → 无选中时按钮禁用；重新勾选后应用
    await safeCheck.setValue(false)
    expect(dialog.find('.enrich-apply').text()).toBe('应用选中项（0 项）')
    expect(dialog.find('.enrich-apply').attributes('disabled')).toBeDefined()
    await safeCheck.setValue(true)
    expect(dialog.find('.enrich-apply').text()).toBe('应用选中项（1 项）')

    await dialog.find('.enrich-apply').trigger('click')
    await flushPromises()

    expect(applyPayload).toEqual({
      items: [
        {
          productId: 'p1',
          baseHash: 'base-hash-1',
          selections: [
            {
              key: 'attribute:4975',
              value: [{ dictionary_value_id: 61936, value: 'Металл' }],
            },
          ],
        },
      ],
    })
    const results = dialog.find('.apply-results')
    expect(results.exists()).toBe(true)
    expect(results.text()).toContain('已应用 1 项')
    expect(results.text()).toContain('预估分 29.5 → 37')
    expect(results.text()).toContain('未自动发布，未写入线上商品')

    // 成功后触发列表与评分环刷新
    const productGets = mocks.http.get.mock.calls.filter(([url]) => url === '/api/products')
    const scorePosts = mocks.http.post.mock.calls.filter(([url]) => url === '/api/catalog/content-scores')
    expect(productGets).toHaveLength(2)
    expect(scorePosts).toHaveLength(2)
    expect(wrapper.findAll('tbody tr')[0].find('.ring-num').text()).toBe('37')
    expect(mocks.toast).toHaveBeenCalledWith('已应用 1 个商品（1 项建议）', 'success')
  })

  it('批量入口传选中商品与选项、失败项重试、冲突应用结果提示且不刷新列表', async () => {
    let jobCreatePayload: unknown = null
    let retryCalled = false
    let retryPayload: unknown = null
    let applyPayload: unknown = null
    let productGetCalls = 0

    const failedJob = {
      ...pendingJob('enr_2', ['p1', 'p2']),
      status: 'completed',
      summary: { total: 2, pending: 0, running: 0, success: 0, failed: 1, skipped: 1 },
      items: [
        {
          productId: 'p1',
          title: '商品 p1',
          status: 'failed',
          error: 'AI 调用超时',
          errorCode: 'ai_failed',
          baseHash: '',
          suggestions: [],
          notes: [],
        },
        {
          productId: 'p2',
          title: '商品 p2',
          status: 'skipped',
          reason: '未发现可安全补全的内容',
          baseHash: '',
          suggestions: [],
          notes: [],
        },
      ],
    }

    const retryCompletedJob = {
      ...pendingJob('enr_2', ['p1', 'p2']),
      status: 'completed',
      summary: { total: 2, pending: 0, running: 0, success: 1, failed: 0, skipped: 1 },
      items: [
        {
          productId: 'p1',
          title: '商品 p1',
          status: 'success',
          baseHash: 'base-hash-2',
          scoreBefore: 40,
          scoreAfterEstimate: 47.5,
          estimatedGain: 7.5,
          suggestions: [suggestionSafe],
          notes: [],
        },
        {
          productId: 'p2',
          title: '商品 p2',
          status: 'skipped',
          reason: '未发现可安全补全的内容',
          baseHash: '',
          suggestions: [],
          notes: [],
        },
      ],
    }

    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/products') {
        productGetCalls += 1
        return { data: { list: rows, total: rows.length } }
      }
      if (url === '/api/products/stats') {
        return { data: { stats: { unpublished: rows.length }, total: rows.length } }
      }
      if (url === '/api/catalog/enrichment/jobs/enr_2') {
        return { data: retryCalled ? retryCompletedJob : failedJob }
      }
      return { data: {} }
    })
    mocks.http.post.mockImplementation(async (url: string, body: unknown) => {
      if (url === '/api/catalog/content-scores') return { data: { items: scoreItems(40), missingIds: [] } }
      if (url === '/api/catalog/enrichment/jobs') {
        jobCreatePayload = body
        return { data: { jobId: 'enr_2', job: pendingJob('enr_2', ['p1', 'p2']) } }
      }
      if (url === '/api/catalog/enrichment/jobs/enr_2/retry') {
        retryCalled = true
        retryPayload = body
        return { data: { jobId: 'enr_2', job: pendingJob('enr_2', ['p1', 'p2']) } }
      }
      if (url === '/api/catalog/enrichment/apply') {
        applyPayload = body
        return {
          data: {
            applied: 0,
            failed: 1,
            results: [
              {
                productId: 'p1',
                ok: false,
                status: 'conflict',
                code: 'conflict',
                error: '商品数据已变更，请重新生成建议后再应用',
                httpStatus: 409,
                currentBaseHash: 'new-base-hash',
              },
            ],
          },
        }
      }
      return { data: {} }
    })

    wrapper = mountView()
    await flushPromises()
    expect(productGetCalls).toBe(1)

    // 未选择时批量按钮禁用；底部栏明确提示已选商品数与批量/一键应用能力
    const footerButton = () => wrapper!.findAll('.footer button').find(btn => btn.text() === '批量 AI 丰富信息')!
    expect(footerButton().attributes('disabled')).toBeDefined()
    expect(footerButton().attributes('title')).toContain('请先勾选商品')

    const rowChecks = wrapper.findAll('tbody tr input[type="checkbox"]')
    await rowChecks[0].setValue(true)
    await rowChecks[1].setValue(true)
    await flushPromises()
    expect(wrapper.find('.footer-left').text()).toContain('已选 2 个商品')
    expect(footerButton().attributes('disabled')).toBeUndefined()
    expect(footerButton().attributes('title')).toContain('已选 2 个商品')
    expect(footerButton().attributes('title')).toContain('一键应用')

    await footerButton().trigger('click')
    await flushPromises()
    const dialog = wrapper.find('.enrichment-dialog')
    expect(dialog.text()).toContain('已选 2 个采集箱商品')

    // 开启两个改写选项后提交任务
    await dialog.find('.rewrite-title-toggle').setValue(true)
    await dialog.find('.rewrite-desc-toggle').setValue(true)
    await dialog.find('.enrich-start').trigger('click')
    await flushPromises()

    expect(jobCreatePayload).toEqual({
      productIds: ['p1', 'p2'],
      options: {
        allowRewriteTitle: true,
        allowRewriteDescription: true,
        allowRichContent: true,
        allowReplaceRichContent: false,
        richTemplateId: 'builtin_main_first',
      },
    })

    // 存在失败项时展示失败原因与重试入口
    expect(dialog.find('.enrich-item[data-product-id="p1"]').text()).toContain('失败原因：AI 调用超时')
    const retryButton = dialog.find('.enrich-retry')
    expect(retryButton.exists()).toBe(true)
    await retryButton.trigger('click')
    await flushPromises()

    expect(retryPayload).toEqual({ includeSkipped: true })
    const retried = dialog.find('.enrich-item[data-product-id="p1"]')
    expect(retried.attributes('data-status')).toBe('success')
    expect(retried.text()).toContain('材料')
    expect(retried.text()).toContain('本地字典')

    // 批量模式：审核阶段显示结果总览；一键应用全部需二次确认
    const overview = dialog.find('.review-overview')
    expect(overview.exists()).toBe(true)
    expect(overview.text()).toContain('批量结果总览')
    expect(overview.text()).toContain('共 2 个商品')
    expect(overview.text()).toContain('建议 1 条（安全 1）')
    expect(overview.findAll('.overview-row')).toHaveLength(2)

    const applyButton = dialog.find('.enrich-apply')
    expect(applyButton.text()).toBe('一键应用全部（1 个商品）')
    await applyButton.trigger('click')
    await flushPromises()
    expect(applyPayload).toBeNull()
    const confirm = dialog.find('.apply-confirm')
    expect(confirm.exists()).toBe(true)
    expect(confirm.text()).toContain('确认一键应用全部')
    expect(confirm.text()).toContain('1 个商品')
    expect(confirm.text()).toContain('1 条建议')
    expect(confirm.text()).toContain('仅写回采集箱草稿，不自动发布、不改线上商品')
    expect(confirm.text()).toContain('另有 1 个商品未勾选建议，将跳过')

    await dialog.find('.enrich-apply-confirm').trigger('click')
    await flushPromises()

    expect(applyPayload).toEqual({
      items: [
        {
          productId: 'p1',
          baseHash: 'base-hash-2',
          selections: [
            {
              key: 'attribute:4975',
              value: [{ dictionary_value_id: 61936, value: 'Металл' }],
            },
          ],
        },
      ],
    })
    const failedResult = dialog.find('.apply-result.failed')
    expect(failedResult.exists()).toBe(true)
    expect(failedResult.text()).toContain('conflict')
    expect(failedResult.text()).toContain('商品数据已变更，请重新生成建议后再应用')
    expect(failedResult.text()).toContain('new-base-hash')
    expect(dialog.find('.apply-summary').text()).toContain('成功 0 个')
    expect(dialog.find('.apply-summary').text()).toContain('冲突 1 个')
    expect(dialog.find('.apply-summary').text()).toContain('未提交 1 个')
    expect(dialog.find('.conflict-note').text()).toContain('重新生成')
    expect(productGetCalls).toBe(1)
    expect(mocks.toast).toHaveBeenCalledWith('应用未成功，请查看失败原因', 'error')
  })

  it('富内容建议默认不勾选、展示 V03 预览卡片与降级提示，应用时提交 richContent 值', async () => {
    const richValue = JSON.stringify({
      version: 0.3,
      content: [{
        widgetName: 'raShowcase',
        type: 'chess',
        blocks: [
          { title: 'Заголовок 1', text: 'Текст 1' },
          { title: 'Заголовок 2', text: 'Текст 2' },
        ],
      }],
    })
    const richSuggestion = {
      key: 'richContent',
      field: 'richContent',
      label: '富内容（图文描述）',
      before: '无富内容',
      after: 'V03 富内容：2 块 / 2 张原图',
      value: richValue,
      source: 'ai',
      reason: '补充 V03 富内容可提升文本评分（+12.5）；需人工审核后应用',
      evidence: [{ source: 'rich_generation', quote: '基于商品标题/描述/属性与可用原图生成' }],
      safe: false,
      preview: {
        blocks: [
          { image_id: '1', url: 'https://cdn.example/a.jpg', title: 'Заголовок 1', text: 'Текст 1', fact_ids: ['title'] },
          { image_id: '2', url: 'https://cdn.example/b.jpg', title: 'Заголовок 2', text: 'Текст 2', fact_ids: ['description'] },
        ],
        omitted: [{ image_id: '3', reason: '原图不可公开访问' }],
        layout: 'chess',
        imageCount: 2,
        warnings: ['部分原图未使用'],
        documentDigest: 'abcdef0123456789abcdef0123456789',
      },
      richMeta: {
        version: 0.3,
        blockCount: 2,
        imageCount: 2,
        layout: 'chess',
        model: { provider: 'openai', model: 'gpt-x', protocol: 'chat' },
        degradeReason: 'vision_not_configured',
      },
    }
    const richJob = {
      ...pendingJob('enr_rich', ['p1']),
      status: 'completed',
      summary: { total: 1, pending: 0, running: 0, success: 1, failed: 0, skipped: 0 },
      options: { allowRewriteTitle: false, allowRewriteDescription: false, allowRichContent: true, richTemplateId: 'builtin_main_first' },
      items: [
        {
          productId: 'p1',
          title: '商品 p1',
          status: 'success',
          baseHash: 'base-hash-rich',
          scoreBefore: 60,
          scoreAfterEstimate: 72.5,
          estimatedGain: 12.5,
          suggestions: [richSuggestion],
          notes: [{ scope: 'richContent', reason: '已生成富内容草稿：V03 富内容：2 块 / 2 张原图，需审核后应用' }],
        },
      ],
    }
    let jobCreatePayload: unknown = null
    let applyPayload: unknown = null
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/catalog/enrichment/jobs/enr_rich') return { data: richJob }
      return baseGetMock()(url)
    })
    mocks.http.post.mockImplementation(async (url: string, body: unknown) => {
      if (url === '/api/catalog/content-scores') {
        return { data: { items: scoreItems(60), missingIds: [] } }
      }
      if (url === '/api/catalog/enrichment/jobs') {
        jobCreatePayload = body
        return { data: { jobId: 'enr_rich', job: pendingJob('enr_rich', ['p1']) } }
      }
      if (url === '/api/catalog/enrichment/apply') {
        applyPayload = body
        return {
          data: {
            applied: 1,
            failed: 0,
            results: [
              {
                productId: 'p1',
                ok: true,
                appliedKeys: ['richContent'],
                scoreBefore: 60,
                scoreAfter: 72.5,
                baseHash: 'base-hash-after-rich',
              },
            ],
          },
        }
      }
      return { data: {} }
    })

    wrapper = mountView()
    await flushPromises()
    await wrapper.findAll('tbody tr')[0].find('td.actions-col').findAll('button')
      .find(btn => btn.text() === 'AI丰富信息')!.trigger('click')
    await flushPromises()
    const dialog = wrapper.find('.enrichment-dialog')
    await dialog.find('.enrich-start').trigger('click')
    await flushPromises()

    expect(jobCreatePayload).toEqual({
      productIds: ['p1'],
      options: {
        allowRewriteTitle: false,
        allowRewriteDescription: false,
        allowRichContent: true,
        allowReplaceRichContent: false,
        richTemplateId: 'builtin_main_first',
      },
    })

    const card = dialog.find('.suggestion-item[data-key="richContent"]')
    expect(card.exists()).toBe(true)
    expect(card.attributes('data-safe')).toBe('false')
    expect(card.text()).toContain('富内容（图文描述）')
    expect(card.text()).toContain('需人工复核')
    expect(card.find('.diff-col.after .diff-text').text()).toContain('V03 富内容：2 块 / 2 张原图')
    expect(card.find('.diff-col.after .diff-text').text()).not.toContain('"content"')
    // 富内容即使后端 safe 标记异常也不默认勾选
    expect((card.find('input[type="checkbox"]').element as HTMLInputElement).checked).toBe(false)
    expect(dialog.find('.enrich-apply').attributes('disabled')).toBeDefined()

    const preview = card.find('.rich-preview')
    expect(preview.exists()).toBe(true)
    expect(preview.attributes('data-layout')).toBe('chess')
    expect(preview.text()).toContain('Ozon V03')
    expect(preview.text()).toContain('棋盘图文')
    expect(preview.text()).toContain('块数 2')
    expect(preview.text()).toContain('原图 2 张')
    expect(preview.text()).toContain('openai / gpt-x / chat')
    expect(preview.text()).toContain('vision_not_configured')
    expect(preview.text()).toContain('部分原图未使用')
    expect(preview.text()).toContain('Заголовок 1')
    expect(preview.text()).toContain('Текст 2')
    expect(preview.text()).toContain('依据：title')
    expect(preview.text()).toContain('原图不可公开访问')
    expect(preview.text()).toContain('文档摘要：abcdef0123456789')
    const images = preview.findAll('.rich-block img')
    expect(images).toHaveLength(2)
    expect(images[0].attributes('src')).toBe('https://cdn.example/a.jpg')

    await card.find('input[type="checkbox"]').setValue(true)
    expect(dialog.find('.enrich-apply').text()).toBe('应用选中项（1 项）')
    await dialog.find('.enrich-apply').trigger('click')
    await flushPromises()
    expect(applyPayload).toEqual({
      items: [
        {
          productId: 'p1',
          baseHash: 'base-hash-rich',
          selections: [{ key: 'richContent', value: richValue }],
        },
      ],
    })
  })

  it('取消勾选生成富内容后提交 allowRichContent=false', async () => {
    let jobCreatePayload: unknown = null
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/catalog/enrichment/jobs/enr_off') {
        return {
          data: {
            ...pendingJob('enr_off', ['p1']),
            status: 'completed',
            summary: { total: 1, pending: 0, running: 0, success: 0, failed: 0, skipped: 1 },
            items: [
              {
                productId: 'p1',
                title: '商品 p1',
                status: 'skipped',
                reason: '未发现可安全补全的内容',
                baseHash: '',
                suggestions: [],
                notes: [{ scope: 'richContent', reason: '已关闭富内容生成（allowRichContent=false），跳过 richContent' }],
              },
            ],
          },
        }
      }
      return baseGetMock()(url)
    })
    mocks.http.post.mockImplementation(async (url: string, body: unknown) => {
      if (url === '/api/catalog/content-scores') return { data: { items: scoreItems(29.5), missingIds: [] } }
      if (url === '/api/catalog/enrichment/jobs') {
        jobCreatePayload = body
        return { data: { jobId: 'enr_off', job: pendingJob('enr_off', ['p1']) } }
      }
      return { data: {} }
    })

    wrapper = mountView()
    await flushPromises()
    await wrapper.findAll('tbody tr')[0].find('td.actions-col').findAll('button')
      .find(btn => btn.text() === 'AI丰富信息')!.trigger('click')
    await flushPromises()
    const dialog = wrapper.find('.enrichment-dialog')
    expect((dialog.find('.replace-rich-toggle').element as HTMLInputElement).disabled).toBe(false)
    await dialog.find('.allow-rich-toggle').setValue(false)
    await flushPromises()
    expect((dialog.find('.replace-rich-toggle').element as HTMLInputElement).disabled).toBe(true)
    await dialog.find('.enrich-start').trigger('click')
    await flushPromises()

    expect(jobCreatePayload).toEqual({
      productIds: ['p1'],
      options: {
        allowRewriteTitle: false,
        allowRewriteDescription: false,
        allowRichContent: false,
        allowReplaceRichContent: false,
      },
    })
    expect(dialog.text()).toContain('allowRichContent=false')
  })

  it('单商品替换已有副内容：选项默认关闭、勾选后生成带替换标记建议，应用携带授权并显示替换结果', async () => {
    const richValue = JSON.stringify({ version: 0.3, content: [{ widgetName: 'raTextBlock', title: 'A', text: 'B' }] })
    const replacementSuggestion = {
      key: 'richContent',
      field: 'richContent',
      label: '富内容（图文描述）',
      before: '将替换已有有效富内容（2 块，原摘要 abcdef012345）',
      after: 'V03 富内容：1 块纯文本',
      value: richValue,
      source: 'ai',
      reason: '将替换已有有效富内容并生成新草稿：按模板生成',
      evidence: [{ source: 'rich_generation', quote: '基于商品标题/描述/属性与可用原图生成' }],
      safe: false,
      replacement: true,
      preview: {
        blocks: [{ title: 'A', text: 'B' }],
        layout: 'text',
        imageCount: 0,
        warnings: ['将替换商品已有有效富内容，应用并确认后旧副内容会被覆盖'],
        documentDigest: 'newdigest0123456789',
      },
      richMeta: {
        version: 0.3,
        blockCount: 1,
        imageCount: 0,
        layout: 'text',
        replacement: true,
        replaced: { status: 'valid', digest: 'abcdef0123456789abcdef0123456789', blockCount: 2 },
      },
    }
    const replacedJob = {
      ...pendingJob('enr_replace', ['p1']),
      status: 'completed',
      options: {
        allowRewriteTitle: false,
        allowRewriteDescription: false,
        allowRichContent: true,
        allowReplaceRichContent: true,
        richTemplateId: 'builtin_main_first',
      },
      summary: { total: 1, pending: 0, running: 0, success: 1, failed: 0, skipped: 0 },
      items: [
        {
          productId: 'p1',
          title: '商品 p1',
          status: 'success',
          baseHash: 'base-hash-replace',
          scoreBefore: 25,
          scoreAfterEstimate: 25,
          estimatedGain: 0,
          suggestions: [replacementSuggestion],
          notes: [],
        },
      ],
    }
    let jobCreatePayload: any = null
    let applyPayload: any = null
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/catalog/enrichment/jobs/enr_replace') return { data: replacedJob }
      return baseGetMock()(url)
    })
    mocks.http.post.mockImplementation(async (url: string, body: any) => {
      if (url === '/api/catalog/content-scores') return { data: { items: scoreItems(25), missingIds: [] } }
      if (url === '/api/catalog/score-optimize') {
        return {
          data: {
            dryRun: true, started: false, runnable: 1, total: 1, skippedCount: 0, blockedCount: 0,
            expectedGain: 0, officialScoring: false, note: '只读预估', items: [], missingIds: [],
          },
        }
      }
      if (url === '/api/catalog/enrichment/jobs') {
        jobCreatePayload = body
        return { data: { jobId: 'enr_replace', job: pendingJob('enr_replace', ['p1']) } }
      }
      if (url === '/api/catalog/enrichment/apply') {
        applyPayload = body
        return {
          data: {
            applied: 1,
            failed: 0,
            results: [{
              productId: 'p1',
              ok: true,
              appliedKeys: ['richContent'],
              scoreBefore: 25,
              scoreAfter: 25,
              baseHash: 'base-hash-replaced',
              replacedRichContent: true,
            }],
          },
        }
      }
      return { data: {} }
    })

    wrapper = mountView()
    await flushPromises()
    await wrapper.findAll('tbody tr')[0].find('td.actions-col').findAll('button')
      .find(btn => btn.text() === 'AI丰富信息')!.trigger('click')
    await flushPromises()
    const dialog = wrapper.find('.enrichment-dialog')
    const replaceToggle = dialog.find('.replace-rich-toggle')
    expect((replaceToggle.element as HTMLInputElement).checked).toBe(false)
    expect((replaceToggle.element as HTMLInputElement).disabled).toBe(false)
    await replaceToggle.setValue(true)
    await flushPromises()
    await dialog.find('.enrich-start').trigger('click')
    await flushPromises()

    expect(jobCreatePayload).toEqual({
      productIds: ['p1'],
      options: {
        allowRewriteTitle: false,
        allowRewriteDescription: false,
        allowRichContent: true,
        allowReplaceRichContent: true,
        richTemplateId: 'builtin_main_first',
      },
    })

    const card = dialog.find('.suggestion-item[data-key="richContent"]')
    expect(card.exists()).toBe(true)
    expect((card.find('input[type="checkbox"]').element as HTMLInputElement).checked).toBe(false)
    expect(card.find('.replace-badge').text()).toBe('将替换已有副内容')
    expect(card.find('.rich-replace-tag').text()).toBe('替换已有副内容')
    expect(card.find('.rich-replace-hint').text()).toContain('覆盖商品已有有效富内容')
    expect(card.find('.rich-replace-hint').text()).toContain('abcdef012345')
    expect(card.find('.rich-warnings').text()).toContain('旧副内容会被覆盖')

    await card.find('input[type="checkbox"]').setValue(true)
    await flushPromises()
    await dialog.find('.enrich-apply').trigger('click')
    await flushPromises()
    expect(applyPayload).toEqual({
      items: [{
        productId: 'p1',
        baseHash: 'base-hash-replace',
        allowReplaceRichContent: true,
        selections: [{ key: 'richContent', value: richValue }],
      }],
    })
    expect(dialog.find('.apply-results').text()).toContain('已替换已有副内容')
    expect(dialog.find('.apply-results').text()).toContain('未自动发布，未写入线上商品')
  })

  it('批量替换已有副内容：二次确认提示其中 N 个商品将替换已有副内容，分项透传授权并按商品显示结果', async () => {
    const richValue = JSON.stringify({ version: 0.3, content: [] })
    const batchReplacementJob = {
      ...pendingJob('enr_batch_replace', ['p1', 'p2']),
      status: 'completed',
      persistence: 'db',
      options: {
        allowRewriteTitle: false,
        allowRewriteDescription: false,
        allowRichContent: true,
        allowReplaceRichContent: true,
        richTemplateId: 'builtin_main_first',
      },
      summary: { total: 2, pending: 0, running: 0, success: 2, failed: 0, skipped: 0 },
      items: [
        {
          productId: 'p1',
          title: '商品 p1',
          status: 'success',
          baseHash: 'base-p1',
          scoreBefore: 25,
          scoreAfterEstimate: 25,
          estimatedGain: 0,
          suggestions: [{
            key: 'richContent',
            field: 'richContent',
            label: '富内容（图文描述）',
            before: '将替换已有有效富内容（1 块，原摘要 olddigest123）',
            after: 'V03 富内容：1 块纯文本',
            value: richValue,
            source: 'ai',
            reason: '将替换已有有效富内容并生成新草稿',
            safe: false,
            replacement: true,
            richMeta: {
              version: 0.3, blockCount: 1, imageCount: 0, layout: 'text', replacement: true,
              replaced: { status: 'valid', digest: 'olddigest123456789', blockCount: 1 },
            },
          }],
          notes: [],
        },
        {
          productId: 'p2',
          title: '商品 p2',
          status: 'success',
          baseHash: 'base-p2',
          scoreBefore: 29.5,
          scoreAfterEstimate: 37,
          estimatedGain: 7.5,
          suggestions: [suggestionSafe],
          notes: [],
        },
      ],
    }
    let applyPayload: any = null
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/catalog/enrichment/jobs/enr_batch_replace') return { data: batchReplacementJob }
      return baseGetMock()(url)
    })
    mocks.http.post.mockImplementation(async (url: string, body: any) => {
      if (url === '/api/catalog/content-scores') return { data: { items: scoreItems(25), missingIds: [] } }
      if (url === '/api/catalog/score-optimize') {
        return {
          data: {
            dryRun: true, started: false, runnable: 2, total: 2, skippedCount: 0, blockedCount: 0,
            expectedGain: 7.5, officialScoring: false, note: '只读预估', items: [], missingIds: [],
          },
        }
      }
      if (url === '/api/catalog/enrichment/jobs') {
        return { data: { jobId: 'enr_batch_replace', job: pendingJob('enr_batch_replace', ['p1', 'p2']) } }
      }
      if (url === '/api/catalog/enrichment/apply') {
        applyPayload = body
        return {
          data: {
            applied: 2,
            failed: 0,
            results: [
              {
                productId: 'p1', ok: true, appliedKeys: ['richContent'],
                scoreBefore: 25, scoreAfter: 25, baseHash: 'after-p1', replacedRichContent: true,
              },
              {
                productId: 'p2', ok: true, appliedKeys: ['attribute:4975'],
                scoreBefore: 29.5, scoreAfter: 37, baseHash: 'after-p2',
              },
            ],
          },
        }
      }
      return { data: {} }
    })

    wrapper = mountView()
    await flushPromises()
    await wrapper.findAll('tbody tr input[type="checkbox"]')[0].setValue(true)
    await wrapper.findAll('tbody tr input[type="checkbox"]')[1].setValue(true)
    await flushPromises()
    await wrapper.findAll('.footer button').find(btn => btn.text() === '批量 AI 丰富信息')!.trigger('click')
    await flushPromises()
    const dialog = wrapper.find('.enrichment-dialog')
    expect((dialog.find('.replace-rich-toggle').element as HTMLInputElement).checked).toBe(false)
    await dialog.find('.replace-rich-toggle').setValue(true)
    await flushPromises()
    await dialog.find('.enrich-start').trigger('click')
    await flushPromises()

    // 默认仅 p2 安全项勾选；richContent 替换建议默认不勾选 → 无替换提示
    expect(dialog.find('.enrich-apply').text()).toBe('一键应用全部（1 个商品）')
    await dialog.find('.enrich-apply').trigger('click')
    await flushPromises()
    expect(dialog.find('.apply-confirm .confirm-replace').exists()).toBe(false)
    await dialog.find('.apply-confirm .btn').trigger('click')
    await flushPromises()

    // 手动勾选替换建议后，确认层明确提示替换数量
    const replacementCheck = dialog.find('.enrich-item[data-product-id="p1"] .suggestion-item[data-key="richContent"] input[type="checkbox"]')
    await replacementCheck.setValue(true)
    await flushPromises()
    expect(dialog.find('.enrich-apply').text()).toBe('一键应用全部（2 个商品）')
    await dialog.find('.enrich-apply').trigger('click')
    await flushPromises()
    const confirm = dialog.find('.apply-confirm')
    expect(confirm.find('.confirm-replace').text()).toContain('其中 1 个商品将替换已有副内容')
    expect(applyPayload).toBeNull()
    await dialog.find('.enrich-apply-confirm').trigger('click')
    await flushPromises()

    expect(applyPayload).toEqual({
      items: [
        {
          productId: 'p1',
          baseHash: 'base-p1',
          allowReplaceRichContent: true,
          selections: [{ key: 'richContent', value: richValue }],
        },
        {
          productId: 'p2',
          baseHash: 'base-p2',
          selections: [{ key: 'attribute:4975', value: [{ dictionary_value_id: 61936, value: 'Металл' }] }],
        },
      ],
    })
    const resultRows = dialog.findAll('.apply-result')
    expect(resultRows).toHaveLength(2)
    expect(resultRows[0].text()).toContain('已替换已有副内容')
    expect(resultRows[1].text()).not.toContain('已替换已有副内容')
    expect(dialog.find('.apply-summary').text()).toContain('成功 2 个')
  })

  it('批量一键应用：总览筛选、二次确认、分片提交、冲突隔离与结果汇总', async () => {
    const originalLength = rows.length
    for (let i = 3; i <= 30; i += 1) {
      rows.push({ ...rows[0], id: `p${i}`, title: `商品 p${i}`, sku: `SKU-${i}` })
    }
    try {
      const ids = Array.from({ length: 30 }, (_, index) => `p${index + 1}`)
      const richSuggestion = {
        ...suggestionAi,
        key: 'richContent',
        field: 'richContent',
        label: '富内容（图文描述）',
        value: JSON.stringify({ version: 0.3, content: [] }),
        after: 'V03 富内容草稿',
        safe: false,
      }
      const successItem = (productId: string, suggestions: unknown[]) => ({
        productId,
        title: `商品 ${productId}`,
        status: 'success',
        baseHash: `base-${productId}`,
        scoreBefore: 29.5,
        scoreAfterEstimate: 37,
        estimatedGain: 7.5,
        suggestions,
        notes: [],
      })
      const jobItems = ids.map((productId, index) => {
        if (index <= 24) return successItem(productId, [suggestionSafe])
        if (index === 25) return successItem(productId, [suggestionAi])
        if (index === 26) return successItem(productId, [richSuggestion])
        if (index === 27) return successItem(productId, [suggestionSafe])
        if (index === 28) {
          return {
            productId,
            title: `商品 ${productId}`,
            status: 'failed',
            error: 'AI 调用超时',
            errorCode: 'ai_failed',
            baseHash: '',
            suggestions: [],
            notes: [],
          }
        }
        return {
          productId,
          title: `商品 ${productId}`,
          status: 'skipped',
          reason: '未发现可安全补全的内容',
          baseHash: '',
          suggestions: [],
          notes: [],
        }
      })
      const batchJob = {
        ...pendingJob('enr_batch', ids),
        status: 'completed',
        persistence: 'db',
        summary: { total: 30, pending: 0, running: 0, success: 28, failed: 1, skipped: 1 },
        items: jobItems,
      }
      let productGetCalls = 0
      const applyRequests: Array<{ items: Array<{ productId: string; baseHash: string; selections: Array<{ key: string; value: unknown }> }> }> = []
      mocks.http.get.mockImplementation(async (url: string) => {
        if (url === '/api/products') {
          productGetCalls += 1
          return { data: { list: rows, total: rows.length } }
        }
        if (url === '/api/products/stats') {
          return { data: { stats: { unpublished: rows.length }, total: rows.length } }
        }
        if (url === '/api/catalog/enrichment/jobs/enr_batch') return { data: batchJob }
        return { data: {} }
      })
      mocks.http.post.mockImplementation(async (url: string, body: unknown) => {
        if (url === '/api/catalog/content-scores') return { data: { items: scoreItems(29.5), missingIds: [] } }
        if (url === '/api/catalog/enrichment/jobs') {
          return { data: { jobId: 'enr_batch', job: pendingJob('enr_batch', ids) } }
        }
        if (url === '/api/catalog/enrichment/apply') {
          const payload = body as { items: Array<{ productId: string }> }
          applyRequests.push(payload)
          const results = payload.items.map(item => (
            item.productId === 'p28'
              ? {
                  productId: item.productId,
                  ok: false,
                  status: 'conflict',
                  code: 'conflict',
                  error: '商品数据已变更，请重新生成建议后再应用',
                  httpStatus: 409,
                  currentBaseHash: 'latest-base-hash',
                }
              : {
                  productId: item.productId,
                  ok: true,
                  appliedKeys: ['attribute:4975'],
                  scoreBefore: 29.5,
                  scoreAfter: 37,
                  baseHash: `after-${item.productId}`,
                }
          ))
          const applied = results.filter(result => result.ok).length
          return { data: { results, applied, failed: results.length - applied } }
        }
        return { data: {} }
      })

      wrapper = mountView()
      await flushPromises()
      expect(productGetCalls).toBe(1)

      await wrapper.find('input[aria-label="全选"]').setValue(true)
      await flushPromises()
      expect(wrapper.find('.footer-left').text()).toContain('已选 30 个商品')
      await wrapper.findAll('.footer button').find(btn => btn.text() === '批量 AI 丰富信息')!.trigger('click')
      await flushPromises()
      const dialog = wrapper.find('.enrichment-dialog')
      await dialog.find('.enrich-start').trigger('click')
      await flushPromises()

      // 批量结果总览：全部商品、状态、各自建议数量与安全项数
      const overview = dialog.find('.review-overview')
      expect(overview.exists()).toBe(true)
      expect(overview.text()).toContain('共 30 个商品 · 生成成功 28 · 跳过 1 · 失败 1')
      expect(overview.text()).toContain('待应用 26 个商品 / 26 条建议')
      expect(overview.findAll('.overview-row')).toHaveLength(30)
      const p27Row = overview.findAll('.overview-row')[26]
      expect(p27Row.text()).toContain('商品 p27')
      expect(p27Row.text()).toContain('建议 1 条（安全 0）')
      expect(p27Row.text()).toContain('已选 0 条')
      expect(p27Row.text()).toContain('已生成')

      // 默认仅安全项：richContent 不勾选；手动勾选 AI 建议后纳入提交口径
      const richCheck = dialog.find('.enrich-item[data-product-id="p27"] .suggestion-item[data-key="richContent"] input[type="checkbox"]')
      expect((richCheck.element as HTMLInputElement).checked).toBe(false)
      const aiCheck = dialog.find('.enrich-item[data-product-id="p26"] .suggestion-item[data-key="title"] input[type="checkbox"]')
      expect((aiCheck.element as HTMLInputElement).checked).toBe(false)
      await aiCheck.setValue(true)
      await flushPromises()
      expect(overview.text()).toContain('待应用 27 个商品 / 27 条建议')
      expect(dialog.find('.enrich-apply').text()).toBe('一键应用全部（27 个商品）')

      // 总览筛选联动详情列表，点击商品可定位/高亮对应项
      const filterButton = (label: string) => overview.findAll('.overview-filter').find(btn => btn.text().startsWith(label))!
      await filterButton('有勾选').trigger('click')
      expect(dialog.findAll('.enrich-items .enrich-item')).toHaveLength(27)
      await filterButton('无勾选').trigger('click')
      expect(dialog.findAll('.enrich-items .enrich-item')).toHaveLength(3)
      await filterButton('失败/冲突').trigger('click')
      expect(dialog.findAll('.enrich-items .enrich-item')).toHaveLength(1)
      await filterButton('全部').trigger('click')
      await overview.findAll('.overview-row')[29].trigger('click')
      await flushPromises()
      expect(dialog.find('.enrich-item[data-product-id="p30"]').classes()).toContain('focused')

      // 二次确认：说明商品数、建议数、仅写回草稿不发布不改线上；取消不提交
      await dialog.find('.enrich-apply').trigger('click')
      await flushPromises()
      expect(applyRequests).toHaveLength(0)
      const confirm = dialog.find('.apply-confirm')
      expect(confirm.exists()).toBe(true)
      expect(confirm.text()).toContain('27 个商品')
      expect(confirm.text()).toContain('27 条建议')
      expect(confirm.text()).toContain('仅写回采集箱草稿，不自动发布、不改线上商品')
      expect(confirm.text()).toContain('沿用当前逐项勾选')
      expect(confirm.text()).toContain('另有 3 个商品未勾选建议，将跳过且保持原样')
      await confirm.findAll('.btn')[0].trigger('click')
      expect(dialog.find('.apply-confirm').exists()).toBe(false)
      expect(applyRequests).toHaveLength(0)

      await dialog.find('.enrich-apply').trigger('click')
      await flushPromises()
      await dialog.find('.enrich-apply-confirm').trigger('click')
      await flushPromises()

      // 按 25 个商品分片提交；无勾选商品（p27 richContent）不提交；p29/p30 不提交
      expect(applyRequests).toHaveLength(2)
      expect(applyRequests[0].items.map(item => item.productId)).toEqual(ids.slice(0, 25))
      expect(applyRequests[1].items.map(item => item.productId)).toEqual(['p26', 'p28'])
      const p26Payload = applyRequests[1].items[0]
      expect(p26Payload).toEqual({
        productId: 'p26',
        baseHash: 'base-p26',
        selections: [{ key: 'title', value: suggestionAi.value }],
      })
      expect(applyRequests.flatMap(req => req.items).some(item => item.productId === 'p27')).toBe(false)

      // 结果汇总：成功 26、冲突 1、未提交 3；冲突项保留在弹窗内可重新生成
      const results = dialog.find('.apply-results')
      expect(results.find('.apply-summary').text()).toContain('成功 26 个')
      expect(results.find('.apply-summary').text()).toContain('冲突 1 个')
      expect(results.find('.apply-summary').text()).toContain('未提交 3 个')
      expect(results.find('.apply-result.failed').text()).toContain('p28')
      expect(results.find('.conflict-note').text()).toContain('重新生成')
      expect(dialog.find('.apply-confirm').exists()).toBe(false)
      expect(dialog.find('.enrich-apply').exists()).toBe(false)
      expect(dialog.find('.enrich-retry').exists()).toBe(true)

      const conflictFilter = dialog.findAll('.overview-filter').find(btn => btn.text().startsWith('仅冲突'))!
      expect(conflictFilter.text()).toBe('仅冲突（1）')
      await conflictFilter.trigger('click')
      expect(dialog.findAll('.enrich-items .enrich-item')).toHaveLength(1)
      expect(dialog.find('.enrich-item[data-product-id="p28"]').text()).toContain('冲突')
      expect(dialog.find('.enrich-item[data-product-id="p28"]').text()).toContain('商品数据已变更')
      await filterButton('全部').trigger('click')
      expect(dialog.find('.overview-row .status-skipped')).toBeDefined()
      expect(dialog.find('.enrich-item[data-product-id="p29"]').text()).toContain('失败原因：AI 调用超时')

      // 应用后刷新采集箱列表与评分环；无发布调用
      expect(productGetCalls).toBe(2)
      const scorePosts = mocks.http.post.mock.calls.filter(([url]) => url === '/api/catalog/content-scores')
      expect(scorePosts).toHaveLength(2)
      const postedUrls = mocks.http.post.mock.calls.map(([url]) => String(url))
      expect(postedUrls.filter(url => url.includes('publish'))).toHaveLength(0)
      expect(mocks.toast).toHaveBeenCalledWith('已应用 26 个商品（27 项建议），1 个未成功', 'info')
    } finally {
      rows.splice(originalLength)
    }
  })
  it('弹窗展示校准口径/可选属性，以及发布默认、可选与证据来源类型标记', async () => {
    const plan = {
      dryRun: true,
      started: false,
      jobId: null,
      job: null,
      reason: '',
      total: 1,
      runnable: 1,
      skippedCount: 0,
      blockedCount: 0,
      expectedGain: 15,
      officialScoring: false,
      optionalAttributeCount: 1,
      note: '预计增益按采集箱内容评分规则本地估算（未上架预估，officialScoring=false，非 Ozon 官方评分）',
      items: [{
        productId: 'p1',
        title: '商品 p1',
        scoreBefore: 29.5,
        plannedGain: 15,
        scoreAfterEstimate: 44.5,
        actions: ['fill_attributes'],
        actionDetails: [{ kind: 'fill_attributes', gapId: 'other_attributes.fill', deltaPoints: 15, official: false, attributes: ['配套'] }],
        blocked: [],
        blockers: [],
        skipped: false,
        reason: '',
        itemOptions: { allowAi: true, optimizeAttributes: true },
        scoringSource: 'calibrated_estimate',
        officialGroupsUsed: false,
        estimated: true,
        scoringBasis: { source: 'calibrated_estimate' },
        optionalAttributeCount: 1,
        optionalAttributes: [{ id: 22232, name: 'HS 编码', reason: '合规字段，禁止 AI/自动填充' }],
      }],
      missingIds: [],
      previewVersion: 'collect-content-score/v1+ozon-content-rating/§7+v2-media',
      recheck: null,
      modules: [],
    }
    const defaultSuggestion = {
      ...suggestionSafe,
      key: 'attribute:4389',
      label: '原产国',
      after: 'Китай',
      value: [{ dictionary_value_id: 90296, value: 'Китай' }],
      source: 'rule',
      reason: '原产国为空且无相反证据：按发布基线默认中国（90296）',
      evidence: [{ source: 'default', quote: '默认原产国：为空且无相反证据 → 90296（Китай）' }],
      default: true,
    }
    const optionalSuggestion = {
      ...suggestionSafe,
      key: 'attribute:4497',
      label: '含包装重量，克',
      after: '450',
      value: [{ value: '450' }],
      source: 'rule',
      reason: '从包装重量证据换算为 450 g',
      evidence: [{ source: '1688.packaging', sourceType: '1688_packaging', quote: 'grossWeight: 450g' }],
      optional: true,
    }
    const completed = {
      ...pendingJob('enr_ui', ['p1']),
      status: 'completed',
      summary: { total: 1, pending: 0, running: 0, success: 1, failed: 0, skipped: 0 },
      items: [{
        productId: 'p1',
        title: '商品 p1',
        status: 'success',
        baseHash: 'base-ui',
        scoreBefore: 29.5,
        scoreAfterEstimate: 44.5,
        estimatedGain: 15,
        suggestions: [defaultSuggestion, optionalSuggestion],
        notes: [{ scope: 'attribute:22232', reason: '「HS 编码」合规字段，禁止 AI/自动填充，仅人工或知识库确认' }],
      }],
    }
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/catalog/rich-templates') {
        return { data: { list: [{ id: 'builtin_main_first', name: '图文·主图优先', kind: 'image_text', imageSource: 'main', maxImages: 4, layout: 'auto', isDefault: true }] } }
      }
      if (url === '/api/catalog/enrichment/jobs/enr_ui') return { data: completed }
      return { data: {} }
    })
    mocks.http.post.mockImplementation(async (url: string) => {
      if (url === '/api/catalog/score-optimize') return { data: plan }
      if (url === '/api/catalog/enrichment/jobs') {
        return { data: { jobId: 'enr_ui', job: { ...pendingJob('enr_ui', ['p1']) } } }
      }
      return { data: {} }
    })
    const wrapper = mount(EnrichmentDialog, {
      attachTo: document.body,
      props: { visible: true, productIds: ['p1'] },
    })
    await flushPromises()
    await flushPromises()
    const dialog = wrapper.find('.enrichment-dialog')
    expect(dialog.exists()).toBe(true)
    expect(dialog.text()).toContain('未上架预估（校准）')
    expect(dialog.text()).toContain('可选/信息完善 1 项（非计分，不计入提分）')
    const planItem = dialog.find('.plan-item[data-product-id="p1"]')
    expect(planItem.text()).toContain('HS 编码')
    expect(planItem.find('.plan-actions').text()).not.toContain('HS 编码')
    expect(dialog.text()).toContain('配套/重量/每包数量/含包装重量需带原文引用才补填')
    expect(dialog.text()).toContain('HS 编码、保修及未列入白名单的受保护字段不自动补全')

    await dialog.find('.enrich-start').trigger('click')
    await flushPromises()
    await flushPromises()
    const reviewText = wrapper.find('.enrichment-dialog').text()
    expect(reviewText).toContain('发布默认')
    expect(reviewText).toContain('可选 / 信息完善')
    expect(reviewText).toContain('1688.packaging · 1688_packaging')
    expect(reviewText).toContain('attribute:22232')
    wrapper.unmount()
  })

})
