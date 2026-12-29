import { nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  toast: vi.fn(),
}))

vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))

import App from '../src/App.vue'
import TaskMonitor from '../src/app/shell/TaskMonitor.vue'
import { refreshTaskMonitor, subscribeTaskMonitorRefresh } from '../src/app/shell/taskSources'

type AnyFn = (...args: any[]) => any

const PATROL_URL = '/api/patrol/monitor/tasks'
const CATALOG_URL = '/api/catalog/enrichment/jobs'

interface MockState {
  patrol: any
  catalog: any
  failPatrol: boolean
  failCatalog: boolean
}

let state: MockState
let wrappers: VueWrapper[] = []
let clipboardWrite: ReturnType<typeof vi.fn>

async function flushMicro(times = 20) {
  for (let i = 0; i < times; i++) {
    await Promise.resolve()
    await nextTick()
  }
}

function emptyPatrol() {
  return { rows: [], total: 0, counts: { all: 0, running: 0, done: 0, failed: 0 } }
}

function emptyCatalog() {
  return {
    list: [],
    total: 0,
    counts: {
      total: 0, active: 0, pending: 0, running: 0,
      completed: 0, interrupted: 0, failed: 0, completedToday: 0,
    },
  }
}

function patrolTask(overrides: Record<string, any> = {}) {
  return {
    id: 1,
    taskId: 'T1',
    taskType: 'SYNC',
    shopName: '店铺甲',
    status: 0,
    totalCount: 10,
    completedCount: 4,
    createTime: '2026-12-25 10:00:00',
    updateTime: null,
    errorMsg: null,
    outputs: [],
    ...overrides,
  }
}

function patrolResponse(rows: any[], counts?: Record<string, number>) {
  const defaultCounts = {
    all: rows.length,
    running: rows.filter((r) => Number(r.status) === 0).length,
    done: rows.filter((r) => Number(r.status) === 1).length,
    failed: rows.filter((r) => Number(r.status) === 3).length,
  }
  return { rows, total: rows.length, counts: counts ?? defaultCounts }
}

function enrichJob(overrides: Record<string, any> = {}) {
  return {
    id: 'enr_1',
    jobId: 'enr_1',
    source: 'catalog_enrichment',
    status: 'running',
    mode: 'manual',
    createdAt: '2026-12-25T10:00:00',
    updatedAt: '2026-12-25T10:00:10',
    startedAt: '2026-12-25T10:00:01',
    finishedAt: null,
    summary: {
      total: 2, pending: 1, running: 1, success: 0, failed: 0, skipped: 0, interrupted: 0,
    },
    progress: { done: 0, total: 2, percent: 0 },
    expectedGain: 0,
    note: '',
    productIds: ['p1', 'p2'],
    items: [
      { productId: 'p1', status: 'running', title: '商品一' },
      { productId: 'p2', status: 'pending', title: '商品二' },
    ],
    canRetry: false,
    canRetrySkipped: false,
    ...overrides,
  }
}

function catalogResponse(jobs: any[], counts?: Record<string, number>) {
  const defaultCounts = {
    total: jobs.length,
    active: jobs.filter((j) => j.status === 'pending' || j.status === 'running').length,
    pending: jobs.filter((j) => j.status === 'pending').length,
    running: jobs.filter((j) => j.status === 'running').length,
    completed: jobs.filter((j) => j.status === 'completed').length,
    interrupted: jobs.filter((j) => j.status === 'interrupted').length,
    failed: jobs.filter(
      (j) => j.status === 'failed' || (j.status === 'completed' && Number(j.summary?.failed || 0) > 0),
    ).length,
    completedToday: 0,
  }
  return { list: jobs, total: jobs.length, counts: counts ?? defaultCounts }
}

function defaultGet(url: string) {
  if (url === PATROL_URL) {
    if (state.failPatrol) return Promise.reject(new Error('patrol down'))
    return Promise.resolve({ data: state.patrol })
  }
  if (url === CATALOG_URL) {
    if (state.failCatalog) return Promise.reject(new Error('catalog down'))
    return Promise.resolve({ data: state.catalog })
  }
  return Promise.reject(new Error(`unexpected GET ${url}`))
}

