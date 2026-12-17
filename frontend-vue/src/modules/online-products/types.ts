/**
 * 内容评分（批量评分 / 批量优化）契约类型。
 *
 * 口径来源：docs/research/ozonAI上品助手/V2.5.9/08-云端AI模块.md 第 7 节
 *   - 三模块：媒体 45 分（"图片和视频"）、文本 25 分（"描述和富文本描述"）、属性 30 分（"其他属性"）
 *   - 等级：<40 低 #f56c6c / <80 基础 #e6a23c / ≥80 高 #67c23a
 *   - 未取得官方评级时显示 "--"（前端渲染为"未评级"，禁止用 0 分冒充）
 *
 * 字段名与后端 `POST /api/content-optimizer/{score|plan|recheck}` 契约一一对应，不要重命名。
 */

/** 官方等级档位。 */
export type ScoreLevel = 'low' | 'basic' | 'high'

/** 等级徽章：label 与 color 由后端按官方口径下发，前端直接用，避免两处取色。 */
export interface ScoreGrade {
  level: ScoreLevel
  label: '低' | '基础' | '高'
  color: string
}

/** 三模块 key。 */
export type ScoreModuleKey = 'media' | 'text' | 'other_attributes'

/** 模块内单条评分条件（如"8 张图片 + 1 个视频"）。 */
export interface ScoreCondition {
  key: string
  /** 官方文案，例如 "8 张图片 + 1 个视频"。 */
  label: string
  fulfilled: boolean
  /** 满足该条件可提高的分值。 */
  deltaPoints: number
}

/** 待补属性（属性模块的 improveAttributes 元素）。 */
export interface ImproveAttribute {
  id: number
  name: string
  filled: boolean
}

/** 单模块得分明细。 */
export interface ScoreModule {
  key: ScoreModuleKey
  /** 官方模块名：图片和视频 / 描述和富文本描述 / 其他属性。 */
  name: string
  /** 权重（百分比，三模块合计 100）。 */
  weight: number
  /** 当前评级（0~maxPoints，可含 0.5）。 */
  rating: number
  /** 满分：media 45 / text 25 / other_attributes 30。 */
  maxPoints: number
  /** 实际得分（rating 的等价数值，便于直接求和）。 */
  points: number
  /** 未满足的条件数。 */
  missingCount: number
  conditions: ScoreCondition[]
  improveAttributes: ImproveAttribute[]
}

/** 可执行动作类型。 */
export type GapActionType =
  | 'add_images'
  | 'add_video'
  | 'extend_description'
  | 'add_rich_content'
  | 'fill_attributes'
  | 'rewrite_title'
  | 'sync_rating'

/** 缺口引用的动作（不含分值，分值在 gap.deltaPoints / 计划行上）。 */
export interface GapActionRef {
  type: GapActionType
  /** 人类可读动作名，例如"补图至 8 张"。 */
  label: string
  params: Record<string, unknown>
}

/** 提拉计划里的一条动作（带分值）。 */
export interface ScoreAction extends GapActionRef {
  deltaPoints: number
}

/** 一条缺口：缺什么 → 当前/目标 → 能提多少分 → 怎么补。 */
export interface ScoreGap {
  id: string
  module: ScoreModuleKey
  code: string
  /** 缺什么，例如"8 张图片 + 1 个视频"。 */
  label: string
  current: string | number | null
  target: string | number | null
  deltaPoints: number
  attributes: ImproveAttribute[]
  action: GapActionRef
  /** 是否可由系统自动补齐；false 表示需人工确认。 */
  auto: boolean
  /** 被阻塞的原因（缺素材、缺模板、依赖未就绪等）。 */
  blocked?: string
}

