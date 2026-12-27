import { nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  toast: vi.fn(),
  router: { push: vi.fn() },
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))
vi.mock('vue-router', () => ({ useRouter: () => mocks.router }))

import SelectionView from '../src/modules/selection/views/SelectionView.vue'
import {
  CATALOG_WAIT_VERIFICATION_MESSAGE,
  describeCatalogImportProgress,
  describeCatalogImportResult,
  isCompleteCatalogProduct,
  type CatalogImportJob,
  type CatalogImportResult,
} from '../src/modules/selection/importFeedback'

const ROW = {
  id: 'asset-338745587',
  title: 'Шарики Ньютона (9 х 9 х 7,5 см)',
  competitor_sku: '338745587',
  category: '玩具',
  task_id: 'task-1',
  product_url: 'https://www.ozon.ru/product/338745587/',
  image_url: 'https://cdn.example/cover.jpg',
  current_price_rub: 750,
  follow_min_price_rub: 800,
  purchase_price_cny: 5.25,
  domestic_freight_cny: 2,
  suggested_price_rub: 750,
  profit_cny: 20,
  commission_rate: 0.1,
  profit_rate: 0.2,
  cny_to_rub: 12.5,
  commission_fee_cny: 5,
  freight_cny: 3,
  last_mile_fee_cny: 2,
  ad_fee_cny: 1,
  other_fee_cny: 1,
  label_fee_cny: 0,
  follow_seller_count: 3,
  competitor_dimensions: {},
  supplier_package: {},
  selected_source: null,
  inquiry_status: '未询盘',
  reply_status: '未回盘',
  is_favorite: 0,
  listing_success_count: 0,
  listing_pending_count: 0,
  listing_total_count: 0,
  listing_fail_reason: null,
  catalog_status: null,
  version: 1,
  observed_at: '2026-12-25T00:00:00Z',
}

const COLLECT_MODE_KEY = 'geekozon.selection.collectMode'

function immediateTimeout() {
  vi.spyOn(window, 'setTimeout').mockImplementation(((handler: TimerHandler) => {
    if (typeof handler === 'function') handler()
    return 0
  }) as unknown as typeof window.setTimeout)
}

/** 可手动推进的定时器：用于断言等待验证 banner 出现/消失以及无定时器泄漏。 */
function installManualTimers() {
  const timers = new Map<number, () => void>()
  let nextId = 1
  vi.spyOn(window, 'setTimeout').mockImplementation(((handler: TimerHandler) => {
    const id = nextId++
    if (typeof handler === 'function') timers.set(id, handler as () => void)
    return id
  }) as unknown as typeof window.setTimeout)
  vi.spyOn(window, 'clearTimeout').mockImplementation(((id: number) => {
    timers.delete(id)
  }) as typeof window.clearTimeout)
  return {
    pending: () => timers.size,
    async tick() {
      const entry = timers.entries().next().value as [number, () => void] | undefined
      if (!entry) return false
      timers.delete(entry[0])
      entry[1]()
      await flushPromises()
      await nextTick()
      return true
    },
  }
}

function setupGets(jobsQueue?: CatalogImportJob[]) {
  const queue = jobsQueue ? [...jobsQueue] : null
  mocks.http.get.mockImplementation(async (url: string) => {
    if (url === '/api/selection/assets') return { data: { list: [ROW], total: 1 } }
    if (url === '/api/selection/filter-options') return { data: { tasks: [], categories: [], connectors: [] } }
    if (url.startsWith('/api/jobs/') && queue) return { data: queue.length > 1 ? queue.shift()! : queue[0] }
    return { data: {} }
  })
}

async function mountView() {
  const wrapper = mount(SelectionView, { global: { stubs: { Teleport: true } } })
  await flushPromises()
  const checkbox = wrapper.find('input[type="checkbox"][aria-label="选择 338745587"]')
  expect(checkbox.exists()).toBe(true)
  await checkbox.trigger('change')
  return wrapper
}

type ViewWrapper = Awaited<ReturnType<typeof mountView>>

