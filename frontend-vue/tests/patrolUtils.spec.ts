import { describe, expect, it } from 'vitest'
import {
  buildComplaintCopyText,
  buildComplaintPreviewLines,
  buildKickExecuteConfirmMsg,
  buildPagerItems,
  buildShopCookieTip,
  calculateDifference,
  cnyToRub,
  DEFAULT_APPEAL_TEXT,
  formatDurationMs,
  formatFileSize,
  formatLogTime,
  formatPatrolPriceCny,
  formatTaskClock,
  kickConfigSummary,
  kickLabel,
  monitorTaskProgress,
  normalizeKickConfig,
  normalizeName,
  normalizeOfferInput,
  parseBatchSearch,
  parsePriceValue,
  progressItemToLogLines,
  shortUrl,
  taskDurationMs,
  translatePriceError,
  trimTxt,
  validatePsdFile,
} from '../src/modules/patrol/utils'

describe('patrol utils · 输入解析', () => {
  it('批量搜索解析：空白/换行/中英文逗号/分号/制表符分隔并去重保序', () => {
    expect(parseBatchSearch('  1001 1002\n1003,1004，1005；1006;1001\t1007  ')).toEqual([
      '1001',
      '1002',
      '1003',
      '1004',
      '1005',
      '1006',
      '1007',
    ])
    expect(parseBatchSearch('')).toEqual([])
    expect(parseBatchSearch('   ')).toEqual([])
    expect(parseBatchSearch(null)).toEqual([])
    expect(parseBatchSearch('A\u00a0B')).toEqual(['A', 'B'])
  })

  it('货号/SKU 输入中文逗号转英文逗号', () => {
    expect(normalizeOfferInput('A，B,C')).toBe('A,B,C')
    expect(normalizeOfferInput(null)).toBe('')
  })

  it('商品名称规范化：去首尾空白、不换行空格、折叠空白', () => {
    expect(normalizeName('  Hello\u00a0  World\u3000X  ')).toBe('Hello World X')
  })

  it('截断文本与证据链接缩写', () => {
    expect(trimTxt('abcdef', 4)).toBe('abcd…')
    expect(trimTxt('abcd', 4)).toBe('abcd')
    expect(trimTxt(null, 4)).toBe('')
    const long = 'https://disk.yandex.ru/client/disk/1234567890/abcdefghij'
    expect(shortUrl(long)).toBe(`${long.slice(0, 22)}…${long.slice(-10)}`)
    expect(shortUrl('https://short')).toBe('https://short')
  })
})

describe('patrol utils · 价格与汇率', () => {
  it('processPrice：去空白、逗号转点、截去末位币符', () => {
    expect(parsePriceValue('1 180 ₽')).toBe(1180)
    expect(parsePriceValue('1 100 ₽')).toBe(1100)
    expect(parsePriceValue('1,5 $')).toBe(1.5)
    expect(parsePriceValue(null)).toBe(0)
  })

  it('差价计算：贵/便宜/暂无数据', () => {
    expect(calculateDifference('1 180 ₽', '1 100 ₽')).toBe('贵80.00')
    expect(calculateDifference('900 ₽', '1 100 ₽')).toBe('便宜200.00')
    expect(calculateDifference('', '1 100 ₽')).toBe('暂无数据')
    expect(calculateDifference('1 180 ₽', null)).toBe('暂无数据')
  })

  it('详情人民币换算与缺失兜底', () => {
    expect(formatPatrolPriceCny('1 180 ₽', 0.08)).toBe('¥94.40')
    expect(formatPatrolPriceCny(null, 0.08)).toBe('—')
    expect(formatPatrolPriceCny('1 180 ₽', 0)).toBe('—')
    expect(cnyToRub('80', 12.5)).toBe('1000.00')
    expect(cnyToRub('', 12.5)).toBeNull()
    expect(cnyToRub('80', null)).toBeNull()
  })

  it('改价错误映射', () => {
    expect(translatePriceError('old price is less than price')).toBe('折扣前价格不能低于售价')
    expect(translatePriceError('MinPrice must be less or equals than price')).toBe('最低价格不能高于售价')
    expect(translatePriceError('discount_too_big')).toBe('折扣过大')
    expect(translatePriceError('discount_for_average_price_is_too_small')).toBe('折扣过小')
    expect(translatePriceError('цена слишком низкая')).toBe('价格过低')
    expect(translatePriceError('цена слишком высокая')).toBe('价格过高')
    expect(translatePriceError('price_out_of_range')).toBe('价格超出允许范围')
    expect(translatePriceError('some other error')).toBeNull()
    expect(translatePriceError('')).toBeNull()
  })
})

