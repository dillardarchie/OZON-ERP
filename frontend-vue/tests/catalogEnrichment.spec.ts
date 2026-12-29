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
    expect(dialog.text()).toContain('生成富内容（图文描述）')
    expect(dialog.text()).toContain('无富内容时用商品原图与俄语卖点生成 Ozon V03 图文；已有有效富内容不覆盖。')
    expect(dialog.text()).not.toContain('富内容（richContent）本期不自动生成')

    await dialog.find('.enrich-start').trigger('click')
    await flushPromises()

    expect(jobCreatePayload).toEqual({
      productIds: ['p1'],
      options: { allowRewriteTitle: false, allowRewriteDescription: false, allowRichContent: true, richTemplateId: 'builtin_main_first' },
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

    // 未选择时批量按钮禁用
    const footerButton = () => wrapper!.findAll('.footer button').find(btn => btn.text() === 'AI 丰富信息')!
    expect(footerButton().attributes('disabled')).toBeDefined()

    const rowChecks = wrapper.findAll('tbody tr input[type="checkbox"]')
    await rowChecks[0].setValue(true)
    await rowChecks[1].setValue(true)
    await flushPromises()
    expect(wrapper.find('.footer-left').text()).toContain('已选 2 条')
    expect(footerButton().attributes('disabled')).toBeUndefined()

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
      options: { allowRewriteTitle: true, allowRewriteDescription: true, allowRichContent: true, richTemplateId: 'builtin_main_first' },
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

    // 应用返回 baseHash 冲突：明确提示并给出最新 hash，不触发列表刷新
    const applyButton = dialog.find('.enrich-apply')
    expect(applyButton.text()).toBe('应用选中项（1 项）')
    await applyButton.trigger('click')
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
      options: { allowRewriteTitle: false, allowRewriteDescription: false, allowRichContent: true, richTemplateId: 'builtin_main_first' },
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
    await dialog.find('.allow-rich-toggle').setValue(false)
    await dialog.find('.enrich-start').trigger('click')
    await flushPromises()

    expect(jobCreatePayload).toEqual({
      productIds: ['p1'],
      options: { allowRewriteTitle: false, allowRewriteDescription: false, allowRichContent: false },
    })
    expect(dialog.text()).toContain('allowRichContent=false')
  })
})
