import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const apiMocks = vi.hoisted(() => ({
  preflightBatch: vi.fn(),
  startBatch: vi.fn(),
  fetchBatchProgress: vi.fn(),
  cancelBatch: vi.fn(),
}))

vi.mock('@/modules/online-products/api/contentOptimizer', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/modules/online-products/api/contentOptimizer')>()
  return {
    ...actual,
    ...apiMocks,
  }
})

vi.mock('@/shared/toast', () => ({ toast: vi.fn() }))

import {
  __resetScoreOptimizeRuntimeForTests,
  useScoreOptimizeFlow,
} from '../src/modules/online-products/composables/useScoreOptimizeFlow'
import {
  createOptimizeTask,
  getTask,
  resetTaskRegistryForTests,
  TASK_REGISTRY_KEY,
  updateTask,
} from '../src/modules/online-products/composables/scoreTaskStore'
import type { BatchProgress } from '../src/modules/online-products/types'
import { deferred } from './helpers'

function mockPreflightOk() {
  apiMocks.preflightBatch.mockImplementation(async (payload: { ids?: number[]; items?: Array<{ id: number }> }) => {
    const ids = payload.items?.length ? payload.items.map((item) => item.id) : payload.ids ?? []
    return { ready: true, checks: [], resolvedIds: ids }
  })
}

function progress(overrides: Partial<BatchProgress> & { groupId: string }): BatchProgress {
  return {
    status: 'running',
    total: 2,
    done: 0,
    running: 1,
    skipped: 0,
    failed: 0,
    partial: 0,
    cancelled: 0,
    pending_submission: 0,
    items: [],
    ...overrides,
  }
}

