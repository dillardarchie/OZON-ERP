import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  buildBatchChunkPayload,
  buildScopeSnapshot,
  consumeSelectionHandoff,
  createOptimizeTask,
  extractSharedFlags,
  getTask,
  loadTaskRegistry,
  readSelectionHandoff,
  resetTaskRegistryForTests,
  SELECTION_HANDOFF_KEY,
  TASK_REGISTRY_KEY,
  validateResolvedIds,
  writeSelectionHandoff,
} from '../src/modules/online-products/composables/scoreTaskStore'

describe('handoff 唯一读写与 TTL', () => {
  beforeEach(() => {
    sessionStorage.clear()
  })

  it.each([1, 100, 101, 200])('handoff 写入/读取 %i 条完整不截断', (count) => {
    const ids = Array.from({ length: count }, (_, index) => index + 1)
    const now = 1_700_000_000_000
    const written = writeSelectionHandoff(ids, 'online-products', now)
    expect(written.ok).toBe(true)
    expect(written.payload?.createdAt).toBe(now)
    expect(written.payload?.expiresAt).toBe(now + 30 * 60 * 1000)
    const raw = JSON.parse(sessionStorage.getItem(SELECTION_HANDOFF_KEY) || '{}')
    expect(raw.createdAt).toBe(now)
    expect(raw.expiresAt).toBe(now + 30 * 60 * 1000)
    expect(raw.ids).toHaveLength(count)

    // 校验不消费：读取后仍存在
    const result = readSelectionHandoff(now + 1000)
    expect(result.status).toBe('ok')
    expect(result.ids).toEqual(ids)
    expect(sessionStorage.getItem(SELECTION_HANDOFF_KEY)).not.toBeNull()

    expect(consumeSelectionHandoff()).toBe(true)
    expect(readSelectionHandoff(now + 1000).status).toBe('empty')
  })

  it('超过 30 分钟返回 expired，不消费原数据', () => {
    const now = 1_700_000_000_000
    writeSelectionHandoff([1, 2, 3], 'online-products', now)
    const result = readSelectionHandoff(now + 30 * 60 * 1000 + 1)
    expect(result.status).toBe('expired')
    expect(result.error).toContain('30 分钟')
    expect(sessionStorage.getItem(SELECTION_HANDOFF_KEY)).not.toBeNull()
  })

  it('损坏 JSON / 空 ID 返回 corrupt', () => {
    sessionStorage.setItem(SELECTION_HANDOFF_KEY, '{bad-json')
    expect(readSelectionHandoff().status).toBe('corrupt')
    sessionStorage.setItem(SELECTION_HANDOFF_KEY, JSON.stringify({ ids: [], createdAt: Date.now(), expiresAt: Date.now() + 1000 }))
    expect(readSelectionHandoff().status).toBe('corrupt')
  })

  it('存储写入失败返回明确错误，读取异常返回 storage_error', () => {
    const setSpy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('QuotaExceededError')
    })
    const written = writeSelectionHandoff([1, 2, 3])
    expect(written.ok).toBe(false)
    expect(written.error).toMatch(/写入本地存储失败|存储/)
    setSpy.mockRestore()

    const getSpy = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('SecurityError')
    })
    const result = readSelectionHandoff()
    expect(result.status).toBe('storage_error')
    getSpy.mockRestore()
  })
})