function getCalls(url: string) {
  return mocks.http.get.mock.calls.filter((call) => call[0] === url)
}

function lastGetParams(url: string) {
  const calls = getCalls(url)
  return calls.length ? calls[calls.length - 1][1]?.params : undefined
}

function lastToast() {
  const calls = mocks.toast.mock.calls
  return calls[calls.length - 1]
}

async function mountMonitor(options: { router?: ReturnType<typeof createTestRouter> } = {}) {
  const router = options.router ?? createTestRouter()
  if (!options.router) {
    await router.push('/patrol')
    await router.isReady()
  }
  const wrapper = mount(TaskMonitor, {
    attachTo: document.body,
    global: { plugins: [router] },
  })
  wrappers.push(wrapper)
  await flushMicro()
  return { wrapper, router }
}

function createTestRouter() {
  const PageStub = { template: '<div class="page-stub" />' }
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', redirect: '/home' },
      { path: '/home', component: PageStub },
      { path: '/collect', component: PageStub },
      { path: '/patrol', component: PageStub },
    ],
  })
}

function findTask(wrapper: VueWrapper, text: string) {
  const found = wrapper.findAll('.pt-monitor-task').find((task) => task.text().includes(text))
  if (!found) throw new Error(`task not found: ${text}`)
  return found
}

beforeEach(() => {
  vi.clearAllMocks()
  state = {
    patrol: emptyPatrol(),
    catalog: emptyCatalog(),
    failPatrol: false,
    failCatalog: false,
  }
  clipboardWrite = vi.fn().mockResolvedValue(undefined)
  Object.defineProperty(navigator, 'clipboard', {
    value: { writeText: clipboardWrite },
    configurable: true,
  })
  mocks.http.get.mockImplementation(defaultGet)
  mocks.http.post.mockResolvedValue({ data: {} })
  mocks.http.delete.mockResolvedValue({ data: { ok: true } })
})