/** 单个商品的评分结果。 */
export interface ScoreItem {
  id: number
  sku: string
  offerId: string
  title: string
  image: string
  score: {
    /** 官方总分（未评级为 null；旧后端可能回落公式分，前端 normalize 后统一为官方分或 null）。 */
    total: number | null
    /** 官方等级徽章（未评级时为后端兜底档，界面以 ready/source 判定未评级）。 */
    grade: ScoreGrade
    /** 官方评级是否已取到；false 时界面必须显示"未评级"。 */
    ready: boolean
    /** official=已同步官方评级；unrated=尚未评级；estimated=仅公式预估（新后端 source 口径，旧后端无此值）。 */
    source: 'official' | 'unrated' | 'estimated'
    syncedAt: string
    /** 官方分（与 total 同值，未评级为 null；新后端下发，旧后端无此字段）。 */
    officialTotal?: number | null
    /** 公式预估总分（本地规则推算；有官方分时同样下发供对比，界面须标注「预估」）。 */
    estimatedTotal?: number | null
    /** 公式预估总分（estimatedTotal 的别名，兼容旧后端/旧代码）。 */
    formulaTotal?: number | null
    /** 是否为公式预估（未评级时 true，官方分时 false）。 */
    isEstimated?: boolean
    /** 本次评分检查时间（ISO 字符串，新后端下发）。 */
    checkedAt?: string
    /** 是否命中后端进程内评分卡缓存（300s）。 */
    cached?: boolean
    /** 评分来源：official=官方分 / estimated=公式预估（未评级）/ unrated=无数据。WS2 展示层用此区分「官方分 vs 预估分」。 */
    scoreSource?: 'official' | 'estimated' | 'unrated'
  }
  modules: ScoreModule[]
  gaps: ScoreGap[]
  /** 把所有缺口补完可提升的分数。 */
  potentialGain: number
}

/** 批量评分汇总。 */
export interface ScoreSummary {
  count: number
  avgScore: number
  gradeDist: Record<ScoreLevel, number>
  /** 全部可提分合计。 */
  totalGain: number
}

export interface ScoreResponse {
  items: ScoreItem[]
  summary: ScoreSummary
}

/** 提拉计划里单个商品的动作集合。 */
export interface ScorePlanItem {
  id: number
  actions: ScoreAction[]
  expectedGain: number
}

export interface ScorePlanResponse {
  items: ScorePlanItem[]
  expectedGainTotal: number
  byModule: Partial<Record<ScoreModuleKey, number>>
  /** 分块生成计划时逐块错误（可读文案）。 */
  errors?: string[]
}

/** 复评结果（执行前后对比）。 */
export interface RecheckItem {
  id: number
  before: number
  after: number
  delta: number
  byModule: Partial<Record<ScoreModuleKey, number>>
}

export interface RecheckResponse {
  items: RecheckItem[]
  /** 分块复评时逐块错误（可读文案），不阻断其余块结果。 */
  errors?: string[]
}

/** 批量优化（既有 /api/content-optimizer/batch）勾选项，供计划执行阶段复用。 */
export interface BatchOptimizeFlags {
  optimizeTitle?: boolean
  optimizeDescription?: boolean
  optimizeAttributes?: boolean
  optimizeRichContent?: boolean
  optimizeImages?: boolean
  completeImageSet?: boolean
  generateVideo?: boolean
  skipOptimized?: boolean
  /** 水印模板 id（0=不加水印仍裁切放大）；后端 service.py 归一为正整数才保留。 */
  retouchTemplateId?: number
}

/** 逐件动作：每个商品只带自己的动作 flags（组级 flags 只保留 skipOptimized / 模板等共享执行策略）。 */
export interface BatchItemAction {
  id: number
  flags: BatchOptimizeFlags
}

/** 冻结的范围快照条目（列表/中心/单条入口共用；含 storeId 供多店铺展示与逐店校验）。 */
export interface OptimizeScopeItem {
  id: number
  storeId?: string | number
  store?: string
  offerId?: string
  sku?: string
  title?: string
  image?: string
}

