import { describe, expect, it, vi } from 'vitest'

import { actionTypesToFlags, recheckScores } from '../src/modules/online-products/api/contentOptimizer'
import { buildPlanExecutionPayload } from '../src/modules/online-products/utils/planExecution'

const httpMock = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }))
vi.mock('@/shared/api/http', () => ({ http: httpMock }))

describe('批量评分/计划/复评分块与逐件动作', () => {
  it('recheck 501 条自动分块为 500 + 1', async () => {
    httpMock.post.mockReset()
    httpMock.post.mockResolvedValue({ data: { items: [{ id: 1, before: 60, after: 70, delta: 10, byModule: {} }] } })
    const ids = Array.from({ length: 501 }, (_, index) => index + 1)
    const result = await recheckScores(ids)
    expect(httpMock.post).toHaveBeenCalledTimes(2)
    expect(httpMock.post.mock.calls[0][0]).toBe('/api/content-optimizer/recheck')
    expect(httpMock.post.mock.calls[0][1].ids).toHaveLength(500)
    expect(httpMock.post.mock.calls[1][1].ids).toEqual([501])
    expect(result.items).toHaveLength(2)
    expect(result.errors).toEqual([])
  })

  it('分块复评中某块失败：保留其余结果并给出可读错误', async () => {
    httpMock.post.mockReset()
    httpMock.post
      .mockResolvedValueOnce({ data: { items: [{ id: 1, before: 60, after: 70, delta: 10, byModule: {} }] } })
      .mockRejectedValueOnce(new Error('服务暂时不可用'))
    const ids = Array.from({ length: 501 }, (_, index) => index + 1)
    const result = await recheckScores(ids)
    expect(result.items).toHaveLength(1)
    expect(result.errors?.[0]).toContain('第 2/2 批')
    expect(result.errors?.[0]).toContain('服务暂时不可用')
  })

  it('计划执行载荷：A 视频 / B 属性 / C 仅同步，各商品动作不串项', () => {
    const payload = buildPlanExecutionPayload([
      { id: 11, actionType: 'add_video' },
      { id: 22, actionType: 'fill_attributes' },
      { id: 33, actionType: 'sync_rating' },
    ])
    expect(payload.flags).toEqual({})
    expect(payload.recheckIds).toEqual([11, 22, 33])
    expect(payload.batchIds).toEqual([11, 22])
    expect(payload.batchItems).toEqual([
      { id: 11, flags: actionTypesToFlags(['add_video']) },
      { id: 22, flags: actionTypesToFlags(['fill_attributes']) },
    ])
    expect(payload.batchItems[0].flags).toEqual({ generateVideo: true })
    expect(payload.batchItems[0].flags.optimizeAttributes).toBeUndefined()
    expect(payload.batchItems[1].flags).toEqual({ optimizeAttributes: true })
    expect(payload.batchItems[1].flags.generateVideo).toBeUndefined()
    expect(payload.batchItems.some((item) => item.id === 33)).toBe(false)
  })

  it('同一商品多个动作合并进该商品自己的 flags，不影响其它商品', () => {
    const payload = buildPlanExecutionPayload([
      { id: 1, actionType: 'add_video' },
      { id: 1, actionType: 'fill_attributes' },
      { id: 2, actionType: 'add_rich_content' },
      { id: 2, actionType: 'sync_rating' },
    ])
    expect(payload.batchItems).toEqual([
      { id: 1, flags: { generateVideo: true, optimizeAttributes: true } },
      { id: 2, flags: { optimizeRichContent: true } },
    ])
    expect(payload.recheckIds).toEqual([1, 2])
  })
})
