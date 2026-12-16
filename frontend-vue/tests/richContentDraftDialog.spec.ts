import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn() },
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))

import RichContentDraftDialog from '../src/modules/online-products/components/RichContentDraftDialog.vue'
import { deferred } from './helpers'

function makeChessDocument() {
  return {
    version: 0.3,
    content: [
      {
        widgetName: 'raShowcase',
        type: 'chess',
        blocks: [
          {
            img: { src: 'https://cdn.example/p1.jpg', srcMobile: 'https://cdn.example/p1-mobile.jpg', alt: 'Заголовок 1' },
            reverse: false,
            title: { items: [{ type: 'text', content: 'Заголовок 1' }] },
            text: { items: [{ type: 'text', content: 'Русский текст первый' }] },
          },
          {
            img: { src: 'https://cdn.example/p2.jpg', srcMobile: 'https://cdn.example/p2-mobile.jpg', alt: 'Заголовок 2' },
            reverse: true,
            title: { items: [{ type: 'text', content: 'Заголовок 2' }] },
            text: { items: [{ type: 'text', content: 'Русский текст второй' }] },
          },
        ],
      },
    ],
  }
}

function makeDetail(overrides: Record<string, any> = {}) {
  const document = makeChessDocument()
  const validation = {
    valid: true,
    schema: 'Draft7',
    layout: 'chess',
    blockCount: 2,
    warnings: ['有效原图仅 2 张，将生成 2 块图文并标记人工复核。'],
  }
  const model = {
    provider: 'openrouter',
    model: 'qwen-vl-max',
    protocol: 'openai',
    promptVersion: 'paired_v1',
    maxTokens: 2200,
    actualImageCount: 3,
    usage: { total_tokens: 321, prompt_tokens: 250, completion_tokens: 71 },
    degradeReason: '',
    fallbackCalls: 0,
  }
  const blocks = [
    { image_id: 'p1', url: 'https://cdn.example/p1.jpg', title: 'Заголовок 1', text: 'Русский текст первый', fact_ids: ['title'], role: 'overview' },
    { image_id: 'p2', url: 'https://cdn.example/p2.jpg', title: 'Заголовок 2', text: 'Русский текст второй', fact_ids: ['attr:1'], role: 'detail' },
  ]
  const deliveredImages = [
    { image_id: 'p1', index: 1, originalUrl: 'https://cdn.example/p1.jpg', mime: 'image/jpeg', bytes: 1000, sha256: 's1', source: 'gallery' },
    { image_id: 'p2', index: 2, originalUrl: 'https://cdn.example/p2.jpg', mime: 'image/jpeg', bytes: 2000, sha256: 's2', source: 'gallery' },
    { image_id: 'p3', index: 3, originalUrl: 'https://cdn.example/p3.jpg', mime: 'image/jpeg', bytes: 3000, sha256: 's3', source: 'gallery' },
  ]
  const omitted = [{ image_id: 'p3', reason: 'не показан на фото' }]
  const selection = { targetCount: 4, validCount: 3, manualReview: true, notes: ['有效原图仅 2 张，将生成 2 块图文并标记人工复核。'] }
  const payload = {
    kind: 'rich_content',
    item: { id: 88, storeId: 1, ozonProductId: '777', ozonOfferId: 'OFF-88', sku: 'SKU-88' },
    document,
    documentVersion: 0.3,
    blocks,
    omitted,
    deliveredImages,
    excludedImages: [{ originalUrl: 'https://cdn.example/bad.jpg', reason: 'download_failed' }],
    selection,
    model,
    template: { id: 5, name: '水印模板A', version: 'template-5' },
    validation,
    original: {
      richContent: { exists: false, valid: false, status: 'missing', reason: '线上没有 11254 富内容。', raw: null, digest: '' },
      title: '商品标题 88',
      images: ['https://cdn.example/p1.jpg'],
    },
    diff: { summary: '仅准备修改 11254 富内容' },
    requiresExplicitOverwrite: false,
    overwriteRequested: false,
  }
  const base: Record<string, any> = {
    id: 501,
    draftId: 501,
    recordId: 9,
    version: 2,
    status: 'pending_review',
    sourceHash: 'b'.repeat(64),
    contentHash: 'a'.repeat(64),
    templateId: 5,
    templateVersion: 'template-5',
    promptVersion: 'paired_v1',
    provider: 'openrouter',
    model: 'qwen-vl-max',
    protocol: 'openai',
    usage: model.usage,
    actualImageCount: 3,
    degradeReason: '',
    canConfirm: true,
    confirmed: false,
    requiresExplicitOverwrite: false,
    confirmBlocker: '',
    validation,
    document,
    payload,
    preview: { blocks, omitted, deliveredImages, excludedImages: payload.excludedImages, selection, document, model, validation, diff: payload.diff },
    diff: payload.diff,
  }
  return { ...base, ...overrides }
}

