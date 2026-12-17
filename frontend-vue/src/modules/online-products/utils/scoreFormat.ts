/**
 * 评分展示用的纯函数与常量（无副作用、无依赖）。
 *
 * 颜色口径与官方一致：达成率 ≥80% 绿、≥50% 橙、其余红；
 * 提分徽章：≥10 分绿、5–9 分蓝、<5 分灰。
 */
import type { ScoreLevel, ScoreModuleKey } from '../types'

export const MODULE_ORDER: ScoreModuleKey[] = ['media', 'text', 'other_attributes']

/** 官方模块名与满分（08-云端AI模块.md 第 7 节）。 */
export const MODULE_META: Record<ScoreModuleKey, { name: string; short: string; maxPoints: number; weight: number }> = {
  media: { name: '图片和视频', short: '图片视频', maxPoints: 45, weight: 45 },
  text: { name: '描述和富文本描述', short: '描述富文本', maxPoints: 25, weight: 25 },
  other_attributes: { name: '其他属性', short: '其他属性', maxPoints: 30, weight: 30 },
}

export function moduleName(key: ScoreModuleKey): string {
  return MODULE_META[key]?.name ?? key
}

export function moduleShort(key: ScoreModuleKey): string {
  return MODULE_META[key]?.short ?? key
}

/** 数值化（后端可能给字符串分数字段）。 */
export function num(value: unknown, fallback = 0): number {
  const n = typeof value === 'number' ? value : Number(value)
  return Number.isFinite(n) ? n : fallback
}

/** 分值显示：整数不带小数点，半分为 1 位小数。 */
export function formatPoints(value: unknown): string {
  const n = num(value)
  return Number.isInteger(n) ? String(n) : n.toFixed(1)
}

/**
 * 评分口径统一（v2 冻结）：
 * - 官方分（content_groups / content_score）为唯一展示口径，未评级显示「未评级」。
 * - 公式预估分必须带「预估」标注，不得冒充官方分（后端未评级时可能回落公式分到 total，必须用下函数判定）。
 */
export type ScoreDisplayKind = 'official' | 'estimated' | 'unrated'

export function scoreDisplayKind(score: { ready?: boolean; source?: string; scoreSource?: string; isEstimated?: boolean; total?: number | null; officialTotal?: number | null } | undefined | null): ScoreDisplayKind {
  if (!score) return 'unrated'
  if (score.scoreSource === 'estimated') return 'estimated'
  if (score.scoreSource === 'official' || score.scoreSource === 'unrated') return score.scoreSource
  // 新后端：未评级 source='estimated'（或 isEstimated=true）且 total=null，不得仅凭 source!==official 误判为 unrated 而丢预估信息
  if (score.source === 'estimated' || score.isEstimated === true) return 'estimated'
  // 旧后端：未评级回落公式分到 total 且 ready=false，按 unrated 处理（预估在 estimatedTotal/formulaTotal）
  if (score.ready === false || score.source === 'unrated') return 'unrated'
  if (score.total == null && score.officialTotal == null) return 'unrated'
  return 'official'
}

/** 评分环/圆环配色冻结口径（v2 M4）：≥80 绿 #16803c / 50–79 蓝 #1a73e8 / <50 红 #c73535（在线商品页现状三档，本期不改橙）。 */
export function officialScoreColor(total: unknown): string {
  const n = num(total)
  if (n >= 80) return '#16803c'
  if (n >= 50) return '#1a73e8'
  return '#c73535'
}

/** 评分图例（与 officialScoreColor 同口径，供列表/弹窗/内容中心共用文案）。 */
export const OFFICIAL_SCORE_LEGEND: Array<{ label: string; color: string }> = [
  { label: '≥80', color: '#16803c' },
  { label: '50–79', color: '#1a73e8' },
  { label: '<50', color: '#c73535' },
]

/** 缓存时间文案：官方评级由 Ozon 计算，本地缓存时间仅作同步提示。 */
export function formatCachedAt(syncedAt: string | null | undefined): string {
  if (!syncedAt) return '缓存 —'
  const date = new Date(syncedAt)
  if (Number.isNaN(date.getTime())) return `缓存 ${syncedAt}`
  const hh = String(date.getHours()).padStart(2, '0')
  const mm = String(date.getMinutes()).padStart(2, '0')
  return `缓存 ${hh}:${mm}`
}

/** 达成率 0~1。 */
export function rate(points: unknown, maxPoints: unknown): number {
  const max = num(maxPoints)
  if (max <= 0) return 0
  return Math.min(1, Math.max(0, num(points) / max))
}

