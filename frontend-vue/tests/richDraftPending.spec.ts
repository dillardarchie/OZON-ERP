import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, vShow, withDirectives } from 'vue'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn() },
  toast: vi.fn(),
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))

import BatchOptimizeDialog from '../src/modules/online-products/components/BatchOptimizeDialog.vue'
import MediaOptimizationDetails from '../src/modules/online-products/components/MediaOptimizationDetails.vue'
import { __resetScoreOptimizeRuntimeForTests } from '../src/modules/online-products/composables/useScoreOptimizeFlow'
import { resetTaskRegistryForTests, summarizeProgress } from '../src/modules/online-products/composables/scoreTaskStore'

function makeDraftDetail() {
  const validation = { valid: true, schema: 'Draft7', layout: 'chess', blockCount: 1, warnings: [] }
  const document = {
    version: 0.3,
    content: [{
      widgetName: 'raShowcase',
      type: 'chess',
      blocks: [{
        img: { src: 'https://cdn.example/1.jpg', srcMobile: 'https://cdn.example/1m.jpg' },
        reverse: false,
        title: { items: [{ type: 'text', content: 'Заголовок' }] },
        text: { items: [{ type: 'text', content: 'Русский текст' }] },
      }],
    }],
  }
  const blocks = [{ image_id: 'p1', url: 'https://cdn.example/1.jpg', title: 'Заголовок', text: 'Русский текст' }]
  const deliveredImages = [{ image_id: 'p1', index: 1, originalUrl: 'https://cdn.example/1.jpg', mime: 'image/jpeg', bytes: 100 }]
  const model = { provider: 'openrouter', model: 'qwen-vl', protocol: 'openai', actualImageCount: 1, usage: { total_tokens: 10 }, degradeReason: '' }
  return {
    id: 77, draftId: 77, version: 1, status: 'pending_review', contentHash: 'd'.repeat(64), canConfirm: true, confirmed: false,
    requiresExplicitOverwrite: false, validation, document,
    payload: {
      item: { id: 1, sku: 'SKU-1', ozonOfferId: 'OFF-1', ozonProductId: 'P-1' },
      document, blocks, deliveredImages, model, validation,
      original: { title: '商品一', richContent: { exists: false, status: 'missing' } },
    },
    preview: { blocks, deliveredImages, model, validation, omitted: [], document },
  }
}

const scopeItem = { id: 1, storeId: 's1', store: '店铺甲', sku: 'SKU-1', title: '商品一', offerId: 'OFF-1' }

