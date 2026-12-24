import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { beforeAll, beforeEach, describe, expect, it } from 'vitest'

type TagProduct = {
  title?: string
  hashtags?: unknown
  tags?: unknown
  tagList?: unknown
  attributes?: Array<Record<string, any>>
  [key: string]: any
}

interface LegacyCollectApi {
  normalizeTagEntries: (list: unknown) => string[]
  formatTagAttributeText: (tags: unknown) => string
  getProductTags: (product: TagProduct) => string[]
  collectEditFormToProduct: (product: TagProduct, opts?: { skipValidation?: boolean }) => void
}

let legacy: LegacyCollectApi

const LEGACY_COLLECT_PATH = resolve(__dirname, '../public/legacy/collect.js')
const LEGACY_COLLECT_MIRROR_PATH = resolve(__dirname, '../../frontend/js/pages/collect.js')

function loadLegacyCollect(): LegacyCollectApi {
  const code = readFileSync(LEGACY_COLLECT_PATH, 'utf8')
  const storeStub = { subscribe: () => () => undefined }
  const routerStub = { register: () => undefined }
  ;(window as any).Store = storeStub
  ;(window as any).Router = routerStub
  // legacy collect.js 由 loader.ts 在运行时动态加载；这里在 jsdom 全局执行后取出标签相关函数。
  const factory = new Function(
    'window',
    'document',
    'Store',
    'Router',
    'console',
    `${code}\n;return { normalizeTagEntries, formatTagAttributeText, getProductTags, collectEditFormToProduct };`,
  )
  return factory(window, document, storeStub, routerStub, console) as LegacyCollectApi
}

beforeAll(() => {
  legacy = loadLegacyCollect()
})

beforeEach(() => {
  document.body.innerHTML = ''
  const w = window as any
  w._currentTags = []
  w._currentAttributes = []
  w._skuAttrs = []
  w._selectedCategory = undefined
})

describe('legacy collect.js 标签统一读写', () => {
  it('getProductTags 按 hashtags → tags → tagList → 23171 顺序读取并去 # / 去重', () => {
    expect(
      legacy.getProductTags({
        hashtags: ['#Сквиш', 'Йо йо', ' Йо   йо ', 'Сквиш'],
        tags: ['镜像标签'],
        attributes: [{ id: 23171, value: '#旧属性' }],
      }),
    ).toEqual(['Сквиш', 'Йо йо'])

    expect(
      legacy.getProductTags({
        tags: ' #a, b，a ',
        attributes: [{ id: 23171, value: '#旧属性' }],
      }),
    ).toEqual(['a', 'b'])

    expect(
      legacy.getProductTags({
        tagList: ['#x', 'x', 'y'],
      }),
    ).toEqual(['x', 'y'])

    // 回退 23171 时去掉 #，不产生 ## 重复显示
    expect(
      legacy.getProductTags({
        attributes: [{ id: '23171', value: '#Шар_трансформер #Йо #йо' }],
      }),
    ).toEqual(['Шар_трансформер', 'Йо', 'йо'])

    expect(
      legacy.getProductTags({
        attributes: [{ attrId: 23171, values: [{ value: '#a #b' }] }],
      }),
    ).toEqual(['a', 'b'])
  })

  it('formatTagAttributeText 与后端 23171 格式化语义一致', () => {
    expect(
      legacy.formatTagAttributeText([
        'Сквиш',
        'Йо йо',
        'Шар-трансформер',
        'Ферромагнитная жидкость',
        'Симпл димпл',
        'Поп иты',
        'Снаперс',
        'Скейт парк',
        'Сквиши',
        'Yo Yo',
      ]),
    ).toBe(
      '#Сквиш #Йо #йо #Шар_трансформер #Ферромагнитная #жидкость #Симпл #димпл ' +
        '#Поп #иты #Снаперс #Скейт #парк #Сквиши #Yo',
    )
    expect(legacy.formatTagAttributeText(['#a-b', 'a b', 'a-b'])).toBe('#a_b #a #b')
  })

  it('保存时写入 hashtags/tags 并同步替换 23171', () => {
    const product: TagProduct = {
      title: 't',
      attributes: [
        { id: 23171, name: 'Хештеги', value: '#старый', values: [{ value: '#старый' }] },
        { id: 9048, name: '型号名称', value: 'AI-1' },
      ],
    }
    ;(window as any)._currentTags = ['#Новый тег', 'Йо йо', 'Новый тег', '']

    legacy.collectEditFormToProduct(product, { skipValidation: true })

    expect(product.hashtags).toEqual(['Новый тег', 'Йо йо'])
    expect(product.tags).toEqual(['Новый тег', 'Йо йо'])
    expect((window as any)._currentTags).toEqual(['Новый тег', 'Йо йо'])

    const tagAttrs = (product.attributes || []).filter(
      attr => String(attr.id ?? attr.attrId ?? attr.attribute_id ?? '') === '23171',
    )
    expect(tagAttrs).toHaveLength(1)
    expect(tagAttrs[0].value).toBe('#Новый #тег #Йо #йо')
    expect(tagAttrs[0].values).toEqual([{ value: '#Новый #тег #Йо #йо' }])
  })

  it('保存空标签时移除旧 23171，无旧属性时按需新增', () => {
    const product: TagProduct = {
      title: 't',
      attributes: [
        { id: 23171, name: 'Хештеги', value: '#старый' },
        { id: 9048, name: '型号名称', value: 'AI-1' },
      ],
    }
    ;(window as any)._currentTags = []
    legacy.collectEditFormToProduct(product, { skipValidation: true })
    expect(product.hashtags).toEqual([])
    expect(product.tags).toEqual([])
    expect((product.attributes || []).some(a => String(a.id) === '23171')).toBe(false)

    const fresh: TagProduct = {
      title: 't',
      attributes: [{ id: 9048, name: '型号名称', value: 'AI-1' }],
    }
    ;(window as any)._currentTags = ['#edc']
    legacy.collectEditFormToProduct(fresh, { skipValidation: true })
    const tagAttrs = (fresh.attributes || []).filter(a => String(a.id) === '23171')
    expect(tagAttrs).toHaveLength(1)
    expect(tagAttrs[0].value).toBe('#edc')
    expect(tagAttrs[0].values).toEqual([{ value: '#edc' }])
  })

  it('frontend/js/pages/collect.js 与运行时 public/legacy/collect.js 保持一致', () => {
    expect(readFileSync(LEGACY_COLLECT_MIRROR_PATH, 'utf8')).toBe(
      readFileSync(LEGACY_COLLECT_PATH, 'utf8'),
    )
  })
})
