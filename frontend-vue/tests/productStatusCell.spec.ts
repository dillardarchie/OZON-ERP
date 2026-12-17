import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn() },
  toast: vi.fn(),
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))

import ProductStatusCell from '../src/modules/online-products/components/ProductStatusCell.vue'

function makeItem(overrides: Record<string, unknown> = {}) {
  return {
    id: 1,
    status: 'onsale',
    statusLabel: '在售中',
    statusCheckedAt: '2026-12-17 10:05:00',
    statusStale: false,
    staleReason: '',
    issues: [],
    issueLevel: 'none',
    issueCount: 0,
    statusSyncError: '',
    ozonStatus: 'active',
    statusDetail: {
      rawStatus: 'active',
      statusUpdatedAt: '2026-12-16T12:45:00Z',
      checkedAt: '2026-12-17 10:05:00',
      stale: false,
      visibility: { hasPrice: true, hasStock: true },
      availabilities: [{ sku: 123, availability: 'AVAILABLE', availabilityLabel: '可售', reasons: [] }],
    },
    ...overrides,
  }
}

const errorItem = makeItem({
  id: 2,
  status: 'error',
  statusLabel: '错误',
  issueLevel: 'error',
  issueCount: 1,
  issues: [{
    level: 'error',
    levelLabel: '错误',
    code: 'UNKNOWN_CODE',
    hintCode: 'UNKNOWN_HINT',
    field: 'primary_image',
    attributeId: 4194,
    state: 'pending',
    titleZh: '图片',
    descriptionZh: null,
    suggestionZh: '核对主图/轮播图是否清晰、与商品一致且符合 Ozon 图片规范；修改后重新提交并同步状态',
    localized: false,
    original: { message: 'Ошибка изображения', description: 'Описание ошибки', params: [] },
    originalRaw: { code: 'UNKNOWN_CODE', texts: { message: 'Ошибка изображения' } },
  }],
})

const warningItem = makeItem({
  id: 3,
  status: 'onsale',
  statusLabel: '在售中',
  issueLevel: 'warning',
  issueCount: 1,
  issues: [{
    level: 'warning',
    levelLabel: '待修改',
    code: 'WARN_CODE',
    field: 'images',
    titleZh: '图片',
    descriptionZh: null,
    suggestionZh: '核对主图/轮播图是否清晰、与商品一致且符合 Ozon 图片规范；修改后重新提交并同步状态',
    localized: false,
    original: { message: 'Проверьте изображение', description: '', params: [] },
  }],
})

const notUpdatedItem = makeItem({
  id: 4,
  status: 'not_updated',
  statusLabel: '未更新',
  statusCheckedAt: null,
  statusStale: true,
  staleReason: '尚未同步商品状态',
  issueLevel: '',
  issueCount: 0,
  statusDetail: { rawStatus: '', checkedAt: null, stale: true, staleReason: '尚未同步商品状态', availabilities: [] },
})

function mountCell(item = makeItem(), options: Record<string, unknown> = {}) {
  return mount(ProductStatusCell, {
    props: { item, ...options },
    attachTo: document.body,
  })
}

function popoverText(): string {
  return document.querySelector('.status-issue-pop')?.textContent || ''
}

