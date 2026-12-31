import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { beforeAll, beforeEach, describe, expect, it } from 'vitest'

interface SkuRow {
  sourcePrice: number
  price: number
  oldPrice: number
  barcode?: string
  minPrice?: number | string
  skuCode?: string
}

interface LegacyCollectApi {
  generateSkuTable: () => void
  addSkuVariantRow: () => void
  collectSkuTableData: () => SkuRow[]
  collectEditFormToProduct: (product: Record<string, unknown>, opts?: { skipValidation?: boolean }) => void
}

const LEGACY_COLLECT_PATH = resolve(__dirname, '../public/legacy/collect.js')
const LEGACY_MAPPING_PATH = resolve(__dirname, '../public/legacy/product-mapping.js')

let legacy: LegacyCollectApi

function loadLegacyCollect(): LegacyCollectApi {
  const mappingCode = readFileSync(LEGACY_MAPPING_PATH, 'utf8')
  const mappingFactory = new Function(
    'window',
    `${mappingCode}\n;return { calcPriceFromSource };`,
  )
  const mapping = mappingFactory(window) as {
    calcPriceFromSource: (sourcePrice: number) => { price: number; oldPrice: number }
  }
  const code = readFileSync(LEGACY_COLLECT_PATH, 'utf8')
  const storeStub = { subscribe: () => () => undefined }
  const routerStub = { register: () => undefined }
  const consoleStub = { log: () => undefined, warn: () => undefined, error: () => undefined }
  const factory = new Function(
    'window',
    'document',
    'Store',
    'Router',
    'console',
    'calcPriceFromSource',
    `${code}\n;return { generateSkuTable, addSkuVariantRow, collectSkuTableData, collectEditFormToProduct };`,
  )
  return factory(
    window,
    document,
    storeStub,
    routerStub,
    consoleStub,
    mapping.calcPriceFromSource,
  ) as LegacyCollectApi
}

function inputValue(selector: string) {
  const el = document.querySelector(selector) as HTMLInputElement | null
  expect(el, selector).not.toBeNull()
  return el!.value
}

function renderForProduct(product: Record<string, unknown>) {
  document.body.innerHTML = `
    <input id="editTitle" value="${String(product.title || '')}" />
    <div id="skuTableWrap"></div>
  `
  ;(window as any)._editingProduct = product
  ;(window as any)._skuAttrs = Array.isArray(product.skuAttrs) ? product.skuAttrs : []
  ;(window as any)._skuImages = {}
  ;(window as any)._pricingConfig = undefined
  legacy.generateSkuTable()
}

const REPORTED_PRODUCT = {
  id: 'id_abaed60168',
  title: 'Набор скейтборда для пальцев с пандусом и аксессуарами',
  platform: 'ozon',
  currency: 'CNY',
  currencyCode: 'CNY',
  price: 59.06,
  oldPrice: 76.78,
  sourcePrice: 15.8,
  skus: [],
  skuAttrs: [],
  images: [],
  store: '',
  weight: '130',
  length: 200,
  width: 100,
  height: 20,
}

beforeAll(() => {
  legacy = loadLegacyCollect()

})

beforeEach(() => {
  document.body.innerHTML = ''
  ;(window as any)._editingProduct = undefined
  ;(window as any)._skuAttrs = []
  ;(window as any)._skuImages = {}
  ;(window as any)._pricingConfig = undefined
})

