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
  renderSkuImageTable: (combos: Array<Record<string, string>>) => void
  collectSkuTableData: () => SkuRow[]
  collectEditFormToProduct: (product: Record<string, unknown>, opts?: { skipValidation?: boolean }) => void
  saveProductData: (product: Record<string, unknown>) => Promise<boolean>
}

interface SkuAttr {
  name: string
  attrId?: number | string
  attrCategory?: 'sales' | 'info'
  skuType: string
  values: string[]
  valueIds?: unknown[]
  dictionaryId?: number
  ozonType?: string
}

const LEGACY_COLLECT_PATH = resolve(__dirname, '../public/legacy/collect.js')
const LEGACY_MAPPING_PATH = resolve(__dirname, '../public/legacy/product-mapping.js')
const LEGACY_APP_PATH = resolve(__dirname, '../../frontend/js/app.js')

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
  const toastProxy = {
    show: (...args: unknown[]) => (window as any).Toast?.show?.(...args),
  }
  const factory = new Function(
    'window',
    'document',
    'Store',
    'Router',
    'console',
    'calcPriceFromSource',
    'Toast',
    `${code}\n;return { generateSkuTable, renderSkuImageTable, collectSkuTableData, collectEditFormToProduct, saveProductData };`,
  )
  return factory(
    window,
    document,
    storeStub,
    routerStub,
    consoleStub,
    mapping.calcPriceFromSource,
    toastProxy,
  ) as LegacyCollectApi
}