/** 本次提交/配置前冻结的只读范围快照。 */
export interface OptimizeScopeSnapshot {
  source: 'list' | 'center' | 'single' | 'retry' | 'plan' | 'auto'
  ids: number[]
  items: OptimizeScopeItem[]
  /** 多店铺件数汇总（展示用；storeId/store 缺省归入“未知店铺”）。 */
  storeCounts: Array<{ store: string; count: number }>
  retry?: boolean
}

/** Expected-score sync state projected onto online-product rows / history / progress. */
export type ScoreSyncState = 'pending' | 'synced' | 'unchanged' | 'failed' | 'superseded' | ''

export interface ListingOptimizationStatus {
  status: string
  at: string | null
  recordId: number | null
  /** Official Ozon content total when this attempt started. */
  scoreBefore?: number | null
  /** Projected total shown as 预计 only while pending/failed; null once settled. */
  scoreExpected?: number | null
  /** True once the official readback settled (synced or confirmed unchanged). */
  scoreSynced?: boolean
  /** Official score after settlement (synced = new score, unchanged = current score). */
  scoreActual?: number | null
  scoreSyncState?: ScoreSyncState | 'checking' | null
  scoreSyncDueAt?: string | null
  scoreSyncLastAt?: string | null
  scoreSyncError?: string
  scoreSyncSettledAt?: string | null
}

export interface ScoreSyncStatusItem {
  id: number
  contentScore?: number | null
  optimizationStatus?: ListingOptimizationStatus | null
}

export interface ScoreSyncStatusResponse {
  items: ScoreSyncStatusItem[]
  records?: Array<{ id: number; optimizationStatus?: ListingOptimizationStatus | null }>
}

/** 批量任务进度行（既有 /api/content-optimizer/batch/progress/{groupId} 的 items[]，字段与 BatchOptimizeDialog 历史实现对齐）。 */
export interface BatchProgressItem {
  id: number
  sku?: string
  title?: string
  image?: string
  offerId?: string
  ratingBefore?: number | null
  ratingAfter?: number | null
  scoreBefore?: number | null
  scoreExpected?: number | null
  scoreSynced?: boolean
  scoreActual?: number | null
  scoreSyncState?: ScoreSyncState | 'checking' | null
  scoreSyncDueAt?: string | null
  scoreSyncLastAt?: string | null
  scoreSyncError?: string | null
  stage?: string
  status: string
  note?: string
  warning?: string
  taskId?: string
  historyId?: number
  canRefresh?: boolean
  attributeGroup?: unknown
  attributeCompletion?: unknown
  media?: unknown
  scoreGroups?: unknown
  /** 富内容草稿相关的待确认/草稿编号字段（后端可能平铺，也可能在 media.richContent）。 */
  draftId?: number | string
  draft_id?: number | string
  draft?: unknown
  draftVersion?: number
  contentHash?: string
  requiresExplicitOverwrite?: boolean
  pendingReview?: boolean
  attributes?: unknown
  platformRating?: { value?: number; status?: string; message?: string } | null
}

/** 后端可选下发的只读并发限额信息（实际并发由服务端环境变量控制）。 */
export interface BatchConcurrencyInfo {
  global?: number
  perStore?: number
  running?: number
  aiText?: number
  aiVision?: number
  aiImage?: number
  imageProcess?: number
  video?: number
  ozonStoreRead?: number
  ozonStoreWrite?: number
  [key: string]: number | undefined
}

/** 批量任务进度（既有 /api/content-optimizer/batch/progress/{groupId}）。 */
export interface BatchProgress {
  groupId?: string
  status: string
  total: number
  done: number
  running: number
  skipped: number
  failed: number
  partial?: number
  cancelled?: number
  pending_submission?: number
  /** 富内容草稿待人工确认数量（不计入完成百分比）。 */
  pending_review?: number
  interrupted?: number
  previouslyOptimized?: number
  percent?: number
  createdAt?: string
  finishedAt?: string
  /** 可选只读并发信息（旧后端可能不下发）。 */
  concurrency?: BatchConcurrencyInfo
  limits?: Record<string, number | string>
  items: BatchProgressItem[]
}