describe('legacy collect.js 编辑器售价默认值（列表=编辑=发布一致）', () => {
  it('SKU 为空的历史智选商品优先展示商品级已设定售价/划线价，不按货源价估算成 29/39', () => {
    renderForProduct(REPORTED_PRODUCT)

    expect(inputValue('#skuTableWrap input[data-sku-source-price="0"]')).toBe('15.8')
    expect(inputValue('#skuTableWrap input[data-sku-price="0"]')).toBe('59.06')
    expect(inputValue('#skuTableWrap input[data-sku-old-price="0"]')).toBe('76.78')

    const rows = legacy.collectSkuTableData()
    expect(rows).toHaveLength(1)
    expect(rows[0].sourcePrice).toBe(15.8)
    expect(rows[0].price).toBe(59.06)
    expect(rows[0].oldPrice).toBe(76.78)
  })

  it('已保存的 SKU 行价格仍优先于商品级价格', () => {
    renderForProduct({
      ...REPORTED_PRODUCT,
      price: 59.06,
      oldPrice: 76.78,
      skus: [{
        title: 'SKU 1',
        combo: {},
        sourcePrice: 10.66,
        price: 70,
        oldPrice: 100,
      }],
    })

    expect(inputValue('#skuTableWrap input[data-sku-price="0"]')).toBe('70')
    expect(inputValue('#skuTableWrap input[data-sku-old-price="0"]')).toBe('100')
  })

  it('保存编辑器时商品级售价/划线价保持 59.06/76.78，不被改成 29/39', () => {
    const product: Record<string, unknown> = {
      ...REPORTED_PRODUCT,
      attributes: [],
      skuAttrs: [],
      skus: [],
    }
    renderForProduct(product)

    legacy.collectEditFormToProduct(product, { skipValidation: true })

    expect(product.price).toBe(59.06)
    expect(product.oldPrice).toBe(76.78)
    const skus = product.skus as SkuRow[]
    expect(skus).toHaveLength(1)
    expect(skus[0].price).toBe(59.06)
    expect(skus[0].oldPrice).toBe(76.78)
    expect(skus[0].sourcePrice).toBe(15.8)
    const variant = (product.variants as SkuRow[])[0]
    expect(variant.price).toBe(59.06)
    expect(variant.oldPrice).toBe(76.78)
  })

  it('商品级没有任何有效售价时才回退到货源价估算公式（29/39）', () => {
    renderForProduct({
      ...REPORTED_PRODUCT,
      price: 0,
      oldPrice: 0,
    })

    expect(inputValue('#skuTableWrap input[data-sku-price="0"]')).toBe('29')
    expect(inputValue('#skuTableWrap input[data-sku-old-price="0"]')).toBe('39')
  })

  it('有商品级售价但缺划线价时不展示货源价估算出的错误划线价', () => {
    renderForProduct({
      ...REPORTED_PRODUCT,
      price: 59.06,
      oldPrice: undefined,
      old_price: undefined,
    })

    expect(inputValue('#skuTableWrap input[data-sku-price="0"]')).toBe('59.06')
    expect(inputValue('#skuTableWrap input[data-sku-old-price="0"]')).toBe('')
  })
  it('preserves barcode and minimum price per SKU and adds an editor row', () => {
    const product: Record<string, unknown> = {
      ...REPORTED_PRODUCT,
      skus: [{ combo: {}, skuCode: 'OZ1001', sku: 'external', sourceSku: 'original', barcode: '490000000001', minPrice: 12.5, price: 20 }],
      skuAttrs: [],
    }
    renderForProduct(product)

    expect(inputValue('#skuTableWrap input[data-sku-barcode="0"]')).toBe('490000000001')
    expect(inputValue('#skuTableWrap input[data-sku-min-price="0"]')).toBe('12.5')
    legacy.addSkuVariantRow()

    const minimumInputs = Array.from(document.querySelectorAll<HTMLInputElement>('#skuTableWrap input[data-sku-min-price]'))
    const barcodeInputs = Array.from(document.querySelectorAll<HTMLInputElement>('#skuTableWrap input[data-sku-barcode]'))
    expect(minimumInputs).toHaveLength(2)
    expect(barcodeInputs).toHaveLength(2)
    minimumInputs[1].value = '8.25'
    barcodeInputs[1].value = '490000000002'

    const saved = legacy.collectSkuTableData()
    expect(saved).toHaveLength(2)
    expect(saved.map(row => row.barcode)).toEqual(['490000000001', '490000000002'])
    expect(saved.map(row => row.minPrice)).toEqual([12.5, 8.25])
    expect(saved[0]).toMatchObject({ skuCode: 'OZ1001', offerId: 'OZ1001', sku: 'external', sourceSku: 'original' })
  })

  it('places minimum price immediately after strike-through price and keeps each row value', () => {
    renderForProduct({
      ...REPORTED_PRODUCT,
      skus: [{ combo: {}, price: 20, oldPrice: 30, minPrice: 12.5 }],
    })

    const oldPrice = document.querySelector('#skuTableWrap input[data-sku-old-price="0"]')!
    const minPrice = document.querySelector('#skuTableWrap input[data-sku-min-price="0"]')!
    expect(oldPrice.closest('td')?.nextElementSibling?.querySelector('input')).toBe(minPrice)
    expect(inputValue('#skuTableWrap input[data-sku-min-price="0"]')).toBe('12.5')
    expect(legacy.collectSkuTableData()[0].minPrice).toBe(12.5)
  })
})
