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

const defaultOptions = {
  allowRewriteTitle: false,
  allowRewriteDescription: false,
  allowRichContent: true,
  allowReplaceRichContent: false,
  richTemplateId: 'builtin_main_first',
}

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
    optionalAttributeCount: 2,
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
        scoringSource: 'calibrated_estimate',
        officialGroupsUsed: false,
        estimated: true,
        scoringBasis: { source: 'calibrated_estimate', officialGroupsUsed: false },
        optionalAttributeCount: 2,
        optionalAttributes: [
          { id: 22232, name: 'HS 编码', reason: '合规字段，禁止 AI/自动填充' },
          { id: 12748, name: '电池片数量', reason: '非计分属性，仅作信息完善' },
        ],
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
    createdAt: '2026-12-29 10:00:00',
    finishedAt: null,
    options: { ...defaultOptions },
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

describe('采集箱统一 AI 丰富信息入口', () => {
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

  it('底栏仅一个统一入口：统一弹窗展示只读预估、显式选项创建持久化 job，中断重试后审核批量应用', async () => {
    const scoreBodies: unknown[] = []
    let jobCreateBody: unknown = null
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
        return { data: dryPlan(1) }
      }
      if (url === '/api/catalog/enrichment/jobs') {
        jobCreateBody = body
        return { data: { jobId: 'enr_s', job: pending } }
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

    // 底栏只保留一个 AI 优化入口，不再出现并列的「一键优化评分缺口」
    const footerButtonTexts = wrapper.findAll('.footer button').map(btn => btn.text())
    expect(footerButtonTexts).toContain('批量 AI 丰富信息')
    expect(footerButtonTexts).not.toContain('一键优化评分缺口')
    expect(wrapper.find('.score-optimize-entry').exists()).toBe(false)
    expect(wrapper.findAll('.footer button').filter(btn => btn.text().includes('AI 丰富信息'))).toHaveLength(1)

    const batchButton = () => wrapper!.findAll('.footer button').find(btn => btn.text() === '批量 AI 丰富信息')!
    expect(batchButton().attributes('disabled')).toBeDefined()
    const rowChecks = wrapper.findAll('tbody tr input[type="checkbox"]')
    await rowChecks[0].setValue(true)
    await rowChecks[1].setValue(true)
    await flushPromises()
    expect(batchButton().attributes('disabled')).toBeUndefined()
    await batchButton().trigger('click')
    await flushPromises()

    expect(scoreBodies).toHaveLength(1)
    expect(scoreBodies[0]).toEqual({
      productIds: ['p1', 'p2'],
      dryRun: true,
      options: defaultOptions,
    })
    const dialog = wrapper.find('.enrichment-dialog')
    expect(dialog.exists()).toBe(true)
    expect(dialog.find('h2').text()).toBe('AI 丰富信息')
    expect(dialog.find('.enrich-options').exists()).toBe(true)
    expect(dialog.find('.score-plan.unified-plan').exists()).toBe(true)
    expect(dialog.text()).toContain('预计总增益 +7.5 分')
    expect(dialog.text()).toContain('可优化 1 / 2 个商品')
    expect(dialog.text()).toContain('officialScoring: false')
    expect(dialog.text()).toContain(planNote)
    expect((dialog.find('.rewrite-title-toggle').element as HTMLInputElement).checked).toBe(false)
    expect((dialog.find('.rewrite-desc-toggle').element as HTMLInputElement).checked).toBe(false)
    expect((dialog.find('.allow-rich-toggle').element as HTMLInputElement).checked).toBe(true)
    expect((dialog.find('.replace-rich-toggle').element as HTMLInputElement).checked).toBe(false)
    const p1Plan = dialog.find('.plan-item[data-product-id="p1"]')
    expect(p1Plan.text()).toContain('预估分 29.5 → 37')
    expect(p1Plan.text()).toContain('+7.5')
    expect(p1Plan.text()).toContain('补全属性（fill_attributes）')
    expect(p1Plan.text()).toContain('未上架预估（校准）')
    expect(p1Plan.text()).toContain('可选 / 信息完善（非计分，2 项）')
    expect(p1Plan.text()).toContain('HS 编码')
    expect(p1Plan.find('.plan-actions').text()).not.toContain('HS 编码')
    expect(dialog.text()).toContain('可选/信息完善 2 项（非计分，不计入提分）')
    expect(p1Plan.find('.plan-blocked').text()).toContain('图片/视频生成待接入影策')
    const p2Plan = dialog.find('.plan-item[data-product-id="p2"]')
    expect(p2Plan.attributes('data-skipped')).toBe('true')
    expect(p2Plan.text()).toContain('已跳过：')
    expect(dialog.find('.enrich-start').text()).toBe('开始生成（预计 +7.5 分）')

    // 开始生成：统一入口创建普通持久化 enrichment job，不再调用 score-optimize(dryRun=false)
    await dialog.find('.enrich-start').trigger('click')
    await flushPromises()
    expect(scoreBodies).toHaveLength(1)
    expect(jobCreateBody).toEqual({ productIds: ['p1', 'p2'], options: defaultOptions })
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
    const confirm = dialog.find('.apply-confirm')
    expect(confirm.exists()).toBe(true)
    expect(confirm.find('.confirm-replace').exists()).toBe(false)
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

  it('预估无缺口时仍按显式选项创建 job；替换选项默认关闭、关闭富内容时禁用且不生效', async () => {
    const scoreBodies: any[] = []
    let jobCreateBody: unknown = null
    const completedSkipped = {
      ...baseJob('enr_explicit', 'completed', {
        summary: { total: 1, pending: 0, running: 0, success: 0, failed: 0, skipped: 1, interrupted: 0 },
        items: [{ productId: 'p1', title: '商品 p1', status: 'skipped', reason: '暂无可自动执行的评分缺口', suggestions: [], notes: [], baseHash: '' }],
      }),
    }
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/catalog/enrichment/jobs/enr_explicit') return { data: completedSkipped }
      return baseGet()(url)
    })
    mocks.http.post.mockImplementation(async (url: string, body: any) => {
      if (url === '/api/catalog/content-scores') {
        return { data: { items: [{ productId: 'p1', score: 29.5 }, { productId: 'p2', score: 10 }], missingIds: [] } }
      }
      if (url === '/api/catalog/score-optimize') {
        scoreBodies.push(body)
        return { data: dryPlan(0) }
      }
      if (url === '/api/catalog/enrichment/jobs') {
        jobCreateBody = body
        return { data: { jobId: 'enr_explicit', job: baseJob('enr_explicit', 'pending', { items: completedSkipped.items }) } }
      }
      return { data: {} }
    })

    wrapper = mountView()
    await flushPromises()
    // 行内操作入口同样打开统一弹窗（单商品上下文）
    const rowActions = wrapper.findAll('tbody tr')[0].find('td.actions-col')
    const rowAiButtons = rowActions.findAll('button').filter(btn => btn.text().includes('AI'))
    expect(rowAiButtons).toHaveLength(1)
    expect(rowAiButtons[0].text()).toBe('AI丰富信息')
    await rowAiButtons[0].trigger('click')
    await flushPromises()

    const dialog = wrapper.find('.enrichment-dialog')
    expect(dialog.find('h2').text()).toBe('AI 丰富信息')
    expect(dialog.text()).toContain('已选 1 个采集箱商品')
    expect(scoreBodies).toHaveLength(1)
    expect(scoreBodies[0]).toEqual({
      productIds: ['p1'],
      dryRun: true,
      options: defaultOptions,
    })
    expect(dialog.find('.plan-notice').text()).toContain('所选商品已达标或暂无可自动执行的评分缺口')
    expect(dialog.find('.plan-item[data-product-id="p1"]').attributes('data-skipped')).toBe('true')
    // 预估无缺口不再禁用开始：显式选项必须被处理
    expect(dialog.find('.enrich-start').attributes('disabled')).toBeUndefined()

    const replaceToggle = dialog.find('.replace-rich-toggle')
    expect((replaceToggle.element as HTMLInputElement).checked).toBe(false)
    expect((replaceToggle.element as HTMLInputElement).disabled).toBe(false)

    // 关闭生成富内容 → 替换选项禁用且自动取消
    await dialog.find('.allow-rich-toggle').setValue(false)
    await flushPromises()
    expect((dialog.find('.replace-rich-toggle').element as HTMLInputElement).disabled).toBe(true)
    expect((dialog.find('.replace-rich-toggle').element as HTMLInputElement).checked).toBe(false)
    expect(scoreBodies[scoreBodies.length - 1].options).toEqual({
      allowRewriteTitle: false,
      allowRewriteDescription: false,
      allowRichContent: false,
      allowReplaceRichContent: false,
      richTemplateId: 'builtin_main_first',
    })

    // 重新开启富内容并显式勾选替换 → dryRun 与创建任务都携带选项
    await dialog.find('.allow-rich-toggle').setValue(true)
    await flushPromises()
    await dialog.find('.replace-rich-toggle').setValue(true)
    await flushPromises()
    expect(scoreBodies[scoreBodies.length - 1].options).toEqual({
      allowRewriteTitle: false,
      allowRewriteDescription: false,
      allowRichContent: true,
      allowReplaceRichContent: true,
      richTemplateId: 'builtin_main_first',
    })

    await dialog.find('.enrich-start').trigger('click')
    await flushPromises()
    expect(scoreBodies.every(body => body.dryRun === true)).toBe(true)
    expect(jobCreateBody).toEqual({
      productIds: ['p1'],
      options: {
        allowRewriteTitle: false,
        allowRewriteDescription: false,
        allowRichContent: true,
        allowReplaceRichContent: true,
        richTemplateId: 'builtin_main_first',
      },
    })
    expect(dialog.text()).toContain('生成完成')
  })

  it('评分详情弹窗仅保留一个统一「AI 丰富信息」入口，点击关闭评分详情并打开同一弹窗', async () => {
    const bodies: unknown[] = []
    const richGapCard = {
      productId: 'p1',
      previewVersion: 'collect-content-score/v1',
      score: 60,
      grade: { level: 'basic', label: '基础' },
      groups: [
        { key: 'media', name: '图片和视频', points: 22.5, maxPoints: 45, percent: 50 },
        { key: 'text', name: '描述和富文本描述', points: 12.5, maxPoints: 25, percent: 50 },
        { key: 'other_attributes', name: '其他属性', points: 25, maxPoints: 30, percent: 83 },
      ],
      attributes: { filled: 8, total: 9, ratio: 0.9, missingRequired: [], missingScored: [] },
      gaps: [{
        id: 'text.rich_or_length', module: 'text', code: 'text.rich_or_length',
        label: '描述超过 500 字符且无富内容：补充富内容可 +12.5 分', deltaPoints: 12.5,
        action: 'rich_text_builder', auto: true,
      }],
      blockers: [],
      media: { imageCount: 1, hasVideo: false, imageTarget: 8, missingImages: 7, videoMissing: true, limited: true, note: '' },
      schemaStatus: 'ready',
      text: { descriptionLength: 680, hasRichContent: false, tier: 'long' },
    }
    mocks.http.get.mockImplementation(baseGet())
    mocks.http.post.mockImplementation(async (url: string, body: any) => {
      if (url === '/api/catalog/content-scores') {
        return { data: { items: [richGapCard, { productId: 'p2', score: 10 }], missingIds: [] } }
      }
      if (url === '/api/catalog/score-optimize') {
        bodies.push(body)
        return { data: dryPlan(1) }
      }
      return { data: {} }
    })

    wrapper = mountView()
    await flushPromises()
    await wrapper.findAll('tbody tr')[0].find('.score-ring').trigger('click')
    await flushPromises()
    const scoreDialog = wrapper.find('.content-score-dialog')
    expect(scoreDialog.exists()).toBe(true)
    expect(scoreDialog.find('.gap-rich-hint').text()).toContain('下方「AI 丰富信息」')
    expect(scoreDialog.find('.gap-rich-btn').exists()).toBe(false)
    expect(scoreDialog.find('.score-optimize-btn').exists()).toBe(false)
    const aiButtons = scoreDialog.findAll('button').filter(btn => btn.text().includes('AI 丰富信息'))
    expect(aiButtons).toHaveLength(1)
    expect(aiButtons[0].classes()).toContain('score-enrich-btn')
    expect(scoreDialog.findAll('button').some(btn => btn.text().includes('一键优化评分缺口'))).toBe(false)

    await aiButtons[0].trigger('click')
    await flushPromises()
    expect(wrapper.find('.content-score-dialog').exists()).toBe(false)
    const dialog = wrapper.find('.enrichment-dialog')
    expect(dialog.exists()).toBe(true)
    expect(dialog.find('h2').text()).toBe('AI 丰富信息')
    expect(dialog.text()).toContain('已选 1 个采集箱商品')
    expect(bodies).toHaveLength(1)
    expect(bodies[0]).toEqual({
      productIds: ['p1'],
      dryRun: true,
      options: defaultOptions,
    })
  })
})