function findImportButton(wrapper: ViewWrapper) {
  const button = wrapper.findAll('button').find((item) => {
    const text = item.text()
    return ['导入采集箱', '补全导入中', '标签页采集中', '等待人工验证'].some((label) => text.includes(label))
  })
  expect(button).toBeTruthy()
  return button!
}

async function openImportDialog(wrapper: ViewWrapper) {
  await findImportButton(wrapper).trigger('click')
  await nextTick()
  expect(wrapper.find('.collect-mode-dialog').exists()).toBe(true)
}

function startButton(wrapper: ViewWrapper) {
  const button = wrapper.findAll('.collect-mode-dialog button').find((item) => item.text() === '开始导入')
  expect(button).toBeTruthy()
  return button!
}

async function chooseMode(wrapper: ViewWrapper, label: string) {
  const card = wrapper.findAll('.collect-mode-card').find((item) => item.text().includes(label))
  expect(card).toBeTruthy()
  await card!.trigger('click')
  await nextTick()
}

async function confirmImport(wrapper: ViewWrapper) {
  await startButton(wrapper).trigger('click')
  await flushPromises()
  await nextTick()
}

let jobResult: CatalogImportResult = {}

async function runImport(result: CatalogImportResult) {
  jobResult = result
  setupGets([{ status: 'completed', result: jobResult }])
  mocks.http.post.mockResolvedValue({ data: { status: 'queued', jobId: 'job-1', total: 1 } })

  immediateTimeout()
  const wrapper = await mountView()
  await openImportDialog(wrapper)
  await chooseMode(wrapper, '独立浏览器')
  await confirmImport(wrapper)
  await flushPromises()
  await flushPromises()
  return wrapper
}

function lastResultToast() {
  const calls = mocks.toast.mock.calls
  expect(calls.length).toBeGreaterThan(0)
  return calls[calls.length - 1] as [string, string]
}

describe('describeCatalogImportResult 纯函数', () => {
  it('全部跳过时返回错误提示并带具体原因', () => {
    const feedback = describeCatalogImportResult({
      converted: 0,
      skipped: 1,
      products: [],
      skippedProducts: [
        { assetId: 'a1', sku: '338745587', status: 'blocked', reason: 'Ozon 反爬挑战页拦截（页面标题: Antibot Challenge Page）' },
      ],
    })
    expect(feedback.type).toBe('error')
    expect(feedback.message).toContain('导入失败')
    expect(feedback.message).toContain('已跳过 1 款')
    expect(feedback.message).toContain('Ozon 反爬挑战页拦截')
    expect(feedback.message).not.toContain('已自动补全')
    expect(feedback.message).not.toContain('已成功导入')
  })

  it('多个跳过原因去重并截断展示', () => {
    const longReason = '很长的原因'.repeat(30)
    const feedback = describeCatalogImportResult({
      converted: 0,
      skipped: 3,
      skippedProducts: [
        { sku: '1', reason: '原因A' },
        { sku: '2', reason: '原因A' },
        { sku: '3', reason: longReason },
        { sku: '4', reason: '原因C' },
      ],
    })
    expect(feedback.type).toBe('error')
    expect(feedback.message).toContain('原因A')
    expect(feedback.message).toContain('等 3 项原因')
    expect(feedback.message).toContain('…；')
    expect(feedback.message).not.toContain(longReason)
  })

  it('保留 blocked/timeout 等后端中文跳过原因原文', () => {
    const feedback = describeCatalogImportResult({
      converted: 0,
      skipped: 2,
      products: [],
      skippedProducts: [
        { sku: '1', status: 'timeout', reason: '等待人工完成 Ozon 验证超时（180 秒）' },
        { sku: '2', status: 'blocked', reason: 'Ozon 反爬挑战页拦截' },
      ],
    })
    expect(feedback.type).toBe('error')
    expect(feedback.message).toContain('等待人工完成 Ozon 验证超时（180 秒）')
    expect(feedback.message).toContain('Ozon 反爬挑战页拦截')
  })

  it('isCompleteCatalogProduct 仅多图且有描述为完整', () => {
    expect(isCompleteCatalogProduct({ imagesCount: 2, hasDescription: true })).toBe(true)
    expect(isCompleteCatalogProduct({ imagesCount: 1, hasDescription: true })).toBe(false)
    expect(isCompleteCatalogProduct({ imagesCount: 5, hasDescription: false })).toBe(false)
    expect(isCompleteCatalogProduct(null)).toBe(false)
  })
})

