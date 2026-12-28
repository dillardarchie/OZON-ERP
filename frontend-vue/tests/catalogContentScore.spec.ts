import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  toast: vi.fn(),
  route: { query: {} as Record<string, string> },
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))
vi.mock('vue-router', () => ({ useRoute: () => mocks.route }))
vi.mock('@/legacy/collect/adapter', () => ({ installLegacyApi: () => undefined }))
vi.mock('@/legacy/collect/loader', () => ({ loadLegacyCollect: () => Promise.resolve() }))

import CollectView from '../src/modules/catalog/views/CollectView.vue'
import {
  collectScoreColor,
  collectScoreTone,
  formatCollectScore,
  type CollectScoreCard,
} from '../src/modules/catalog/utils/contentScore'

const rows = [
  { id: 'p-low', title: '低分商品', sku: 'SKU-LOW', status: 'unpublished', group: '未分组', category: '玩具', price: 10, currency: 'CNY', store: '店', sourcePrice: null, sourceId: '', sourceName: '', sourceLink: '', assignee: '', claimedAt: null, createdAt: '2026-12-28 10:00:00', note: '', publishStatus: null, images: ['https://cdn/1.jpg'] },
  { id: 'p-mid', title: '中分商品', sku: 'SKU-MID', status: 'unpublished', group: '未分组', category: '玩具', price: 20, currency: 'CNY', store: '店', sourcePrice: null, sourceId: '', sourceName: '', sourceLink: '', assignee: '', claimedAt: null, createdAt: '2026-12-28 10:00:00', note: '', publishStatus: null, images: ['https://cdn/2.jpg'] },
  { id: 'p-high', title: '高分商品', sku: 'SKU-HIGH', status: 'unpublished', group: '未分组', category: '玩具', price: 30, currency: 'CNY', store: '店', sourcePrice: null, sourceId: '', sourceName: '', sourceLink: '', assignee: '', claimedAt: null, createdAt: '2026-12-28 10:00:00', note: '', publishStatus: null, images: ['https://cdn/3.jpg'] },
]

function baseCard(productId: string, score: number, overrides: Partial<CollectScoreCard> = {}): CollectScoreCard {
  return {
    productId,
    previewVersion: 'collect-content-score/v1+ozon-content-rating/§7',
    score,
    grade: { level: score >= 80 ? 'high' : score >= 40 ? 'basic' : 'low', label: score >= 80 ? '高' : score >= 40 ? '基础' : '低' },
    groups: [
      { key: 'media', name: '图片和视频', points: Math.min(45, score * 0.45), maxPoints: 45, percent: Math.round(Math.min(100, score * 1) * 10) / 10 },
      { key: 'text', name: '描述和富文本描述', points: Math.min(25, score * 0.25), maxPoints: 25, percent: Math.min(100, score) },
      { key: 'other_attributes', name: '其他属性', points: Math.max(0, score - Math.min(45, score * 0.45) - Math.min(25, score * 0.25)), maxPoints: 30, percent: Math.min(100, score) },
    ],
    attributes: { filled: 2, total: 9, ratio: 0.2222, missingRequired: [{ id: 8229, name: '类型' }], missingScored: [{ id: 4975, name: '材料' }, { id: 22576, name: '抗压玩具类型' }] },
    gaps: [],
    blockers: [],
    mediaLimited: false,
    media: { imageCount: 8, hasVideo: true, imageTarget: 8, missingImages: 0, videoMissing: false, limited: false, note: '图片与视频已满足满分条件' },
    schemaStatus: 'ready',
    schemaNote: '类目属性已就绪',
    text: { descriptionLength: 150, hasRichContent: false, tier: 'ok' },
    officialScoring: false,
    note: '未上架预估：按 Ozon 内容评分规则本地估算',
    ...overrides,
  }
}

