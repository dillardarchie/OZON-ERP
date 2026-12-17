<script setup lang="ts">
/**
 * 状态与问题内容面板（气泡与详情弹窗内联共用）。
 * 中文优先：主状态 + 问题级别/字段标题/建议；Ozon 原文可展开保留，不编造原因。
 */
import { computed, reactive } from 'vue'
import type { IssueItem, OnlineProductStatusFields } from '../types'
import {
  availabilityLabel,
  formatSyncTime,
  isItemStale,
  issueCounts,
  issueLevelLabel,
  issueLevelTone,
  originalTextOf,
  paramsTextOf,
  sortIssues,
  staleReasonOf,
  statusLabel,
} from '../utils/statusIssues'

const props = withDefaults(defineProps<{
  item: OnlineProductStatusFields & { id: number; status: string; statusLabel?: string }
  presentation?: 'cell' | 'inline'
  syncing?: boolean
}>(), { presentation: 'cell', syncing: false })

const emit = defineEmits<{
  (e: 'sync'): void
  (e: 'view-detail'): void
}>()

const expandedOriginal = reactive<Record<string, boolean>>({})
const expandedDiag = reactive<Record<string, boolean>>({})

const label = computed(() => statusLabel(props.item.status, props.item.statusLabel))
const issues = computed<IssueItem[]>(() => sortIssues(props.item.issues))
const counts = computed(() => issueCounts(props.item))
const detail = computed(() => props.item.statusDetail || {})
const stale = computed(() => isItemStale(props.item))
const staleReason = computed(() => staleReasonOf(props.item))
const checkedAt = computed(() => props.item.statusCheckedAt || detail.value.checkedAt || '')
const syncError = computed(() => props.item.statusSyncError || detail.value.syncError || '')
const hasBlocking = computed(() => issues.value.some((i) => i.level === 'error'))
const hasWarning = computed(() => issues.value.some((i) => i.level === 'warning'))

const headerSummary = computed(() => {
  const parts: string[] = [label.value]
  if (counts.value.error > 0) parts.push(`错误 ${counts.value.error}`)
  if (counts.value.warning > 0) parts.push(`待修改 ${counts.value.warning}`)
  if (!counts.value.error && !counts.value.warning && counts.value.info > 0) parts.push(`提示 ${counts.value.info}`)
  return parts.join(' · ')
})

const statusNote = computed(() => {
  const d = detail.value
  const notes: string[] = []
  if (props.item.status === 'archived') {
    notes.push(d.autoArchived ? '系统自动归档' : '手动归档')
  }
  if (d.statusName) notes.push(`状态名：${d.statusName}`)
  if (d.statusDescription) notes.push(`状态说明：${d.statusDescription}`)
  if (d.statusTooltip) notes.push(`平台提示：${d.statusTooltip}`)
  if (d.statusFailed && String(d.statusFailed).toLowerCase() !== 'none') notes.push(`失败标识：${d.statusFailed}`)
  if (d.moderateStatus) notes.push(`审核状态：${d.moderateStatus}`)
  if (d.validationStatus) notes.push(`校验状态：${d.validationStatus}`)
  if (!notes.length && !issues.value.length && (props.item.status === 'error' || props.item.status === 'reviewing')) {
    notes.push('平台未返回具体字段级错误，可在 Ozon 卖家后台该商品卡片查看详情')
  }
  if (!notes.length && props.item.status === 'not_updated') {
    notes.push('尚未成功同步商品状态，请点击下方「同步本商品状态」重试')
  }
  return notes
})

const availabilityRows = computed(() => {
  const rows = Array.isArray(detail.value.availabilities) ? detail.value.availabilities : []
  return rows.map((entry, index) => ({
    key: `${entry.sku ?? index}-${index}`,
    label: availabilityLabel(entry),
    sku: entry.sku != null && entry.sku !== '' ? String(entry.sku) : '',
    reasons: (entry.reasons || []).map((r) => String(r?.text || '').trim()).filter(Boolean),
  }))
})

const availabilityHints = computed(() => {
  const hints = Array.isArray(detail.value.availabilityHints) ? [...detail.value.availabilityHints] : []
  const vis = detail.value.visibility || {}
  if (vis.hasPrice === false && !hints.includes('缺少有效价格')) hints.push('缺少有效价格')
  if (vis.hasStock === false && !hints.includes('无可用库存')) hints.push('无可用库存')
  return hints
})

const hasExtra = computed(() => statusNote.value.length > 0 || availabilityRows.value.length > 0 || availabilityHints.value.length > 0)
const showEmptyFallback = computed(() => !issues.value.length && !hasExtra.value)

