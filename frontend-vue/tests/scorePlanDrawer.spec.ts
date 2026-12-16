import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h } from 'vue'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn() },
  toast: vi.fn(),
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))

import ScorePlanDrawer from '../src/modules/online-products/components/ScorePlanDrawer.vue'
import { __resetScoreOptimizeRuntimeForTests } from '../src/modules/online-products/composables/useScoreOptimizeFlow'
import { resetTaskRegistryForTests } from '../src/modules/online-products/composables/scoreTaskStore'

const DrawerStub = defineComponent({
  name: 'ElDrawer',
  props: { modelValue: Boolean, title: String, size: String },
  setup(_props, { slots }) {
    return () => h('div', { class: 'drawer-stub' }, [slots.default?.(), slots.footer?.()])
  },
})
const AlertStub = defineComponent({
  name: 'ElAlert',
  props: { title: String, type: String },
  setup(props) {
    return () => h('div', { class: 'el-alert-stub' }, props.title ?? '')
  },
})
const passthrough = (name: string) => defineComponent({
  name,
  setup(_props, { slots }) {
    return () => h('div', slots.default?.())
  },
})
const ButtonStub = defineComponent({
  name: 'ElButton',
  props: { disabled: Boolean, loading: Boolean },
  emits: ['click'],
  setup(props, { emit, slots }) {
    return () => h('button', { disabled: props.disabled, onClick: () => emit('click') }, slots.default?.())
  },
})
const CheckboxStub = defineComponent({
  name: 'ElCheckbox',
  props: { modelValue: Boolean },
  emits: ['change'],
  setup(props, { emit, slots }) {
    return () => h('label', [
      h('input', {
        type: 'checkbox',
        checked: props.modelValue,
        onChange: (event: Event) => emit('change', (event.target as HTMLInputElement).checked),
      }),
      slots.default?.(),
    ])
  },
})

function planItem(id: number, actionType: string, deltaPoints = 5) {
  return {
    id,
    expectedGain: deltaPoints,
    actions: [{ type: actionType, label: `动作 ${actionType}`, params: {}, deltaPoints }],
  }
}