describe('范围快照与逐件 flags 隔离', () => {
  it('范围快照包含 storeId 并汇总每店件数', () => {
    const snapshot = buildScopeSnapshot('list', [
      { id: 1, storeId: 's1', store: '店铺甲', sku: 'A', title: 'A', offerId: 'O-A' },
      { id: 2, storeId: 's2', store: '店铺乙', sku: 'B', title: 'B', offerId: 'O-B' },
      { id: 3, storeId: 's1', store: '店铺甲', sku: 'C', title: 'C', offerId: 'O-C' },
      { id: 1, storeId: 's1', store: '店铺甲', sku: 'A', title: 'A', offerId: 'O-A' },
    ])
    expect(snapshot.ids).toEqual([1, 2, 3])
    expect(snapshot.storeCounts).toEqual([
      { store: '店铺甲', count: 2 },
      { store: '店铺乙', count: 1 },
    ])
  })

  it('A 只视频、B 只属性：组级 flags 只保留共享策略，逐件 items 不串项', () => {
    const payload = buildBatchChunkPayload(
      {
        ids: [11, 22],
        flags: { skipOptimized: true, retouchTemplateId: 5, optimizeTitle: true },
        items: [
          { id: 11, flags: { generateVideo: true } },
          { id: 22, flags: { optimizeAttributes: true } },
        ],
      },
      [11, 22],
    )
    // 组级 flags 不包含任何动作键，也不泄漏 optimizeTitle
    expect(payload.flags).toEqual({ skipOptimized: true, retouchTemplateId: 5 })
    expect(extractSharedFlags({ optimizeTitle: true, generateVideo: true, skipOptimized: true })).toEqual({ skipOptimized: true })
    expect(payload.items).toHaveLength(2)
    expect(payload.items[0].flags.generateVideo).toBe(true)
    expect(payload.items[0].flags.optimizeAttributes).toBeUndefined()
    expect(payload.items[1].flags.optimizeAttributes).toBe(true)
    expect(payload.items[1].flags.generateVideo).toBeUndefined()
    // 共享策略显式下发到每件
    expect(payload.items[0].flags.skipOptimized).toBe(true)
    expect(payload.items[0].flags.retouchTemplateId).toBe(5)
  })

  it('旧 {ids, flags} 调用展开为逐件相同动作且组级不含动作', () => {
    const payload = buildBatchChunkPayload(
      { ids: [1, 2], flags: { optimizeTitle: true, completeImageSet: true, retouchTemplateId: 9 } },
      [1, 2],
    )
    expect(payload.flags).toEqual({ retouchTemplateId: 9 })
    expect(payload.items.every((item) => item.flags.optimizeTitle === true && item.flags.completeImageSet === true)).toBe(true)
  })

  it('resolvedIds 必须与冻结集合完全一致', () => {
    expect(validateResolvedIds([1, 2], [1, 2]).ok).toBe(true)
    const missing = validateResolvedIds([1, 2, 3], [1, 2])
    expect(missing.ok).toBe(false)
    expect(missing.missing).toEqual([3])
    const extra = validateResolvedIds([1], [1, 2])
    expect(extra.ok).toBe(false)
    expect(extra.extra).toEqual([2])
    expect(validateResolvedIds([1], undefined).ok).toBe(false)
  })

  it('任务注册表按 taskId 存储并可读取', () => {
    resetTaskRegistryForTests()
    const task = createOptimizeTask({
      source: 'list',
      ids: [1, 2],
      items: [{ id: 1 }, { id: 2 }],
      actions: [{ id: 1, flags: { generateVideo: true } }],
      flags: { skipOptimized: true },
    })
    expect(getTask(task.taskId)?.ids).toEqual([1, 2])
    expect(JSON.parse(sessionStorage.getItem(TASK_REGISTRY_KEY) || '{}').tasks[task.taskId]).toBeTruthy()
  })

  it('reload 读取注册表保留活跃任务原状态，不直接降级为 interrupted', () => {
    resetTaskRegistryForTests()
    sessionStorage.setItem(TASK_REGISTRY_KEY, JSON.stringify({
      version: 1,
      tasks: {
        active: { taskId: 'active', status: 'running', startedAt: 1000, ids: [1], total: 1, groups: [{ groupId: 'g1', ids: [1], total: 1 }] },
        broken: { taskId: 'broken', status: 'unknown', startedAt: 900, ids: [2], total: 1, groups: [] },
        legit: { taskId: 'legit', status: 'interrupted', startedAt: 800, ids: [3], total: 1, groups: [] },
      },
    }))
    loadTaskRegistry(true)
    expect(getTask('active')?.status).toBe('running')
    expect(getTask('broken')?.status).toBe('unknown')
    expect(getTask('legit')?.status).toBe('interrupted')
  })
})