describe('describeCatalogImportProgress 纯函数', () => {
  it('waiting_verification：返回验证明细并保持等待标记', () => {
    const progress = describeCatalogImportProgress({
      status: 'waiting_verification',
      partial_result: {
        stage: 'waiting_verification',
        processed: 1,
        total: 3,
        currentSku: '111',
        verification: {
          needHuman: true,
          reason: 'antibot_challenge',
          message: '检测到 Ozon 滑块验证，请在标签页中完成',
          sku: '111',
          tabUrl: 'https://www.ozon.ru/product/111/',
        },
      },
    })
    expect(progress.waitingVerification).toBe(true)
    expect(progress.stage).toBe('waiting_verification')
    expect(progress.message).toContain('滑块验证')
    expect(progress.verification).toMatchObject({
      needHuman: true,
      reason: 'antibot_challenge',
      sku: '111',
      tabUrl: 'https://www.ozon.ru/product/111/',
    })
  })

  it('status=running 但 partial_result.stage=waiting_verification 同样视为等待人工验证', () => {
    const progress = describeCatalogImportProgress({
      status: 'running',
      partial_result: { stage: 'waiting_verification', verification: { sku: '222' } },
    })
    expect(progress.waitingVerification).toBe(true)
    expect(progress.verification?.needHuman).toBe(true)
    expect(progress.verification?.sku).toBe('222')
    expect(progress.message).toBe(CATALOG_WAIT_VERIFICATION_MESSAGE)
  })

  it('running 采集进度：生成第 x/y 个商品与 SKU 文案', () => {
    const progress = describeCatalogImportProgress({
      status: 'running',
      partial_result: { stage: 'collecting', processed: 1, total: 3, currentSku: '333' },
    })
    expect(progress.stage).toBe('collecting')
    expect(progress.waitingVerification).toBe(false)
    expect(progress.verification).toBeNull()
    expect(progress.message).toBe('正在采集第 2/3 个商品：SKU 333')
  })

  it('running 阶段优先展示后端 partial_result.message', () => {
    const progress = describeCatalogImportProgress({
      status: 'running',
      partial_result: { stage: 'enriching', message: '正在补全 5 个商品详情' },
    })
    expect(progress.stage).toBe('enriching')
    expect(progress.message).toBe('正在补全 5 个商品详情')
  })

  it('completed：stage=done 且无等待验证', () => {
    const progress = describeCatalogImportProgress({
      status: 'completed',
      result: { converted: 1, skipped: 0, products: [{ imagesCount: 2, hasDescription: true }] },
    })
    expect(progress.stage).toBe('done')
    expect(progress.waitingVerification).toBe(false)
    expect(progress.message).toBe('导入完成')
  })

  it('failed / interrupted：stage=failed 且不误报等待验证', () => {
    const failed = describeCatalogImportProgress({ status: 'failed', error: '浏览器标签页不可用' })
    expect(failed.stage).toBe('failed')
    expect(failed.waitingVerification).toBe(false)
    expect(failed.verification).toBeNull()
    const interrupted = describeCatalogImportProgress({ status: 'interrupted' })
    expect(interrupted.stage).toBe('failed')
    expect(interrupted.waitingVerification).toBe(false)
  })

  it('空 job 不抛错', () => {
    expect(describeCatalogImportProgress(null).stage).toBe('queued')
    expect(describeCatalogImportProgress(undefined).waitingVerification).toBe(false)
  })
})

