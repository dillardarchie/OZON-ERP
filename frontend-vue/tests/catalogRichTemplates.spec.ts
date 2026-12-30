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

import EnrichmentDialog from '../src/modules/catalog/components/EnrichmentDialog.vue'
import CollectView from '../src/modules/catalog/views/CollectView.vue'

function builtinTemplates() {
  return [
    {
      id: 'builtin_main_first', name: '图文·主图优先', kind: 'image_text', imageSource: 'main',
      maxImages: 4, layout: 'auto', promptHint: '', builtin: true, editable: false,
      deletable: false, isDefault: true, sortOrder: 10,
    },
    {
      id: 'builtin_detail_first', name: '图文·细节图优先', kind: 'image_text', imageSource: 'detail',
      maxImages: 4, layout: 'auto', promptHint: '', builtin: true, editable: false,
      deletable: false, isDefault: false, sortOrder: 20,
    },
    {
      id: 'builtin_all_images', name: '图文·全部图片', kind: 'image_text', imageSource: 'all',
      maxImages: 8, layout: 'auto', promptHint: '', builtin: true, editable: false,
      deletable: false, isDefault: false, sortOrder: 30,
    },
    {
      id: 'builtin_text_only', name: '纯文字', kind: 'text_only', imageSource: 'none',
      maxImages: 1, layout: 'text', promptHint: '', builtin: true, editable: false,
      deletable: false, isDefault: false, sortOrder: 40,
    },
  ]
}

function pendingJob(id: string, productIds: string[]) {
  return {
    id,
    status: 'pending',
    options: {},
    items: productIds.map(pid => ({ productId: pid, status: 'pending', suggestions: [], notes: [], baseHash: '' })),
    summary: { total: productIds.length, pending: productIds.length, running: 0, success: 0, failed: 0, skipped: 0 },
    persistence: 'db',
  }
}

function completedEmptyJob(id: string, productIds: string[]) {
  return {
    ...pendingJob(id, productIds),
    status: 'completed',
    summary: { total: productIds.length, pending: 0, running: 0, success: 0, failed: 0, skipped: productIds.length },
    items: productIds.map(pid => ({ productId: pid, status: 'skipped', suggestions: [], notes: [], baseHash: '' })),
  }
}

