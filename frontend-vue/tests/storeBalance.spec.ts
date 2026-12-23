import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  toast: vi.fn(),
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))
vi.mock('@/shared/toast', () => ({ toast: mocks.toast }))

import StoreView from '../src/modules/store/views/StoreView.vue'

function makeStore(overrides: Record<string, unknown> = {}) {
  return {
    id: 1,
    storeId: '1001',
    alias: 'AI-18',
    currency: 'CNY',
    storeGroup: '默认',
    notifyOn: true,
    authType: 'API授权',
    authStatus: 'active',
    ckStatus: '有效',
    authTime: null,
    todayLimit: 0,
    clientId: 'c1',
    hasApiKey: true,
    apiKey: '******',
    keyExpiresAt: '2027-01-01',
    dailyListingRemain: 1,
    totalListingRemain: 10,
    warehouseCount: 1,
    balanceAmount: 577.72,
    balanceCurrency: 'RUB',
    balanceCnyAmount: 46.22,
    balanceExchangeRate: 12.5,
    balanceRateUpdatedAt: '2026-12-17 09:00:00',
    balanceRateSource: 'pricing_config',
    balanceConvertible: true,
    balancePeriod: '2026-12-15~2026-12-31',
    metricsFetchedAt: '2026-12-17 09:22:00',
    metricsError: null,
    ...overrides,
  }
}

const defaultRate = {
  currencyFrom: 'CNY',
  currencyTo: 'RUB',
  rate: 12.5,
  updatedAt: '2026-12-17 09:00:00',
  source: 'pricing_config',
}

let currentStores: ReturnType<typeof makeStore>[] = []
let currentRate: Record<string, unknown> = { ...defaultRate }
let currentActiveJobs: Array<Record<string, unknown>> = []
type ExtraGetHandler = (url: string) => { data: unknown } | undefined

function makeMetricsJob(overrides: Record<string, unknown> = {}) {
  return {
    jobId: 'job-1',
    scope: 'all',
    storePk: null,
    status: 'running',
    total: 1,
    processed: 0,
    succeeded: 0,
    failed: 0,
    percent: 0,
    error: '',
    result: { targets: [], results: [] },
    createdAt: '2026-12-23 10:00:00',
    startedAt: '2026-12-23 10:00:00',
    finishedAt: '',
    updatedAt: '2026-12-23 10:00:01',
    heartbeatAt: '2026-12-23 10:00:01',
    ...overrides,
  }
}

function setupHttp(extraGet?: ExtraGetHandler) {
  mocks.http.get.mockImplementation(async (url: string) => {
    const extra = extraGet?.(url)
    if (extra !== undefined) return extra
    if (url === '/api/stores') return { data: { list: currentStores.map((store) => ({ ...store })) } }
    if (url === '/api/stores/groups') return { data: ['默认'] }
    if (url === '/api/stores/metrics-refresh-jobs/active') {
      return { data: { items: currentActiveJobs.map((job) => ({ ...job })) } }
    }
    if (url === '/api/pricing/exchange-rate') return { data: { ...currentRate } }
    throw new Error(`unexpected GET ${url}`)
  })
}

async function mountView(
  stores: ReturnType<typeof makeStore>[],
  rate: Record<string, unknown> = defaultRate,
  options: { activeJobs?: Array<Record<string, unknown>>; get?: ExtraGetHandler } = {},
) {
  currentStores = stores
  currentRate = { ...rate }
  currentActiveJobs = options.activeJobs ?? []
  setupHttp(options.get)
  const wrapper = mount(StoreView)
  await flushPromises()
  return wrapper
}

function balanceCells(wrapper: ReturnType<typeof mount>) {
  return wrapper.findAll('tbody tr').map((row) => row.find('.balance-cell'))
}

function buttonByText(wrapper: ReturnType<typeof mount>, text: string) {
  const button = wrapper.findAll('button').find((item) => item.text().includes(text))
  expect(button, `button containing ${text}`).toBeTruthy()
  return button!
}

beforeEach(() => {
  mocks.http.get.mockReset()
  mocks.http.post.mockReset()
  mocks.toast.mockReset()
})

afterEach(() => {
  vi.useRealTimers()
})