describe('SelectionView 导入采集箱结果提示', () => {
  beforeEach(() => {
    mocks.toast.mockReset()
    mocks.http.get.mockReset()
    mocks.http.post.mockReset()
    window.localStorage.clear()
    jobResult = {}
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('全部补全失败：错误样式提示跳过数量与原因，不再提示已自动补全', async () => {
    await runImport({
      converted: 0,
      skipped: 1,
      products: [],
      skippedProducts: [
        { assetId: 'asset-338745587', sku: '338745587', status: 'blocked', reason: 'Ozon 反爬挑战页拦截（页面标题: Antibot Challenge Page）' },
      ],
    })
    const [message, type] = lastResultToast()
    expect(type).toBe('error')
    expect(message).toContain('导入失败')
    expect(message).toContain('已跳过 1 款')
    expect(message).toContain('Ozon 反爬挑战页拦截')
    expect(message).not.toContain('已自动补全')
  })

  it('部分成功且商品补全完整：如实展示成功数、跳过数及原因', async () => {
    await runImport({
      converted: 1,
      skipped: 1,
      products: [{ assetId: 'a1', productId: 'p1', imagesCount: 5, hasDescription: true }],
      skippedProducts: [{ assetId: 'a2', sku: '2', status: 'blocked', reason: 'Ozon 反爬挑战页拦截' }],
    })
    const [message, type] = lastResultToast()
    expect(type).toBe('warning')
    expect(message).toContain('已成功导入 1 款商品至采集箱')
    expect(message).toContain('已自动补全买家前台高清图、长描述与标签')
    expect(message).toContain('跳过 1 款')
    expect(message).toContain('Ozon 反爬挑战页拦截')
  })

  it('成功但商品补全不完整：提示补全不完整可稍后重试，不宣称已自动补全', async () => {
    await runImport({
      converted: 1,
      skipped: 0,
      products: [{ assetId: 'a1', productId: 'p1', imagesCount: 1, hasDescription: false }],
      skippedProducts: [],
    })
    const [message, type] = lastResultToast()
    expect(type).toBe('warning')
    expect(message).toContain('补全不完整，可稍后重试导入')
    expect(message).not.toContain('已自动补全')
  })

  it('部分成功但商品补全不完整：同时展示跳过数与原因，不宣称已自动补全', async () => {
    await runImport({
      converted: 1,
      skipped: 1,
      products: [{ assetId: 'a1', productId: 'p1', imagesCount: 1, hasDescription: false }],
      skippedProducts: [{ assetId: 'a2', sku: '2', status: 'partial', reason: '补全不完整，缺少：图片' }],
    })
    const [message, type] = lastResultToast()
    expect(type).toBe('warning')
    expect(message).toContain('补全不完整，可稍后重试导入')
    expect(message).toContain('跳过 1 款')
    expect(message).toContain('补全不完整，缺少：图片')
    expect(message).not.toContain('已自动补全')
  })

  it('全部成功且补全完整：保留原成功提示', async () => {
    await runImport({
      converted: 1,
      skipped: 0,
      products: [{ assetId: 'a1', productId: 'p1', imagesCount: 10, hasDescription: true }],
      skippedProducts: [],
    })
    const [message, type] = lastResultToast()
    expect(type).toBe('success')
    expect(message).toBe('已成功导入 1 款商品至采集箱（已自动补全买家前台高清图、长描述与标签）')
  })
})

describe('SelectionView 采集方式选择与人工验证提示', () => {
  beforeEach(() => {
    mocks.toast.mockReset()
    mocks.http.get.mockReset()
    mocks.http.post.mockReset()
    window.localStorage.clear()
    jobResult = {}
  })

  afterEach(() => {
    vi.restoreAllMocks()
    window.localStorage.clear()
  })

  it('未勾选商品时点击导入采集箱：提示先勾选，不打开弹窗', async () => {
    setupGets()
    const wrapper = mount(SelectionView, { global: { stubs: { Teleport: true } } })
    await flushPromises()
    const button = findImportButton(wrapper)
    expect(button.attributes('disabled')).toBeUndefined()
    await button.trigger('click')
    await nextTick()
    expect(mocks.toast).toHaveBeenCalledWith('请先勾选要导入采集箱的商品', 'error')
    expect(wrapper.find('.collect-mode-dialog').exists()).toBe(false)
    expect(mocks.http.post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('选择弹窗展示两种采集方式、未选择禁用开始，并记住上次选择', async () => {
    setupGets()
    const wrapper = await mountView()
    await openImportDialog(wrapper)
    const dialog = wrapper.find('.collect-mode-dialog')
    expect(dialog.text()).toContain('选择导入采集方式')
    expect(dialog.text()).toContain('独立浏览器（推荐）')
    expect(dialog.text()).toContain('使用后台独立浏览器补全，无需人工操作')
    expect(dialog.text()).toContain('当前登录浏览器标签页')
    expect(dialog.text()).toContain('在当前登录的 Orca 浏览器中新开 Ozon 标签页采集')
    expect(dialog.text()).toContain('如出现滑块验证，请在标签页中人工完成验证')
    expect(startButton(wrapper).attributes('disabled')).toBeDefined()

    // 取消不发起请求
    const cancel = dialog.findAll('button').find((item) => item.text() === '取消')
    await cancel!.trigger('click')
    await nextTick()
    expect(wrapper.find('.collect-mode-dialog').exists()).toBe(false)
    expect(mocks.http.post).not.toHaveBeenCalled()

    // 记住上次选择：再次打开时自动选中并允许开始
    window.localStorage.setItem(COLLECT_MODE_KEY, 'browser_tab')
    await openImportDialog(wrapper)
    const remembered = wrapper.findAll('.collect-mode-card').find((item) => item.text().includes('当前登录浏览器标签页'))
    expect(remembered!.classes()).toContain('selected')
    expect(remembered!.attributes('aria-checked')).toBe('true')
    expect(startButton(wrapper).attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('选择 browser_tab：提交 collectMode，等待验证 banner 出现、通过后切换、完成后消失', async () => {
    const timers = installManualTimers()
    setupGets([
      {
        status: 'waiting_verification',
        partial_result: {
          stage: 'waiting_verification',
          processed: 0,
          total: 1,
          currentSku: '338745587',
          verification: {
            needHuman: true,
            reason: 'antibot_challenge',
            message: '检测到 Ozon 滑块验证，请在标签页中完成',
            sku: '338745587',
            tabUrl: 'https://www.ozon.ru/product/338745587/',
          },
        },
      },
      { status: 'running', partial_result: { stage: 'collecting', processed: 0, total: 1, currentSku: '338745587' } },
      {
        status: 'completed',
        result: {
          converted: 1,
          skipped: 0,
          products: [{ assetId: 'asset-338745587', imagesCount: 3, hasDescription: true }],
          skippedProducts: [],
        },
      },
    ])
    mocks.http.post.mockResolvedValue({ data: { status: 'queued', jobId: 'job-1', total: 1, collectMode: 'browser_tab' } })

    const wrapper = await mountView()
    await openImportDialog(wrapper)
    await chooseMode(wrapper, '当前登录浏览器标签页')
    await confirmImport(wrapper)

    expect(mocks.http.post).toHaveBeenCalledWith('/api/selection/assets/to-catalog', {
      ids: ['asset-338745587'],
      collectMode: 'browser_tab',
    })
    expect(wrapper.find('.collect-mode-dialog').exists()).toBe(false)
    expect(mocks.toast).toHaveBeenCalledWith(
      '已提交 1 款商品，正在当前登录浏览器标签页采集，请留意验证提示',
      'success',
    )
    expect(findImportButton(wrapper).text()).toContain('标签页采集中')
    expect(findImportButton(wrapper).attributes('disabled')).toBeDefined()

    // 第 1 次轮询：waiting_verification → 持久提示条
    expect(await timers.tick()).toBe(true)
    const banner = wrapper.find('.verification-banner')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('请在 Orca 浏览器标签页中完成 Ozon 验证，完成后自动继续')
    expect(banner.text()).toContain('检测到 Ozon 滑块验证')
    expect(banner.text()).toContain('338745587')
    expect(banner.text()).toContain('https://www.ozon.ru/product/338745587/')
    expect(banner.text()).toContain('180 秒')
    expect(banner.findAll('button').some((item) => item.text() === '停止等待')).toBe(true)
    expect(findImportButton(wrapper).text()).toContain('等待人工验证')

    // 第 2 次轮询：running/collecting → 验证已通过，继续采集
    expect(await timers.tick()).toBe(true)
    expect(wrapper.find('.verification-banner.passed').exists()).toBe(true)
    expect(wrapper.find('.verification-banner').text()).toContain('验证已通过，继续采集')
    expect(findImportButton(wrapper).text()).toContain('标签页采集中')

    // 第 3 次轮询：completed → 结果提示、提示条消失、按钮恢复
    expect(await timers.tick()).toBe(true)
    expect(wrapper.find('.verification-banner').exists()).toBe(false)
    const [message, type] = lastResultToast()
    expect(type).toBe('success')
    expect(message).toContain('已成功导入 1 款商品至采集箱')
    expect(findImportButton(wrapper).text()).toBe('导入采集箱')
    expect(timers.pending()).toBe(0)
    wrapper.unmount()
  })

  it('选择独立浏览器（camoufox）：提交 collectMode 并提示后台导入', async () => {
    const timers = installManualTimers()
    setupGets([{ status: 'failed', error: '浏览器标签页不可用，请确认 Orca 正在运行' }])
    mocks.http.post.mockResolvedValue({ data: { status: 'queued', jobId: 'job-1', total: 1, collectMode: 'camoufox' } })

    const wrapper = await mountView()
    await openImportDialog(wrapper)
    await chooseMode(wrapper, '独立浏览器')
    await confirmImport(wrapper)

    expect(mocks.http.post).toHaveBeenCalledWith('/api/selection/assets/to-catalog', {
      ids: ['asset-338745587'],
      collectMode: 'camoufox',
    })
    expect(window.localStorage.getItem(COLLECT_MODE_KEY)).toBe('camoufox')
    expect(mocks.toast).toHaveBeenCalledWith('已提交 1 款商品，后台正在导入…', 'success')

    // 任务失败：展示后端错误并恢复按钮
    expect(await timers.tick()).toBe(true)
    const [message, type] = lastResultToast()
    expect(type).toBe('error')
    expect(message).toContain('浏览器标签页不可用')
    expect(wrapper.find('.verification-banner').exists()).toBe(false)
    expect(findImportButton(wrapper).text()).toBe('导入采集箱')
    expect(findImportButton(wrapper).attributes('disabled')).toBeUndefined()
    expect(timers.pending()).toBe(0)
    wrapper.unmount()
  })

  it('等待验证时点击停止等待：清除提示与定时器，提示后台仍会继续', async () => {
    const timers = installManualTimers()
    setupGets([
      {
        status: 'waiting_verification',
        partial_result: { stage: 'waiting_verification', verification: { sku: '338745587', message: '请完成滑块' } },
      },
    ])
    mocks.http.post.mockResolvedValue({ data: { status: 'queued', jobId: 'job-1', total: 1 } })

    const wrapper = await mountView()
    await openImportDialog(wrapper)
    await chooseMode(wrapper, '当前登录浏览器标签页')
    await confirmImport(wrapper)
    expect(await timers.tick()).toBe(true)
    expect(wrapper.find('.verification-banner').exists()).toBe(true)

    const stop = wrapper.findAll('.verification-banner button').find((item) => item.text() === '停止等待')
    await stop!.trigger('click')
    await flushPromises()
    await nextTick()
    expect(wrapper.find('.verification-banner').exists()).toBe(false)
    expect(mocks.toast).toHaveBeenCalledWith(expect.stringContaining('已停止等待'), 'info')
    expect(findImportButton(wrapper).text()).toBe('导入采集箱')
    expect(timers.pending()).toBe(0)
    wrapper.unmount()
  })

  it('等待验证期间卸载组件会清理轮询定时器', async () => {
    const timers = installManualTimers()
    setupGets([
      {
        status: 'waiting_verification',
        partial_result: { stage: 'waiting_verification', verification: { sku: '338745587' } },
      },
    ])
    mocks.http.post.mockResolvedValue({ data: { status: 'queued', jobId: 'job-1', total: 1 } })

    const wrapper = await mountView()
    await openImportDialog(wrapper)
    await chooseMode(wrapper, '当前登录浏览器标签页')
    await confirmImport(wrapper)
    expect(await timers.tick()).toBe(true)
    expect(timers.pending()).toBe(1)
    wrapper.unmount()
    expect(timers.pending()).toBe(0)
  })
})