/** 页面里"商品行"用的紧凑结构（商品列表接口 + 评分结果合并后）。 */
export interface ScoreRow extends ScoreItem {
  /** 评分请求尚未返回时为 true，界面显示"评分中"。 */
  pending?: boolean
}

/** 店铺凭证/可同步状态（GET /api/online-products/store-options）。 */
export type StoreCredentialStatus = 'ok' | 'unauthorized' | 'ck_expired' | 'no_api_credential'

/** 在线商品页店铺筛选选项（来自店铺表 + 商品计数聚合）。 */
export interface StoreOption {
  id: number
  ozonStoreId: string
  alias: string
  authType: string
  authStatus: string
  credentialStatus: StoreCredentialStatus
  syncable: boolean
  reason: string
  productCount: number
  lastSyncedAt: string | null
}

/** GET /api/online-products/store-options 响应。 */
export interface StoreOptionsResponse {
  list: StoreOption[]
  totalStores: number
  syncableStores: number
  unboundProductCount: number
}

/** 全店同步时单个店铺的结果。 */
export interface StoreSyncResult {
  storeId: number
  ozonStoreId?: string
  alias: string
  ok: boolean
  total: number
  synced?: number
  inserted: number
  updated: number
  failed: number
  orphanDeleted: number
  error: string
}

/** 全店同步时被跳过的店铺及中文原因。 */
export interface SkippedStore {
  storeId: number
  ozonStoreId?: string
  alias: string
  credentialStatus?: StoreCredentialStatus
  reason: string
}

/** POST /api/online-products/sync（无 storeId）响应：保留旧顶层聚合字段并新增明细。 */
export interface SyncAllResponse {
  total: number
  synced: number
  inserted: number
  updated: number
  failed: number
  orphanDeleted: number
  storeId?: string | number | null
  storeName?: string
  storeResults?: StoreSyncResult[]
  skippedStores?: SkippedStore[]
}

// ===== 促销活动详情与退出（Ozon Promos） =====

/** v5/product/info/prices -> price_detail.marketingActions 项。 */
export interface MarketingActionSummary {
  title?: string
  value?: number | string | null
  dateFrom?: string
  dateTo?: string
}

/** 在线商品 priceDetail 缓存结构（扩展可选促销字段，兼容旧缓存）。 */
export interface OnlinePriceDetail {
  offerId?: string
  productId?: number | string | null
  currency?: string
  salePrice?: number | null
  oldPrice?: number | null
  /** 卖家活动后的上限价（marketing_seller_price），不是最终结算价。 */
  promoPrice?: number | null
  minPrice?: number | null
  minPriceValidUntil?: string | null
  marketingPeriodFrom?: string | null
  marketingPeriodTo?: string | null
  marketingActions?: MarketingActionSummary[] | null
  ozonActionsExist?: boolean
  autoAddToOzonActionsListEnabled?: boolean
  commissionPercent?: number | null
  commissionAmount?: number | null
  saleSchema?: string
  competitorPrice?: number | null
  priceIndexColor?: string | null
  priceIndexKey?: string | null
  priceIndexLabel?: string | null
  ozonIndexPrice?: number | null
  ozonIndexCurrency?: string | null
  /** 自动应用活动；不等于已参与促销活动。 */
  autoActionEnabled?: boolean
  syncedAt?: string
}

export interface Promotion {
  actionId: string | null
  title: string
  actionType: string
  isVoucher: boolean
  discountType: string
  discountValue: number | string | null
  dateFrom: string
  dateTo: string
  freezeDate: string
  status: 'active' | 'planned' | 'ended' | 'frozen' | string
  addMode: string
  actionPrice: number | null
  maxActionPrice: number | null
  alertMaxActionPrice: number | null
  alertMaxActionPriceFailed: boolean
  minSellerPrice: number | null
  basePrice: number | null
  oldPrice: number | null
  currency: string
  stock: number | null
  source: string
  exitMode: 'deactivate' | 'price_raise' | 'unsupported' | string
  exitable: boolean
  exitDisabledReason: string
}