/** 加载 legacy app.js 中真实的 Toast 实现（innerHTML 展示路径），并返回其挂载容器。 */
function installLegacyToast(): HTMLElement {
  const container = document.createElement('div')
  container.id = 'toastContainer'
  document.body.appendChild(container)
  const appCode = readFileSync(LEGACY_APP_PATH, 'utf8')
  const consoleStub = { log: () => undefined, warn: () => undefined, error: () => undefined }
  const fetchStub = () => Promise.resolve({ json: () => Promise.resolve({ code: 200, data: {} }) })
  const factory = new Function(
    'window',
    'document',
    'console',
    'fetch',
    'lucide',
    'Header',
    'Sidebar',
    'Router',
    appCode,
  )
  factory(
    window,
    document,
    consoleStub,
    fetchStub,
    { createIcons: () => undefined },
    { init: () => undefined },
    { init: () => undefined, toggle: () => undefined },
    { init: () => undefined },
  )
  return container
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
    <input id="editTitle" />
    <div id="skuTableWrap"></div>
    <span id="skuImageCount"></span>
    <table><tbody id="skuImageTableBody"></tbody></table>
  `
  const titleInput = document.getElementById('editTitle') as HTMLInputElement
  titleInput.value = String(product.title || '')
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

  it('销售值/info 值含引号、&、< 与注入标记时原样往返且不可伪造身份', () => {
    const maliciousColor = '红色" data-sku-attr-id="999999" data-sku-attr-name="伪造" data-original="<x>&y'
    const maliciousSize = 'M&<" data-sku-attr-id="888888'
    const maliciousInfo = '长"度&<x> data-sku-info-attr="777777"'
    const product = baseProduct({
      title: '标题" data-sku-attr-id="555555',
      skus: [
        {
          title: '测试商品',
          combo: {
            商品颜色: maliciousColor,
            尺码: maliciousSize,
            备注: maliciousInfo,
          },
          sourcePrice: 10,
          price: 20,
          oldPrice: 30,
          minPrice: 12.5,
        },
      ],
    })
    const infoAttr = { ...INFO_LENGTH_ATTR, name: '备注', ozonType: 'String', skuType: 'info' }
    renderForProduct(product, [infoAttr, COLOR_ATTR, SIZE_ATTR])

    const cells = Array.from(document.querySelectorAll<HTMLTableCellElement>('#skuTableWrap td[data-original]'))
    expect(cells).toHaveLength(2)
    const colorCell = document.querySelector<HTMLTableCellElement>('#skuTableWrap td[data-sku-attr-id="10096"]')
    const sizeCell = document.querySelector<HTMLTableCellElement>('#skuTableWrap td[data-sku-attr-id="14197"]')
    expect(colorCell).not.toBeNull()
    expect(sizeCell).not.toBeNull()
    expect(colorCell!.getAttribute('data-original')).toBe(maliciousColor)
    expect(colorCell!.textContent).toBe(maliciousColor)
    expect(colorCell!.getAttribute('data-sku-attr-name')).toBe('商品颜色')
    expect(sizeCell!.getAttribute('data-original')).toBe(maliciousSize)
    expect(sizeCell!.textContent).toBe(maliciousSize)
    // 注入 marker 不能生成伪造单元格或伪造身份
    expect(document.querySelector('#skuTableWrap td[data-sku-attr-id="999999"]')).toBeNull()
    expect(document.querySelector('#skuTableWrap td[data-sku-attr-id="888888"]')).toBeNull()
    expect(document.querySelector('#skuTableWrap td[data-sku-attr-name="伪造"]')).toBeNull()
    expect(document.querySelectorAll('#skuTableWrap td[data-sku-attr-id]')).toHaveLength(2)

    const infoInput = document.querySelector<HTMLInputElement>('#skuTableWrap input[data-sku-info-attr="9050"]')
    expect(infoInput).not.toBeNull()
    expect(infoInput!.value).toBe(maliciousInfo)
    expect(infoInput!.getAttribute('data-sku-info-name')).toBe('备注')
    expect(document.querySelector('#skuTableWrap input[data-sku-info-attr="777777"]')).toBeNull()
    expect(document.querySelectorAll('#skuTableWrap input.sku-info-input')).toHaveLength(1)

    const titleInput = document.querySelector<HTMLInputElement>('#skuTableWrap input.sku-title-input')
    expect(titleInput!.value).toBe('标题" data-sku-attr-id="555555')
    expect(document.querySelectorAll('#skuTableWrap td[data-sku-attr-id="555555"]')).toHaveLength(0)

    expect(legacy.collectSkuTableData()[0].combo).toEqual({
      商品颜色: maliciousColor,
      尺码: maliciousSize,
      备注: maliciousInfo,
    })

    legacy.collectEditFormToProduct(product, { skipValidation: true })
    const savedSkus = product.skus as SkuRow[]
    expect(savedSkus).toHaveLength(1)
    expect(savedSkus[0].combo).toEqual({
      商品颜色: maliciousColor,
      尺码: maliciousSize,
      备注: maliciousInfo,
    })
    expect(savedSkus[0].minPrice).toBe(12.5)
  })

  it('无 attrId 的销售/信息属性按源数组索引身份映射，属性名含注入标记也不可伪造身份', () => {
    const evilName = '颜色" data-sku-attr-id="666666" data-sku-attr-name="伪造'
    const salesColor: SkuAttr = {
      name: evilName,
      attrCategory: 'sales',
      skuType: 'select',
      values: ['红&"<'],
    }
    const salesSize: SkuAttr = {
      name: '尺码',
      attrCategory: 'sales',
      skuType: 'select',
      values: ['M'],
    }
    const infoLength: SkuAttr = {
      name: '长度',
      attrCategory: 'info',
      skuType: 'info',
      values: [],
      ozonType: 'String',
    }
    renderForProduct(baseProduct(), [infoLength, salesColor, salesSize])
    setInfoInputs(['7'])

    expect(document.querySelectorAll('#skuTableWrap td[data-sku-attr-id]')).toHaveLength(0)
    const colorCell = document.querySelector<HTMLTableCellElement>('#skuTableWrap td[data-sku-attr-index="1"]')
    const sizeCell = document.querySelector<HTMLTableCellElement>('#skuTableWrap td[data-sku-attr-index="2"]')
    expect(colorCell!.getAttribute('data-sku-attr-name')).toBe(evilName)
    expect(colorCell!.getAttribute('data-original')).toBe('红&"<')
    expect(sizeCell!.getAttribute('data-original')).toBe('M')
    expect(document.querySelector('#skuTableWrap td[data-sku-attr-id="666666"]')).toBeNull()
    expect(document.querySelector('#skuTableWrap td[data-sku-attr-name="伪造"]')).toBeNull()
    const infoInput = document.querySelector<HTMLInputElement>('#skuTableWrap input[data-sku-info-index="0"]')
    expect(infoInput!.getAttribute('data-sku-info-name')).toBe('长度')

    const rows = legacy.collectSkuTableData()
    expect(rows).toHaveLength(1)
    expect(rows[0].combo).toEqual({ [evilName]: '红&"<', 尺码: 'M', 长度: '7' })
  })

  it('重复同名无 attrId 属性存在歧义时 fail-closed 而非静默串列', () => {
    const duplicateNoIdAttrs: SkuAttr[] = [
      { name: '颜色', attrCategory: 'sales', skuType: 'select', values: ['红'] },
      { name: '颜色', attrCategory: 'sales', skuType: 'select', values: ['蓝'] },
    ]
    renderForProduct(baseProduct(), duplicateNoIdAttrs)

    // 两个无 attrId 列各自仍有唯一源索引身份
    const cells = Array.from(document.querySelectorAll<HTMLTableCellElement>('#skuTableWrap td[data-sku-attr-index]'))
    expect(cells.map(cell => cell.getAttribute('data-sku-attr-index'))).toEqual(['0', '1'])
    expect(cells.every(cell => !cell.hasAttribute('data-sku-attr-id'))).toBe(true)

    expect(() => legacy.collectSkuTableData()).toThrow('SKU属性身份存在歧义，已拒绝保存')
  })

  it('hostile duplicate name 的 fail-closed 错误经 legacy Toast innerHTML 展示时不注入 DOM/不执行内容', async () => {
    const hostileName = '<img src=x onerror="window.__toastXss=1"><script>window.__toastXss=2</script>'
    const hostileValue = '<svg onload="window.__toastXss=3"></svg>'
    const duplicateHostile: SkuAttr[] = [
      { name: hostileName, attrId: 91001, attrCategory: 'sales', skuType: 'select', values: [hostileValue] },
      { name: hostileName, attrId: 91002, attrCategory: 'sales', skuType: 'select', values: ['blue'] },
    ]
    const product = baseProduct({ title: '测试商品' })
    renderForProduct(product, duplicateHostile)
    ;(window as any).__toastXss = undefined
    const container = installLegacyToast()

    let caught: Error | null = null
    try {
      legacy.collectSkuTableData()
    } catch (error) {
      caught = error as Error
    }
    expect(caught).toBeInstanceOf(Error)
    expect(caught!.message).toBe('SKU属性身份存在歧义，已拒绝保存')
    expect(caught!.message).not.toContain(hostileName)
    expect(caught!.message).not.toContain('<')

    const result = await legacy.saveProductData(product)
    expect(result).toBe(false)
    expect((window as any).__toastXss).toBeUndefined()
    expect(container.children).toHaveLength(1)

    const toast = container.firstElementChild as HTMLElement
    expect(toast.querySelector('img')).toBeNull()
    expect(toast.querySelector('script')).toBeNull()
    expect(toast.querySelector('svg[onload]')).toBeNull()
    expect(document.querySelectorAll('#toastContainer img, #toastContainer script')).toHaveLength(0)
    const messageSpan = toast.querySelector('span')
    expect(messageSpan).not.toBeNull()
    expect(messageSpan!.children).toHaveLength(0)
    expect(toast.textContent).toContain('保存失败: SKU属性身份存在歧义，已拒绝保存')
    expect(toast.textContent).not.toContain('<img')
    expect(toast.textContent).not.toContain(hostileName)

    // 普通重复属性仍 fail-closed
    renderForProduct(baseProduct(), [
      { name: '颜色', attrCategory: 'sales', skuType: 'select', values: ['红'] },
      { name: '颜色', attrCategory: 'sales', skuType: 'select', values: ['蓝'] },
    ])
    expect(() => legacy.collectSkuTableData()).toThrow('SKU属性身份存在歧义，已拒绝保存')
  })
})

function renderImageTableOnly() {
  document.body.innerHTML = `
    <span id="skuImageCount"></span>
    <table><tbody id="skuImageTableBody"></tbody></table>
  `
  ;(window as any).__skuImageXss = undefined
  ;(window as any)._skuImages = {}
}

describe('legacy collect.js SKU 图片表格动态文本转义', () => {
  it('SKU combo 动态文本按 HTML text context 编码，不生成活动元素或属性', () => {
    renderImageTableOnly()
    const imgPayload = '<img src=x onerror="window.__skuImageXss=1">'
    const attrPayload = '红色" data-x="1" onmouseover="window.__skuImageXss=2"><svg onload="window.__skuImageXss=3"></svg>'
    const markupPayload = "M & <b>bold</b> 'quote'"

    legacy.renderSkuImageTable([
      { 商品颜色: imgPayload },
      { 商品颜色: attrPayload },
      { 商品颜色: markupPayload, 尺码: 'L' },
    ])

    const tbody = document.getElementById('skuImageTableBody')!
    const labels = Array.from(tbody.querySelectorAll<HTMLElement>('.sku-image-label'))
    expect(labels).toHaveLength(3)
    expect(labels.map(label => label.textContent)).toEqual([
      imgPayload,
      attrPayload,
      `${markupPayload} / L`,
    ])
    labels.forEach(label => expect(label.children).toHaveLength(0))
    expect(tbody.querySelector('img')).toBeNull()
    expect(tbody.querySelector('svg')).toBeNull()
    expect(tbody.querySelector('b')).toBeNull()
    expect(tbody.querySelector('[onerror], [onload], [onmouseover], [data-x]')).toBeNull()
    expect((window as any).__skuImageXss).toBeUndefined()
    expect(tbody.querySelectorAll('tr[data-sku-image-index]')).toHaveLength(3)
    expect(
      Array.from(tbody.querySelectorAll('.sku-image-count-small')).map(el => el.textContent),
    ).toEqual(['0/30 张', '0/30 张', '0/30 张'])
    expect(document.getElementById('skuImageCount')!.textContent).toBe('0')
  })

  it('销售属性值含注入标记时，经 generateSkuTable 渲染到图片表格仍仅显示为文本', () => {
    renderImageTableOnly()
    const payload = '<img src=x onerror="window.__skuImageXss=1">'
    renderForProduct(baseProduct(), [
      {
        name: '商品颜色',
        attrId: 10096,
        attrCategory: 'sales',
        skuType: 'color',
        values: [payload, '红色'],
        valueIds: [],
        dictionaryId: 10096,
      },
    ])

    const tbody = document.getElementById('skuImageTableBody')!
    const labels = Array.from(tbody.querySelectorAll<HTMLElement>('.sku-image-label'))
    expect(labels.map(label => label.textContent)).toEqual([payload, '红色(красный)'])
    labels.forEach(label => expect(label.children).toHaveLength(0))
    expect(tbody.querySelector('img')).toBeNull()
    expect(tbody.querySelector('[onerror]')).toBeNull()
    expect(tbody.querySelectorAll('tr[data-sku-image-index]')).toHaveLength(2)
    expect((window as any).__skuImageXss).toBeUndefined()
  })

  it('已保存 Ozon SKU combo 的注入标记在图片表格中仅显示为文本', () => {
    renderImageTableOnly()
    const payload = '尺码" onmouseover="window.__skuImageXss=2"><svg onload="window.__skuImageXss=3"></svg>'
    const product = baseProduct({
      skus: [{ title: '测试商品', combo: { 尺码: payload } }],
    })
    renderForProduct(product, [SIZE_ATTR])

    const tbody = document.getElementById('skuImageTableBody')!
    const label = tbody.querySelector<HTMLElement>('.sku-image-label')!
    expect(label.textContent).toBe(payload)
    expect(label.children).toHaveLength(0)
    expect(tbody.querySelector('svg')).toBeNull()
    expect(tbody.querySelector('[onmouseover], [onload]')).toBeNull()
    expect(tbody.querySelectorAll('tr[data-sku-image-index]')).toHaveLength(1)
    expect((window as any).__skuImageXss).toBeUndefined()
  })

  it('正常颜色标签、图片计数、表格列与图片渲染语义保持不变', () => {
    renderImageTableOnly()
    const product = baseProduct({
      images: [],
      skus: [
        {
          title: '测试商品',
          combo: { 商品颜色: '红色', 尺码: 'M' },
          sourcePrice: 10,
          price: 20,
          oldPrice: 30,
          images: ['https://img.example.com/a.jpg'],
        },
      ],
    })
    renderForProduct(product, [COLOR_ATTR, { ...SIZE_ATTR, values: ['M'] }])

    const tbody = document.getElementById('skuImageTableBody')!
    expect(tbody.querySelectorAll('tr[data-sku-image-index]')).toHaveLength(1)
    const row = tbody.querySelector<HTMLTableRowElement>('tr[data-sku-image-index="0"]')!
    expect(row.querySelector('.sku-image-label')!.textContent).toBe('红色(красный) / M')
    expect(row.querySelector('.sku-image-count-small')!.textContent).toBe('1/30 张')
    const cells = row.querySelectorAll('td')
    expect(cells).toHaveLength(2)
    expect(cells[0].classList.contains('col-sku')).toBe(true)
    expect(cells[1].classList.contains('col-img')).toBe(true)
    expect(row.querySelector('#skuImageCell-0')).not.toBeNull()

    const img = row.querySelector<HTMLImageElement>('.sku-image-card img')
    expect(img).not.toBeNull()
    expect(img!.getAttribute('src')).toBe(
      '/api/image_proxy?url=' + encodeURIComponent('https://img.example.com/a.jpg'),
    )
    expect(img!.getAttribute('alt')).toBe('SKU图片1')
    expect(row.querySelector('.main-badge')!.textContent).toBe('主图')
    expect(row.querySelectorAll('.card-action-btn')).toHaveLength(4)
    expect(document.getElementById('skuImageCount')!.textContent).toBe('1')
  })

  it('空组合保持占位行与两列表格语义', () => {
    renderImageTableOnly()
    legacy.renderSkuImageTable([])

    const tbody = document.getElementById('skuImageTableBody')!
    const placeholder = tbody.querySelector<HTMLTableCellElement>('.table-empty')
    expect(tbody.querySelectorAll('tr')).toHaveLength(1)
    expect(placeholder).not.toBeNull()
    expect(placeholder!.getAttribute('colspan')).toBe('2')
    expect(placeholder!.textContent).toBe('添加销售属性后在此处管理各SKU图片')
  })
})