describe('ScorePlanDrawer >500 分块生成计划与错误可读', () => {
  let wrapper: ReturnType<typeof mount> | null = null

  beforeEach(() => {
    sessionStorage.clear()
    resetTaskRegistryForTests()
    __resetScoreOptimizeRuntimeForTests()
    vi.clearAllMocks()
    mocks.http.get.mockResolvedValue({ data: {} })
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    __resetScoreOptimizeRuntimeForTests()
  })

  function mountDrawer(ids: number[]) {
    return mount(ScorePlanDrawer, {
      props: { modelValue: false, ids, items: ids.slice(0, 3).map((id) => ({ id, title: `商品${id}`, sku: `SKU-${id}` })) },
      global: {
        stubs: {
          ElDrawer: DrawerStub,
          ElAlert: AlertStub,
          ElSkeleton: true,
          ElCheckbox: CheckboxStub,
          ElButton: ButtonStub,
          ElProgress: true,
          ElTag: true,
          ElEmpty: true,
        },
      },
    })
  }

  it('501 条分块请求计划并合并结果', async () => {
    mocks.http.post.mockImplementation(async (url: string, payload: any) => {
      if (url === '/api/content-optimizer/plan') {
        return {
          data: {
            items: payload.ids.map((id: number) => planItem(id, 'fill_attributes')),
            expectedGainTotal: payload.ids.length,
            byModule: { other_attributes: payload.ids.length },
          },
        }
      }
      return { data: {} }
    })
    const ids = Array.from({ length: 501 }, (_, index) => index + 1)
    wrapper = mountDrawer(ids)
    await wrapper.setProps({ modelValue: true })
    await flushPromises()
    const planCalls = mocks.http.post.mock.calls.filter(([url]) => url === '/api/content-optimizer/plan')
    expect(planCalls).toHaveLength(2)
    expect(planCalls[0][1].ids).toHaveLength(500)
    expect(planCalls[1][1].ids).toEqual([501])
    expect(wrapper.text()).toContain('全计划预计可提分')
    expect(wrapper.text()).toContain('501')
  })

  it('第二块计划失败时其余计划仍展示，并逐条列出可读错误', async () => {
    mocks.http.post
      .mockResolvedValueOnce({
        data: {
          items: [planItem(1, 'add_video', 8)],
          expectedGainTotal: 8,
          byModule: { media: 8 },
        },
      })
      .mockRejectedValueOnce(new Error('服务暂时不可用'))
    const ids = Array.from({ length: 501 }, (_, index) => index + 1)
    wrapper = mountDrawer(ids)
    await wrapper.setProps({ modelValue: true })
    await flushPromises()
    expect(wrapper.text()).toContain('第 2/2 批计划失败')
    expect(wrapper.text()).toContain('服务暂时不可用')
    // 第一块计划仍展示
    expect(wrapper.text()).toContain('动作 add_video')
  })

  it('计划执行时 sync_rating 不进入带动作 items，仅进入复评', async () => {
    // 使用真实 api mock 验证 execute 请求体：先加载一个计划，再执行并让预检/batch 成功
    mocks.http.post.mockImplementation(async (url: string, payload: any) => {
      if (url === '/api/content-optimizer/plan') {
        return {
          data: {
            items: [
              { ...planItem(11, 'add_video', 5), actions: [{ type: 'add_video', label: '生成视频', params: {}, deltaPoints: 5 }] },
              { ...planItem(22, 'fill_attributes', 5), actions: [{ type: 'fill_attributes', label: '补属性', params: {}, deltaPoints: 5 }] },
              { ...planItem(33, 'sync_rating', 0), actions: [{ type: 'sync_rating', label: '同步评级', params: {}, deltaPoints: 0 }] },
            ],
            expectedGainTotal: 10,
            byModule: { media: 5, other_attributes: 5 },
          },
        }
      }
      if (url === '/api/content-optimizer/preflight') {
        return { data: { ready: true, checks: [], resolvedIds: payload.items.map((item: any) => item.id) } }
      }
      if (url === '/api/content-optimizer/batch') {
        return { data: { groupId: 'g-plan', total: payload.ids.length } }
      }
      if (url === '/api/content-optimizer/recheck') {
        return { data: { items: payload.ids.map((id: number) => ({ id, before: 60, after: 65, delta: 5, byModule: {} })) } }
      }
      return { data: {} }
    })
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url.startsWith('/api/content-optimizer/batch/progress/')) {
        return {
          data: {
            groupId: 'g-plan', status: 'finished', total: 2, done: 2, running: 0, skipped: 0, failed: 0,
            partial: 0, cancelled: 0, pending_submission: 0, items: [{ id: 11, status: 'done' }],
          },
        }
      }
      return { data: {} }
    })
    wrapper = mountDrawer([11, 22, 33])
    await wrapper.setProps({ modelValue: true })
    await flushPromises()
    // 手动勾选只有 sync_rating 的 C 行
    const syncRow = wrapper.findAll('li.plan-row').find((row) => row.text().includes('同步评级'))
    expect(syncRow).toBeTruthy()
    await syncRow!.find('input[type="checkbox"]').setValue(true)
    await flushPromises()
    const executeBtn = wrapper.findAll('button').find((item) => item.text().includes('执行并复评'))
    expect(executeBtn).toBeTruthy()
    await executeBtn!.trigger('click')
    // waitForTerminal 每 300ms 轮询，这里用真实等待
    await new Promise((resolve) => setTimeout(resolve, 450))
    await flushPromises()
    const batchCall = mocks.http.post.mock.calls.find(([url]) => url === '/api/content-optimizer/batch')
    expect(batchCall).toBeTruthy()
    const payload = batchCall![1]
    expect(payload.ids).toEqual([11, 22])
    expect(payload.flags).toEqual({})
    expect(payload.items).toEqual([
      { id: 11, flags: { generateVideo: true } },
      { id: 22, flags: { optimizeAttributes: true } },
    ])
    const recheckCalls = mocks.http.post.mock.calls.filter(([url]) => url === '/api/content-optimizer/recheck')
    expect(recheckCalls).toHaveLength(1)
    expect(recheckCalls[0][1].ids).toEqual(expect.arrayContaining([11, 22, 33]))
  })
})
