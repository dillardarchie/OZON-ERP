import { describe, expect, it } from 'vitest'

import { buildHttpError } from '../src/shared/api/http'
import { extractDraftStatus, extractRichDraftRef } from '../src/modules/online-products/utils/richDraft'

/**
 * 契约测试：对齐 backend/erp/modules/content_optimizer/router.py + service.py 的真实响应形状。
 * - HTTPException(status, "中文原因") => FastAPI `{ detail: "..." }`
 * - Pydantic 校验失败 => `{ detail: [{ loc, msg, type }] }`
 * - history_row / _progress_item 顶层字段：status / phase / draftId / draftVersion / draftStatus / contentHash
 */
describe('富内容草稿 API 错误与进度/历史字段契约', () => {
  it('409 字符串 detail（草稿过期/不可确认/需显式覆盖）映射为 message + status', () => {
    const error = buildHttpError({ detail: '草稿版本或内容摘要已过期，请刷新后重新确认。' }, 'Request failed', 409)
    expect(error.status).toBe(409)
    expect(error.message).toBe('草稿版本或内容摘要已过期，请刷新后重新确认。')
  })

  it('422 字符串 detail（草稿校验未通过）与 Pydantic 数组 detail 都能保留可读原因', () => {
    const appError = buildHttpError({ detail: '草稿校验未通过，不能确认提交。' }, 'Request failed', 422)
    expect(appError.status).toBe(422)
    expect(appError.message).toBe('草稿校验未通过，不能确认提交。')

    const pydantic = buildHttpError({
      detail: [{ loc: ['body', 'version'], msg: 'Field required', type: 'missing' }],
    }, 'Request failed', 422)
    expect(pydantic.status).toBe(422)
    expect(pydantic.message).toContain('Field required')
  })

  it('history_row 顶层 draftStatus/draftId 与 media.richContent 双路径均可读取', () => {
    const pendingRow = {
      id: 9, sku: 'SKU-1', status: 'pending_review', phase: 'pending_confirmation',
      draftId: 77, draftVersion: 2, draftStatus: 'pending_review', contentHash: 'a'.repeat(64),
      media: { richContent: { status: 'pending_review', draftId: 77, draftVersion: 2, contentHash: 'a'.repeat(64) } },
    }
    expect(extractRichDraftRef(pendingRow)).toMatchObject({ draftId: 77, pending: true })
    expect(extractDraftStatus(pendingRow)).toBe('pending_review')

    const submittedRow = {
      id: 9, sku: 'SKU-1', status: 'pending_submission', phase: 'pending_confirmation',
      draftId: 77, draftVersion: 2, draftStatus: 'pending_readback', contentHash: 'a'.repeat(64),
      media: { richContent: { status: 'submitted', draftId: 77 } },
    }
    expect(extractRichDraftRef(submittedRow)).toMatchObject({ draftId: 77, pending: false })
    expect(extractDraftStatus(submittedRow)).toBe('pending_readback')
  })

  it('旧格式只有 report_after JSON 时仍可识别 pending_review 与提交后状态', () => {
    const reportAfter = JSON.stringify({
      version: 1,
      draft: { id: 88, version: 1, status: 'pending_readback', contentHash: 'h'.repeat(64) },
      media: { richContent: { status: 'submitted', draftId: 88 } },
    })
    expect(extractDraftStatus({ status: 'pending_submission', report_after: reportAfter })).toBe('pending_readback')
    expect(extractDraftStatus({
      status: 'failed',
      report_after: JSON.stringify({ draft: { id: 88, status: 'pending_review' }, media: { richContent: { status: 'pending_review', draftId: 88 } } }),
    })).toBe('pending_review')
  })
})