function mountDialog(draftId = 501) {
  return mount(RichContentDraftDialog, { props: { draftId } })
}

function confirmButton(wrapper: VueWrapper) {
  return wrapper.find('[data-action="confirm"]')
}

describe('RichContentDraftDialog 富内容草稿预览与确认', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.http.get.mockResolvedValue({ data: makeDetail() })
    mocks.http.post.mockResolvedValue({
      data: { draftId: 501, version: 2, contentHash: 'a'.repeat(64), status: 'pending_readback', taskId: 'task-99', message: '等待回读' },
    })
  })

  afterEach(() => {
    vi.clearAllMocks()
  })

  it('按 draftId 加载并展示商品/校验/送模图/图文块/omitted/模型用量/JSON；桌面与移动预览可切换', async () => {
    const wrapper = mountDialog()
    expect(wrapper.text()).toContain('正在加载草稿')
    await flushPromises()
    expect(mocks.http.get).toHaveBeenCalledWith('/api/content-optimizer/drafts/501')

    const text = wrapper.text()
    expect(text).toContain('富内容草稿预览与确认')
    expect(text).toContain('商品标题 88')
    expect(text).toContain('88')
    expect(text).toContain('SKU-88')
    expect(text).toContain('v2')
    expect(text).toContain('a'.repeat(64))
    expect(text).toContain('校验通过')
    expect(text).toContain('有效原图仅 2 张')
    expect(text).toContain('实际送模图清单（3 张）')
    expect(text).toContain('p1')
    expect(text).toContain('p3')
    expect(text).toContain('Заголовок 1')
    expect(text).toContain('Русский текст первый')
    expect(text).toContain('Заголовок 2')
    expect(text).toContain('Русский текст второй')
    expect(text).toContain('被模型省略的送模图（1）')
    expect(text).toContain('не показан на фото')
    expect(text).toContain('openrouter')
    expect(text).toContain('qwen-vl-max')
    expect(text).toContain('total_tokens 321')
    expect(text).toContain('是否降级')
    expect(text).toContain('否')
    expect(text).toContain('预览效果，非 Ozon 最终渲染')
    const json = wrapper.find('[data-test="draft-json"]').text()
    expect(json).toContain('raShowcase')
    expect(json).toContain('Заголовок 1')
    expect(wrapper.findAll('.delivered-thumb').length).toBe(3)

    const preview = wrapper.find('.draft-preview')
    expect(preview.attributes('data-preview-mode')).toBe('desktop')
    expect(preview.find('.preview-image img').attributes('src')).toBe('https://cdn.example/p1.jpg')

    await wrapper.find('[data-action="preview-mobile"]').trigger('click')
    expect(wrapper.find('.draft-preview').attributes('data-preview-mode')).toBe('mobile')
    expect(wrapper.find('.draft-preview .preview-image img').attributes('src')).toBe('https://cdn.example/p1-mobile.jpg')
    expect(wrapper.find('[data-action="preview-mobile"]').attributes('aria-pressed')).toBe('true')

    await wrapper.find('[data-action="preview-desktop"]').trigger('click')
    expect(wrapper.find('.draft-preview').attributes('data-preview-mode')).toBe('desktop')
    expect(wrapper.find('.draft-preview .preview-image img').attributes('src')).toBe('https://cdn.example/p1.jpg')
  })

  it('兼容 roll + raTextBlock 文档结构（无 preview.blocks 时从 document 解析）', async () => {
    const document = {
      version: 0.3,
      content: [
        {
          widgetName: 'raShowcase',
          type: 'roll',
          blocks: [
            { img: { src: 'https://cdn.example/r1.jpg', srcMobile: 'https://cdn.example/r1m.jpg' } },
            { img: { src: 'https://cdn.example/r2.jpg', srcMobile: 'https://cdn.example/r2m.jpg' } },
          ],
        },
        { widgetName: 'raTextBlock', title: { items: [{ type: 'text', content: 'Ролл заголовок 1' }] }, text: { items: [{ type: 'text', content: 'Ролл текст 1' }] } },
        { widgetName: 'raTextBlock', title: { items: [{ type: 'text', content: 'Ролл заголовок 2' }] }, text: { items: [{ type: 'text', content: 'Ролл текст 2' }] } },
      ],
    }
    const deliveredImages = [
      { image_id: 'p1', index: 1, originalUrl: 'https://cdn.example/r1.jpg', mime: 'image/jpeg', bytes: 10 },
      { image_id: 'p2', index: 2, originalUrl: 'https://cdn.example/r2.jpg', mime: 'image/jpeg', bytes: 20 },
    ]
    const detail = makeDetail({
      document,
      payload: {
        ...makeDetail().payload,
        document,
        blocks: undefined,
        omitted: [],
        deliveredImages,
        validation: { valid: true, layout: 'roll', blockCount: 2, warnings: [] },
        model: { provider: 'p', model: 'm', actualImageCount: 2, usage: {}, degradeReason: '' },
        original: { richContent: { exists: false }, title: 'Roll 商品' },
      },
      preview: {
        blocks: undefined,
        omitted: [],
        deliveredImages,
        document,
        validation: { valid: true, layout: 'roll', blockCount: 2, warnings: [] },
        model: { provider: 'p', model: 'm', actualImageCount: 2, usage: {}, degradeReason: '' },
      },
      validation: { valid: true, layout: 'roll', blockCount: 2, warnings: [] },
    })
    mocks.http.get.mockResolvedValue({ data: detail })
    const wrapper = mountDialog(777)
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('Ролл заголовок 1')
    expect(text).toContain('Ролл текст 1')
    expect(text).toContain('Ролл заголовок 2')
    expect(text).toContain('Ролл текст 2')
    expect(wrapper.findAll('.draft-block')).toHaveLength(2)
    expect(wrapper.findAll('.draft-block .block-image')).toHaveLength(2)
    expect(wrapper.find('[data-test="draft-json"]').text()).toContain('raTextBlock')
  })

  it('确认提交带 version+contentHash+唯一 requestId；双击只发一次并显示已提交待回读', async () => {
    const gate = deferred<any>()
    mocks.http.post.mockReturnValue(gate.promise)
    const wrapper = mountDialog()
    await flushPromises()
    const button = confirmButton(wrapper)
    expect(button.attributes('disabled')).toBeUndefined()
    button.element.dispatchEvent(new Event('click', { bubbles: true }))
    button.element.dispatchEvent(new Event('click', { bubbles: true }))
    await flushPromises()
    await nextTick()

    const calls = mocks.http.post.mock.calls.filter(([url]) => url === '/api/content-optimizer/drafts/501/confirm')
    expect(calls).toHaveLength(1)
    const body = calls[0][1]
    expect(body.version).toBe(2)
    expect(body.contentHash).toBe('a'.repeat(64))
    expect(typeof body.requestId).toBe('string')
    expect(body.requestId.length).toBeGreaterThan(8)
    expect(body.overwriteExisting).toBe(false)

    gate.resolve({
      data: { draftId: 501, version: 2, contentHash: 'a'.repeat(64), status: 'pending_readback', taskId: 'task-99', message: '已提交待回读' },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('已提交，待回读确认')
    expect(wrapper.find('[data-notice="submitted"]').exists()).toBe(true)
    expect(confirmButton(wrapper).attributes('disabled')).toBeDefined()
    const emitted = wrapper.emitted('confirmed')
    expect(emitted).toBeTruthy()
    expect(emitted![0][0]).toMatchObject({ draftId: 501, status: 'pending_readback', taskId: 'task-99' })
    expect(wrapper.text()).toContain('task-99')
  })

  it('409 冲突显示错误并重新 GET 最新草稿，不自动重试提交', async () => {
    const first = makeDetail({ version: 2 })
    const second = makeDetail({ version: 3, contentHash: 'c'.repeat(64) })
    mocks.http.get
      .mockResolvedValueOnce({ data: first })
      .mockResolvedValueOnce({ data: second })
    mocks.http.post.mockRejectedValue(Object.assign(new Error('草稿版本或内容摘要已过期，请刷新后重新确认。'), { status: 409 }))
    const wrapper = mountDialog()
    await flushPromises()
    await confirmButton(wrapper).trigger('click')
    await flushPromises()
    await nextTick()

    expect(mocks.http.get).toHaveBeenCalledTimes(2)
    expect(mocks.http.post).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('草稿冲突')
    expect(wrapper.text()).toContain('草稿版本或内容摘要已过期')
    expect(wrapper.text()).toContain('已重新加载最新草稿')
    expect(wrapper.find('[data-test="draft-version"]').text()).toContain('v3')
    expect(wrapper.find('[data-test="content-hash"]').text()).toBe('c'.repeat(64))
    expect(wrapper.find('[data-notice="conflict"]').exists()).toBe(true)
    // 刷新后不会自动重发
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledTimes(1)
  })

  it('网络超时显示提交结果未知，禁止自动/再次重发', async () => {
    mocks.http.post.mockRejectedValue(new Error('timeout of 30000ms exceeded'))
    const wrapper = mountDialog()
    await flushPromises()
    await confirmButton(wrapper).trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('提交结果未知，请稍后刷新核对')
    expect(wrapper.find('[data-notice="unknown"]').exists()).toBe(true)
    expect(wrapper.emitted('confirmed')).toBeFalsy()
    expect(confirmButton(wrapper).attributes('disabled')).toBeDefined()
    confirmButton(wrapper).element.dispatchEvent(new Event('click', { bubbles: true }))
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledTimes(1)
  })

  it('422 错误显示可读原因且不标记为未知', async () => {
    mocks.http.post.mockRejectedValue(Object.assign(new Error('草稿校验未通过，不能确认提交。'), { status: 422 }))
    const wrapper = mountDialog()
    await flushPromises()
    await confirmButton(wrapper).trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('草稿校验未通过，不能确认提交。')
    expect(wrapper.find('[data-notice="error"]').exists()).toBe(true)
    expect(wrapper.find('[data-notice="unknown"]').exists()).toBe(false)
    expect(mocks.http.post).toHaveBeenCalledTimes(1)
  })

  it('确认接口返回 HTTP 200 但 status=unknown：显示结果未知并锁定，绝不自动重试', async () => {
    mocks.http.post.mockResolvedValueOnce({
      data: { draftId: 501, version: 2, contentHash: 'a'.repeat(64), status: 'unknown', taskId: '', message: '提交结果未知，请人工核对 Ozon 状态。', idempotent: false },
    })
    const wrapper = mountDialog()
    await flushPromises()
    await confirmButton(wrapper).trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-notice="unknown"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('提交结果未知')
    expect(wrapper.emitted('confirmed')).toBeFalsy()
    expect(confirmButton(wrapper).attributes('disabled')).toBeDefined()
  })

  it('确认接口返回 HTTP 200 但 status=failed：展示后端失败原因且不发出 confirmed 事件', async () => {
    mocks.http.post.mockResolvedValueOnce({
      data: { draftId: 501, version: 2, contentHash: 'a'.repeat(64), status: 'failed', taskId: '', message: '提交被 Ozon 拒绝：bad request', idempotent: false },
    })
    const wrapper = mountDialog()
    await flushPromises()
    await confirmButton(wrapper).trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-notice="error"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('提交被 Ozon 拒绝')
    expect(wrapper.emitted('confirmed')).toBeFalsy()
  })

  it('取消/关闭不调用 confirm', async () => {
    const wrapper = mountDialog()
    await flushPromises()
    await wrapper.find('[data-action="cancel"]').trigger('click')
    await wrapper.find('.draft-close').trigger('click')
    expect(wrapper.emitted('close')).toHaveLength(2)
    expect(mocks.http.post).not.toHaveBeenCalled()
  })

  it('损坏的已有 11254：显示保护与损坏原因，勾选显式覆盖后 confirm 传 overwriteExisting=true', async () => {
    const detail = makeDetail({
      requiresExplicitOverwrite: true,
      confirmBlocker: '线上已有 11254 富内容（有效或无法解析），确认时需显式传 overwriteExisting=true。',
      validation: { valid: true, layout: 'chess', blockCount: 2, warnings: ['线上 11254 富内容不是合法 JSON，无法解析。'] },
      payload: {
        ...makeDetail().payload,
        requiresExplicitOverwrite: true,
        overwriteRequested: false,
        original: {
          richContent: { exists: true, valid: false, status: 'corrupt', reason: '线上 11254 富内容不是合法 JSON，无法解析。', raw: '{bad-json', digest: 'x' },
          title: '商品标题 88',
        },
      },
    })
    mocks.http.get.mockResolvedValue({ data: detail })
    const wrapper = mountDialog()
    await flushPromises()
    const warning = wrapper.find('[data-test="overwrite-warning"]')
    expect(warning.exists()).toBe(true)
    expect(warning.text()).toContain('已有 11254 保护')
    expect(warning.text()).toContain('损坏')
    expect(warning.text()).toContain('不是合法 JSON')
    expect(warning.text()).toContain('overwriteExisting=true')
    expect(confirmButton(wrapper).attributes('disabled')).toBeDefined()
    await confirmButton(wrapper).trigger('click')
    expect(mocks.http.post).not.toHaveBeenCalled()

    await wrapper.find('[data-test="overwrite-ack"]').setValue(true)
    expect(confirmButton(wrapper).attributes('disabled')).toBeUndefined()
    await confirmButton(wrapper).trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledTimes(1)
    const body = mocks.http.post.mock.calls[0][1]
    expect(body.overwriteExisting).toBe(true)
    expect(body.version).toBe(2)
    expect(body.contentHash).toBe('a'.repeat(64))
  })

  it('线上已有有效 11254：明确警告默认保护，不勾选不能提交', async () => {
    const detail = makeDetail({
      requiresExplicitOverwrite: true,
      payload: {
        ...makeDetail().payload,
        requiresExplicitOverwrite: true,
        overwriteRequested: false,
        original: {
          richContent: { exists: true, valid: true, status: 'valid', reason: '线上已有有效富内容。', raw: '{"version":0.3}', digest: 'y' },
          title: '商品标题 88',
        },
      },
    })
    mocks.http.get.mockResolvedValue({ data: detail })
    const wrapper = mountDialog()
    await flushPromises()
    const warning = wrapper.find('[data-test="overwrite-warning"]').text()
    expect(warning).toContain('有效')
    expect(warning).toContain('默认保护不覆盖')
    expect(confirmButton(wrapper).attributes('disabled')).toBeDefined()
    expect(wrapper.find('[data-test="overwrite-ack"]').exists()).toBe(true)
  })

  it('加载失败显示错误并可重试', async () => {
    mocks.http.get.mockRejectedValueOnce(new Error('网络读取失败'))
    const wrapper = mountDialog()
    await flushPromises()
    expect(wrapper.text()).toContain('网络读取失败')
    expect(wrapper.find('[data-action="retry-load"]').exists()).toBe(true)
    await wrapper.find('[data-action="retry-load"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('商品标题 88')
    expect(mocks.http.get).toHaveBeenCalledTimes(2)
    expect(mocks.http.post).not.toHaveBeenCalled()
  })
})