describe('useScoreOptimizeFlow 任务生命周期', () => {
  beforeEach(() => {
    sessionStorage.clear()
    resetTaskRegistryForTests()
    __resetScoreOptimizeRuntimeForTests()
    vi.clearAllMocks()
    mockPreflightOk()
  })

  afterEach(() => {
    __resetScoreOptimizeRuntimeForTests()
  })

  it('预检 resolvedIds 与冻结快照不一致时阻止提交并展示差异', async () => {
    apiMocks.preflightBatch.mockResolvedValue({ ready: true, checks: [], resolvedIds: [1] })
    const flow = useScoreOptimizeFlow()
    await expect(flow.start({ ids: [1, 2], flags: { optimizeAttributes: true } })).rejects.toMatchObject({
      missingIds: [2],
    })
    expect(apiMocks.startBatch).not.toHaveBeenCalled()
    expect(getTask(flow.taskId.value)).toBeNull()
  })

  it('防双击：提交进行中再次调用 start 不重复发请求', async () => {
    const gate = deferred<{ ready: boolean; checks: never[]; resolvedIds: number[] }>()
    apiMocks.preflightBatch.mockReturnValueOnce(gate.promise)
    apiMocks.startBatch.mockResolvedValue({ groupId: 'g1', total: 1 })
    apiMocks.fetchBatchProgress.mockResolvedValue(progress({ groupId: 'g1', status: 'finished', total: 1, done: 1, running: 0 }))
    const flow = useScoreOptimizeFlow()
    const first = flow.start({ ids: [1], flags: { optimizeAttributes: true } })
    const second = await flow.start({ ids: [1], flags: { optimizeAttributes: true } })
    expect(second).toBeNull()
    expect(apiMocks.preflightBatch).toHaveBeenCalledTimes(1)
    gate.resolve({ ready: true, checks: [], resolvedIds: [1] })
    const result = await first
    expect(result?.groupIds).toEqual(['g1'])
    expect(apiMocks.startBatch).toHaveBeenCalledTimes(1)
  })

  it('首轮轮询失败不触发完成、不清任务，按退避重试', async () => {
    apiMocks.startBatch.mockResolvedValue({ groupId: 'g1', total: 2 })
    apiMocks.fetchBatchProgress.mockRejectedValue(new Error('network error'))
    const onFinish = vi.fn()
    const flow = useScoreOptimizeFlow()
    const result = await flow.start(
      { ids: [1, 2], flags: { optimizeAttributes: true }, items: [{ id: 1, flags: { optimizeAttributes: true } }, { id: 2, flags: { optimizeAttributes: true } }] },
      { onFinish },
    )
    expect(result?.groupIds).toEqual(['g1'])
    expect(onFinish).not.toHaveBeenCalled()
    const task = getTask(result?.taskId)
    expect(task).not.toBeNull()
    expect(task?.status).toBe('running')
    expect(task?.terminalSummary).toBeUndefined()
    expect(flow.isRunning.value).toBe(true)
    expect(flow.pollError.value).toContain('进度读取失败')
    expect(flow.percent.value).toBe(0)
  })

  it('finished_pending 显示待平台确认，不计 100%，不清任务', async () => {
    apiMocks.startBatch.mockResolvedValue({ groupId: 'g-pending', total: 2 })
    apiMocks.fetchBatchProgress.mockResolvedValue(progress({
      groupId: 'g-pending',
      status: 'finished_pending',
      total: 2,
      done: 1,
      running: 0,
      pending_submission: 1,
      items: [
        { id: 1, status: 'done' },
        { id: 2, status: 'pending_submission' },
      ],
    }))
    const onFinish = vi.fn()
    const flow = useScoreOptimizeFlow()
    const result = await flow.start(
      { ids: [1, 2], flags: { optimizeAttributes: true } },
      { onFinish },
    )
    expect(onFinish).toHaveBeenCalledTimes(1)
    expect(flow.percent.value).toBeLessThan(100)
    const task = getTask(result?.taskId)
    expect(task).not.toBeNull()
    expect(task?.status).toBe('pending_confirmation')
    expect(task?.terminalSummary?.pendingSubmission).toBe(1)
    expect(flow.isRunning.value).toBe(false)
    // 任务仍在注册表中（未清理）
    expect(Object.keys(JSON.parse(sessionStorage.getItem(TASK_REGISTRY_KEY) || '{}').tasks || {})).toContain(result?.taskId)
  })

  it('终态恢复先展示摘要并通知宿主刷新，不先清任务；清理需显式删除', async () => {
    apiMocks.startBatch.mockResolvedValue({ groupId: 'g-done', total: 1 })
    apiMocks.fetchBatchProgress.mockResolvedValue(progress({
      groupId: 'g-done',
      status: 'finished',
      total: 1,
      done: 1,
      running: 0,
      items: [{ id: 1, status: 'done', historyId: 88 }],
    }))
    const flow = useScoreOptimizeFlow()
    const result = await flow.start({ ids: [1], flags: { optimizeAttributes: true } })
    expect(result?.taskId).toBeTruthy()
    flow.reset()
    // 新实例模拟重新挂载/重新打开任务查看
    const onFinish = vi.fn()
    const flow2 = useScoreOptimizeFlow()
    const progresses = await flow2.resume(result!.taskId, { onFinish })
    expect(progresses).toHaveLength(1)
    expect(onFinish).toHaveBeenCalledTimes(1)
    expect(flow2.task.value?.terminalSummary?.done).toBe(1)
    expect(getTask(result!.taskId)).not.toBeNull()
    flow2.reset()
    expect(getTask(result!.taskId)).not.toBeNull()
    flow2.deleteTask(result!.taskId)
    expect(getTask(result!.taskId)).toBeNull()
  })

  it('201 件第二组建组失败：保留已建首组、可继续轮询、不丢组', async () => {
    const ids = Array.from({ length: 201 }, (_, index) => index + 1)
    apiMocks.startBatch
      .mockResolvedValueOnce({ groupId: 'g-first', total: 200 })
      .mockRejectedValueOnce(new Error('HTTP 409 前置条件未就绪'))
    apiMocks.fetchBatchProgress.mockResolvedValue(progress({
      groupId: 'g-first', status: 'running', total: 200, running: 1,
    }))
    const flow = useScoreOptimizeFlow()
    const result = await flow.start({ ids, flags: { optimizeAttributes: true } })
    expect(result?.groupIds).toEqual(['g-first'])
    expect(result?.partialError).toContain('第 2/2 组')
    expect(apiMocks.startBatch).toHaveBeenCalledTimes(2)
    const task = getTask(result?.taskId)
    expect(task?.groups).toHaveLength(1)
    expect(task?.groups[0].groupId).toBe('g-first')
    expect(task?.incomplete).toBe(true)
    // 已建组立即持久化
    const saved = JSON.parse(sessionStorage.getItem(TASK_REGISTRY_KEY) || '{}')
    expect(saved.tasks[result!.taskId].groups[0].groupId).toBe('g-first')
    expect(flow.isRunning.value).toBe(true)
  })

  it('POST /batch 超时 = 结果未知，禁止自动重试，保留任务待核对', async () => {
    apiMocks.startBatch.mockRejectedValue(new Error('timeout of 30000ms exceeded'))
    const flow = useScoreOptimizeFlow()
    const result = await flow.start({ ids: [1, 2], flags: { optimizeAttributes: true } })
    expect(result?.unknown).toBe(true)
    expect(result?.partialError).toContain('结果未知')
    expect(apiMocks.startBatch).toHaveBeenCalledTimes(1)
    const task = getTask(result?.taskId)
    expect(task?.status).toBe('unknown')
    expect(task?.unknown).toBe(true)
    expect(task?.groups).toEqual([])
  })

  it('首组成功、第二组超时：保留首组并标记未知，不重试', async () => {
    const ids = Array.from({ length: 201 }, (_, index) => index + 1)
    apiMocks.startBatch
      .mockResolvedValueOnce({ groupId: 'g-ok', total: 200 })
      .mockRejectedValueOnce(new Error('Network Error'))
    apiMocks.fetchBatchProgress.mockResolvedValue(progress({
      groupId: 'g-ok', status: 'running', total: 200, running: 1,
    }))
    const flow = useScoreOptimizeFlow()
    const result = await flow.start({ ids, flags: { optimizeAttributes: true } })
    expect(result?.groupIds).toEqual(['g-ok'])
    expect(result?.unknown).toBe(true)
    expect(apiMocks.startBatch).toHaveBeenCalledTimes(2)
    const task = getTask(result?.taskId)
    expect(task?.groups).toHaveLength(1)
    expect(task?.unknown).toBe(true)
    expect(task?.incomplete).toBe(true)
  })

  it('手动预置终态任务后可被 resume 读取且保留', async () => {
    resetTaskRegistryForTests()
    const task = createOptimizeTask({
      source: 'list', ids: [5], items: [{ id: 5 }], actions: [{ id: 5, flags: { optimizeAttributes: true } }],
      flags: { optimizeAttributes: true }, plannedIds: [5],
    })
    // 直接写入一组已建组（模拟进程内已创建）
    updateTask(task.taskId, {
      status: 'running',
      groups: [{ groupId: 'g5', ids: [5], total: 1 }],
      total: 1,
    })
    apiMocks.fetchBatchProgress.mockResolvedValue(progress({
      groupId: 'g5', status: 'finished', total: 1, done: 1, running: 0,
      items: [{ id: 5, status: 'done' }],
    }))
    const flow = useScoreOptimizeFlow()
    await flow.resume(task.taskId)
    expect(flow.task.value?.terminalSummary?.done).toBe(1)
    expect(getTask(task.taskId)).not.toBeNull()
  })

  it('reload 后 resume：后端 group 仍非终态时继续 schedulePoll 并保持 running', async () => {
    vi.useFakeTimers()
    try {
      apiMocks.fetchBatchProgress.mockResolvedValue(progress({
        groupId: 'g-reload', status: 'running', total: 1, done: 0, running: 1, items: [],
      }))
      const task = createOptimizeTask({
        source: 'list', ids: [1], items: [{ id: 1 }], actions: [{ id: 1, flags: { optimizeAttributes: true } }],
        flags: { optimizeAttributes: true }, plannedIds: [1],
      })
      updateTask(task.taskId, {
        status: 'running', total: 1, groups: [{ groupId: 'g-reload', ids: [1], total: 1 }],
      })
      const flow = useScoreOptimizeFlow()
      await flow.resume(task.taskId)
      expect(apiMocks.fetchBatchProgress).toHaveBeenCalledWith('g-reload')
      expect(getTask(task.taskId)?.status).toBe('running')
      expect(getTask(task.taskId)?.terminalSummary).toBeUndefined()
      expect(flow.isRunning.value).toBe(true)
      await vi.advanceTimersByTimeAsync(1500)
      expect(apiMocks.fetchBatchProgress.mock.calls.length).toBeGreaterThanOrEqual(2)
    } finally {
      vi.useRealTimers()
    }
  })
})
