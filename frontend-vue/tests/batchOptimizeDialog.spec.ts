import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn() },
  toast: vi.fn(),
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))

import BatchOptimizeDialog from '../src/modules/online-products/components/BatchOptimizeDialog.vue'
import { __resetScoreOptimizeRuntimeForTests } from '../src/modules/online-products/composables/useScoreOptimizeFlow'
import { resetTaskRegistryForTests, TASK_REGISTRY_KEY } from '../src/modules/online-products/composables/scoreTaskStore'
import { deferred } from './helpers'

const scopeItems = [
  { id: 1, storeId: 's1', store: '店铺甲', sku: 'SKU-1', title: '商品一', offerId: 'OFF-1' },
  { id: 2, storeId: 's2', store: '店铺乙', sku: 'SKU-2', title: '商品二', offerId: 'OFF-2' },
]

const defaultStubs = {
  AttributeCompletionDetails: true,
  AttributeGroupRating: true,
  MediaOptimizationDetails: true,
}

function setupHttp(overrides: {
  preflight?: (payload: any) => Promise<any>
  batch?: (payload: any) => Promise<any>
  templates?: () => Promise<any>
} = {}) {
  mocks.http.get.mockImplementation(async (url: string) => {
    if (url === '/api/media/watermark/templates') {
      if (overrides.templates) return overrides.templates()
      return { data: { list: [{ id: 15, name: '水印模板A', isDefault: false }] } }
    }
    if (url === '/api/ai/models/purposes') {
      return { data: { text: { model: 'deepseek-v4.1-flash' }, image: { model: 'gpt-image-2.6' } } }
    }
    if (url.startsWith('/api/content-optimizer/batch/progress/')) {
      return {
        data: {
          groupId: 'g1', status: 'finished', total: 2, done: 2, running: 0, skipped: 0, failed: 0,
          partial: 0, cancelled: 0, pending_submission: 0, items: [],
        },
      }
    }
    return { data: {} }
  })
  mocks.http.post.mockImplementation(async (url: string, payload: any) => {
    if (url === '/api/content-optimizer/preflight') {
      if (overrides.preflight) return overrides.preflight(payload)
      const ids = (payload.items ?? payload.ids ?? []).map((item: any) => (typeof item === 'number' ? item : item.id))
      return { data: { ready: true, checks: [], resolvedIds: ids } }
    }
    if (url === '/api/content-optimizer/batch') {
      if (overrides.batch) return overrides.batch(payload)
      return { data: { groupId: 'g1', total: payload.ids?.length ?? 0 } }
    }
    return { data: {} }
  })
}

function mountDialog(extraProps: Record<string, unknown> = {}) {
  return mount(BatchOptimizeDialog, {
    props: { ids: [1, 2], items: scopeItems, ...extraProps },
    global: { stubs: defaultStubs },
  })
}

function checkboxByLabel(wrapper: VueWrapper, text: string) {
  const label = wrapper.findAll('label.opt-row').find((item) => item.text().includes(text))
  if (!label) throw new Error(`找不到选项：${text}`)
  return label.find('input[type="checkbox"]')
}

function buttonByText(wrapper: VueWrapper, text: string) {
  const button = wrapper.findAll('button').find((item) => item.text().includes(text))
  if (!button) throw new Error(`找不到按钮：${text}`)
  return button
}

