import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { computed, defineComponent, h, inject, onMounted, provide, type ComputedRef } from 'vue'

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
import { resetTaskRegistryForTests } from '../src/modules/online-products/composables/scoreTaskStore'

function makeDraftDetail() {
  const validation = { valid: true, schema: 'Draft7', layout: 'chess', blockCount: 1, warnings: [] }
  const document = {
    version: 0.3,
    content: [{
      widgetName: 'raShowcase',
      type: 'chess',
      blocks: [{
        img: { src: 'https://cdn.example/1.jpg', srcMobile: 'https://cdn.example/1.jpg' },
        title: { items: [{ type: 'text', content: 'Заголовок' }] },
        text: { items: [{ type: 'text', content: 'Русский текст' }] },
      }],
    }],
  }
  const blocks = [{ image_id: 'p1', url: 'https://cdn.example/1.jpg', title: 'Заголовок', text: 'Русский текст' }]
  const deliveredImages = [{ image_id: 'p1', index: 1, originalUrl: 'https://cdn.example/1.jpg' }]
  return {
    id: 77, draftId: 77, version: 1, status: 'pending_review', contentHash: 'e'.repeat(64), canConfirm: true,
    validation, document,
    payload: { item: { id: 1, sku: 'SKU-1' }, blocks, deliveredImages, validation, original: { title: '商品一', richContent: { exists: false } } },
    preview: { blocks, deliveredImages, validation, omitted: [], document },
  }
}

const TableStub = defineComponent({
  name: 'ElTable',
  props: { data: { type: Array, default: () => [] } },
  emits: ['selection-change', 'row-click'],
  setup(props, { slots, expose }) {
    expose({
      toggleRowSelection: (row: { id: number }, selected: boolean) => {
        mocks.toggleCalls.push({ id: row.id, selected })
      },
    })
    provide('tableData', computed(() => props.data as any[]))
    return () => h('div', { class: 'el-table-stub' }, slots.default?.())
  },
})

const ColumnStub = defineComponent({
  name: 'ElTableColumn',
  props: { label: String, prop: String, width: [String, Number], minWidth: [String, Number] },
  setup(props, { slots }) {
    const data = inject<ComputedRef<any[]>>('tableData', computed(() => []))
    return () => h('div', { class: 'el-col-stub', 'data-label': props.label }, data.value.map((row, index) => h(
      'div',
      { class: 'el-cell-stub', key: index },
      slots.default ? slots.default({ row, $index: index }) : String(row?.[props.prop || ''] ?? ''),
    )))
  },
})

const CollapseStub = defineComponent({
  name: 'ElCollapse',
  props: { modelValue: { type: Array, default: () => [] } },
  emits: ['update:modelValue', 'change'],
  setup(_props, { emit, slots }) {
    onMounted(() => {
      emit('update:modelValue', ['history'])
      emit('change', ['history'])
    })
    return () => h('div', { class: 'el-collapse-stub' }, slots.default?.())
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

const Passthrough = (name: string) => defineComponent({
  name,
  setup(_props, { slots }) {
    return () => h('div', slots.default?.())
  },
})

const stubs = {
  ElTable: TableStub,
  ElTableColumn: ColumnStub,
  ElCollapse: CollapseStub,
  ElCollapseItem: Passthrough('ElCollapseItem'),
  ElButton: ButtonStub,
  ElSelect: Passthrough('ElSelect'),
  ElOption: true,
  ElTag: Passthrough('ElTag'),
  ElProgress: true,
  ElAlert: true,
  ElEmpty: true,
  ElSkeleton: true,
  ElDrawer: true,
  ElCheckbox: true,
  ScoreModuleCard: true,
  GapActionList: true,
  ScorePlanDrawer: true,
  BatchOptimizeDialog: true,
}

describe('ContentOptimizerView 优化历史中的富内容草稿待确认', () => {
  beforeEach(() => {
    sessionStorage.clear()
    resetTaskRegistryForTests()
    __resetScoreOptimizeRuntimeForTests()
    vi.clearAllMocks()
    mocks.route.query = {}
    mocks.toggleCalls.length = 0
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/online-products') return { data: { list: [], total: 0 } }
      if (url === '/api/content-optimizer/history') {
        return {
          data: {
            items: [
              {
                id: 9,
                sku: 'SKU-1',
                title: '商品一',
                status: 'failed',
                resultNote: '富内容草稿已生成，待人工确认后提交 Ozon；未修改线上 11254。',
                createdAt: '2026-12-17 10:00:00',
                report_after: JSON.stringify({
                  version: 1,
                  draft: { id: 77, version: 1, status: 'pending_review' },
                  media: { richContent: { status: 'pending_review', draftId: 77 } },
                }),
              },
            ],
          },
        }
      }
      if (url === '/api/content-optimizer/drafts/77') return { data: makeDraftDetail() }
      return { data: {} }
    })
    mocks.http.post.mockResolvedValue({ data: {} })
  })

  it('历史行显示「富内容草稿待确认」而非失败，点击按钮打开草稿弹窗', async () => {
    const wrapper = mount(ContentOptimizerView, {
      global: { stubs, directives: { loading: () => undefined } },
    })
    await flushPromises()
    await flushPromises()
    const historyBlock = wrapper.find('.history-block')
    expect(historyBlock.exists()).toBe(true)
    const historyText = historyBlock.text()
    expect(historyText).toContain('富内容草稿待确认')
    expect(historyText).not.toContain('失败')
    const openBtn = historyBlock.find('[data-action="open-draft"]')
    expect(openBtn.exists()).toBe(true)
    await openBtn.trigger('click')
    await flushPromises()
    expect(mocks.http.get).toHaveBeenCalledWith('/api/content-optimizer/drafts/77')
    expect(wrapper.find('.draft-dialog').exists()).toBe(true)
    expect(wrapper.find('.draft-dialog').text()).toContain('富内容草稿预览与确认')
    wrapper.unmount()
  })

  it('确认后刷新历史：后端返回 status=pending_submission + draftStatus=pending_readback 时显示已提交待回读', async () => {
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/online-products') return { data: { list: [], total: 0 } }
      if (url === '/api/content-optimizer/history') {
        return {
          data: {
            items: [{
              id: 9,
              sku: 'SKU-1',
              title: '商品一',
              status: 'pending_submission',
              phase: 'pending_confirmation',
              draftId: 77,
              draftVersion: 1,
              draftStatus: 'pending_readback',
              contentHash: 'e'.repeat(64),
              media: { richContent: { status: 'submitted', draftId: 77, draftVersion: 1, contentHash: 'e'.repeat(64) } },
              resultNote: '富内容草稿已人工确认并提交 Ozon 审核，等待回读。',
              createdAt: '2026-12-17 10:01:00',
            }],
          },
        }
      }
      return { data: {} }
    })
    const wrapper = mount(ContentOptimizerView, {
      global: { stubs, directives: { loading: () => undefined } },
    })
    await flushPromises()
    await flushPromises()
    const historyBlock = wrapper.find('.history-block')
    expect(historyBlock.exists()).toBe(true)
    expect(historyBlock.text()).toContain('已提交，待回读')
    expect(historyBlock.text()).not.toContain('富内容草稿待确认')
    wrapper.unmount()
  })
})