/** 进度条颜色：按达成率。 */
export function rateColor(points: unknown, maxPoints: unknown): string {
  const r = rate(points, maxPoints)
  if (r >= 0.8) return '#67c23a'
  if (r >= 0.5) return '#e6a23c'
  return '#f56c6c'
}

/** 等级 → Element Plus tag type（颜色另由后端 grade.color 决定，这里只做兜底的语义映射）。 */
export function levelTagType(level: ScoreLevel | undefined): 'success' | 'warning' | 'danger' {
  if (level === 'high') return 'success'
  if (level === 'basic') return 'warning'
  return 'danger'
}

export type DeltaTone = 'strong' | 'normal' | 'weak'

/** 提分徽章档位：≥10 绿 / 5–9 蓝 / <5 灰。 */
export function deltaTone(delta: unknown): DeltaTone {
  const n = num(delta)
  if (n >= 10) return 'strong'
  if (n >= 5) return 'normal'
  return 'weak'
}

export function deltaClass(delta: unknown): string {
  return `delta-badge delta-${deltaTone(delta)}`
}

/** 当前值 → 目标值 的可读写法。 */
export function currentToTarget(current: unknown, target: unknown): string {
  const text = (v: unknown) => (v === null || v === undefined || v === '' ? '—' : String(v))
  return `${text(current)} → ${text(target)}`
}

/** "未评级" 判定：未同步官方评级，或后端明确标记 ready=false。 */
export function isUnrated(score: { ready?: boolean; source?: string; scoreSource?: string; isEstimated?: boolean; total?: number | null; officialTotal?: number | null } | undefined | null): boolean {
  if (!score) return true
  return scoreDisplayKind(score) !== 'official'
}

/** 是否为公式预估分（未评级回落公式计算，必须标注「预估」）。 */
export function isEstimated(score: { ready?: boolean; source?: string; scoreSource?: string; isEstimated?: boolean; total?: number | null; officialTotal?: number | null } | undefined | null): boolean {
  if (!score) return false
  if (score.scoreSource) return score.scoreSource === 'estimated'
  if (score.isEstimated === true) return true
  if (score.source === 'estimated') return true
  return score.ready === false && score.source !== 'official'
}

/* ── 预计分自动同步：状态口径与文案纯函数（供列表/悬浮/进度/历史/测试共用） ── */

export type ScoreSyncDisplayState = 'pending' | 'failed' | 'synced' | 'unchanged' | 'none'

export interface ScoreSyncStatusLike {
  scoreSynced?: boolean | null
  scoreSyncState?: string | null
  scoreExpected?: number | null
  scoreActual?: number | null
}

export function scoreSyncStateOf(status: ScoreSyncStatusLike | undefined | null): ScoreSyncDisplayState {
  if (!status) return 'none'
  const raw = status.scoreSyncState
  if (raw === 'synced' || raw === 'unchanged' || raw === 'failed') return raw
  if (raw === 'pending' || raw === 'checking') return 'pending'
  if (status.scoreSynced === true) return 'synced'
  if (status.scoreExpected != null) return 'pending'
  return 'none'
}

/** 预计值是否仍在等待/失败待重试（落定后不得再显示预计）。 */
export function isProjectedSyncState(state: ScoreSyncDisplayState): boolean {
  return state === 'pending' || state === 'failed'
}

export function scoreSyncLabel(state: ScoreSyncDisplayState): string {
  if (state === 'pending') return '预计'
  if (state === 'failed') return '同步失败'
  if (state === 'synced') return '已同步'
  if (state === 'unchanged') return '官方未变化'
  return ''
}

/** 历史/进度里的同步状态说明；空串表示旧记录无同步状态。 */
export function scoreSyncNote(state: ScoreSyncDisplayState): string {
  if (state === 'pending') return '待同步'
  if (state === 'failed') return '同步失败'
  if (state === 'synced') return '已同步官方'
  if (state === 'unchanged') return '官方未变化'
  return ''
}

/** 从 "YYYY-MM-DD HH:MM:SS" 或 ISO 字符串提取 HH:mm（后端时间为本地 naive 时间，避免时区偏移）。 */
export function formatSyncClock(value?: string | null): string {
  if (!value) return ''
  const match = String(value).match(/(\d{1,2}):(\d{2})/)
  return match ? `${match[1].padStart(2, '0')}:${match[2]}` : ''
}

/** 解析后端 naive 本地时间字符串为毫秒时间戳；无效返回 null。 */
export function parseSyncTime(value?: string | null): number | null {
  if (!value) return null
  const parsed = new Date(String(value).replace(' ', 'T')).getTime()
  return Number.isNaN(parsed) ? null : parsed
}
