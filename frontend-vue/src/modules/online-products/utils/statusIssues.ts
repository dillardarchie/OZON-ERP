/**
 * 在线商品状态与问题展示纯函数（中文优先，无 IO）。
 */
import type { AvailabilityItem, IssueItem, OnlineProductStatusFields } from '../types'

export const STATUS_LABELS: Record<string, string> = {
  onsale: '在售中',
  ready: '准备销售',
  reviewing: '审核中',
  error: '错误',
  rejected: '审核不通过',
  offline: '已下架',
  archived: '已归档',
  not_updated: '未更新',
  needs_fix: '待修改',
}

export const ISSUE_LEVEL_LABELS: Record<string, string> = {
  error: '错误',
  warning: '待修改',
  info: '提示',
}

export const ISSUE_LEVEL_ORDER: Record<string, number> = { error: 0, warning: 1, info: 2 }

const LEVEL_TONE: Record<string, string> = { error: 'error', warning: 'warning', info: 'info' }

export function statusLabel(status?: string | null, explicit?: string | null): string {
  if (explicit) return explicit
  const key = String(status || '').trim()
  return STATUS_LABELS[key] || key || '未更新'
}

/** 主徽章色调：沿用现有状态色系类名（s-onsale / s-reviewing / s-error ...）。 */
export function statusTone(status?: string | null): string {
  const key = String(status || '').trim()
  if (key === 'rejected') return 'error'
  if (!key) return 'not_updated'
  return key
}

export function issueLevelLabel(level?: string | null): string {
  const key = String(level || '').trim()
  return ISSUE_LEVEL_LABELS[key] || '提示'
}

export function issueLevelTone(level?: string | null): string {
  const key = String(level || '').trim()
  return LEVEL_TONE[key] || 'info'
}

export function sortIssues(issues?: IssueItem[] | null): IssueItem[] {
  if (!Array.isArray(issues)) return []
  return issues
    .map((issue, index) => ({ issue, index }))
    .sort((a, b) => {
      const la = ISSUE_LEVEL_ORDER[String(a.issue?.level || 'info')] ?? 9
      const lb = ISSUE_LEVEL_ORDER[String(b.issue?.level || 'info')] ?? 9
      return la === lb ? a.index - b.index : la - lb
    })
    .map((entry) => entry.issue)
}

export interface IssueCounts {
  error: number
  warning: number
  info: number
  total: number
}

/** 统计问题徽章数量：优先按 issues 明细，缺失时用 issueLevel/issueCount 兜底。 */
export function issueCounts(item?: (OnlineProductStatusFields & { status?: string }) | null): IssueCounts {
  const issues = Array.isArray(item?.issues) ? item!.issues! : []
  const counts: IssueCounts = { error: 0, warning: 0, info: 0, total: 0 }
  if (issues.length) {
    for (const issue of issues) {
      const level = String(issue?.level || 'info')
      if (level === 'error') counts.error += 1
      else if (level === 'warning') counts.warning += 1
      else counts.info += 1
      counts.total += 1
    }
    return counts
  }
  const fallbackCount = Number(item?.issueCount || 0)
  const level = String(item?.issueLevel || '')
  if (fallbackCount > 0) {
    if (level === 'error') counts.error = fallbackCount
    else if (level === 'warning') counts.warning = fallbackCount
    else counts.info = fallbackCount
    counts.total = fallbackCount
  }
  return counts
}

export function issueSummary(item?: (OnlineProductStatusFields & { status?: string }) | null): string {
  const issues = sortIssues(item?.issues)
  const counts = issueCounts(item)
  const parts: string[] = []
  const titlesFor = (level: string) => {
    const seen: string[] = []
    for (const issue of issues) {
      if (String(issue?.level || 'info') !== level) continue
      const title = String(issue?.titleZh || issue?.field || '商品卡片')
      if (!seen.includes(title)) seen.push(title)
    }
    return seen.slice(0, 3).join('、')
  }
  if (counts.error > 0) {
    const titles = titlesFor('error')
    parts.push(`错误${counts.error}${titles ? ': ' + titles : ''}`)
  }
  if (counts.warning > 0) {
    const titles = titlesFor('warning')
    parts.push(`待修改${counts.warning}${titles ? ': ' + titles : ''}`)
  }
  if (!parts.length && counts.info > 0) {
    const titles = titlesFor('info')
    parts.push(`提示${counts.info}${titles ? ': ' + titles : ''}`)
  }
  return parts.join('；')
}

export function formatSyncTime(value?: string | null): string {
  if (!value) return ''
  const text = String(value).replace('T', ' ').replace('Z', '')
  const match = text.match(/^(\d{4})-(\d{2})-(\d{2})[ ](\d{2}):(\d{2})/)
  if (match) return `${match[2]}-${match[3]} ${match[4]}:${match[5]}`
  if (text.length >= 16) return text.slice(5, 16)
  return text
}

export function formatFullTime(value?: string | null): string {
  if (!value) return '未知'
  return String(value).replace('T', ' ').replace('Z', '').slice(0, 19)
}

export function isItemStale(item?: OnlineProductStatusFields | null): boolean {
  if (!item) return true
  if (typeof item.statusStale === 'boolean') return item.statusStale
  if (typeof item.statusDetail?.stale === 'boolean') return item.statusDetail.stale
  return !item.statusCheckedAt && !item.statusDetail?.checkedAt
}

export function staleReasonOf(item?: OnlineProductStatusFields | null): string {
  if (!item) return '尚未同步商品状态'
  return item.staleReason || item.statusDetail?.staleReason || (isItemStale(item) ? '状态尚未同步或已过期' : '')
}

export function availabilityLabel(entry?: AvailabilityItem | null): string {
  if (!entry) return '未知'
  if (entry.availabilityLabel) return entry.availabilityLabel
  const raw = String(entry.availability || '').toUpperCase()
  if (raw === 'AVAILABLE') return '可售'
  if (raw === 'HIDDEN') return '隐藏'
  if (raw === 'UNAVAILABLE') return '不可售（SKU 已移除）'
  return raw || '未知'
}

export function originalTextOf(issue?: IssueItem | null): string {
  const original = issue?.original
  if (!original) return ''
  return [original.message, original.description, original.shortDescription]
    .map((part) => String(part || '').trim())
    .filter(Boolean)
    .join('\n')
}

export function paramsTextOf(issue?: IssueItem | null): string {
  const params = issue?.original?.params
  if (!Array.isArray(params) || !params.length) return ''
  return params
    .map((p) => `${p?.name || '参数'}=${p?.value ?? ''}`)
    .join(', ')
}