describe('采集箱副内容模板选择与模板管理', () => {
  let wrapper: ReturnType<typeof mount> | null = null

  beforeEach(() => {
    vi.clearAllMocks()
    mocks.route.query = {}
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    document.body.innerHTML = ''
  })

  it('手动模式展示模板下拉、默认主图优先、纯文字提示不选图/vision 并随任务提交 richTemplateId', async () => {
    let jobPayload: any = null
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/catalog/rich-templates') {
        return { data: { list: builtinTemplates(), total: 4, defaultId: 'builtin_main_first' } }
      }
      if (url.startsWith('/api/catalog/enrichment/jobs/')) {
        return { data: completedEmptyJob('enr_tpl', ['p1']) }
      }
      return { data: {} }
    })
    mocks.http.post.mockImplementation(async (url: string, body: any) => {
      if (url === '/api/catalog/enrichment/jobs') {
        jobPayload = body
        return { data: { jobId: 'enr_tpl', job: pendingJob('enr_tpl', ['p1']) } }
      }
      return { data: {} }
    })

    wrapper = mount(EnrichmentDialog, {
      attachTo: document.body,
      props: { visible: false, productIds: ['p1'] },
    })
    await wrapper.setProps({ visible: true })
    await flushPromises()

    const dialog = wrapper.find('.enrichment-dialog')
    const select = dialog.find('.rich-template-select')
    expect(select.exists()).toBe(true)
    expect((select.element as HTMLSelectElement).value).toBe('builtin_main_first')
    const options = select.findAll('option').map(opt => opt.text())
    expect(options).toEqual(['图文·主图优先', '图文·细节图优先', '图文·全部图片', '纯文字'])
    expect(dialog.find('.rich-template-desc').text()).toContain('主图优先')
    expect(dialog.find('.manage-templates-btn').text()).toBe('管理模板')
    expect(dialog.find('.text-only-hint').exists()).toBe(false)

    await select.setValue('builtin_text_only')
    await flushPromises()
    const hint = dialog.find('.text-only-hint')
    expect(hint.exists()).toBe(true)
    expect(hint.text()).toContain('不选图')
    expect(hint.text()).toContain('vision')
    expect(hint.text()).toContain('无图商品')

    await dialog.find('.enrich-start').trigger('click')
    await flushPromises()
    expect(jobPayload).toEqual({
      productIds: ['p1'],
      options: {
        allowRewriteTitle: false,
        allowRewriteDescription: false,
        allowRichContent: true,
        allowReplaceRichContent: false,
        richTemplateId: 'builtin_text_only',
      },
    })

    // 关闭/重开后保留当前选择（同一组件实例内共享）
    await wrapper.setProps({ visible: false })
    await wrapper.setProps({ visible: true })
    await flushPromises()
    expect((wrapper.find('.rich-template-select').element as HTMLSelectElement).value).toBe('builtin_text_only')
  })

  it('管理模板：内置只读可复制、表单校验、创建/编辑/删除即时刷新且选中模板被删后回退默认', async () => {
    let templates = builtinTemplates()
    let seq = 0
    const postBodies: any[] = []
    const putBodies: any[] = []

    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/catalog/rich-templates') {
        return { data: { list: templates.map(row => ({ ...row })), total: templates.length, defaultId: 'builtin_main_first' } }
      }
      if (url.startsWith('/api/catalog/enrichment/jobs/')) {
        return { data: completedEmptyJob('enr_m', ['p1']) }
      }
      return { data: {} }
    })
    mocks.http.post.mockImplementation(async (url: string, body: any) => {
      if (url === '/api/catalog/rich-templates') {
        postBodies.push(body)
        seq += 1
        const created = {
          id: `tpl_${seq}`, ...body, builtin: false, editable: true,
          deletable: true, isDefault: false, sortOrder: 100,
        }
        templates = [...templates, created]
        return { data: { template: created } }
      }
      if (url.endsWith('/reset')) {
        templates = builtinTemplates()
        return { data: { list: templates, total: templates.length, defaultId: 'builtin_main_first' } }
      }
      if (url === '/api/catalog/enrichment/jobs') {
        return { data: { jobId: 'enr_m', job: pendingJob('enr_m', ['p1']) } }
      }
      return { data: {} }
    })
    mocks.http.put.mockImplementation(async (url: string, body: any) => {
      const id = url.split('/').pop()
      putBodies.push({ id, body })
      const updated = { ...templates.find(row => row.id === id), ...body }
      templates = templates.map(row => (row.id === id ? updated : row))
      return { data: { template: updated } }
    })
    mocks.http.delete.mockImplementation(async (url: string) => {
      const id = url.split('/').pop()
      templates = templates.filter(row => row.id !== id)
      return { data: { ok: true, id } }
    })

    wrapper = mount(EnrichmentDialog, {
      attachTo: document.body,
      props: { visible: false, productIds: ['p1'] },
    })
    await wrapper.setProps({ visible: true })
    await flushPromises()

    await wrapper.find('.manage-templates-btn').trigger('click')
    await flushPromises()

    const manager = wrapper.find('.rich-template-manager')
    expect(manager.exists()).toBe(true)
    expect(manager.findAll('.template-row')).toHaveLength(4)
    for (const row of manager.findAll('.template-row')) {
      expect(row.attributes('data-builtin')).toBe('true')
      expect(row.find('.template-copy-btn').exists()).toBe(true)
      expect(row.find('.template-edit-btn').exists()).toBe(false)
      expect(row.find('.template-delete-btn').exists()).toBe(false)
    }

    // 校验错误：空名称不发请求
    await manager.find('.template-row[data-template-id="builtin_main_first"] .template-copy-btn').trigger('click')
    const form = manager.find('.template-form')
    expect(form.exists()).toBe(true)
    expect(form.find('.form-title').text()).toContain('复制内置模板')
    expect((form.find('.template-name-input').element as HTMLInputElement).value).toBe('图文·主图优先 副本')
    await form.find('.template-name-input').setValue('   ')
    await form.trigger('submit')
    await flushPromises()
    expect(form.find('.template-form-error').text()).toContain('请填写模板名称')
    expect(postBodies).toHaveLength(0)

    // 纯文字模板：类型切换自动约束字段
    await form.find('.template-name-input').setValue('我的纯文字模板')
    await form.find('.template-kind-select').setValue('text_only')
    await flushPromises()
    expect((form.find('.template-source-select').element as HTMLSelectElement).value).toBe('none')
    expect((form.find('.template-max-images-input').element as HTMLInputElement).value).toBe('1')
    expect((form.find('.template-layout-select').element as HTMLSelectElement).value).toBe('text')
    expect(form.find('.template-text-only-hint').text()).toContain('不选图')
    expect(form.find('.template-text-only-hint').text()).toContain('vision')
    await form.trigger('submit')
    await flushPromises()

    expect(postBodies).toEqual([{
      name: '我的纯文字模板', kind: 'text_only', imageSource: 'none',
      maxImages: 1, layout: 'text', promptHint: '',
    }])
    expect(manager.findAll('.template-row')).toHaveLength(5)
    const createdRow = manager.find('.template-row[data-template-id="tpl_1"]')
    expect(createdRow.exists()).toBe(true)
    expect(createdRow.find('.template-badge.custom').text()).toBe('自定义')
    // 父级模板下拉立即刷新
    const parentOptions = wrapper.find('.rich-template-select').findAll('option').map(opt => opt.text())
    expect(parentOptions).toContain('我的纯文字模板（自定义）')

    // 选中新建模板，再编辑：非法图片数被前端拦截
    await wrapper.find('.rich-template-select').setValue('tpl_1')
    await flushPromises()
    await createdRow.find('.template-edit-btn').trigger('click')
    const editForm = manager.find('.template-form')
    expect(editForm.find('.form-title').text()).toContain('编辑自定义模板')
    await editForm.find('.template-kind-select').setValue('image_text')
    await flushPromises()
    await editForm.find('.template-name-input').setValue('我的细节图文')
    await editForm.find('.template-source-select').setValue('detail')
    await editForm.find('.template-max-images-input').setValue(9)
    await editForm.find('.template-layout-select').setValue('roll')
    await editForm.trigger('submit')
    await flushPromises()
    expect(editForm.find('.template-form-error').text()).toContain('1–8')
    expect(putBodies).toHaveLength(0)

    await editForm.find('.template-max-images-input').setValue(5)
    await editForm.find('.template-prompt-hint-input').setValue('  更口语一点  ')
    await editForm.trigger('submit')
    await flushPromises()
    expect(putBodies).toEqual([{
      id: 'tpl_1',
      body: {
        name: '我的细节图文', kind: 'image_text', imageSource: 'detail',
        maxImages: 5, layout: 'roll', promptHint: '更口语一点',
      },
    }])
    expect(manager.find('.template-row[data-template-id="tpl_1"]').text()).toContain('我的细节图文')

    // 删除自定义模板：选中项回退默认模板，列表即时刷新
    await manager.find('.template-row[data-template-id="tpl_1"] .template-delete-btn').trigger('click')
    await flushPromises()
    expect(manager.find('.template-row[data-template-id="tpl_1"]').exists()).toBe(false)
    expect((wrapper.find('.rich-template-select').element as HTMLSelectElement).value).toBe('builtin_main_first')

    // 恢复默认：清除自定义模板（即使后端仍存在额外自定义也会被替换）
    templates = [
      ...templates,
      {
        id: 'tpl_extra', name: '额外模板', kind: 'image_text', imageSource: 'main',
        maxImages: 4, layout: 'auto', promptHint: '', builtin: false, editable: true,
        deletable: true, isDefault: false, sortOrder: 100,
      },
    ]
    await wrapper.find('.manage-templates-btn').trigger('click')
    // 管理弹窗已打开，再点击会保持打开；直接使用重置
    await manager.find('.reset-templates-btn').trigger('click')
    await flushPromises()
    expect(manager.findAll('.template-row')).toHaveLength(4)
    expect(manager.text()).not.toContain('额外模板')
    expect(mocks.http.post).toHaveBeenCalledWith('/api/catalog/rich-templates/reset', {})
  })

  it('统一入口共享同一模板选择：评分详情入口与底栏批量入口走同一弹窗，dryRun 与创建 job 均携带完整选项和当前模板', async () => {
    const scoreBodies: any[] = []
    const jobBodies: any[] = []
    const rows = [
      {
        id: 'p1', title: '低分商品', sku: 'SKU-1', status: 'unpublished', group: '未分组', category: '玩具',
        categoryPath: '玩具', price: 59.9, currency: 'CNY', store: '店', sourcePrice: 18,
        sourceId: '1688-1', sourceName: '货源', sourceLink: '', assignee: '张三',
        claimedAt: null, createdAt: '2026-12-28 10:00:00', note: '', publishStatus: null,
        images: ['https://cdn.example/1.jpg'], videos: [],
      },
    ]
    const richGapCard = {
      productId: 'p1', previewVersion: 'v1', score: 60,
      grade: { level: 'basic', label: '基础' },
      groups: [
        { key: 'media', name: '图片和视频', points: 22.5, maxPoints: 45, percent: 50 },
        { key: 'text', name: '描述和富文本描述', points: 12.5, maxPoints: 25, percent: 50 },
        { key: 'other_attributes', name: '其他属性', points: 25, maxPoints: 30, percent: 83 },
      ],
      attributes: { filled: 8, total: 9, ratio: 0.9, missingRequired: [], missingScored: [] },
      gaps: [{
        id: 'text.rich_or_length', module: 'text', code: 'text.rich_or_length',
        label: '描述超过 500 字符且无富内容；补充富内容可 +12.5 分', deltaPoints: 12.5,
        action: 'rich_text_builder', auto: true,
      }],
      blockers: [],
      text: { descriptionLength: 680, hasRichContent: false, tier: 'long' },
      schemaStatus: 'ready',
      media: { imageCount: 1, hasVideo: false, imageTarget: 8, missingImages: 7, videoMissing: true, limited: true, note: '' },
    }
    const dryPlan = (templateId: string) => ({
      dryRun: true, started: false, jobId: null, job: null,
      total: 1, runnable: 1, skippedCount: 0, blockedCount: 0, expectedGain: 12.5,
      officialScoring: false, note: '本地预估', missingIds: [], recheck: null, modules: [],
      richTemplates: builtinTemplates(),
      selectedRichTemplate: builtinTemplates().find(tpl => tpl.id === templateId),
      items: [{
        productId: 'p1', title: '低分商品', scoreBefore: 60, plannedGain: 12.5,
        scoreAfterEstimate: 72.5, actions: ['add_rich_content'], blocked: [], blockers: [],
        skipped: false, reason: '', itemOptions: { allowRichContent: true },
      }],
    })
    const optionsWith = (templateId: string) => ({
      allowRewriteTitle: false,
      allowRewriteDescription: false,
      allowRichContent: true,
      allowReplaceRichContent: false,
      richTemplateId: templateId,
    })
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/products') return { data: { list: rows, total: 1 } }
      if (url === '/api/products/stats') return { data: { stats: { unpublished: 1 }, total: 1 } }
      if (url === '/api/catalog/rich-templates') {
        return { data: { list: builtinTemplates(), total: 4, defaultId: 'builtin_main_first' } }
      }
      if (url.startsWith('/api/catalog/enrichment/jobs/')) {
        return { data: completedEmptyJob('enr_manual', ['p1']) }
      }
      return { data: {} }
    })
    mocks.http.post.mockImplementation(async (url: string, body: any) => {
      if (url === '/api/catalog/content-scores') {
        return { data: { items: [richGapCard], missingIds: [] } }
      }
      if (url === '/api/catalog/score-optimize') {
        scoreBodies.push(body)
        return { data: dryPlan(body.options?.richTemplateId || 'builtin_main_first') }
      }
      if (url === '/api/catalog/enrichment/jobs') {
        jobBodies.push(body)
        return { data: { jobId: 'enr_manual', job: pendingJob('enr_manual', ['p1']) } }
      }
      return { data: {} }
    })

    wrapper = mount(CollectView, {
      attachTo: document.body,
      global: { stubs: { Plus: true, RefreshCw: true, Search: true, Trash2: true } },
    })
    await flushPromises()

    // 入口 1：评分详情弹窗唯一统一入口「AI 丰富信息」→ 统一弹窗，自动 dryRun 预估
    await wrapper.findAll('tbody tr')[0].find('.score-ring').trigger('click')
    await flushPromises()
    expect(wrapper.find('.content-score-dialog .gap-rich-btn').exists()).toBe(false)
    await wrapper.find('.content-score-dialog .score-enrich-btn').trigger('click')
    await flushPromises()
    expect(wrapper.find('.content-score-dialog').exists()).toBe(false)
    const dialog = wrapper.find('.enrichment-dialog')
    expect(dialog.find('h2').text()).toBe('AI 丰富信息')
    expect(dialog.text()).toContain('已选 1 个采集箱商品')
    expect(scoreBodies).toHaveLength(1)
    expect(scoreBodies[0]).toEqual({
      productIds: ['p1'],
      dryRun: true,
      options: optionsWith('builtin_main_first'),
    })

    // 切换模板触发重新 dryRun；创建 job 使用当前选择
    await dialog.find('.rich-template-select').setValue('builtin_detail_first')
    await flushPromises()
    expect(scoreBodies[scoreBodies.length - 1]).toEqual({
      productIds: ['p1'],
      dryRun: true,
      options: optionsWith('builtin_detail_first'),
    })
    await dialog.find('.enrich-start').trigger('click')
    await flushPromises()
    expect(jobBodies[0]).toEqual({
      productIds: ['p1'],
      options: optionsWith('builtin_detail_first'),
    })
    await dialog.findAll('.dialog-foot .btn').find(btn => btn.text() === '关闭')!.trigger('click')
    await flushPromises()

    // 入口 2：底栏「批量 AI 丰富信息」→ 同一统一弹窗，保留上次模板选择
    await wrapper.findAll('tbody tr input[type="checkbox"]')[0].setValue(true)
    await flushPromises()
    await wrapper.findAll('.footer button').find(btn => btn.text() === '批量 AI 丰富信息')!.trigger('click')
    await flushPromises()
    const batchDialog = wrapper.find('.enrichment-dialog')
    expect(batchDialog.find('h2').text()).toBe('AI 丰富信息')
    const scoreSelect = batchDialog.find('.rich-template-select')
    expect((scoreSelect.element as HTMLSelectElement).value).toBe('builtin_detail_first')
    expect(scoreBodies[scoreBodies.length - 1]).toEqual({
      productIds: ['p1'],
      dryRun: true,
      options: optionsWith('builtin_detail_first'),
    })

    await scoreSelect.setValue('builtin_text_only')
    await flushPromises()
    expect(scoreBodies[scoreBodies.length - 1]).toEqual({
      productIds: ['p1'],
      dryRun: true,
      options: optionsWith('builtin_text_only'),
    })
    expect(batchDialog.find('.text-only-hint').text()).toContain('不选图')
    expect(batchDialog.find('.text-only-hint').text()).toContain('vision')

    await batchDialog.find('.enrich-start').trigger('click')
    await flushPromises()
    expect(jobBodies[1]).toEqual({
      productIds: ['p1'],
      options: optionsWith('builtin_text_only'),
    })
    // 统一后所有预估请求都是 dryRun=true，不再走 score-optimize dryRun=false
    expect(scoreBodies.every(body => body.dryRun === true)).toBe(true)
  })
})
