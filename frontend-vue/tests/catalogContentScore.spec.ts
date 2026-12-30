import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  toast: vi.fn(),
  route: { query: {} as Record<string, string> },
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))
vi.mock('vue-router', () => ({ useRoute: () => mocks.route, useRouter: () => ({ push: () => undefined }) }))
vi.mock('@/legacy/collect/adapter', () => ({ installLegacyApi: () => undefined }))
vi.mock('@/legacy/collect/loader', () => ({ loadLegacyCollect: () => Promise.resolve() }))

import CollectView from '../src/modules/catalog/views/CollectView.vue'
import ContentScoreDialog from '../src/modules/catalog/components/ContentScoreDialog.vue'
import {
  collectScoreColor,
  collectScoreTone,
  displaySuggestionValue,
  formatCollectScore,
  richLayoutLabel,
  summarizeRichContentValue,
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

  it('文本 rich_or_length 缺口给出富内容入口并可直接打开 AI 丰富信息弹窗', async () => {
    const richCard = baseCard('p-high', 60, {
      score: 60,
      grade: { level: 'basic', label: '基础' },
      text: { descriptionLength: 680, hasRichContent: false, tier: 'long' },
      gaps: [
        {
          id: 'text.rich_or_length',
          module: 'text',
          code: 'text.rich_or_length',
          label: '描述超过 500 字符且无富内容：当前 680 字符；补充富内容或精简至 101–500 字可 +12.5 分',
          current: 680,
          target: 500,
          deltaPoints: 12.5,
          action: 'rich_text_builder',
          auto: true,
        },
      ],
    })
    mocks.http.post.mockImplementation(async (url: string) => {
      if (url === '/api/catalog/content-scores') {
        return { data: { items: [cards[0], cards[1], richCard], missingIds: [] } }
      }
      return { data: {} }
    })
    wrapper = mountView()
    await flushPromises()
    await wrapper.findAll('tbody tr')[2].find('.score-ring').trigger('click')
    await flushPromises()

    const scoreDialog = wrapper.find('.content-score-dialog')
    expect(scoreDialog.exists()).toBe(true)
    expect(scoreDialog.find('.gap-rich-hint').text()).toContain('+12.5 分')
    expect(scoreDialog.find('.gap-rich-hint').text()).toContain('下方「AI 丰富信息」')
    expect(scoreDialog.find('.gap-rich-btn').exists()).toBe(false)
    expect(scoreDialog.find('.score-optimize-btn').exists()).toBe(false)
    const aiButtons = scoreDialog.findAll('button').filter(btn => btn.text().includes('AI'))
    expect(aiButtons).toHaveLength(1)
    expect(aiButtons[0].classes()).toContain('score-enrich-btn')
    expect(aiButtons[0].text()).toBe('AI 丰富信息')
    await aiButtons[0].trigger('click')
    await flushPromises()

    expect(wrapper.find('.content-score-dialog').exists()).toBe(false)
    const enrichDialog = wrapper.find('.enrichment-dialog')
    expect(enrichDialog.exists()).toBe(true)
    expect(enrichDialog.text()).toContain('已选 1 个采集箱商品')
    expect(enrichDialog.find('h2').text()).toBe('AI 丰富信息')
    expect((enrichDialog.find('.allow-rich-toggle').element as HTMLInputElement).checked).toBe(true)
    expect((enrichDialog.find('.replace-rich-toggle').element as HTMLInputElement).checked).toBe(false)
  })

  it('101–500 字符无富内容时仅提示富内容不加分，不展示误导性入口', async () => {
    const midCard = baseCard('p-mid', 70, {
      score: 70,
      text: { descriptionLength: 320, hasRichContent: false, tier: 'ok' },
      gaps: [],
    })
    const dialog = mount(ContentScoreDialog, {
      attachTo: document.body,
      props: {
        visible: true,
        product: { id: 'p-mid', title: '中分商品' },
        card: midCard,
      },
    })
    await flushPromises()
    const note = dialog.find('.text-rich-note')
    expect(note.exists()).toBe(true)
    expect(note.text()).toContain('101–500')
    expect(note.text()).toContain('不会增加本项分数')
    expect(note.text()).toContain('默认开启')
    expect(dialog.find('.gap-rich-btn').exists()).toBe(false)
    expect(dialog.text()).not.toContain('+12.5')
    dialog.unmount()
  })

  it('校准分母与官方缓存/可选属性分开展示，不把非计分字段混入计分缺口', async () => {
    const calibratedCard = baseCard('p-cal', 77.5, {
      score: 77.5,
      scoringSource: 'calibrated_estimate',
      officialGroupsUsed: false,
      attributes: {
        filled: 9,
        total: 12,
        ratio: 0.75,
        estimated: true,
        scoringSource: 'calibrated_estimate',
        basisNote: '未上架预估（校准）：按类目属性定义排除系统/媒体/文档/服务/合规等非计分字段',
        missingRequired: [],
        missingScored: [{ id: 4384, name: '配套' }],
        missingBaseline: [{ id: 8229, name: '类型', baseline: true, reason: '发布默认/系统字段（不计作提分属性）' }],
        optionalMissing: [{ id: 22232, name: 'HS 编码' }],
      },
      optionalAttributeCount: 16,
      optionalAttributes: [
        { id: 22232, name: 'HS 编码', reason: '合规字段，禁止 AI/自动填充' },
        { id: 12748, name: '电池片数量', reason: '非计分属性，仅作信息完善' },
      ],
    })
    const calibrated = mount(ContentScoreDialog, {
      attachTo: document.body,
      props: { visible: true, product: { id: 'p-cal', title: '校准商品' }, card: calibratedCard },
    })
    await flushPromises()
    const calText = calibrated.text()
    expect(calText).toContain('未上架预估（校准）')
    expect(calText).toContain('非 Ozon 官方评分')
    expect(calText).toContain('（未上架预估（校准），非官方口径）')
    expect(calText).toContain('未填计分属性：')
    expect(calText).toContain('配套')
    expect(calText).toContain('发布默认 / 系统字段（不计入提分）：')
    expect(calText).toContain('可选 / 信息完善（非计分，16 项）')
    expect(calText).toContain('HS 编码')
    expect(calibrated.find('.missing-chip.optional').exists()).toBe(true)
    calibrated.unmount()

    const officialCard = baseCard('p-off', 62.5, {
      score: 62.5,
      scoringSource: 'official_groups',
      officialGroupsUsed: true,
      attributes: {
        filled: 9,
        total: 12,
        ratio: 0.75,
        estimated: false,
        scoringSource: 'official_groups',
        officialRating: 50,
        officialWeight: 30,
        officialPoints: 15,
        missingRequired: [],
        missingScored: [{ id: 4384, name: '配套' }],
        missingBaseline: [],
        optionalMissing: [{ id: 8789, name: 'PDF文件名称' }],
      },
      optionalAttributeCount: 1,
      optionalAttributes: [{ id: 8789, name: 'PDF文件名称', reason: '非计分/信息完善字段' }],
    })
    const official = mount(ContentScoreDialog, {
      attachTo: document.body,
      props: { visible: true, product: { id: 'p-off', title: '官方缓存商品' }, card: officialCard },
    })
    await flushPromises()
    const offText = official.text()
    expect(offText).toContain('本店已同步的 Ozon 官方评分缓存（other_attributes）')
    expect(offText).toContain('（官方评分缓存 other_attributes）')
    expect(offText).not.toContain('（未上架预估（校准），非官方口径）')
    expect(offText).toContain('PDF文件名称')
    official.unmount()
  })

  it('richContent 展示摘要而非裸 JSON，布局可读', () => {
    const paired = JSON.stringify({
      version: 0.3,
      content: [{
        widgetName: 'raShowcase',
        type: 'chess',
        blocks: [{ title: 'A', text: 'B' }, { title: 'C', text: 'D' }],
      }],
    })
    expect(displaySuggestionValue(paired, 'richContent')).toBe('V03 富内容：2 块 / 2 张原图')
    expect(displaySuggestionValue(paired)).toBe('V03 富内容：2 块 / 2 张原图')
    expect(displaySuggestionValue({
      version: 0.3,
      content: [{ widgetName: 'raTextBlock', title: 'A', text: 'B' }],
    }, 'richContent')).toBe('V03 富内容：1 块纯文本')
    expect(summarizeRichContentValue('V03 富内容：2 块')).toBe('')
    expect(summarizeRichContentValue('not-json')).toBe('')
    expect(richLayoutLabel('chess')).toContain('棋盘')
    expect(richLayoutLabel('roll')).toContain('滚动')
    expect(richLayoutLabel('text')).toContain('纯文本')
  })
})