describe('BatchOptimizeDialog 配置与提交契约', () => {
  beforeEach(() => {
    sessionStorage.clear()
    resetTaskRegistryForTests()
    __resetScoreOptimizeRuntimeForTests()
    vi.clearAllMocks()
    setupHttp()
  })

  afterEach(() => {
    __resetScoreOptimizeRuntimeForTests()
  })

  it('打开弹窗只展示配置：不调用 /score，显示本页 N 件、并列店铺、模型/张数/模板', async () => {
    const wrapper = mountDialog()
    await flushPromises()
    await nextTick()
    expect(mocks.http.post.mock.calls.some(([url]) => String(url).includes('/score'))).toBe(false)
    expect(mocks.http.post).not.toHaveBeenCalled()
    const text = wrapper.text()
    expect(text).toContain('本页 2 件')
    expect(text).toContain('店铺甲 1 件')
    expect(text).toContain('店铺乙 1 件')
    expect(text).toContain('deepseek-v4.1-flash')
    expect(text).toContain('gpt-image-2.6')
    expect(text).toContain('补至 8 张')
    expect(text).toContain('水印模板A')
    // 三模块顺序 45/25/30 + 执行策略独立
    const labels = wrapper.findAll('.group-label').map((node) => node.text())
    expect(labels[0]).toContain('图片和视频（45 分）')
    expect(labels[1]).toContain('描述和富文本描述（25 分）')
    expect(labels[2]).toContain('其他属性（30 分）')
    expect(labels[3]).toContain('执行策略')
  })

  it('标题改写默认关闭（含单条重试），主动勾选后确认区提示将修改 N 件线上标题', async () => {
    const wrapper = mountDialog()
    await flushPromises()
    const titleBox = checkboxByLabel(wrapper, '改写线上标题')
    expect((titleBox.element as HTMLInputElement).checked).toBe(false)
    expect(wrapper.text()).not.toContain('将修改 2 件线上标题')
    await titleBox.setValue(true)
    expect(wrapper.text()).toContain('将修改 2 件线上标题')

    const retryWrapper = mountDialog({ ids: [2], items: [scopeItems[1]], retry: true })
    await flushPromises()
    const retryTitle = checkboxByLabel(retryWrapper, '改写线上标题')
    expect((retryTitle.element as HTMLInputElement).checked).toBe(false)
  })

  it('套图单选 completeImageSet 也保留 retouchTemplateId，且组级 flags 不泄漏动作', async () => {
    const wrapper = mountDialog()
    await flushPromises()
    await checkboxByLabel(wrapper, '使用 AI 补全套图').setValue(true)
    await checkboxByLabel(wrapper, '优化图片').setValue(false)
    expect((wrapper.find('#batch-retouch-template').element as HTMLSelectElement).disabled).toBe(false)

    await buttonByText(wrapper, '确认并提交 Ozon').trigger('click')
    await flushPromises()
    const batch = mocks.http.post.mock.calls.find(([url]) => url === '/api/content-optimizer/batch')
    expect(batch).toBeTruthy()
    const payload = batch![1]
    expect(payload.ids).toEqual([1, 2])
    expect(payload.flags.retouchTemplateId).toBe(15)
    expect(payload.flags.completeImageSet).toBeUndefined()
    expect(payload.flags.optimizeTitle).toBeUndefined()
    expect(payload.items).toHaveLength(2)
    for (const item of payload.items) {
      expect(item.flags.completeImageSet).toBe(true)
      expect(item.flags.optimizeImages).toBeUndefined()
      expect(item.flags.retouchTemplateId).toBe(15)
      expect(item.flags.optimizeAttributes).toBe(true)
    }
  })

  it('异步加载模板不覆盖用户已选模板', async () => {
    const gate = deferred<{ data: { list: Array<{ id: number; name: string; isDefault: boolean }> } }>()
    setupHttp({ templates: () => gate.promise })
    const wrapper = mountDialog()
    await nextTick()
    const select = wrapper.find('#batch-retouch-template')
    await select.setValue('off')
    gate.resolve({ data: { list: [{ id: 15, name: '水印模板A', isDefault: true }] } })
    await flushPromises()
    expect((select.element as HTMLSelectElement).value).toBe('off')
    expect(wrapper.text()).toContain('关闭（不叠加水印，仍裁切放大）')
  })

  it('防双击：提交中重复点击只发一次预检', async () => {
    const gate = deferred<any>()
    setupHttp({ preflight: () => gate.promise })
    const wrapper = mountDialog()
    await flushPromises()
    const button = buttonByText(wrapper, '确认并提交 Ozon')
    button.element.dispatchEvent(new Event('click', { bubbles: true }))
    button.element.dispatchEvent(new Event('click', { bubbles: true }))
    await nextTick()
    const preflightCalls = mocks.http.post.mock.calls.filter(([url]) => url === '/api/content-optimizer/preflight')
    expect(preflightCalls).toHaveLength(1)
    gate.resolve({ data: { ready: true, checks: [], resolvedIds: [1, 2] } })
    await flushPromises()
    const batchCalls = mocks.http.post.mock.calls.filter(([url]) => url === '/api/content-optimizer/batch')
    expect(batchCalls).toHaveLength(1)
  })

  it('预检 resolvedIds 与冻结快照不一致时阻止提交并展示差异', async () => {
    setupHttp({ preflight: async () => ({ data: { ready: true, checks: [], resolvedIds: [1] } }) })
    const wrapper = mountDialog()
    await flushPromises()
    await buttonByText(wrapper, '确认并提交 Ozon').trigger('click')
    await flushPromises()
    expect(mocks.http.post.mock.calls.some(([url]) => url === '/api/content-optimizer/batch')).toBe(false)
    expect(wrapper.text()).toContain('不一致')
    expect(wrapper.text()).toContain('缺失 1 件')
  })

  it('范围在打开时冻结：父组件改变 props 不影响本次提交范围', async () => {
    const wrapper = mountDialog()
    await flushPromises()
    await wrapper.setProps({ ids: [1], items: [scopeItems[0]] })
    await buttonByText(wrapper, '确认并提交 Ozon').trigger('click')
    await flushPromises()
    const batch = mocks.http.post.mock.calls.find(([url]) => url === '/api/content-optimizer/batch')
    expect(batch?.[1].ids).toEqual([1, 2])
  })

  it('后端 /batch 409 结构化 detail：展示缺失商品明细而不只是通用失败', async () => {
    setupHttp({
      batch: async () => {
        const error = new Error('部分所选商品已不存在，请刷新列表后重试。') as Error & {
          checks?: unknown[]
          missingIds?: number[]
        }
        error.checks = [{ key: 'all_products_found', label: '商品选择有效', ok: false, required: true }]
        error.missingIds = [2]
        throw error
      },
    })
    const wrapper = mountDialog()
    await flushPromises()
    await buttonByText(wrapper, '确认并提交 Ozon').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('部分所选商品已不存在')
    expect(wrapper.text()).toContain('缺失 1 件')
    expect(wrapper.text()).toContain('ID 2')
  })

  it('空范围不提交', async () => {
    const wrapper = mountDialog({ ids: [], items: [] })
    await flushPromises()
    await buttonByText(wrapper, '确认并提交 Ozon').trigger('click')
    await flushPromises()
    expect(mocks.http.post).not.toHaveBeenCalled()
    expect(mocks.toast).toHaveBeenCalled()
  })

  it('finished_pending 显示待平台确认，不计 100%，任务保留可清理', async () => {
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/media/watermark/templates') return { data: { list: [{ id: 15, name: '水印模板A', isDefault: false }] } }
      if (url === '/api/ai/models/purposes') return { data: { text: { model: 'm' }, image: { model: 'i' } } }
      if (url.startsWith('/api/content-optimizer/batch/progress/')) {
        return {
          data: {
            groupId: 'g1', status: 'finished_pending', total: 2, done: 1, running: 0, skipped: 0, failed: 0,
            partial: 0, cancelled: 0, pending_submission: 1, items: [
              { id: 1, status: 'done', title: '商品一' },
              { id: 2, status: 'pending_submission', title: '商品二' },
            ],
          },
        }
      }
      return { data: {} }
    })
    const wrapper = mountDialog()
    await flushPromises()
    await buttonByText(wrapper, '确认并提交 Ozon').trigger('click')
    await flushPromises()
    await nextTick()
    const text = wrapper.text()
    expect(text).toContain('待平台确认')
    expect(wrapper.find('.pct').text().startsWith('50%')).toBe(true)
    // 终态保留“查看结果/清理记录”，任务仍在注册表（未清理）
    expect(wrapper.find('[data-action="view-result"]').exists()).toBe(true)
    expect(wrapper.find('[data-action="cleanup-task"]').exists()).toBe(true)
    const tasks = Object.keys(JSON.parse(sessionStorage.getItem(TASK_REGISTRY_KEY) || '{"tasks":{}}').tasks)
    expect(tasks.length).toBeGreaterThan(0)
  })
})