afterEach(() => {
  for (const wrapper of wrappers.splice(0)) {
    try {
      wrapper.unmount()
    } catch {
      /* ignore */
    }
  }
  document.body.innerHTML = ''
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' })
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('全局任务监控 · 全站统一悬浮框', () => {
  it('App.vue 在首页 / 采集箱 / 跟卖监控路由均只挂载一个任务监控悬浮框', async () => {
    const router = createTestRouter()
    await router.push('/home')
    await router.isReady()
    const wrapper = mount(App, {
      attachTo: document.body,
      global: {
        plugins: [router],
        stubs: { 'el-config-provider': { template: '<div><slot /></div>' } },
      },
    })
    wrappers.push(wrapper)
    await flushPromises()
    await flushMicro()

    for (const path of ['/home', '/collect', '/patrol']) {
      await router.push(path)
      await flushPromises()
      await flushMicro()
      expect(wrapper.findAll('.pt-monitor').length).toBe(1)
      expect(wrapper.find('.pt-monitor__title').text()).toBe('任务监控')
    }
    expect(getCalls(PATROL_URL).length).toBeGreaterThan(0)
    expect(getCalls(CATALOG_URL).length).toBeGreaterThan(0)
  })

  it('跟卖监控任务回归：收起角标/展开统计/任务卡/文件链接/失败原因/筛选/复制/删除/空态', async () => {
    state.patrol = patrolResponse([
      patrolTask(),
      patrolTask({
        id: 2,
        taskId: 'T2',
        taskType: 'EXPORT_COSELLING',
        shopName: '店铺乙',
        status: 1,
        totalCount: 2,
        completedCount: 2,
        createTime: '2026-12-25 09:00:00',
        updateTime: '2026-12-25 09:00:05',
        outputs: [{ name: '导出.csv', url: 'https://x.example/1.csv', size: 2048 }],
      }),
      patrolTask({
        id: 3,
        taskId: 'T3',
        taskType: 'SYNC',
        shopName: '店铺甲',
        status: 3,
        errorMsg: '超时',
        createTime: '2026-12-25 08:00:00',
      }),
    ])
    const { wrapper } = await mountMonitor()
    const monitor = wrapper.find('.pt-monitor')
    expect(monitor.classes()).toContain('is-collapsed')
    expect(monitor.find('.pt-monitor__title').text()).toBe('任务监控')
    expect(monitor.find('.pt-monitor__badge').text()).toBe('1')

    await monitor.find('.pt-monitor__bar').trigger('click')
    await flushMicro()
    expect(monitor.classes()).toContain('is-expanded')
    expect(monitor.text()).toContain('任务数据仅保留6小时，到期自动清空且无法恢复')
    expect(monitor.text()).toContain('采集箱 AI 任务持久化保存：最长保留2小时，最多50个任务，单任务最多200个商品')
    expect(lastGetParams(PATROL_URL)).toEqual({
      pageNum: 1,
      pageSize: 100,
      taskTypes: 'EXPORT_COSELLING,SYNC',
    })
    expect(lastGetParams(CATALOG_URL)).toEqual({ limit: 50 })

    const stats = monitor.findAll('.pt-monitor-stat')
    expect(stats.map((s) => s.text().replace(/\s+/g, ''))).toEqual([
      '全部任务3',
      '执行中1',
      '执行完成1',
      '失败1',
    ])
    const tasks = monitor.findAll('.pt-monitor-task')
    expect(tasks.length).toBe(3)
    expect(tasks[0].text()).toContain('商品同步')
    expect(tasks[0].text()).toContain('店铺甲')
    expect(tasks[0].text()).toContain('执行中')
    expect(tasks[0].text()).toContain('10:00:00')
    expect(tasks[0].text()).toContain('40%')
    expect(tasks[0].text()).toContain('进度：4 / 10')
    expect(tasks[0].text()).toContain('#T1')
    expect(tasks[1].text()).toContain('导出被跟数据')
    expect(tasks[1].text()).toContain('成功')
    expect(tasks[1].text()).toContain('耗时 5秒')
    expect(tasks[1].find('.pt-monitor-output').text()).toContain('导出.csv')
    expect(tasks[1].find('.pt-monitor-output').text()).toContain('2.0 KB')
    expect(tasks[1].find('.pt-monitor-output').attributes('href')).toBe('https://x.example/1.csv')
    expect(tasks[2].text()).toContain('失败')
    expect(tasks[2].text()).toContain('失败原因：超时')
    expect(monitor.findAll('.pt-monitor-task__delete').length).toBe(3)

    // 统计卡筛选
    await stats[2].trigger('click')
    await flushMicro()
    expect(monitor.findAll('.pt-monitor-task').length).toBe(1)
    expect(monitor.findAll('.pt-monitor-task')[0].text()).toContain('导出被跟数据')
    expect(stats[2].classes()).toContain('is-active')
    await stats[0].trigger('click')
    await flushMicro()
    expect(monitor.findAll('.pt-monitor-task').length).toBe(3)

    // 复制任务ID
    await findTask(wrapper, '#T1').find('.pt-monitor-task__id').trigger('click')
    await flushMicro()
    expect(clipboardWrite).toHaveBeenCalledWith('T1')
    expect(lastToast()).toEqual(['任务ID已复制', 'success'])

    // 删除确认
    await findTask(wrapper, '#T1').find('.pt-monitor-task__delete').trigger('click')
    const confirm = wrapper.find('.pt-confirm')
    expect(confirm.exists()).toBe(true)
    expect(confirm.text()).toContain('删除后将永久移除该任务记录，确认删除吗?')
    expect(confirm.text()).toContain('删除任务')
    const patrolCallsBefore = getCalls(PATROL_URL).length
    await confirm.findAll('button').find((btn) => btn.text().includes('删除任务'))!.trigger('click')
    await flushMicro()
    expect(mocks.http.delete).toHaveBeenCalledWith('/api/patrol/monitor/tasks/1')
    expect(lastToast()).toEqual(['任务已删除', 'success'])
    expect(getCalls(PATROL_URL).length).toBeGreaterThan(patrolCallsBefore)
  })

  it('空列表与刷新按钮：展开显示暂无任务，刷新重新拉取两类来源', async () => {
    const { wrapper } = await mountMonitor()
    await wrapper.find('.pt-monitor__bar').trigger('click')
    await flushMicro()
    expect(wrapper.find('.pt-monitor__empty').text()).toBe('暂无任务')
    expect(wrapper.findAll('.pt-monitor-stat').map((s) => s.text().replace(/\s+/g, ''))).toEqual([
      '全部任务0', '执行中0', '执行完成0', '失败0',
    ])
    const patrolBefore = getCalls(PATROL_URL).length
    const catalogBefore = getCalls(CATALOG_URL).length
    await wrapper.find('.pt-monitor__icon-btn[aria-label="刷新任务监控"]').trigger('click')
    await flushMicro()
    expect(getCalls(PATROL_URL).length).toBe(patrolBefore + 1)
    expect(getCalls(CATALOG_URL).length).toBe(catalogBefore + 1)
  })

  it('统一分页：按时间倒序合并两类来源，每页 5 条', async () => {
    const rows = Array.from({ length: 6 }, (_, index) =>
      patrolTask({
        id: index + 1,
        taskId: `T${index + 1}`,
        status: index === 0 ? 0 : 1,
        createTime: `2026-12-25 0${9 - index}:00:00`,
        updateTime: `2026-12-25 0${9 - index}:00:01`,
      }),
    )
    state.patrol = patrolResponse(rows)
    const { wrapper } = await mountMonitor()
    await wrapper.find('.pt-monitor__bar').trigger('click')
    await flushMicro()
    expect(wrapper.find('.pt-monitor__page-info').text()).toBe('1 / 2')
    expect(wrapper.findAll('.pt-monitor-task').length).toBe(5)
    const next = wrapper.findAll('.pt-monitor__page-btn').find((b) => b.text() === '下一页')!
    await next.trigger('click')
    await flushMicro()
    expect(wrapper.find('.pt-monitor__page-info').text()).toBe('2 / 2')
    expect(wrapper.findAll('.pt-monitor-task').length).toBe(1)
    expect(wrapper.find('.pt-monitor-task').text()).toContain('商品同步')
    const prev = wrapper.findAll('.pt-monitor__page-btn').find((b) => b.text() === '上一页')!
    await prev.trigger('click')
    await flushMicro()
    expect(wrapper.find('.pt-monitor__page-info').text()).toBe('1 / 2')
  })

  it('采集箱 AI 任务卡：来源/模式/状态/进度/增益，逐商品展开，重试参数与前往采集箱，不显示删除', async () => {
    state.catalog = catalogResponse([
      enrichJob({
        id: 'enr_run',
        status: 'running',
        mode: 'manual',
        createdAt: '2026-12-25T10:00:00',
        progress: { done: 1, total: 2, percent: 50 },
        summary: { total: 2, pending: 0, running: 1, success: 1, failed: 0, skipped: 0, interrupted: 0 },
        expectedGain: 7.5,
        items: [
          { productId: 'p1', status: 'success', title: '商品一', scoreBefore: 30, scoreAfterEstimate: 37.5, estimatedGain: 7.5 },
          { productId: 'p2', status: 'running', title: '商品二' },
        ],
      }),
      enrichJob({
        id: 'enr_partial',
        status: 'completed',
        mode: 'score_optimize',
        createdAt: '2026-12-25T09:00:00',
        finishedAt: '2026-12-25T09:00:20',
        progress: { done: 2, total: 2, percent: 100 },
        summary: { total: 2, pending: 0, running: 0, success: 1, failed: 1, skipped: 0, interrupted: 0 },
        canRetry: true,
        canRetrySkipped: false,
        items: [
          {
            productId: 'p3', status: 'success', title: '商品三',
            scoreBefore: 30, scoreAfterEstimate: 37, estimatedGain: 7,
          },
          {
            productId: 'p4', status: 'failed', title: '商品四',
            scoreBefore: 20, scoreAfterEstimate: 20, error: 'AI 调用失败',
          },
        ],
      }),
      enrichJob({
        id: 'enr_skip',
        status: 'completed',
        mode: 'manual',
        createdAt: '2026-12-25T08:00:00',
        finishedAt: '2026-12-25T08:00:10',
        progress: { done: 1, total: 1, percent: 100 },
        summary: { total: 1, pending: 0, running: 0, success: 0, failed: 0, skipped: 1, interrupted: 0 },
        canRetry: false,
        canRetrySkipped: true,
        items: [
          {
            productId: 'p5', status: 'skipped', title: '商品五',
            reason: '未发现可安全补全的内容',
          },
        ],
      }),
      enrichJob({
        id: 'enr_failed',
        status: 'failed',
        mode: 'manual',
        createdAt: '2026-12-25T07:00:00',
        finishedAt: '2026-12-25T07:00:03',
        summary: { total: 1, pending: 0, running: 0, success: 0, failed: 1, skipped: 0, interrupted: 0 },
        progress: { done: 1, total: 1, percent: 100 },
        note: 'AI 服务异常',
        items: [{ productId: 'p6', status: 'failed', title: '商品六', error: '上游超时' }],
      }),
    ])
    const { wrapper, router } = await mountMonitor()
    const pushSpy = vi.spyOn(router, 'push')
    await wrapper.find('.pt-monitor__bar').trigger('click')
    await flushMicro()

    const stats = wrapper.findAll('.pt-monitor-stat')
    expect(stats.map((s) => s.text().replace(/\s+/g, ''))).toEqual([
      '全部任务4',
      '执行中1',
      '执行完成1',
      '失败2',
    ])
    const cards = wrapper.findAll('.pt-monitor-task')
    expect(cards.length).toBe(4)
    expect(cards[0].attributes('data-source')).toBe('catalog_enrichment')
    expect(cards[0].text()).toContain('采集箱 AI · AI 丰富信息')
    expect(cards[0].text()).toContain('共 2 个商品')
    expect(cards[0].text()).toContain('运行中')
    expect(cards[0].text()).toContain('50%')
    expect(cards[0].text()).toContain('进度：1 / 2')
    expect(cards[0].text()).toContain('#enr_run')
    expect(cards[0].text()).toContain('预计 +7.5 分')

    const partial = findTask(wrapper, '部分失败')
    expect(partial.text()).toContain('采集箱 AI · 评分缺口优化')
    expect(partial.text()).toContain('失败原因：1 个商品处理失败，可展开查看')
    expect(partial.text()).toContain('耗时 20秒')
    expect(partial.text()).toContain('失败 1')
    expect(partial.find('.pt-monitor-task__retry').text()).toBe('重试')

    const skipped = findTask(wrapper, '跳过 1')
    expect(skipped.text()).toContain('已完成')
    expect(skipped.find('.pt-monitor-task__retry').text()).toBe('重试跳过项')

    const failed = findTask(wrapper, 'AI 服务异常')
    expect(failed.text()).toContain('失败')
    expect(failed.text()).toContain('#enr_failed')

    // 队列中/运行中任务不显示重试；采集箱任务不显示删除
    expect(cards[0].find('.pt-monitor-task__retry').exists()).toBe(false)
    expect(wrapper.findAll('.pt-monitor-task__delete').length).toBe(0)
    expect(wrapper.findAll('.pt-monitor-task__collect').length).toBe(4)

    // 逐商品摘要展开
    const toggle = partial.find('.pt-monitor-task__items-toggle')
    expect(toggle.text()).toBe('查看商品（2）')
    await toggle.trigger('click')
    expect(toggle.text()).toBe('收起商品')
    const items = partial.findAll('.pt-monitor-item')
    expect(items.length).toBe(2)
    expect(items[0].text()).toContain('已完成')
    expect(items[0].text()).toContain('商品三')
    expect(items[0].text()).toContain('p3')
    expect(items[0].text()).toContain('30→37')
    expect(items[0].text()).toContain('+7')
    expect(items[1].text()).toContain('失败')
    expect(items[1].text()).toContain('商品四')
    expect(items[1].text()).toContain('AI 调用失败')
    await toggle.trigger('click')
    expect(partial.find('.pt-monitor-task__items').exists()).toBe(false)

    // 重试（canRetry -> includeSkipped=false）并刷新
    const catalogCallsBefore = getCalls(CATALOG_URL).length
    await partial.find('.pt-monitor-task__retry').trigger('click')
    await flushMicro()
    expect(mocks.http.post).toHaveBeenCalledWith('/api/catalog/enrichment/jobs/enr_partial/retry', {
      includeSkipped: false,
    })
    expect(getCalls(CATALOG_URL).length).toBeGreaterThan(catalogCallsBefore)

    // 重试（仅 canRetrySkipped -> includeSkipped=true）
    mocks.http.post.mockClear()
    await findTask(wrapper, '跳过 1').find('.pt-monitor-task__retry').trigger('click')
    await flushMicro()
    expect(mocks.http.post).toHaveBeenCalledWith('/api/catalog/enrichment/jobs/enr_skip/retry', {
      includeSkipped: true,
    })

    // 前往采集箱
    await findTask(wrapper, '部分失败').find('.pt-monitor-task__collect').trigger('click')
    await flushMicro()
    expect(pushSpy).toHaveBeenCalledWith('/collect')
  })

  it('重试失败给出错误提示且不抛未捕获异常', async () => {
    state.catalog = catalogResponse([
      enrichJob({
        id: 'enr_retry_fail',
        status: 'completed',
        canRetry: true,
        summary: { total: 1, pending: 0, running: 0, success: 0, failed: 1, skipped: 0, interrupted: 0 },
        items: [{ productId: 'p1', status: 'failed', error: '失败' }],
      }),
    ])
    mocks.http.post.mockRejectedValue(new Error('重试被拒绝'))
    const { wrapper } = await mountMonitor()
    await wrapper.find('.pt-monitor__bar').trigger('click')
    await flushMicro()
    await wrapper.find('.pt-monitor-task__retry').trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['重试被拒绝', 'error'])
  })

  it('统一计数/排序/筛选：汇总跟卖任务与采集箱任务（pending 计入执行中、部分失败与已中断计入失败）', async () => {
    state.patrol = patrolResponse(
      [
        patrolTask({ id: 1, taskId: 'P1', createTime: '2026-12-25 10:00:00' }),
        patrolTask({
          id: 2, taskId: 'P2', status: 1, totalCount: 1, completedCount: 1,
          createTime: '2026-12-25 08:00:00', updateTime: '2026-12-25 08:00:05',
        }),
        patrolTask({ id: 3, taskId: 'P3', status: 3, errorMsg: '失败', createTime: '2026-12-25 05:00:00' }),
      ],
      { all: 3, running: 1, done: 1, failed: 1 },
    )
    state.catalog = catalogResponse(
      [
        enrichJob({
          id: 'enr_pending', status: 'pending', createdAt: '2026-12-25T09:00:00',
          summary: { total: 1, pending: 1, running: 0, success: 0, failed: 0, skipped: 0, interrupted: 0 },
          progress: { done: 0, total: 1, percent: 0 },
          items: [{ productId: 'x1', status: 'pending' }],
        }),
        enrichJob({
          id: 'enr_partial', status: 'completed', createdAt: '2026-12-25T07:00:00',
          summary: { total: 2, pending: 0, running: 0, success: 1, failed: 1, skipped: 0, interrupted: 0 },
          progress: { done: 2, total: 2, percent: 100 },
          canRetry: true,
          items: [{ productId: 'x2', status: 'failed', error: '失败' }],
        }),
        enrichJob({
          id: 'enr_interrupted', status: 'interrupted', createdAt: '2026-12-25T06:00:00',
          summary: { total: 1, pending: 0, running: 0, success: 0, failed: 0, skipped: 0, interrupted: 1 },
          progress: { done: 0, total: 1, percent: 0 },
          items: [{ productId: 'x3', status: 'interrupted', reason: '服务重启' }],
        }),
      ],
      { total: 3, active: 1, pending: 1, running: 0, completed: 1, interrupted: 1, failed: 1, completedToday: 0 },
    )
    const { wrapper } = await mountMonitor()
    await wrapper.find('.pt-monitor__bar').trigger('click')
    await flushMicro()

    expect(wrapper.findAll('.pt-monitor-stat').map((s) => s.text().replace(/\s+/g, ''))).toEqual([
      '全部任务6',
      '执行中2',
      '执行完成1',
      '失败3',
    ])
    const cards = wrapper.findAll('.pt-monitor-task')
    expect(cards.length).toBe(5)
    expect(cards.map((c) => c.find('.pt-monitor-task__type').text())).toEqual([
      '商品同步',
      '采集箱 AI · AI 丰富信息',
      '商品同步',
      '采集箱 AI · AI 丰富信息',
      '采集箱 AI · AI 丰富信息',
    ])
    expect(cards[1].text()).toContain('排队中')
    expect(cards[3].text()).toContain('部分失败')
    expect(cards[4].text()).toContain('已中断')
    expect(cards[4].text()).toContain('中断原因：1 个商品未完成，可重试继续')
    expect(wrapper.find('.pt-monitor__page-info').text()).toBe('1 / 2')
    await wrapper.findAll('.pt-monitor__page-btn').find((b) => b.text() === '下一页')!.trigger('click')
    await flushMicro()
    expect(wrapper.findAll('.pt-monitor-task').length).toBe(1)
    expect(wrapper.find('.pt-monitor-task').text()).toContain('#P3')

    // 筛选失败：含跟卖失败、采集箱部分失败与已中断
    await wrapper.findAll('.pt-monitor-stat')[3].trigger('click')
    await flushMicro()
    expect(wrapper.findAll('.pt-monitor-task').length).toBe(3)
    expect(wrapper.find('.pt-monitor__page-info').text()).toBe('1 / 1')
    const failedTexts = wrapper.findAll('.pt-monitor-task').map((c) => c.text())
    expect(failedTexts[0]).toContain('#enr_partial')
    expect(failedTexts[1]).toContain('#enr_interrupted')
    expect(failedTexts[2]).toContain('#P3')

    // 筛选执行完成：仅跟卖成功 + 采集箱无失败已完成（此处只有跟卖成功）
    await wrapper.findAll('.pt-monitor-stat')[2].trigger('click')
    await flushMicro()
    expect(wrapper.findAll('.pt-monitor-task').length).toBe(1)
    expect(wrapper.find('.pt-monitor-task').text()).toContain('#P2')
  })

  it('接口失败安静处理：单来源失败不影响另一来源，续刷恢复；全部失败保留已有数据且不弹 toast', async () => {
    state.patrol = patrolResponse([patrolTask({ id: 1, taskId: 'P1' })])
    state.failCatalog = true
    const { wrapper } = await mountMonitor()
    await wrapper.find('.pt-monitor__bar').trigger('click')
    await flushMicro()
    expect(wrapper.findAll('.pt-monitor-task').length).toBe(1)
    expect(wrapper.find('.pt-monitor-task').text()).toContain('#P1')
    expect(mocks.toast).not.toHaveBeenCalled()
    expect(wrapper.text()).not.toContain('失败原因')

    // 采集箱恢复后刷新出现采集箱任务
    state.failCatalog = false
    state.catalog = catalogResponse([
      enrichJob({ id: 'enr_ok', status: 'completed', mode: 'manual', createdAt: '2026-12-25T11:00:00' }),
    ])
    await wrapper.find('.pt-monitor__icon-btn[aria-label="刷新任务监控"]').trigger('click')
    await flushMicro()
    expect(wrapper.findAll('.pt-monitor-task').length).toBe(2)
    expect(wrapper.findAll('.pt-monitor-task')[0].text()).toContain('采集箱 AI')
    expect(mocks.toast).not.toHaveBeenCalled()

    // 全部失败：保留上次数据，不抛错不弹 toast
    state.failPatrol = true
    state.failCatalog = true
    await wrapper.find('.pt-monitor__icon-btn[aria-label="刷新任务监控"]').trigger('click')
    await flushMicro()
    expect(wrapper.findAll('.pt-monitor-task').length).toBe(2)
    expect(mocks.toast).not.toHaveBeenCalled()
  })

  it('全局刷新事件：refreshTaskMonitor 触发已挂载悬浮框立即刷新，取消订阅后不再触发', async () => {
    const { wrapper } = await mountMonitor()
    await wrapper.find('.pt-monitor__bar').trigger('click')
    await flushMicro()
    const before = getCalls(PATROL_URL).length
    refreshTaskMonitor()
    await flushMicro()
    expect(getCalls(PATROL_URL).length).toBe(before + 1)

    const customSpy = vi.fn()
    const unsubscribe = subscribeTaskMonitorRefresh(customSpy)
    refreshTaskMonitor()
    expect(customSpy).toHaveBeenCalledTimes(1)
    unsubscribe()
    refreshTaskMonitor()
    expect(customSpy).toHaveBeenCalledTimes(1)
  })

  it('轮询与 visible/hidden 暂停、卸载清理', async () => {
    vi.useFakeTimers()
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' })
    state.patrol = patrolResponse([patrolTask({ id: 1, taskId: 'P1', status: 0 })])
    const { wrapper } = await mountMonitor()
    await wrapper.find('.pt-monitor__bar').trigger('click')
    await flushMicro()
    const start = getCalls(PATROL_URL).length
    await vi.advanceTimersByTimeAsync(5000)
    await flushMicro()
    expect(getCalls(PATROL_URL).length).toBe(start + 1)
    await vi.advanceTimersByTimeAsync(5000)
    await flushMicro()
    expect(getCalls(PATROL_URL).length).toBe(start + 2)

    // 页面隐藏时暂停轮询
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' })
    await vi.advanceTimersByTimeAsync(5000)
    await flushMicro()
    expect(getCalls(PATROL_URL).length).toBe(start + 2)

    // 恢复可见后继续
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' })
    await vi.advanceTimersByTimeAsync(5000)
    await flushMicro()
    expect(getCalls(PATROL_URL).length).toBe(start + 3)

    // 卸载清理定时器
    wrapper.unmount()
    wrappers = wrappers.filter((w) => w !== wrapper)
    await vi.advanceTimersByTimeAsync(15000)
    await flushMicro()
    expect(getCalls(PATROL_URL).length).toBe(start + 3)
  })

  it('收起且无运行中任务时不轮询，收起后再次点击展开会刷新', async () => {
    vi.useFakeTimers()
    state.patrol = patrolResponse([
      patrolTask({ id: 1, taskId: 'P1', status: 1, totalCount: 1, completedCount: 1, updateTime: '2026-12-25 10:00:05' }),
    ])
    const { wrapper } = await mountMonitor()
    const before = getCalls(PATROL_URL).length
    await vi.advanceTimersByTimeAsync(5000)
    await flushMicro()
    expect(getCalls(PATROL_URL).length).toBe(before)
    await wrapper.find('.pt-monitor__bar').trigger('click')
    await flushMicro()
    expect(getCalls(PATROL_URL).length).toBe(before + 1)
    // 无运行中任务，展开也不自动轮询
    await vi.advanceTimersByTimeAsync(10000)
    await flushMicro()
    expect(getCalls(PATROL_URL).length).toBe(before + 1)
  })

  it('跟卖监控任务删除失败时提示错误', async () => {
    state.patrol = patrolResponse([patrolTask({ id: 9, taskId: 'P9' })])
    mocks.http.delete.mockRejectedValue(new Error('删除被拒绝'))
    const { wrapper } = await mountMonitor()
    await wrapper.find('.pt-monitor__bar').trigger('click')
    await flushMicro()
    await wrapper.find('.pt-monitor-task__delete').trigger('click')
    const confirm = wrapper.find('.pt-confirm')
    await confirm.findAll('button').find((btn) => btn.text().includes('删除任务'))!.trigger('click')
    await flushMicro()
    expect(lastToast()).toEqual(['删除被拒绝', 'error'])
  })
})