const cards: CollectScoreCard[] = [
  baseCard('p-low', 35, {
    score: 35,
    grade: { level: 'low', label: '低' },
    schemaStatus: 'missing_schema',
    schemaNote: '待补类目：本地缺少类目属性定义',
    attributes: { filled: 0, total: 0, ratio: 0, missingRequired: [], missingScored: [], estimated: false },
    groups: [
      { key: 'media', name: '图片和视频', points: 22.5, maxPoints: 45, percent: 50 },
      { key: 'text', name: '描述和富文本描述', points: 12.5, maxPoints: 25, percent: 50 },
      { key: 'other_attributes', name: '其他属性', points: 0, maxPoints: 30, percent: 0 },
    ],
    gaps: [{ id: 'other_attributes.schema', module: 'other_attributes', label: '待补类目：本地缺少类目属性定义：无法确定属性计分分母', deltaPoints: 0, auto: false }],
    media: { imageCount: 5, hasVideo: false, imageTarget: 8, missingImages: 3, videoMissing: true, limited: true, note: '图片/视频不足：图片/视频生成待接入影策，本次仅提示缺口' },
    mediaLimited: true,
  }),
  baseCard('p-mid', 77.5, {
    grade: { level: 'basic', label: '基础' },
    groups: [
      { key: 'media', name: '图片和视频', points: 22.5, maxPoints: 45, percent: 50 },
      { key: 'text', name: '描述和富文本描述', points: 25, maxPoints: 25, percent: 100 },
      { key: 'other_attributes', name: '其他属性', points: 30, maxPoints: 30, percent: 100 },
    ],
    gaps: [
      { id: 'media.images', module: 'media', label: '图片不足：当前 5 张，下一档需 8 张（还差 3 张，+4.5 分）', deltaPoints: 4.5, auto: false, action: 'generate_images' },
      { id: 'media.video', module: 'media', label: '缺少视频：补充 1 个商品视频可 +18 分', deltaPoints: 18, auto: false, action: 'generate_video' },
    ],
    media: { imageCount: 5, hasVideo: false, imageTarget: 8, missingImages: 3, videoMissing: true, limited: true, note: '图片/视频不足：图片/视频生成待接入影策，本次仅提示缺口' },
    mediaLimited: true,
    blockers: ['缺少商品视频', '必须属性「类型」未填写'],
    attributes: { filled: 9, total: 9, ratio: 1, missingRequired: [], missingScored: [] },
  }),
  baseCard('p-high', 85, {
    grade: { level: 'high', label: '高' },
    groups: [
      { key: 'media', name: '图片和视频', points: 45, maxPoints: 45, percent: 100 },
      { key: 'text', name: '描述和富文本描述', points: 25, maxPoints: 25, percent: 100 },
      { key: 'other_attributes', name: '其他属性', points: 15, maxPoints: 30, percent: 50 },
    ],
    gaps: [{ id: 'other_attributes.fill', module: 'other_attributes', label: '属性不足：已填 7/9', deltaPoints: 15, auto: true }],
  }),
]

function setupHttp() {
  mocks.http.get.mockImplementation(async (url: string) => {
    if (url === '/api/products') return { data: { list: rows, total: rows.length } }
    if (url === '/api/products/stats') return { data: { stats: { unpublished: rows.length }, total: rows.length } }
    return { data: {} }
  })
  mocks.http.post.mockImplementation(async (url: string) => {
    if (url === '/api/catalog/content-scores') {
      return {
        data: {
          items: cards,
          missingIds: [],
          previewVersion: 'collect-content-score/v1+ozon-content-rating/§7',
        },
      }
    }
    return { data: {} }
  })
}

function mountView() {
  return mount(CollectView, {
    attachTo: document.body,
    global: { stubs: { Plus: true, RefreshCw: true, Search: true, Trash2: true } },
  })
}

