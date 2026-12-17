import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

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

function setupHttp() {
  mocks.http.get.mockImplementation(async (url: string) => {
    if (url === '/api/stores') return { data: { list: currentStores.map((store) => ({ ...store })) } }
    if (url === '/api/stores/groups') return { data: ['默认'] }
    if (url === '/api/pricing/exchange-rate') return { data: { ...currentRate } }
    throw new Error(`unexpected GET ${url}`)
  })
}

async function mountView(stores: ReturnType<typeof makeStore>[], rate: Record<string, unknown> = defaultRate) {
  currentStores = stores
  currentRate = { ...rate }
  setupHttp()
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

  it('refresh-all reports failed aliases and reasons, keeps all six rows and marks failed row', async () => {
    const stores = Array.from({ length: 6 }, (_, index) =>
      makeStore({
        id: index + 1,
        storeId: `s${index + 1}`,
        alias: `AI-${index + 13}`,
        balanceAmount: index === 5 ? 577.72 : 0,
        balanceCnyAmount: index === 5 ? 46.22 : 0,
      }),
    )
    const wrapper = await mountView(stores)
    const failedAlias = stores[5].alias
    mocks.http.post.mockImplementation(async (url: string) => {
      if (url === '/api/stores/refresh-all-metrics') {
        const results = stores.map((store, index) => {
          if (index === 5) {
            return {
              storeId: store.storeId,
              alias: store.alias,
              ok: false,
              error: 'balance: upstream 500',
              balanceOk: false,
              balanceError: 'upstream 500',
            }
          }
          return {
            storeId: store.storeId,
            alias: store.alias,
            ok: true,
            error: '',
            balanceOk: true,
            balanceError: '',
          }
        })
        // 刷新失败后后端保留旧缓存并写入 metricsError
        currentStores = stores.map((store, index) =>
          index === 5
            ? { ...store, metricsError: 'balance: upstream 500', metricsFetchedAt: '2026-12-16 23:47:00' }
            : store,
        )
        return { data: { total: 6, succeeded: 5, failed: 1, results } }
      }
      throw new Error(`unexpected POST ${url}`)
    })

    await buttonByText(wrapper, '同步店铺 API 状态').trigger('click')
    await flushPromises()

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