describe('ProductStatusCell 状态与问题徽章', () => {
  let wrappers: ReturnType<typeof mount>[] = []
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.http.post.mockResolvedValue({ data: {} })
    wrappers = []
  })
  afterEach(() => {
    wrappers.forEach((w) => w.unmount())
    wrappers = []
    document.body.innerHTML = ''
  })

  it('错误/待修改/in在售中/审核中/未更新均渲染中文徽章与问题计数', async () => {
    const errorWrapper = mountCell(errorItem)
    wrappers.push(errorWrapper)
    expect(errorWrapper.find('.ps-badge').text()).toBe('错误')
    expect(errorWrapper.find('.ps-issue-badge.error').text()).toBe('错误 1')

    const warningWrapper = mountCell(warningItem)
    wrappers.push(warningWrapper)
    expect(warningWrapper.find('.ps-badge').text()).toBe('在售中')
    expect(warningWrapper.find('.ps-issue-badge.warning').text()).toBe('待修改 1')
    expect(warningWrapper.find('.ps-badge.s-onsale').exists()).toBe(true)

    const reviewingWrapper = mountCell(makeItem({ id: 5, status: 'reviewing', statusLabel: '审核中' }))
    wrappers.push(reviewingWrapper)
    expect(reviewingWrapper.find('.ps-badge').text()).toBe('审核中')

    const onsaleWrapper = mountCell(makeItem())
    wrappers.push(onsaleWrapper)
    expect(onsaleWrapper.find('.ps-badge').text()).toBe('在售中')
    expect(onsaleWrapper.find('.ps-issue-badge').exists()).toBe(false)

    const staleWrapper = mountCell(notUpdatedItem)
    wrappers.push(staleWrapper)
    expect(staleWrapper.find('.ps-badge').text()).toBe('未更新')
    // 主徽章已是「未更新」时不再渲染第二个同名徽章（去重）
    expect(staleWrapper.find('.ps-stale-badge').exists()).toBe(false)
    await staleWrapper.find('.status-cell-trigger').trigger('click')
    await nextTick()
    expect(document.querySelector('.sic-stale-tag')).toBeNull()
    document.body.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()
    // 主徽章为其它状态且快照过期时仍保留 p28 的「未更新」提示
    const staleOnsale = mountCell(makeItem({
      id: 6, status: 'onsale', statusLabel: '在售中', statusCheckedAt: '2026-12-17 10:00:00', statusStale: true,
      staleReason: '状态快照已过期',
    }))
    wrappers.push(staleOnsale)
    expect(staleOnsale.find('.ps-badge').text()).toBe('在售中')
    expect(staleOnsale.find('.ps-stale-badge').text()).toBe('未更新')
  })

  it('悬停 150ms 打开 Teleport 中文气泡：标题/建议/Ozon 原文可见，Esc 与滚动关闭并回焦', async () => {
    vi.useFakeTimers()
    try {
      const wrapper = mountCell(errorItem)
      wrappers.push(wrapper)
      const trigger = wrapper.find('.status-cell-trigger')
      await trigger.trigger('mouseenter')
      expect(document.querySelector('.status-issue-pop')).toBeNull()
      vi.advanceTimersByTime(150)
      await nextTick()
      expect(document.querySelector('.status-issue-pop')).not.toBeNull()
      const text = popoverText()
      expect(text).toContain('错误 · 错误 1')
      expect(text).toContain('图片')
      expect(text).toContain('核对主图/轮播图')
      expect(text).toContain('Ошибка изображения')
      expect(text).toContain('平台状态更新 12-16 12:45')
      expect(text).toContain('ERP 同步 12-17 10:05')

      // 展开诊断信息
      const diagBtn = document.querySelector('.sic-diag-toggle') as HTMLButtonElement
      diagBtn.click()
      await nextTick()
      expect(popoverText()).toContain('UNKNOWN_CODE')
      expect(popoverText()).toContain('attribute_id：4194')

      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
      await nextTick()
      expect(document.querySelector('.status-issue-pop')).toBeNull()
      expect(document.activeElement).toBe(trigger.element)

      // 聚焦立即打开；滚动关闭
      await trigger.trigger('focus')
      await nextTick()
      expect(document.querySelector('.status-issue-pop')).not.toBeNull()
      window.dispatchEvent(new Event('scroll'))
      await nextTick()
      expect(document.querySelector('.status-issue-pop')).toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })

  it('点击固定，点击外部关闭', async () => {
    const wrapper = mountCell(warningItem)
    wrappers.push(wrapper)
    await wrapper.find('.status-cell-trigger').trigger('click')
    await nextTick()
    expect(document.querySelector('.status-issue-pop')).not.toBeNull()
    expect(popoverText()).toContain('平台标记为非阻断，商品仍可售')
    expect(popoverText()).toContain('待修改 1')
    document.body.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()
    expect(document.querySelector('.status-issue-pop')).toBeNull()
  })

  it('未知 code 不编造具体原因，仅展示字段级中文标题/建议与 Ozon 原文', async () => {
    const wrapper = mountCell(errorItem)
    wrappers.push(wrapper)
    await wrapper.find('.status-cell-trigger').trigger('click')
    await nextTick()
    const text = popoverText()
    expect(text).toContain('图片')
    expect(text).toContain('Ошибка изображения')
    expect(text).not.toContain('原因：')
    expect(text).not.toContain('您编辑了卡片')
    expect(text).not.toContain('为其创建新卡')
  })

  it('气泡内“同步本商品状态”调用 POST /{id}/sync-status 并 emit updated', async () => {
    const updated = { ...warningItem, issueLevel: 'none', issueCount: 0, issues: [] }
    mocks.http.post.mockResolvedValue({ data: updated })
    const wrapper = mountCell(warningItem)
    wrappers.push(wrapper)
    await wrapper.find('.status-cell-trigger').trigger('click')
    await nextTick()
    const syncBtn = document.querySelector('.sic-sync') as HTMLButtonElement
    expect(syncBtn).toBeTruthy()
    syncBtn.click()
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledWith('/api/online-products/3/sync-status')
    const emitted = wrapper.emitted('updated')
    expect(emitted).toBeTruthy()
    expect((emitted![0][0] as { issueLevel: string }).issueLevel).toBe('none')
    expect(mocks.toast).toHaveBeenCalled()
  })

  it('inline 模式直接渲染内容且不产生 Teleport 气泡', async () => {
    const wrapper = mountCell(warningItem, { presentation: 'inline' })
    wrappers.push(wrapper)
    expect(document.querySelector('.status-issue-pop')).toBeNull()
    const text = wrapper.text()
    expect(text).toContain('在售中 · 待修改 1')
    expect(text).toContain('图片')
    expect(text).toContain('建议：')
    expect(text).toContain('Проверьте изображение')
    expect(wrapper.find('.sic-view-detail').exists()).toBe(false)
    // 内联仍可同步
    mocks.http.post.mockResolvedValue({ data: { ...warningItem, id: 3 } })
    await wrapper.find('.sic-sync').trigger('click')
    await flushPromises()
    expect(mocks.http.post).toHaveBeenCalledWith('/api/online-products/3/sync-status')
  })
})
