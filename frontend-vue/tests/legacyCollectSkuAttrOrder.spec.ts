import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { beforeAll, beforeEach, describe, expect, it } from 'vitest'

type SkuRow = {
  combo: Record<string, string>
  minPrice?: number | string
  price?: number
  oldPrice?: number
  sourcePrice?: number
}

interface LegacyCollectApi {
  generateSkuTable: () => void
  collectSkuTableData: () => SkuRow[]
  collectEditFormToProduct: (product: Record<string, unknown>, opts?: { skipValidation?: boolean }) => void
}

interface SkuAttr {
  name: string
  attrId: number
  attrCategory: 'sales' | 'info'
  skuType: string
  values: string[]
  valueIds?: unknown[]
  dictionaryId?: number
  ozonType?: string
}

const LEGACY_COLLECT_PATH = resolve(__dirname, '../public/legacy/collect.js')
const LEGACY_MAPPING_PATH = resolve(__dirname, '../public/legacy/product-mapping.js')

let legacy: LegacyCollectApi

function loadLegacyCollect(): LegacyCollectApi {
  const mappingCode = readFileSync(LEGACY_MAPPING_PATH, 'utf8')
  const mappingFactory = new Function('window', `${mappingCode}\n;return { calcPriceFromSource };`)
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
    `${code}\n;return { generateSkuTable, collectSkuTableData, collectEditFormToProduct };`,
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

const COLOR_ATTR: SkuAttr = {
  name: '商品颜色',
  attrId: 10096,
  attrCategory: 'sales',
  skuType: 'color',
  values: ['红色'],
  valueIds: [],
  dictionaryId: 10096,
}

const SIZE_ATTR: SkuAttr = {
  name: '尺码',
  attrId: 14197,
  attrCategory: 'sales',
  skuType: 'select',
  values: ['M', 'L'],
  valueIds: [],
  dictionaryId: 14197,
}

const INFO_LENGTH_ATTR: SkuAttr = {
  name: '长度',
  attrId: 9050,
  attrCategory: 'info',
  skuType: 'info',
  values: [],
  ozonType: 'Integer',
}

function baseProduct(overrides: Record<string, unknown> = {}) {
  return {
    id: 'sku-attr-order-1',
    title: '测试商品',
    platform: 'ozon',
    currency: 'CNY',
    currencyCode: 'CNY',
    price: 59.06,
    oldPrice: 76.78,
    sourcePrice: 15.8,
    skus: [],
    skuAttrs: [],
    attributes: [],
    images: [],
    weight: '130',
    length: 200,
    width: 100,
    height: 20,
    ...overrides,
  }
}

function renderForProduct(product: Record<string, unknown>, skuAttrs: SkuAttr[]) {
  document.body.innerHTML = `
    <input id="editTitle" value="${String(product.title || '')}" />
    <div id="skuTableWrap"></div>
  `
  ;(window as any)._editingProduct = product
  ;(window as any)._skuAttrs = JSON.parse(JSON.stringify(skuAttrs))
  ;(window as any)._skuImages = {}
  ;(window as any)._pricingConfig = undefined
  legacy.generateSkuTable()
}

function setInfoInputs(values: string[]) {
  const inputs = Array.from(
    document.querySelectorAll<HTMLInputElement>('#skuTableWrap input.sku-info-input'),
  )
  expect(inputs).toHaveLength(values.length)
  inputs.forEach((input, index) => {
    input.value = values[index]
  })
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
  ;(window as any)._currentTags = []
  ;(window as any)._currentAttributes = []
  ;(window as any)._selectedCategory = undefined
})

describe('legacy collect.js SKU 属性按稳定身份映射', () => {
  it('info 属性排在 sales 属性之前时，商品颜色/尺码不会清空或串列', () => {
    renderForProduct(baseProduct(), [INFO_LENGTH_ATTR, COLOR_ATTR, SIZE_ATTR])
    setInfoInputs(['10', '20'])

    const rows = legacy.collectSkuTableData()
    expect(rows).toHaveLength(2)
    expect(rows[0].combo).toMatchObject({ 商品颜色: '红色', 尺码: 'M', 长度: '10' })
    expect(rows[1].combo).toMatchObject({ 商品颜色: '红色', 尺码: 'L', 长度: '20' })
  })

  it('原有 sales 在 info 之前的顺序仍按属性身份正确收集', () => {
    renderForProduct(baseProduct(), [COLOR_ATTR, SIZE_ATTR, INFO_LENGTH_ATTR])
    setInfoInputs(['30', '40'])

    const rows = legacy.collectSkuTableData()
    expect(rows).toHaveLength(2)
    expect(rows[0].combo).toMatchObject({ 商品颜色: '红色', 尺码: 'M', 长度: '30' })
    expect(rows[1].combo).toMatchObject({ 商品颜色: '红色', 尺码: 'L', 长度: '40' })
  })

  it('info 在 sales 之前时每 SKU 最低价仍保存并正确回显', () => {
    const product = baseProduct({
      skus: [
        {
          title: '测试商品',
          combo: { 商品颜色: '红色', 尺码: 'M' },
          sourcePrice: 10,
          price: 20,
          oldPrice: 30,
          minPrice: 12.5,
        },
        {
          title: '测试商品',
          combo: { 商品颜色: '红色', 尺码: 'L' },
          sourcePrice: 10,
          price: 21,
          oldPrice: 31,
          minPrice: 8.25,
        },
      ],
    })
    renderForProduct(product, [INFO_LENGTH_ATTR, COLOR_ATTR, SIZE_ATTR])

    const minPriceInputs = Array.from(
      document.querySelectorAll<HTMLInputElement>('#skuTableWrap input[data-sku-min-price]'),
    )
    expect(minPriceInputs.map(input => input.value)).toEqual(['12.5', '8.25'])

    setInfoInputs(['10', '20'])
    legacy.collectEditFormToProduct(product, { skipValidation: true })

    const savedSkus = product.skus as SkuRow[]
    expect(savedSkus).toHaveLength(2)
    expect(savedSkus[0].combo).toMatchObject({ 商品颜色: '红色', 尺码: 'M', 长度: '10' })
    expect(savedSkus[1].combo).toMatchObject({ 商品颜色: '红色', 尺码: 'L', 长度: '20' })
    expect(savedSkus.map(sku => sku.minPrice)).toEqual([12.5, 8.25])

    // 保存后的数据重新渲染仍回显同一组最低价与组合
    renderForProduct(product, product.skuAttrs as SkuAttr[])
    expect(
      Array.from(
        document.querySelectorAll<HTMLInputElement>('#skuTableWrap input[data-sku-min-price]'),
      ).map(input => input.value),
    ).toEqual(['12.5', '8.25'])
    expect(legacy.collectSkuTableData().map(sku => sku.combo)).toEqual([
      { 商品颜色: '红色', 尺码: 'M', 长度: '10' },
      { 商品颜色: '红色', 尺码: 'L', 长度: '20' },
    ])
  })
})