function originalText(issue: IssueItem): string {
  return originalTextOf(issue)
}
function paramsText(issue: IssueItem): string {
  return paramsTextOf(issue)
}
function rawText(issue: IssueItem): string {
  if (!issue.originalRaw) return ''
  try {
    return JSON.stringify(issue.originalRaw)
  } catch {
    return ''
  }
}
function toggleOriginal(key: string) {
  expandedOriginal[key] = !expandedOriginal[key]
}
function toggleDiag(key: string) {
  expandedDiag[key] = !expandedDiag[key]
}
function sync() {
  if (props.syncing) return
  emit('sync')
}
function viewDetail() {
  emit('view-detail')
}
</script>

<template>
  <div class="status-issue-content" :class="[`presentation-${presentation}`]">
    <div class="sic-head">
      <div class="sic-title-row">
        <span class="sic-title">{{ headerSummary }}</span>
        <span v-if="stale && label !== '未更新'" class="sic-stale-tag">未更新</span>
      </div>
      <div class="sic-time">
        平台状态更新 {{ formatSyncTime(detail.statusUpdatedAt) || '未知' }} · ERP 同步 {{ formatSyncTime(checkedAt) || '未同步' }}
      </div>
    </div>

    <div v-if="stale" class="sic-alert warning" role="status">
      状态可能已过期（{{ staleReason || (checkedAt ? `上次成功 ${formatSyncTime(checkedAt)}` : '尚未同步商品状态') }}）
    </div>
    <div v-if="syncError" class="sic-alert error" role="alert">最近同步失败：{{ syncError }}</div>

    <div v-if="hasWarning && !hasBlocking && item.status === 'onsale'" class="sic-nonblocking">
      平台标记为非阻断，商品仍可售
    </div>

    <div v-if="issues.length" class="sic-issue-list">
      <article
        v-for="(issue, idx) in issues"
        :key="`${issue.code || issue.field || 'issue'}-${idx}`"
        class="sic-issue"
        :class="`level-${issueLevelTone(issue.level)}`"
      >
        <div class="sic-issue-head">
          <span class="sic-level" :class="`tone-${issueLevelTone(issue.level)}`">{{ issue.levelLabel || issueLevelLabel(issue.level) }}</span>
          <span class="sic-issue-title">{{ issue.titleZh || '商品卡片' }}</span>
        </div>
        <div v-if="issue.descriptionZh" class="sic-desc">原因：{{ issue.descriptionZh }}</div>
        <div class="sic-original">
          <span class="sic-label">Ozon 原文：</span>
          <template v-if="originalText(issue)">
            <span class="sic-original-text" :class="{ collapsed: !expandedOriginal[`o-${idx}`] }">{{ originalText(issue) }}</span>
            <button
              v-if="originalText(issue).length > 60"
              type="button"
              class="sic-inline-btn"
              @click="toggleOriginal(`o-${idx}`)"
            >{{ expandedOriginal[`o-${idx}`] ? '收起 Ozon 原文' : '展开 Ozon 原文' }}</button>
          </template>
          <span v-else class="sic-muted">Ozon 未返回文字说明</span>
        </div>
        <div v-if="issue.suggestionZh" class="sic-suggestion">建议：{{ issue.suggestionZh }}</div>
        <button type="button" class="sic-diag-toggle" @click="toggleDiag(`d-${idx}`)">
          {{ expandedDiag[`d-${idx}`] ? '收起诊断信息与 Ozon 原文' : '诊断信息与 Ozon 原文' }}
        </button>
        <div v-if="expandedDiag[`d-${idx}`]" class="sic-diag">
          <div>code：{{ issue.code || '-' }}　hint_code：{{ issue.hintCode || '-' }}</div>
          <div>field：{{ issue.field || '-' }}　attribute_id：{{ issue.attributeId ?? '-' }}　level：{{ issue.level || '-' }}　state：{{ issue.state || '-' }}</div>
          <div v-if="issue.attributeName">attribute_name：{{ issue.attributeName }}</div>
          <div v-if="paramsText(issue)">params：{{ paramsText(issue) }}</div>
          <div v-if="rawText(issue)" class="sic-raw">完整原始数据：{{ rawText(issue) }}</div>
        </div>
      </article>
    </div>

    <div v-if="hasExtra" class="sic-extra">
      <div v-for="(note, idx) in statusNote" :key="`n-${idx}`" class="sic-note">{{ note }}</div>
      <div v-if="availabilityRows.length" class="sic-availability">
        <div class="sic-sub-title">可用性 / 不可见原因</div>
        <div v-for="row in availabilityRows" :key="row.key" class="sic-avail-row">
          <span class="sic-avail-label">{{ row.label }}</span>
          <span v-if="row.sku" class="sic-muted">SKU {{ row.sku }}</span>
          <div v-for="(reason, ri) in row.reasons" :key="`r-${ri}`" class="sic-reason">Ozon 原文：{{ reason }}</div>
        </div>
      </div>
      <div v-if="availabilityHints.length" class="sic-hints">
        <span v-for="hint in availabilityHints" :key="hint" class="sic-hint">{{ hint }}</span>
      </div>
    </div>

    <div v-if="showEmptyFallback" class="sic-empty">平台未返回字段级错误</div>

    <div class="sic-footer">
      <button type="button" class="sic-btn primary sic-sync" :disabled="syncing" @click.stop="sync">
        {{ syncing ? '同步中…' : '同步本商品状态' }}
      </button>
      <button v-if="presentation === 'cell'" type="button" class="sic-btn sic-view-detail" @click.stop="viewDetail">查看详情</button>
    </div>
  </div>
