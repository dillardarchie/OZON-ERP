import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, nextTick } from 'vue'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn() },
  toast: vi.fn(),
  route: { query: {} as Record<string, string> },
  toggleCalls: [] as Array<{ id: number; selected: boolean }>,
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))
vi.mock('vue-router', () => ({ useRoute: () => mocks.route }))

import ContentOptimizerView from '../src/modules/online-products/views/ContentOptimizerView.vue'
import { __resetScoreOptimizeRuntimeForTests } from '../src/modules/online-products/composables/useScoreOptimizeFlow'
import {
  resetTaskRegistryForTests,
  SELECTION_HANDOFF_KEY,
  writeSelectionHandoff,
} from '../src/modules/online-products/composables/scoreTaskStore'
import { makeScoreItem } from './helpers'

const TableStub = defineComponent({
  name: 'ElTable',
  props: { data: { type: Array, default: () => [] } },
  emits: ['selection-change', 'row-click'],
  setup(_props, { expose, slots }) {
    expose({
      toggleRowSelection: (row: { id: number }, selected: boolean) => {
        mocks.toggleCalls.push({ id: row.id, selected })
      },
    })
    return () => h('div', { class: 'el-table-stub' }, slots.default?.())
  },
})

const ButtonStub = defineComponent({
  name: 'ElButton',
  props: { disabled: Boolean, loading: Boolean, type: String, size: String, link: Boolean, title: String },
  emits: ['click'],
  setup(props, { emit, slots }) {
    return () => h('button', {
      type: 'button',
      disabled: props.disabled,
      onClick: (event: MouseEvent) => emit('click', event),
    }, slots.default?.())
  },
})

const AlertStub = defineComponent({
  name: 'ElAlert',
  props: { title: String, type: String },
  setup(props, { slots }) {
    return () => h('div', { class: 'el-alert-stub' }, [props.title ?? '', slots.default?.()])
  },
})

const passthroughStub = (name: string) => defineComponent({
  name,
  setup(_props, { slots }) {
    return () => h('div', slots.default?.())
  },
})

const defaultStubs = {
  ElTable: TableStub,
  ElTableColumn: true,
  ElButton: ButtonStub,
  ElSelect: passthroughStub('ElSelect'),
  ElOption: true,
  ElTag: passthroughStub('ElTag'),
  ElProgress: true,
  ElAlert: AlertStub,
  ElCollapse: passthroughStub('ElCollapse'),
  ElCollapseItem: passthroughStub('ElCollapseItem'),
  ElEmpty: true,
  ElSkeleton: true,
  ElDrawer: passthroughStub('ElDrawer'),
  ElCheckbox: true,
  ScoreModuleCard: true,
  GapActionList: true,
  ScorePlanDrawer: true,
  BatchOptimizeDialog: true,
}

const scoreMap = new Map<number, Record<string, unknown>>()
let onlineIds: number[] = []

function setupHttp() {
  mocks.http.get.mockImplementation(async (url: string, config?: { params?: Record<string, number> }) => {
    if (url === '/api/online-products') {
      const page = Number(config?.params?.page ?? 1)
      const size = Number(config?.params?.pageSize ?? 500)
      const start = (page - 1) * size
      const list = onlineIds.slice(start, start + size).map((id) => ({ id }))
      return { data: { list, total: onlineIds.length } }
    }
    if (url === '/api/content-optimizer/history') return { data: { items: [] } }
    return { data: {} }
  })
  mocks.http.post.mockImplementation(async (url: string, payload: any) => {
    if (url === '/api/content-optimizer/score') {
      const ids: number[] = payload?.ids ?? []
      const items = ids.filter((id) => scoreMap.has(id)).map((id) => makeScoreItem(id, scoreMap.get(id) as any))
      return {
        data: {
          items,
          summary: {
            count: items.length,
            avgScore: 60,
            gradeDist: { low: 0, basic: 0, high: 0 },
            totalGain: 0,
          },
        },
      }
    }
    if (url === '/api/content-optimizer/recheck') return { data: { items: [] } }
    return { data: {} }
  })
}

function mountView() {
  return mount(ContentOptimizerView, {
    global: {
      stubs: defaultStubs,
      directives: { loading: () => undefined },
    },
  })
}