describe('patrol utils · 投诉文案', () => {
  it('复制文本：含真实证明链接', () => {
    const text = buildComplaintCopyText('OWN1', [{ sku: 'A' }, { sku: 'B' }], 'https://disk.yandex.ru/d/1')
    expect(text).toContain('您好，我要投诉别的卖家未经我的允许复制了我的商品内容，严重影响了我的权益，请查证后将他们下架删除！')
    expect(text).toContain('我的ozon sku id：OWN1')
    expect(text).toContain('我要投诉抄袭的商品：')
    expect(text).toContain('1.ozon sku id:A\n2.ozon sku id:B')
    expect(text.endsWith('我的证明文件链接：https://disk.yandex.ru/d/1')).toBe(true)
  })

  it('复制文本：无链接时使用可替换占位', () => {
    const text = buildComplaintCopyText('OWN1', [{ sku: 'A' }], '')
    expect(text.endsWith('我的证明文件链接：请补充 PSD 源文件网盘链接，推荐 Yandex 网盘(复制替换后发送 Ozon 客服)')).toBe(true)
  })

  it('预览行：无链接时提示先点生成PSD证明', () => {
    const lines = buildComplaintPreviewLines('OWN1', [{ sku: 'A' }], null)
    expect(lines[0]).toContain('您好，我要投诉别的卖家')
    expect(lines[1]).toBe('我的ozon sku id：OWN1')
    expect(lines[2]).toBe('我要投诉抄袭的商品：')
    expect(lines[3]).toBe('1.ozon sku id:A')
    expect(lines[4]).toBe('我的证明文件链接：请先点『生成PSD证明』自动上传 Yandex 网盘(或将占位替换为真实链接)')
  })
})

describe('patrol utils · 踢跟卖辅助', () => {
  it('kickLabel 优先级：SKU > 货号 > 商品#userShopId', () => {
    expect(kickLabel({ sku: '123', offerId: 'OF1', userShopId: 9 })).toBe('SKU 123')
    expect(kickLabel({ sku: '', offerId: 'OF1', userShopId: 9 })).toBe('货号 OF1')
    expect(kickLabel({ sku: null, offerId: '', userShopId: 9 })).toBe('商品#9')
    expect(kickLabel({ sku: null, offerId: null, userShopId: null })).toBe('商品')
  })

  it('Cookie 不可用提示：最多 5 个店铺名', () => {
    expect(buildShopCookieTip(['A', 'B'])).toBe('店铺Cookie不可用，请重新绑定后重试（涉及店铺：A、B）')
    expect(buildShopCookieTip(['A', 'B', 'C', 'D', 'E', 'F', 'G'])).toBe(
      '店铺Cookie不可用，请重新绑定后重试（涉及店铺：A、B、C、D、E 等 7 个店铺）',
    )
  })

  it('配置归一化：默认值、空文案回退模板、非法值兜底', () => {
    const defaults = normalizeKickConfig(null)
    expect(defaults).toEqual({
      cond1: false,
      cond2: true,
      cond3: true,
      appeal: 'notMine',
      text: DEFAULT_APPEAL_TEXT,
      psd: true,
    })
    const normalized = normalizeKickConfig({ cond1: true, cond2: false, cond3: false, appeal: 'price', text: '   ', psd: false })
    expect(normalized.cond1).toBe(true)
    expect(normalized.cond2).toBe(false)
    expect(normalized.cond3).toBe(false)
    expect(normalized.appeal).toBe('price')
    expect(normalized.text).toBe(DEFAULT_APPEAL_TEXT)
    expect(normalized.psd).toBe(false)
    expect(normalizeKickConfig({ appeal: 'bad' }).appeal).toBe('notMine')
    expect(normalizeKickConfig({ conds: ['cond1', 'cond3'], text: ' x ' }).text).toBe('x')
    expect(normalizeKickConfig({ conds: ['cond1', 'cond3'] }).cond1).toBe(true)
    expect(normalizeKickConfig({ conds: ['cond1', 'cond3'] }).cond2).toBe(false)
  })

  it('执行确认文案区分是否开启 PSD', () => {
    expect(buildKickExecuteConfirmMsg(true)).toContain('每图层 35 积分')
    expect(buildKickExecuteConfirmMsg(true)).toContain('提交后无法撤回')
    expect(buildKickExecuteConfirmMsg(false)).not.toContain('PSD')
    expect(buildKickExecuteConfirmMsg(false)).toContain('提交后无法撤回')
  })

  it('配置摘要', () => {
    const summary = kickConfigSummary({
      cond1: true,
      cond2: false,
      cond3: true,
      appeal: 'price',
      text: 'abc',
      psd: true,
    })
    expect(summary).toContain('比我贵的、和我相同的')
    expect(summary).toContain('申诉=价格异常')
    expect(summary).toContain('上传证据(PSD)=开启')
  })

  it('PSD 文件校验：后缀与 100MB 上限', () => {
    expect(validatePsdFile({ name: 'proof.psd', size: 100 })).toBeNull()
    expect(validatePsdFile({ name: 'PROOF.PSD', size: 104857600 })).toBeNull()
    expect(validatePsdFile({ name: 'proof.png', size: 100 })).toBe('仅支持 .psd 文件')
    expect(validatePsdFile({ name: 'proof.psd', size: 104857601 })).toBe('文件超过 100MB，请压缩后再上传')
    expect(validatePsdFile(null)).toBeNull()
  })

  it('逐商品结果日志行', () => {
    const lines = progressItemToLogLines({
      sku: 'S1',
      ok: true,
      total: 3,
      matched: 2,
      skipped: 1,
      complaints: [
        { competitorSku: 'C1', priceRub: 99, result: '成功' },
        { competitorSku: 'C2', result: '失败', msg: 'x'.repeat(50) },
        { competitorSku: 'C3', matched: true, result: '未提交' },
        { competitorSku: 'C4', matched: false, result: null },
      ],
    })
    expect(lines[0]).toEqual({ type: 'info', text: '[SKU S1] 竞品共 3 条，命中 2 条，未命中/跳过 1 条' })
    expect(lines[1]).toEqual({ type: 'success', text: '[成功] SKU C1 价99₽' })
    expect(lines[2]).toEqual({ type: 'error', text: `[失败] SKU C2 ${'x'.repeat(40)}…` })
    expect(lines[3]).toEqual({ type: 'info', text: '[命中·未提交] SKU C3' })
    expect(lines[4]).toEqual({ type: 'info', text: '[未命中] SKU C4' })
    const failed = progressItemToLogLines({ sku: 'S2', ok: false, msg: 'boom' })
    expect(failed).toEqual([{ type: 'error', text: '[SKU S2] boom' }])
  })

  it('日志时间格式 MM-DD HH:mm:ss', () => {
    expect(formatLogTime(new Date(2026, 0, 5, 9, 8, 7))).toBe('01-05 09:08:07')
  })
})