</template>

<style scoped>
.status-issue-content{font-size:12px;line-height:1.6;color:#26344a;text-align:left}
.sic-head{display:flex;flex-direction:column;gap:2px;margin-bottom:8px}
.sic-title-row{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.sic-title{font-size:13px;font-weight:700;color:#172033}
.sic-stale-tag{font-size:11px;padding:0 5px;border-radius:3px;background:#fff7e5;color:#b26a00;border:1px solid #f0d39a}
.sic-time{font-size:11px;color:#7a8798}
.sic-alert{padding:6px 8px;border-radius:6px;margin-bottom:8px;font-size:12px}
.sic-alert.warning{background:#fff8e8;border:1px solid #f3dba8;color:#945b00}
.sic-alert.error{background:#fff1f1;border:1px solid #f2c4c4;color:#a82b2b}
.sic-nonblocking{padding:5px 8px;border-radius:6px;background:#f0f9eb;border:1px solid #d8efcd;color:#3a7d44;margin-bottom:8px}
.sic-issue-list{display:flex;flex-direction:column;gap:8px;margin-bottom:8px}
.sic-issue{border:1px solid #e4e8ee;border-radius:6px;padding:8px 9px;background:#fbfcfe}
.sic-issue.level-error{border-left:3px solid #e64545}
.sic-issue.level-warning{border-left:3px solid #e6a23c}
.sic-issue.level-info{border-left:3px solid #8a97a8}
.sic-issue-head{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:4px}
.sic-level{font-size:11px;font-weight:600;padding:1px 6px;border-radius:10px;border:1px solid transparent}
.sic-level.tone-error{background:#fef0f0;color:#c73535;border-color:#f6cfcf}
.sic-level.tone-warning{background:#fdf6ec;color:#b26a00;border-color:#f0d6ac}
.sic-level.tone-info{background:#f4f6f9;color:#5c6b7d;border-color:#dfe5ec}
.sic-issue-title{font-weight:600;color:#1f2d3d;font-size:12px}
.sic-desc,.sic-suggestion{color:#334155;margin-top:3px}
.sic-original{margin-top:4px;color:#4b5a6d;word-break:break-word}
.sic-label{color:#7a8798}
.sic-original-text{white-space:pre-wrap;word-break:break-word}
.sic-original-text.collapsed{display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.sic-inline-btn{border:0;background:none;color:#1766c1;padding:0 3px;font-size:11px;cursor:pointer}
.sic-diag-toggle{border:0;background:none;color:#1766c1;padding:0;font-size:11px;cursor:pointer;margin-top:4px}
.sic-diag-toggle:hover{text-decoration:underline}
.sic-diag{margin-top:5px;padding:6px 7px;border-radius:5px;background:#f3f5f8;color:#435268;font-size:11px;word-break:break-word}
.sic-raw{max-height:80px;overflow:auto;font-family:ui-monospace,monospace}
.sic-extra{border-top:1px dashed #e4e8ee;padding-top:7px;margin-bottom:6px}
.sic-note{color:#4b5a6d;margin-bottom:2px}
.sic-sub-title{font-weight:600;color:#334155;margin-bottom:2px}
.sic-avail-row{margin-bottom:3px}
.sic-avail-label{font-weight:600;color:#334155;margin-right:6px}
.sic-reason{color:#4b5a6d;padding-left:2px}
.sic-hints{display:flex;gap:5px;flex-wrap:wrap;margin-top:4px}
.sic-hint{padding:1px 6px;border-radius:10px;background:#fef0f0;color:#c73535;border:1px solid #f6cfcf}
.sic-empty{color:#5c6b7d;padding:6px 0}
.sic-muted{color:#8a97a8}
.sic-footer{display:flex;align-items:center;gap:8px;border-top:1px solid #edf1f6;padding-top:8px;margin-top:4px}
.sic-btn{border:1px solid #d7dee8;background:#fff;color:#334155;border-radius:5px;padding:4px 9px;font-size:12px;cursor:pointer}
.sic-btn:hover:not(:disabled){border-color:#b9d4f5;color:#1766c1}
.sic-btn.primary{background:#1766c1;border-color:#1766c1;color:#fff}
.sic-btn.primary:hover:not(:disabled){background:#1256a3;color:#fff}
.sic-btn:disabled{opacity:.6;cursor:default}
</style>
