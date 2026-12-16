<script lang="ts">
import type { AttributeGroupResult } from './AttributeGroupRating.vue'

interface MediaState {
  status: string
  message?: string
  mode?: 'retouch' | 'ai_set'
  beforeCount?: number
  afterCount?: number
  generatedCount?: number
  submittedCount?: number
  verifiedCount?: number
  template?: string | Record<string, unknown>
  model?: string | Record<string, unknown>
  /** 富内容草稿字段（后端可能平铺在 richContent 状态里，也可能只在顶层/ report_after）。 */
  draftId?: number | string
  draft_id?: number | string
  draftVersion?: number
  contentHash?: string
  requiresExplicitOverwrite?: boolean
  actualImageCount?: number
  degradeReason?: string
  draft?: Record<string, unknown>
  [key: string]: unknown
}
export type MediaResults = Partial<Record<'images' | 'video' | 'richContent', MediaState>>
export type ScoreGroups = Partial<Record<'media' | 'text', AttributeGroupResult>>
</script>

<script setup lang="ts">
import { computed } from 'vue'
import AttributeGroupRating from './AttributeGroupRating.vue'
import { extractRichDraftRef } from '../utils/richDraft'

const props = withDefaults(defineProps<{ media?: MediaResults | null; scores?: ScoreGroups | null; showDraftAction?: boolean }>(), {
  showDraftAction: true,
})
const emit = defineEmits<{ (e: 'open-draft', draftId: number): void }>()
const names = { images: '图片', video: '视频', richContent: '富内容' } as const
const rows = computed(() => (Object.keys(names) as Array<keyof MediaResults>).flatMap(key => {
  const entry = props.media?.[key]
  if (!entry) return []
  const ref = extractRichDraftRef(entry)
  const pending = ref.pending || entry.status === 'pending_review'
  const displayStatus = pending ? 'pending_review' : entry.status
  return [{
    key,
    label: names[key],
    ...entry,
    pending,
    draftId: ref.draftId ?? (key === 'richContent' ? extractRichDraftRef(props.media).draftId : null),
    displayStatus,
  }]
}))
const statusLabels: Record<string, string> = {
  planned: '待处理', generated: '已生成', submitted: '已提交', pending_readback: '待回读',
  count_observed: '已回读张数', verified: '回读已确认', skipped: '跳过', failed: '未完成', not_submitted: '未回写',
  pending_review: '富内容草稿待确认', platform_normalized: '平台已改写待核对', unknown: '提交结果未知',
}
function metaText(value: string | Record<string, unknown> | undefined): string {
  if (!value) return ''
  if (typeof value === 'string') return value
  const record = value as Record<string, unknown>
  const parts = [record.provider, record.model].filter((part) => typeof part === 'string' && part)
  return parts.length ? parts.join(' / ') : ''
}
</script>

<template>
  <div v-if="rows.length || scores" class="optimization-details">
    <div
      v-for="row in rows"
      :key="row.key"
      class="mode-result"
      :data-mode="row.key"
      :data-stage="row.status"
      :data-display-status="row.displayStatus"
    >
      <span class="mode-title">{{ row.label }}</span>
      <span class="tag" :class="row.displayStatus">{{ statusLabels[row.displayStatus] ?? row.displayStatus }}</span>
      <span v-if="row.key === 'images' && row.beforeCount != null" class="counts">{{ row.beforeCount }} 张<template v-if="row.afterCount != null"> → {{ row.afterCount }} 张</template></span>
      <small v-if="row.message">{{ row.message }}</small>
      <small v-if="metaText(row.template) || metaText(row.model)">{{ metaText(row.template) || metaText(row.model) }}</small>
      <button
        v-if="row.key === 'richContent' && row.draftId && props.showDraftAction !== false"
        type="button"
        class="draft-open"
        data-action="open-draft"
        @click="emit('open-draft', row.draftId)"
      >{{ row.pending ? '查看并确认富内容草稿' : '查看富内容草稿' }}</button>
      <small v-else-if="row.key === 'richContent' && row.pending && props.showDraftAction !== false" class="draft-missing">
        草稿待确认，但后端暂未返回 draftId；请刷新任务进度或到优化历史查看。
      </small>
    </div>
    <AttributeGroupRating v-if="scores?.media" :result="scores.media" label="媒体评分" />
    <AttributeGroupRating v-if="scores?.text" :result="scores.text" label="文案与富内容评分" />
  </div>
</template>

<style scoped>
.optimization-details { display: grid; gap: 4px; margin: 6px 0; min-width: 0; white-space: normal; }
.mode-result { font-size: 12px; line-height: 1.45; color: #42526b; }
.mode-title { font-weight: 650; margin-right: 5px; }
.tag { display: inline-block; border-radius: 4px; padding: 1px 5px; color: #516079; background: #eaf0f7; }
.tag.verified { background: #e8f6ee; color: #176641; }
.tag.pending_readback, .tag.count_observed, .tag.submitted { background: #fff3d8; color: #83520b; }
.tag.pending_review { background: #fff3d8; color: #83520b; font-weight: 650; }
.tag.failed, .tag.not_submitted { background: #fff0ec; color: #914329; }
.counts { display: inline-block; margin-left: 6px; }
.draft-open { margin-left: 6px; border: 1px solid #b9d0ff; border-radius: 6px; background: #f2f7ff; color: #1c56d6; padding: 2px 8px; font-size: 11px; font-weight: 650; cursor: pointer; }
.draft-open:hover { background: #e6f0ff; }
.draft-missing { display: block; color: #a56810; margin-top: 2px; }
small { display: block; color: #5f6f87; overflow-wrap: anywhere; }
</style>