describe('patrol utils · 分页 / 任务监控', () => {
  it('分页项：首尾窗口与省略号', () => {
    expect(buildPagerItems(1, 5)).toEqual([1, 2, 3, 4, 5])
    expect(buildPagerItems(1, 2406)).toEqual([1, 2, 3, 4, 5, 6, 'next-more', 2406])
    expect(buildPagerItems(100, 2406)).toEqual([1, 'prev-more', 98, 99, 100, 101, 102, 'next-more', 2406])
    expect(buildPagerItems(2406, 2406)).toEqual([1, 'prev-more', 2401, 2402, 2403, 2404, 2405, 2406])
  })

  it('耗时 / 文件大小 / 时钟 / 进度格式化', () => {
    expect(formatDurationMs(500)).toBe('500毫秒')
    expect(formatDurationMs(5000)).toBe('5秒')
    expect(formatDurationMs(125000)).toBe('2分5秒')
    expect(formatDurationMs(120000)).toBe('2分')
    expect(formatDurationMs(7200000)).toBe('2小时')
    expect(formatDurationMs(null)).toBe('')
    expect(formatFileSize(2048)).toBe('2.0 KB')
    expect(formatFileSize(0)).toBe('')
    expect(formatTaskClock('2026-12-25 10:20:30')).toBe('10:20:30')
    expect(monitorTaskProgress({ completedCount: 3, totalCount: 7 })).toBe(42)
    expect(monitorTaskProgress({ completedCount: 3, totalCount: 0 })).toBe(0)
  })

  it('任务耗时：执行中按 now-create，已完成按 update-create，失败为空', () => {
    const create = '2026-12-25 10:00:00'
    const update = '2026-12-25 10:00:05'
    const createMs = Date.parse('2026-12-25T10:00:00')
    expect(taskDurationMs({ status: 0, createTime: create, updateTime: null }, createMs + 3000)).toBe(3000)
    expect(taskDurationMs({ status: 1, createTime: create, updateTime: update }, createMs + 99999)).toBe(5000)
    expect(taskDurationMs({ status: 3, createTime: create, updateTime: update }, createMs)).toBeNull()
    expect(taskDurationMs({ status: 0, createTime: null, updateTime: null }, createMs)).toBeNull()
  })
})
