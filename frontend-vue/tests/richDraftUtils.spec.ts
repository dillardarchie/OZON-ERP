import { describe, expect, it } from 'vitest'

import { buildRichDraftView, extractRichDraftRef, isRichDraftPending } from '../src/modules/online-products/utils/richDraft'

describe('extractRichDraftRef 富内容待确认字段容错解析', () => {
  it('读取顶层 status=pending_review + draftId', () => {
    const ref = extractRichDraftRef({ status: 'pending_review', draftId: 12 })
    expect(ref).toMatchObject({ draftId: 12, pending: true, status: 'pending_review' })
  })

  it('读取 snake_case draft_id 与 media.richContent.status', () => {
    const ref = extractRichDraftRef({
      status: 'finished',
      draft_id: '13',
      media: { richContent: { status: 'pending_review', requiresExplicitOverwrite: true } },
    })
    expect(ref.draftId).toBe(13)
    expect(ref.pending).toBe(true)
    expect(ref.requiresExplicitOverwrite).toBe(true)
    expect(isRichDraftPending({ media: { richContent: { status: 'pending_review' } } })).toBe(true)
  })

  it('读取 media.richContent.draftId，即使外层 status 仍为旧后端 failed 也识别为待确认', () => {
    const row = {
      id: 1,
      status: 'failed',
      media: { richContent: { status: 'pending_review', draftId: 15, draftVersion: 2 } },
    }
    const ref = extractRichDraftRef(row)
    expect(ref).toMatchObject({ draftId: 15, pending: true })
    expect(isRichDraftPending(row)).toBe(true)
  })

  it('读取 report_after JSON 字符串中的 draft / media.richContent', () => {
    const row = {
      status: 'pending_review',
      report_after: JSON.stringify({
        version: 1,
        draft: { id: 14, version: 1, status: 'pending_review' },
        media: { richContent: { status: 'pending_review', draftId: 14 } },
      }),
    }
    const ref = extractRichDraftRef(row)
    expect(ref.draftId).toBe(14)
    expect(ref.pending).toBe(true)
  })

  it('读取 reportAfter/draft.id 与 result.draftId；无草稿返回 null/false', () => {
    expect(extractRichDraftRef({ reportAfter: { draft: { id: 16 } }, status: 'done' })).toMatchObject({
      draftId: 16,
      pending: false,
    })
    expect(extractRichDraftRef({ result: { draftId: 17, status: 'pending_review' } })).toMatchObject({
      draftId: 17,
      pending: true,
    })
    expect(extractRichDraftRef({ status: 'done' })).toMatchObject({ draftId: null, pending: false })
    expect(extractRichDraftRef(null)).toMatchObject({ draftId: null, pending: false })
  })
})

describe('buildRichDraftView 归一化', () => {
  const baseDetail: any = {
    id: 5,
    draftId: 5,
    version: 1,
    status: 'pending_review',
    contentHash: 'h'.repeat(64),
    canConfirm: true,
    validation: { valid: true, layout: 'chess', blockCount: 1, warnings: ['warn'] },
    document: { version: 0.3, content: [{ widgetName: 'raShowcase', type: 'chess', blocks: [] }] },
    payload: {
      item: { id: 9, sku: 'S', ozonOfferId: 'O', ozonProductId: 'P' },
      original: { title: '商品', richContent: { exists: false, status: 'missing' } },
    },
    preview: {
      blocks: [{ image_id: 'p1', url: 'https://cdn/p1.jpg', title: 'T', text: 'Text' }],
      deliveredImages: [{ image_id: 'p1', index: 1, originalUrl: 'https://cdn/p1.jpg', mime: 'image/jpeg', bytes: 5 }],
      model: { provider: 'Prov', model: 'Model', actualImageCount: 1, usage: { total_tokens: 10 }, degradeReason: 'text_fallback' },
    },
  }

  it('输出商品信息/布局/校验/送模图/模型与降级信息', () => {
    const view = buildRichDraftView(baseDetail)
    expect(view.productTitle).toBe('商品')
    expect(view.item).toMatchObject({ id: '9', sku: 'S', offerId: 'O', productId: 'P' })
    expect(view.validation.layout).toBe('chess')
    expect(view.validation.warnings).toEqual(['warn'])
    expect(view.blocks).toHaveLength(1)
    expect(view.blocks[0]).toMatchObject({ title: 'T', text: 'Text', imageId: 'p1' })
    expect(view.deliveredImages[0].imageId).toBe('p1')
    expect(view.model).toMatchObject({ provider: 'Prov', model: 'Model', actualImageCount: 1, degraded: true })
    expect(view.model.usageText).toContain('total_tokens 10')
    expect(view.needsOverwrite).toBe(false)
  })
})