describe('StoreView balance currency conversion', () => {
  it('shows converted CNY as primary and original RUB/rate/period in secondary and title', async () => {
    const wrapper = await mountView([makeStore()])
    const cell = balanceCells(wrapper)[0]
    const text = cell.text()
    expect(text).toContain('46.22 CNY')
    expect(text).toContain('原币 577.72 RUB')
    expect(cell.find('.balance-main').attributes('title')).toContain('汇率 1 CNY = 12.5 RUB')
    expect(cell.find('.balance-main').attributes('title')).toContain('2026-12-17 09:00:00')
    expect(cell.find('.balance-main').attributes('title')).toContain('2026-12-15~2026-12-31')
    expect(wrapper.html()).toContain('合同币种')
    const headers = wrapper.findAll('thead th').map((th) => th.text())
    expect(headers).toContain('合同币种')
    expect(headers).toContain('余额（折合人民币）')
    expect(wrapper.find('.rate-bar').text()).toContain('1 CNY = 12.5 RUB')
    expect(wrapper.find('.rate-bar').text()).toContain('更新于 2026-12-17 09:00:00')
  })

  it('shows CNY original amount without conversion note', async () => {
    const wrapper = await mountView([
      makeStore({
        balanceAmount: 12.67,
        balanceCurrency: 'CNY',
        balanceCnyAmount: 12.67,
        balanceExchangeRate: 1,
        balanceRateSource: 'same_currency',
      }),
    ])
    const cell = balanceCells(wrapper)[0]
    expect(cell.text()).toContain('12.67 CNY')
    expect(cell.text()).toContain('原币 12.67 CNY（无需折算）')
    expect(cell.text()).not.toContain('汇率 1')
  })

  it('shows negative balance in red and zero without negative sign', async () => {
    const wrapper = await mountView([
      makeStore({ id: 1, storeId: 'n1', balanceAmount: -63.11, balanceCnyAmount: -5.05 }),
      makeStore({ id: 2, storeId: 'z1', balanceAmount: 0, balanceCnyAmount: 0 }),
    ])
    const cells = balanceCells(wrapper)
    expect(cells[0].text()).toContain('-5.05 CNY')
    expect(cells[0].find('.balance-main').classes()).toContain('balance-negative')
    expect(cells[1].text()).toContain('0.00 CNY')
    expect(cells[1].text()).not.toContain('-0.00')
    expect(cells[1].find('.balance-main').classes()).not.toContain('balance-negative')
  })

  it('degrades when original currency is unknown without showing CNY', async () => {
    const wrapper = await mountView([
      makeStore({
        balanceAmount: 577.72,
        balanceCurrency: null,
        balanceCnyAmount: null,
        balanceExchangeRate: null,
        balanceRateSource: 'unavailable',
        balanceConvertible: false,
      }),
    ])
    const cell = balanceCells(wrapper)[0]
    expect(cell.text()).toContain('577.72 原币未知')
    expect(cell.text()).toContain('原币未知，请点击刷新')
    expect(cell.text()).not.toContain('CNY')
    expect(cell.find('.balance-main').classes()).toContain('balance-warning')
  })

  it('degrades when rate is unavailable or currency is unsupported without showing CNY', async () => {
    const wrapper = await mountView(
      [
        makeStore({ id: 1, storeId: 'r1', alias: 'RUB店', balanceCurrency: 'RUB', balanceCnyAmount: null, balanceExchangeRate: null, balanceRateSource: 'unavailable', balanceConvertible: false }),
        makeStore({ id: 2, storeId: 'u1', alias: 'USD店', balanceAmount: 10, balanceCurrency: 'USD', balanceCnyAmount: null, balanceExchangeRate: null, balanceRateSource: 'unavailable', balanceConvertible: false }),
      ],
      { ...defaultRate, rate: null, updatedAt: null, source: 'unavailable' },
    )
    const cells = balanceCells(wrapper)
    expect(cells[0].text()).toContain('577.72 RUB')
    expect(cells[0].text()).toContain('汇率不可用，暂未折算人民币')
    expect(cells[0].text()).not.toContain('CNY')
    expect(cells[0].find('.balance-main').classes()).toContain('balance-warning')
    expect(cells[1].text()).toContain('10.00 USD')
    expect(cells[1].text()).toContain('暂不支持 USD 折算')
    expect(cells[1].text()).not.toContain('CNY')
    expect(wrapper.find('.rate-bar').text()).toContain('汇率不可用')
  })

  it('keeps cached balance and shows last refresh failure with cache time', async () => {
    const wrapper = await mountView([
      makeStore({
        balanceAmount: 577.72,
        metricsFetchedAt: '2026-12-16 23:47:00',
        metricsError: 'balance: ozon timeout',
      }),
    ])
    const cell = balanceCells(wrapper)[0]
    expect(cell.text()).toContain('46.22 CNY')
    expect(cell.text()).toContain('原币 577.72 RUB')
    expect(cell.text()).toContain('上次刷新失败，缓存于 2026-12-16 23:47:00')
    expect(cell.find('.balance-error-tag').text()).toBe('刷新失败')
    expect(cell.find('.balance-main').attributes('title')).toContain('ozon timeout')
  })

  it('refresh-all creates and polls a job, reports failed aliases and keeps cached rows', async () => {
    vi.useFakeTimers()
    const stores = Array.from({ length: 6 }, (_, index) =>
      makeStore({
        id: index + 1,
        storeId: `s${index + 1}`,
        alias: `AI-${index + 13}`,
        balanceAmount: index === 5 ? 577.72 : 0,
        balanceCnyAmount: index === 5 ? 46.22 : 0,
      }),
    )
    const failedAlias = stores[5].alias
    const results = stores.map((store, index) => {
      if (index === 5) {
        return {
          storePk: store.id,
          storeId: store.storeId,
          alias: store.alias,
          ok: false,
          error: 'balance: upstream 500',
          balanceOk: false,
          balanceError: 'upstream 500',
        }
      }
      return {
        storePk: store.id,
        storeId: store.storeId,
        alias: store.alias,
        ok: true,
        error: '',
        balanceOk: true,
        balanceError: '',
      }
    })
    let pollCount = 0
    const wrapper = await mountView(stores, defaultRate, {
      get: (url) => {
        if (url !== '/api/stores/metrics-refresh-jobs/job-all') return undefined
        pollCount += 1
        if (pollCount === 1) {
          return {
            data: makeMetricsJob({
              jobId: 'job-all',
              scope: 'all',
              status: 'running',
              total: 6,
              processed: 2,
              succeeded: 1,
              failed: 1,
              percent: 33,
            }),
          }
        }
        currentStores = stores.map((store, index) =>
          index === 5
            ? { ...store, metricsError: 'balance: upstream 500', metricsFetchedAt: '2026-12-16 23:47:00' }
            : store,
        )
        return {
          data: makeMetricsJob({
            jobId: 'job-all',
            scope: 'all',
            status: 'partial',
            total: 6,
            processed: 6,
            succeeded: 5,
            failed: 1,
            percent: 100,
            error: `${failedAlias}：upstream 500`,
            result: { results },
          }),
        }
      },
    })
    mocks.http.post.mockImplementation(async (url: string) => {
      if (url === '/api/stores/metrics-refresh-jobs') {
        return {
          data: makeMetricsJob({
            jobId: 'job-all',
            scope: 'all',
            status: 'queued',
            total: 6,
          }),
        }
      }
      throw new Error(`unexpected POST ${url}`)
    })

    const refreshAllButton = buttonByText(wrapper, '同步店铺 API 状态')
    await refreshAllButton.trigger('click')
    await flushPromises()

    expect(mocks.http.post).toHaveBeenCalledWith('/api/stores/metrics-refresh-jobs', {})
    expect(refreshAllButton.text()).toContain('同步中 2/6（33%）')
    expect(refreshAllButton.attributes('disabled')).toBeDefined()
    expect(pollCount).toBe(1)

    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()

    expect(pollCount).toBe(2)
    expect(mocks.toast).toHaveBeenCalled()
    const message = String(mocks.toast.mock.calls[0][0])
    expect(message).toContain('成功 5/6')
    expect(message).toContain('失败 1 家')
    expect(message).toContain(failedAlias)
    expect(message).toContain('upstream 500')
    expect(wrapper.findAll('tbody tr')).toHaveLength(6)
    const failedCell = balanceCells(wrapper)[5]
    expect(failedCell.text()).toContain('46.22 CNY')
    expect(failedCell.text()).toContain('上次刷新失败，缓存于 2026-12-16 23:47:00')
    expect(failedCell.find('.balance-error-tag').text()).toBe('刷新失败')
    const postedUrls = mocks.http.post.mock.calls.map(([url]) => String(url))
    expect(postedUrls).toEqual(['/api/stores/metrics-refresh-jobs'])
    expect(postedUrls).not.toContain('/api/stores/refresh-all-metrics')
    wrapper.unmount()
  })

  it('refresh AI-15 uses a background job instead of waiting on the legacy metrics endpoint', async () => {
    vi.useFakeTimers()
    const store = makeStore({ id: 15, storeId: '580015', alias: 'AI-15' })
    let pollCount = 0
    const wrapper = await mountView([store], defaultRate, {
      get: (url) => {
        if (url !== '/api/stores/metrics-refresh-jobs/job-ai15') return undefined
        pollCount += 1
        if (pollCount === 1) {
          return {
            data: makeMetricsJob({
              jobId: 'job-ai15',
              scope: 'store',
              storePk: 15,
              status: 'running',
              total: 1,
              processed: 0,
              percent: 0,
            }),
          }
        }
        currentStores = [{ ...store, metricsFetchedAt: '2026-12-23 10:00:05', metricsError: null }]
        return {
          data: makeMetricsJob({
            jobId: 'job-ai15',
            scope: 'store',
            storePk: 15,
            status: 'succeeded',
            total: 1,
            processed: 1,
            succeeded: 1,
            percent: 100,
            result: {
              results: [
                {
                  storePk: 15,
                  storeId: '580015',
                  alias: 'AI-15',
                  ok: true,
                  error: '',
                  balanceOk: true,
                  balanceError: '',
                },
              ],
            },
          }),
        }
      },
    })
    mocks.http.post.mockImplementation(async (url: string, payload: Record<string, unknown>) => {
      if (url === '/api/stores/metrics-refresh-jobs' && payload.storeId === 15) {
        return {
          data: makeMetricsJob({
            jobId: 'job-ai15',
            scope: 'store',
            storePk: 15,
            status: 'queued',
            total: 1,
          }),
        }
      }
      throw new Error(`unexpected POST ${url}`)
    })

    const refreshButton = wrapper
      .find('tbody tr')
      .findAll('button.action-link')
      .find((button) => button.text().includes('刷新'))!
    await refreshButton.trigger('click')
    await flushPromises()

    expect(mocks.http.post).toHaveBeenCalledWith('/api/stores/metrics-refresh-jobs', { storeId: 15 })
    expect(refreshButton.text()).toContain('刷新中')
    expect(refreshButton.attributes('disabled')).toBeDefined()
    expect(refreshButton.attributes('title')).toContain('已处理 0/1')
    expect(pollCount).toBe(1)

    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()

    expect(pollCount).toBe(2)
    expect(mocks.toast).toHaveBeenCalledWith('指标已刷新', 'success')
    const postedUrls = mocks.http.post.mock.calls.map(([url]) => String(url))
    expect(postedUrls).toEqual(['/api/stores/metrics-refresh-jobs'])
    expect(postedUrls).not.toContain('/api/stores/15/metrics')
    wrapper.unmount()
  })

  it('restores an active refresh job after the page reopens', async () => {
    vi.useFakeTimers()
    const store = makeStore({ id: 15, storeId: '580015', alias: 'AI-15' })
    const activeJob = makeMetricsJob({
      jobId: 'job-restore',
      scope: 'store',
      storePk: 15,
      status: 'running',
      total: 1,
      processed: 0,
      percent: 0,
    })
    let pollCount = 0
    const wrapper = await mountView([store], defaultRate, {
      activeJobs: [activeJob],
      get: (url) => {
        if (url !== '/api/stores/metrics-refresh-jobs/job-restore') return undefined
        pollCount += 1
        if (pollCount === 1) return { data: activeJob }
        return {
          data: makeMetricsJob({
            ...activeJob,
            status: 'succeeded',
            processed: 1,
            succeeded: 1,
            percent: 100,
            result: {
              results: [
                {
                  storePk: 15,
                  storeId: '580015',
                  alias: 'AI-15',
                  ok: true,
                  error: '',
                  balanceOk: true,
                  balanceError: '',
                },
              ],
            },
          }),
        }
      },
    })

    expect(mocks.http.get).toHaveBeenCalledWith('/api/stores/metrics-refresh-jobs/active')
    expect(pollCount).toBe(1)
    const refreshButton = wrapper
      .find('tbody tr')
      .findAll('button.action-link')
      .find((button) => button.text().includes('刷新中'))!
    expect(refreshButton.attributes('disabled')).toBeDefined()

    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()

    expect(pollCount).toBe(2)
    expect(mocks.toast).toHaveBeenCalledWith('指标已刷新', 'success')
    wrapper.unmount()
  })

  it('updates exchange rate through pricing endpoint and reloads conversion', async () => {
    const wrapper = await mountView([makeStore()])
    mocks.http.post.mockImplementation(async (url: string, payload: { rate: number }) => {
      if (url === '/api/pricing/exchange-rate') {
        currentRate = { ...defaultRate, rate: payload.rate, updatedAt: '2026-12-17 10:00:00' }
        currentStores = [makeStore({ balanceCnyAmount: 57.77, balanceExchangeRate: payload.rate, balanceRateUpdatedAt: '2026-12-17 10:00:00' })]
        return { data: { ...currentRate } }
      }
      throw new Error(`unexpected POST ${url}`)
    })

    await buttonByText(wrapper, '更新汇率').trigger('click')
    await flushPromises()
    const input = wrapper.find('.modal-overlay input[type="number"]')
    expect(input.exists()).toBe(true)
    await input.setValue('10')
    await buttonByText(wrapper, '保存并刷新折算').trigger('click')
    await flushPromises()

    expect(mocks.http.post).toHaveBeenCalledWith('/api/pricing/exchange-rate', { rate: 10 })
    expect(mocks.toast).toHaveBeenCalledWith(expect.stringContaining('汇率已更新'), 'success')
    expect(wrapper.find('.rate-bar').text()).toContain('1 CNY = 10 RUB')
    expect(wrapper.find('.rate-bar').text()).toContain('更新于 2026-12-17 10:00:00')
    expect(balanceCells(wrapper)[0].text()).toContain('57.77 CNY')
  })
})