describe('CollectView 属性评分环与评分详情', () => {
  let wrapper: ReturnType<typeof mountView> | null = null

  beforeEach(() => {
    vi.clearAllMocks()
    mocks.route.query = {}
    setupHttp()
  })
  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    document.body.innerHTML = ''
  })

  it('评分颜色/小数格式口径：<40 红、40–79.9 橙、≥80 绿，1 位小数估算分', () => {
    expect(collectScoreColor(39.9)).toBe('#c73535')
    expect(collectScoreColor(40)).toBe('#d98200')
    expect(collectScoreColor(79.9)).toBe('#d98200')
    expect(collectScoreColor(80)).toBe('#16803c')
    expect(collectScoreTone(35)).toBe('low')
    expect(collectScoreTone(77.5)).toBe('mid')
    expect(collectScoreTone(80)).toBe('high')
    expect(formatCollectScore(77.5)).toBe('77.5')
    expect(formatCollectScore(80)).toBe('80')
    expect(formatCollectScore(null)).toBe('—')
  })

  it('列表批量预估 POST 一次，三档评分环展示对应颜色与数值', async () => {
    wrapper = mountView()
    await flushPromises()

    const scoreCalls = mocks.http.post.mock.calls.filter(([url]) => url === '/api/catalog/content-scores')
    expect(scoreCalls).toHaveLength(1)
    expect(scoreCalls[0][1]).toEqual({ productIds: ['p-low', 'p-mid', 'p-high'] })

    const tableRows = wrapper.findAll('tbody tr')
    expect(tableRows).toHaveLength(3)

    const lowRing = tableRows[0].find('.score-ring')
    const midRing = tableRows[1].find('.score-ring')
    const highRing = tableRows[2].find('.score-ring')
    expect(lowRing.attributes('data-tone')).toBe('low')
    expect(lowRing.find('.ring-num').text()).toBe('35')
    expect(lowRing.find('.ring-value').attributes('style')).toContain('rgb(199, 53, 53)')
    expect(midRing.attributes('data-tone')).toBe('mid')
    expect(midRing.find('.ring-num').text()).toBe('77.5')
    expect(midRing.find('.ring-value').attributes('style')).toContain('rgb(217, 130, 0)')
    expect(highRing.attributes('data-tone')).toBe('high')
    expect(highRing.find('.ring-num').text()).toBe('85')
    expect(highRing.find('.ring-value').attributes('style')).toContain('rgb(22, 128, 60)')
  })

  it('点击评分环打开详情弹窗：三模块、缺口、阻断项、预估声明与媒体限制说明，无虚假生成按钮', async () => {
    wrapper = mountView()
    await flushPromises()

    const midRing = wrapper.findAll('tbody tr')[1].find('.score-ring')
    await midRing.trigger('click')
    await flushPromises()

    const dialog = wrapper.find('.content-score-dialog')
    expect(dialog.exists()).toBe(true)
    const text = dialog.text()
    expect(text).toContain('未上架预估，仅按 Ozon 内容评分规则估算')
    expect(text).toContain('非 Ozon 官方评分')
    expect(text).toContain('中分商品')

    const groups = dialog.findAll('.score-group')
    expect(groups).toHaveLength(3)
    expect(groups[0].attributes('data-group')).toBe('media')
    expect(groups[0].text()).toContain('图片和视频')
    expect(groups[0].text()).toContain('22.5')
    expect(groups[0].text()).toContain('/ 45')
    expect(groups[1].text()).toContain('描述和富文本描述')
    expect(groups[1].text()).toContain('25')
    expect(groups[2].text()).toContain('其他属性')
    expect(groups[2].text()).toContain('30')

    expect(text).toContain('图片不足：当前 5 张，下一档需 8 张')
    expect(text).toContain('缺少视频：补充 1 个商品视频可 +18 分')
    expect(text).toContain('缺少商品视频')
    expect(text).toContain('必须属性「类型」未填写')
    expect(dialog.findAll('.blocker-item')).toHaveLength(2)

    const media = dialog.find('.media-shortfall')
    expect(media.exists()).toBe(true)
    expect(media.text()).toContain('图片：5 / 8 张')
    expect(media.text()).toContain('缺少视频')
    expect(media.text()).toContain('图片/视频生成待接入影策')
    // 不提供虚假的图片/视频生成按钮
    const buttonTexts = dialog.findAll('button').map(btn => btn.text())
    expect(buttonTexts.some(label => label.includes('生成图片') || label.includes('生成视频'))).toBe(false)

    // 关闭弹窗
    await dialog.find('.icon-close').trigger('click')
    await flushPromises()
    expect(wrapper.find('.content-score-dialog').exists()).toBe(false)

    // 待补类目降级展示
    await wrapper.findAll('tbody tr')[0].find('.score-ring').trigger('click')
    await flushPromises()
    const lowDialog = wrapper.find('.content-score-dialog')
    expect(lowDialog.find('.schema-warning').text()).toContain('待补类目')
    expect(lowDialog.text()).toContain('属性分按 0 计')
    expect(lowDialog.text()).toContain('已填 0 / 0')

    await lowDialog.find('.icon-close').trigger('click')
    await flushPromises()
    expect(wrapper.find('.content-score-dialog').exists()).toBe(false)
  })
})
