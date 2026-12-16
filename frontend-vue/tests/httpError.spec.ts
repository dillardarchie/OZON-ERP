import { describe, expect, it } from 'vitest'

import { buildHttpError, extractMessage } from '../src/shared/api/http'

describe('HTTP 错误契约：结构化 FastAPI detail 透传', () => {
  it('字符串 detail 取 message 且保留 status', () => {
    const error = buildHttpError({ detail: '商品不存在' }, 'fallback', 404)
    expect(error.message).toBe('商品不存在')
    expect(error.status).toBe(404)
    expect(error.detail).toBeUndefined()
  })

  it('/batch 409 对象 detail：checks/missingIds/groupId 挂到 Error 上供入口展示', () => {
    const detail = {
      message: '部分所选商品已不存在，请刷新列表后重试。',
      missingIds: [2],
      missingSkus: ['SKU-2'],
      checks: [{ key: 'all_products_found', label: '商品选择有效', ok: false, required: true }],
    }
    const error = buildHttpError({ detail }, 'fallback', 409)
    expect(error.message).toBe(detail.message)
    expect(error.status).toBe(409)
    expect(error.detail).toBe(detail)
    expect(error.missingIds).toEqual([2])
    expect(error.missingSkus).toEqual(['SKU-2'])
    expect(error.checks).toEqual(detail.checks)
  })

  it('503 对象 detail：保留 groupId/groupIds 以便保留已建组跟踪', () => {
    const error = buildHttpError({
      detail: { message: '任务组已创建但后台执行启动失败', groupId: 'g-1', groupIds: ['g-1'] },
    }, 'fallback', 503)
    expect(error.groupId).toBe('g-1')
    expect(error.groupIds).toEqual(['g-1'])
    expect(error.message).toContain('后台执行启动失败')
  })

  it('extractMessage 兼容旧 Flask msg 与对象 detail 序列化兜底', () => {
    expect(extractMessage({ msg: '旧版错误' }, 'fallback')).toBe('旧版错误')
    expect(extractMessage({ detail: { code: 'bad', retryable: false } }, 'fallback')).toBe('{"code":"bad","retryable":false}')
    expect(extractMessage(undefined, 'fallback')).toBe('fallback')
  })
})