export interface PriceBreakdown {
  currency: string
  sale: number | null
  old: number | null
  promo: number | null
  min: number | null
  minValidUntil: string | null
  priceIndexColor: string
  priceIndexKey?: string
  priceIndexLabel: string
  commissionPercent: number | null
  commissionAmount: number | null
  saleSchema: string
}

export interface PromotionDetail {
  itemId: number
  productId: string
  offerId: string
  title: string
  storeId?: number | string | null
  currency: string
  source: 'live' | 'cache' | string
  stale: boolean
  degraded: boolean
  message: string
  syncedAt: string
  participating: boolean
  participatingCount: number
  promotions: Promotion[]
  priceBreakdown: PriceBreakdown
}

export interface ExitPromotionRequest {
  requestId: string
  actionId: string
  expectProductId: string
  expectActionTitle: string
  confirmed: boolean
}

export interface ExitPromotionResponse {
  requestId: string
  status: 'succeeded' | 'failed' | 'unknown' | string
  actionId: string
  actionTitle: string
  exitMode: string
  message: string
  alreadyExited?: boolean
  promotions: PromotionDetail | null
  priceDetail?: OnlinePriceDetail | null
}

export interface PromotionExitStatus {
  requestId: string
  status: string
  actionId: string
  actionTitle: string
  actionType: string
  exitMode: string
  errorCode: string
  errorMessage: string
  message: string
  createdAt?: string | null
  finishedAt?: string | null
}

/** ===== 在线商品状态与问题（P28）===== */

export interface IssueParam {
  name?: string
  value?: string
}

export interface IssueOriginal {
  message?: string
  description?: string
  shortDescription?: string
  attributeName?: string
  params?: IssueParam[]
}

export interface IssueItem {
  level: 'error' | 'warning' | 'info' | string
  levelLabel?: string
  code?: string
  hintCode?: string
  field?: string
  attributeId?: number | null
  attributeName?: string
  state?: string
  titleZh?: string
  descriptionZh?: string | null
  suggestionZh?: string
  localized?: boolean
  original?: IssueOriginal | null
  originalRaw?: Record<string, unknown> | null
}

export interface AvailabilityReason {
  id?: number | string | null
  text?: string
}

export interface AvailabilityItem {
  sku?: string | number | null
  source?: string
  availability?: string
  availabilityLabel?: string
  reasons?: AvailabilityReason[]
}

export interface StatusDetail {
  rawStatus?: string
  statusName?: string
  statusDescription?: string
  statusTooltip?: string
  statusFailed?: string
  moderateStatus?: string
  validationStatus?: string
  statusUpdatedAt?: string
  isCreated?: boolean | null
  archived?: boolean
  autoArchived?: boolean
  visibility?: { hasPrice?: boolean | null; hasStock?: boolean | null }
  availabilities?: AvailabilityItem[]
  availabilityHints?: string[]
  checkedAt?: string | null
  stale?: boolean
  staleReason?: string
  syncError?: string
  statusesRaw?: Record<string, unknown> | null
}

export interface OnlineProductStatusFields {
  statusLabel?: string
  ozonStatus?: string
  statusCheckedAt?: string | null
  statusDetail?: StatusDetail | null
  issues?: IssueItem[]
  issueLevel?: string
  issueCount?: number
  statusSyncError?: string
  statusStale?: boolean
  staleReason?: string
}

export interface SyncStatusStoreSummary {
  storeId: string
  storeName: string
  status: 'ok' | 'partial' | 'failed' | 'skipped' | string
  checked: number
  updated: number
  failed: number
  skipped: number
  message: string
}

export interface SyncStatusResponse {
  checked: number
  updated: number
  failed: number
  skipped: number
  finishedAt: string
  storeSummary: SyncStatusStoreSummary[]
}