describe('ContentOptimizerView 带入/回显/分块汇总', () => {
  let wrapper: ReturnType<typeof mountView> | null = null

  beforeEach(() => {
    sessionStorage.clear()
    resetTaskRegistryForTests()
    __resetScoreOptimizeRuntimeForTests()
    vi.clearAllMocks()
    mocks.route.query = {}
    mocks.toggleCalls.length = 0
    scoreMap.clear()
    onlineIds = []
    for (let id = 1; id <= 5; id += 1) scoreMap.set(id, {})
    setupHttp()
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    __resetScoreOptimizeRuntimeForTests()
  })

  it('?ids= 带入后通过 el-table ref toggleRowSelection 真实回显勾选', async () => {
    mocks.route.query = { ids: '1,2' }
    wrapper = mountView()
    await flushPromises()
    await nextTick()
    await flushPromises()
    const scoreCalls = mocks.http.post.mock.calls.filter(([url]) => url === '/api/content-optimizer/score')
    expect(scoreCalls).toHaveLength(1)
    expect(scoreCalls[0][1].ids).toEqual([1, 2])
    const selectedTrue = mocks.toggleCalls.filter((call) => call.selected).map((call) => call.id).sort((a, b) => a - b)
    expect(selectedTrue).toEqual([1, 2])
    expect(wrapper.text()).toContain('已带入 2 件商品')
    expect(wrapper.text()).toContain('本页已选 2 件')
  })

  it('>100 条只走 handoff：完整 150 条以 handoff 为准，不被 query 前 2 条覆盖，成功后消费清理', async () => {
    for (let id = 1; id <= 150; id += 1) scoreMap.set(id, {})
    const handoffIds = Array.from({ length: 150 }, (_, index) => index + 1)
    writeSelectionHandoff(handoffIds, 'online-products')
    mocks.route.query = { ids: '1,2' }
    wrapper = mountView()
    await flushPromises()
    await nextTick()
    await flushPromises()
    const scoreCalls = mocks.http.post.mock.calls.filter(([url]) => url === '/api/content-optimizer/score')
    expect(scoreCalls).toHaveLength(1)
    expect(scoreCalls[0][1].ids).toHaveLength(150)
    expect(new Set(scoreCalls[0][1].ids).size).toBe(150)
    expect(sessionStorage.getItem(SELECTION_HANDOFF_KEY)).toBeNull()
    expect(mocks.toggleCalls.filter((call) => call.selected)).toHaveLength(150)
    expect(wrapper.text()).toContain('本页已选 150 件')
  })

  it('过期 handoff 提示重选，不消费为有效选择且不回落全选', async () => {
    writeSelectionHandoff([1, 2], 'online-products', Date.now() - 31 * 60 * 1000)
    onlineIds = [1, 2, 3, 4, 5]
    wrapper = mountView()
    await flushPromises()
    await nextTick()
    await flushPromises()
    expect(mocks.toast.mock.calls.some(([text]) => String(text).includes('过期') && String(text).includes('重新选择'))).toBe(true)
    expect(wrapper.text()).toContain('评分优化（0）')
    expect(mocks.toggleCalls.filter((call) => call.selected)).toHaveLength(0)
  })

  it('请求过 ID 但全部失效：禁止回落全选，提示重新选择', async () => {
    mocks.route.query = { ids: '999,998' }
    wrapper = mountView()
    await flushPromises()
    await nextTick()
    await flushPromises()
    expect(mocks.toast.mock.calls.some(([text]) => String(text).includes('失效') && String(text).includes('重新选择'))).toBe(true)
    expect(mocks.toggleCalls.filter((call) => call.selected)).toHaveLength(0)
    expect(wrapper.text()).toContain('评分优化（0）')
    expect(wrapper.text()).not.toContain('本页已选 5 件')
  })

  it('688 件分块评分后表格与汇总 count=688（不只取最后一块）', async () => {
    for (let id = 1; id <= 688; id += 1) scoreMap.set(id, { potentialGain: 5 })
    onlineIds = Array.from({ length: 688 }, (_, index) => index + 1)
    wrapper = mountView()
    await flushPromises()
    await flushPromises()
    await flushPromises()
    await nextTick()
    const scoreCalls = mocks.http.post.mock.calls.filter(([url]) => url === '/api/content-optimizer/score')
    expect(scoreCalls).toHaveLength(4)
    expect(scoreCalls.map((call) => call[1].ids.length)).toEqual([200, 200, 200, 88])
    const statValues = wrapper.findAll('.stat-value').map((node) => node.text())
    expect(statValues[0]).toBe('688')
    expect(wrapper.find('.toolbar-count').text()).toContain('688')
  })
})