describe('富内容草稿待确认状态与入口', () => {
  beforeEach(() => {
    sessionStorage.clear()
    resetTaskRegistryForTests()
    __resetScoreOptimizeRuntimeForTests()
    vi.clearAllMocks()
  })

  afterEach(() => {
    __resetScoreOptimizeRuntimeForTests()
  })

  it('MediaOptimizationDetails 显示「富内容草稿待确认」而非失败，并提供打开草稿按钮', async () => {
    const wrapper = mount(MediaOptimizationDetails, {
      props: {
        media: {
          draftId: 78,
          richContent: {
            status: 'pending_review',
            message: '富内容草稿已生成（待人工确认后提交），默认未写入线上 11254。',
          } as any,
        } as any,
      },
    })
    const text = wrapper.text()
    expect(text).toContain('富内容草稿待确认')
    expect(text).not.toContain('失败')
    expect(text).not.toContain('未完成')
    const button = wrapper.find('[data-action="open-draft"]')
    expect(button.exists()).toBe(true)
    await button.trigger('click')
    expect(wrapper.emitted('open-draft')).toEqual([[78]])
  })

  it('MediaOptimizationDetails 草稿待确认但缺 draftId 时提示刷新且不渲染按钮', () => {
    const wrapper = mount(MediaOptimizationDetails, {
      props: { media: { richContent: { status: 'pending_review' } } },
    })
    expect(wrapper.text()).toContain('富内容草稿待确认')
    expect(wrapper.find('[data-action="open-draft"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('draftId')
  })

  it('BatchOptimizeDialog 进度行 pending_review：不显示失败/不算 100%，按钮打开弹窗，确认后刷新进度为待平台确认', async () => {
    let progressCalls = 0
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/media/watermark/templates') return { data: { list: [{ id: 15, name: '水印模板A', isDefault: false }] } }
      if (url === '/api/ai/models/purposes') return { data: { text: { model: 'm' }, image: { model: 'i' } } }
      if (url === '/api/content-optimizer/drafts/77') return { data: makeDraftDetail() }
      if (url.startsWith('/api/content-optimizer/batch/progress/')) {
        progressCalls += 1
        if (progressCalls === 1) {
          return {
            data: {
              groupId: 'g1', status: 'finished_pending', total: 1, done: 0, running: 0, skipped: 0,
              failed: 1, partial: 0, cancelled: 0, pending_submission: 0, pending_review: 1,
              items: [{
                id: 1, sku: 'SKU-1', title: '商品一', offerId: 'OFF-1', status: 'failed', stage: 'finished',
                note: '富内容草稿已生成，待人工确认后提交 Ozon；未修改线上 11254。',
                media: { richContent: { status: 'pending_review', draftId: 77, draftVersion: 1, contentHash: 'd'.repeat(64), message: '富内容草稿已生成（待人工确认后提交），默认未写入线上 11254。' } },
              }],
            },
          }
        }
        return {
          data: {
            groupId: 'g1', status: 'finished_pending', total: 1, done: 0, running: 0, skipped: 0,
            failed: 0, partial: 0, cancelled: 0, pending_submission: 1, pending_review: 0,
            items: [{
              id: 1, sku: 'SKU-1', title: '商品一', offerId: 'OFF-1', status: 'pending_submission', stage: 'confirming',
              note: '富内容已提交，待 Ozon 回读。', taskId: 'task-777',
              media: { richContent: { status: 'submitted', draftId: 77, message: '富内容已提交，待 Ozon 回读。' } },
            }],
          },
        }
      }
      return { data: {} }
    })
    mocks.http.post.mockImplementation(async (url: string, payload: any) => {
      if (url === '/api/content-optimizer/preflight') return { data: { ready: true, checks: [], resolvedIds: [1] } }
      if (url === '/api/content-optimizer/batch') return { data: { groupId: 'g1', total: 1 } }
      if (url === '/api/content-optimizer/drafts/77/confirm') {
        return { data: { draftId: 77, version: 1, contentHash: 'd'.repeat(64), status: 'pending_readback', taskId: 'task-777', message: '等待回读' } }
      }
      return { data: {} }
    })

    const wrapper = mount(BatchOptimizeDialog, {
      props: { ids: [1], items: [scopeItem] },
      global: { stubs: { AttributeCompletionDetails: true, AttributeGroupRating: true, MediaOptimizationDetails: true } },
    })
    await flushPromises()
    const startBtn = wrapper.findAll('button').find((item) => item.text().includes('确认并提交 Ozon'))
    expect(startBtn).toBeTruthy()
    await startBtn!.trigger('click')
    await flushPromises()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('富内容草稿待确认')
    expect(text).not.toContain('失败')
    expect(wrapper.find('.result-table .badge').text()).toContain('富内容草稿待确认')
    expect(wrapper.find('.pct').text().startsWith('0%')).toBe(true)
    expect(wrapper.find('.pct').text()).toContain('不计入 100%')
    expect(text).toContain('富内容待确认')

    const download = wrapper.find('[data-action="open-draft"]')
    expect(download.exists()).toBe(true)
    await download.trigger('click')
    await flushPromises()
    expect(mocks.http.get).toHaveBeenCalledWith('/api/content-optimizer/drafts/77')
    expect(wrapper.find('.draft-dialog').exists()).toBe(true)
    expect(wrapper.find('.draft-dialog').text()).toContain('富内容草稿预览与确认')
    expect(wrapper.find('.draft-dialog').text()).toContain('商品一')
    expect(wrapper.find('.draft-dialog').text()).toContain('Русский текст')

    await wrapper.find('.draft-dialog [data-action="confirm"]').trigger('click')
    await flushPromises()
    await flushPromises()
    const confirmCalls = mocks.http.post.mock.calls.filter(([url]) => url === '/api/content-optimizer/drafts/77/confirm')
    expect(confirmCalls).toHaveLength(1)
    expect(confirmCalls[0][1]).toMatchObject({ version: 1, contentHash: 'd'.repeat(64), overwriteExisting: false })
    expect(wrapper.find('.draft-dialog').text()).toContain('已提交，待回读确认')
    expect(progressCalls).toBeGreaterThanOrEqual(2)
    expect(wrapper.find('.result-table .badge').text()).toContain('待平台确认')
  })

  it('summarizeProgress：后端即使把待确认草稿条目计入 failed，也不计失败并计入 pendingReview', () => {
    const summary = summarizeProgress([{
      groupId: 'g2', status: 'finished_pending', total: 1, done: 0, running: 0, skipped: 0, failed: 1,
      partial: 0, cancelled: 0, pending_submission: 0, pending_review: 1,
      items: [{
        id: 1, status: 'failed', draftId: 88, draftStatus: 'pending_review',
        media: { richContent: { status: 'pending_review', draftId: 88, draftVersion: 1, contentHash: 'f'.repeat(64) } },
      }],
    }])
    expect(summary.failed).toBe(0)
    expect(summary.pendingReview).toBe(1)
    expect(summary.done).toBe(0)
  })

  it('BatchOptimizeDialog 保持单根节点，父页 v-show=false 能真正隐藏弹窗', async () => {
    mocks.http.get.mockResolvedValue({ data: {} })
    const Host = defineComponent({
      render: () => withDirectives(
        h(BatchOptimizeDialog, { ids: [1], items: [scopeItem] }),
        [[vShow, false]],
      ),
    })
    const wrapper = mount(Host, {
      global: { stubs: { AttributeCompletionDetails: true, AttributeGroupRating: true, MediaOptimizationDetails: true } },
    })
    await flushPromises()
    const root = wrapper.find('.batch-optimize-root')
    expect(root.exists()).toBe(true)
    expect(root.attributes('style') || '').toContain('display: none')
    wrapper.unmount()
  })
})
