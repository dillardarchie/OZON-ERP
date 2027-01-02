<script setup lang="ts">
/**
 * 采集箱「AI 丰富信息」弹窗：
 * 选选项（默认只补缺失，不改写已有有效标题/描述）→ 创建后台 job → 轮询进度 →
 * 逐项审核建议（默认勾选安全项）→ 应用选中项写回采集箱并刷新评分环。
 *
 * 只写采集箱 products，不自动发布、不写线上商品；AI 建议必须经后端证据/字典校验。
 */
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { http } from '@/shared/api/http'
import { toast } from '@/shared/toast'
import RichTemplateManager from './RichTemplateManager.vue'
import {
  DEFAULT_RICH_TEMPLATE_ID,
  FALLBACK_RICH_TEMPLATES,
  displaySuggestionValue,
  enrichmentSourceLabel,
  formatCollectScore,
  richLayoutLabel,
  richTemplateIsTextOnly,
  richTemplateSummary,
  scoreOptimizeActionLabel,
  type EnrichmentApplyResult,
  type EnrichmentJob,
  type EnrichmentJobItem,
  type EnrichmentSuggestion,
  type RichTemplate,
  type RichTemplateListResponse,
  type ScoreOptimizePlan,
} from '../utils/contentScore'

const props = withDefaults(defineProps<{
  visible: boolean
  productIds: string[]
}>(), {
  productIds: () => [],
})
const emit = defineEmits<{
  (e: 'close'): void
  (e: 'applied'): void
}>()

type Phase = 'setup' | 'running' | 'review'

const phase = ref<Phase>('setup')
const dialogTitle = 'AI 丰富信息'
const plan = ref<ScoreOptimizePlan | null>(null)
const planLoading = ref(false)
const planError = ref('')
const notice = ref('')
let planSeq = 0
const allowRewriteTitle = ref(false)
const allowRewriteDescription = ref(false)
const allowRichContent = ref(true)
// 副内容「不为空也能替换」：默认关闭；仅在生成富内容开启时生效。
const allowReplaceRichContent = ref(false)
// 副内容模板：统一弹窗共用同一选择（含单商品与批量）；
// 跨弹窗重开保留选择（模板仍存在时），模板被删除/恢复默认后自动回退默认模板。
const richTemplates = ref<RichTemplate[]>(FALLBACK_RICH_TEMPLATES.map(row => ({ ...row })))
const selectedRichTemplateId = ref(DEFAULT_RICH_TEMPLATE_ID)
const richTemplatesError = ref('')
const richTemplatesLoading = ref(false)
const templateManagerOpen = ref(false)
let templateLoadSeq = 0
const selectedRichTemplate = computed(() => (
  richTemplates.value.find(row => row.id === selectedRichTemplateId.value) || null
))
const selectedRichTemplateIsTextOnly = computed(() => richTemplateIsTextOnly(selectedRichTemplate.value))
const selectedRichTemplateSummary = computed(() => richTemplateSummary(selectedRichTemplate.value))
const job = ref<EnrichmentJob | null>(null)
const jobId = ref('')
const starting = ref(false)
const applying = ref(false)
const error = ref('')
const applyResults = ref<EnrichmentApplyResult[] | null>(null)
const selection = ref<Record<string, Record<string, boolean>>>({})
const productCount = computed(() => new Set(props.productIds.filter(Boolean)).size)
// 批量流程（一次勾选多个商品）：审核阶段显示总览、二次确认与一键应用全部。
type OverviewFilter = 'all' | 'selected' | 'unselected' | 'problem' | 'conflict'
const isBatch = computed(() => productCount.value > 1)
const confirmApplyOpen = ref(false)
const applyProgress = ref('')
const lastApplySubmittedIds = ref<string[]>([])
const overviewFilter = ref<OverviewFilter>('all')
const focusedProductId = ref('')
const itemsSection = ref<HTMLElement | null>(null)
const APPLY_CHUNK_SIZE = 25
let pollTimer: ReturnType<typeof setTimeout> | null = null
let pollSeq = 0

const STATUS_LABELS: Record<string, string> = {
  pending: '排队中',
  running: '生成中',
  success: '已生成',
  failed: '失败',
  skipped: '已跳过',
  interrupted: '已中断',
}

function clearTimer() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}
function stopPolling() {
  clearTimer()
  pollSeq++
}

function resetApplyState() {
  applyResults.value = null
  confirmApplyOpen.value = false
  applyProgress.value = ''
  lastApplySubmittedIds.value = []
  overviewFilter.value = 'all'
  focusedProductId.value = ''
}

function resetForOpen() {
  stopPolling()
  planSeq++
  phase.value = 'setup'
  allowRewriteTitle.value = false
  allowRewriteDescription.value = false
  allowRichContent.value = true
  allowReplaceRichContent.value = false
  templateManagerOpen.value = false
  job.value = null
  jobId.value = ''
  starting.value = false
  applying.value = false
  error.value = ''
  notice.value = ''
  plan.value = null
  planLoading.value = false
  planError.value = ''
  selection.value = {}
  resetApplyState()
  const loadSeq = ++templateLoadSeq
  void (async () => {
    await loadRichTemplates(loadSeq)
    if (loadSeq !== templateLoadSeq || !props.visible) return
    void loadScorePlan()
  })()
}

function ensureSelectedTemplateValid() {
  if (!richTemplates.value.length) {
    richTemplates.value = FALLBACK_RICH_TEMPLATES.map(row => ({ ...row }))
  }
  if (!richTemplates.value.some(row => row.id === selectedRichTemplateId.value)) {
    const fallback = richTemplates.value.find(row => row.isDefault || row.id === DEFAULT_RICH_TEMPLATE_ID)
    selectedRichTemplateId.value = fallback?.id || richTemplates.value[0]?.id || DEFAULT_RICH_TEMPLATE_ID
  }
}

async function loadRichTemplates(seq?: number) {
  richTemplatesLoading.value = true
  try {
    const response = await http.get<RichTemplateListResponse>('/api/catalog/rich-templates')
    if (seq !== undefined && seq !== templateLoadSeq) return
    const data = response.data
    if (!data || !Array.isArray(data.list) || !data.list.length) {
      throw new Error('模板列表响应格式无效')
    }
    richTemplates.value = data.list
    richTemplatesError.value = ''
  } catch (e) {
    if (seq !== undefined && seq !== templateLoadSeq) return
    richTemplatesError.value = (e as Error).message
    // 保留当前加载过的列表；首次加载失败时已由兜底内置模板保证默认项可选
  } finally {
    if (seq === undefined || seq === templateLoadSeq) {
      ensureSelectedTemplateValid()
      richTemplatesLoading.value = false
    }
  }
}

function onTemplatesUpdated(list: RichTemplate[]) {
  if (!Array.isArray(list) || !list.length) return
  const previous = selectedRichTemplateId.value
  richTemplates.value = list
  richTemplatesError.value = ''
  ensureSelectedTemplateValid()
  if (selectedRichTemplateId.value !== previous && phase.value === 'setup' && !job.value) {
    void loadScorePlan()
  }
}

function onOptionsChanged() {
  if (!allowRichContent.value) allowReplaceRichContent.value = false
  if (phase.value === 'setup' && !job.value && props.visible) {
    void loadScorePlan()
  }
}

function onTemplateChange() {
  ensureSelectedTemplateValid()
  if (phase.value === 'setup' && !job.value && props.visible) {
    void loadScorePlan()
  }
}

function openTemplateManager() {
  templateManagerOpen.value = true
}

function selectedRichTemplateOption(): string {
  return selectedRichTemplateId.value || DEFAULT_RICH_TEMPLATE_ID
}

function planOptionsRequest(): Record<string, unknown> {
  return {
    allowRewriteTitle: allowRewriteTitle.value,
    allowRewriteDescription: allowRewriteDescription.value,
    allowRichContent: allowRichContent.value,
    allowReplaceRichContent: Boolean(allowRichContent.value && allowReplaceRichContent.value),
    richTemplateId: selectedRichTemplateOption(),
  }
}

async function loadScorePlan() {
  const ids = [...new Set(props.productIds.filter(Boolean))]
  if (!ids.length) {
    plan.value = null
    return
  }
  const seq = ++planSeq
  planLoading.value = true
  planError.value = ''
  notice.value = ''
  try {
    const response = await http.post<ScoreOptimizePlan>('/api/catalog/score-optimize', {
      productIds: ids,
      dryRun: true,
      options: planOptionsRequest(),
    })
    if (seq !== planSeq) return
    const data = response.data
    if (!data || typeof data !== 'object' || !Array.isArray(data.items)) {
      throw new Error('评分缺口优化预估响应格式无效')
    }
    plan.value = data
    if (Array.isArray(data.richTemplates) && data.richTemplates.length) {
      richTemplates.value = data.richTemplates
      ensureSelectedTemplateValid()
    }
    if (!data.runnable && data.reason) notice.value = data.reason
  } catch (e) {
    if (seq !== planSeq) return
    plan.value = null
    planError.value = `评分预估暂不可用：${(e as Error).message}（仍可直接开始生成）`
  } finally {
    if (seq === planSeq) planLoading.value = false
  }
}

watch(
  () => props.visible,
  (visible) => {
    if (visible) resetForOpen()
    else stopPolling()
  },
  { immediate: true },
)
onBeforeUnmount(() => stopPolling())

function syncSelection(current: EnrichmentJob | null) {
  if (!current) {
    selection.value = {}
    return
  }
  const next: Record<string, Record<string, boolean>> = {}
  for (const item of current.items || []) {
    const previous = selection.value[item.productId] || {}
    const map: Record<string, boolean> = {}
    for (const suggestion of item.suggestions || []) {
      const old = previous[suggestion.key]
      const isRich = suggestion.field === 'richContent' || suggestion.key === 'richContent'
      map[suggestion.key] = typeof old === 'boolean' ? old : isRich ? false : Boolean(suggestion.safe)
    }
    next[item.productId] = map
  }
  selection.value = next
}

function isSelected(productId: string, key: string): boolean {
  return Boolean(selection.value[productId]?.[key])
}
function setSelected(productId: string, key: string, checked: boolean) {
  const current = selection.value[productId] || {}
  selection.value = {
    ...selection.value,
    [productId]: { ...current, [key]: checked },
  }
}
const selectedTotal = computed(() => {
  let total = 0
  for (const map of Object.values(selection.value)) {
    for (const checked of Object.values(map)) if (checked) total += 1
  }
  return total
})

function schedulePoll() {
  clearTimer()
  pollTimer = setTimeout(() => {
    pollTimer = null
    void pollJob()
  }, 600)
}

async function pollJob() {
  if (!jobId.value) return
  const seq = ++pollSeq
  try {
    const response = await http.get<EnrichmentJob>(`/api/catalog/enrichment/jobs/${jobId.value}`)
    if (seq !== pollSeq) return
    const data = response.data
    if (!data || typeof data !== 'object' || !Array.isArray(data.items)) {
      throw new Error('任务状态响应格式无效')
    }
    job.value = data
    error.value = ''
    syncSelection(data)
    if (data.status === 'completed' || data.status === 'interrupted') {
      clearTimer()
      phase.value = 'review'
      return
    }
    phase.value = 'running'
    schedulePoll()
  } catch (e) {
    if (seq !== pollSeq) return
    error.value = `查询任务进度失败：${(e as Error).message}`
    if (phase.value === 'running') schedulePoll()
  }
}

async function start() {
  if (starting.value) return
  const ids = [...new Set(props.productIds.filter(Boolean))]
  if (!ids.length) {
    toast('请先选择要丰富信息的商品', 'info')
    return
  }
  stopPolling()
  starting.value = true
  error.value = ''
  resetApplyState()
  job.value = null
  jobId.value = ''
  selection.value = {}
  phase.value = 'running'
  try {
    const options: Record<string, unknown> = {
      allowRewriteTitle: allowRewriteTitle.value,
      allowRewriteDescription: allowRewriteDescription.value,
      allowRichContent: allowRichContent.value,
      allowReplaceRichContent: Boolean(allowRichContent.value && allowReplaceRichContent.value),
    }
    if (allowRichContent.value) {
      options.richTemplateId = selectedRichTemplateOption()
    }
    const response = await http.post<{ jobId: string; job: EnrichmentJob }>('/api/catalog/enrichment/jobs', {
      productIds: ids,
      options,
    })
    const data = response.data
    const id = data?.jobId || data?.job?.id || ''
    if (!id) throw new Error('后端未返回任务 ID')
    jobId.value = id
    job.value = data.job || null
    syncSelection(job.value)
    await pollJob()
  } catch (e) {
    error.value = `创建丰富信息任务失败：${(e as Error).message}`
    phase.value = 'setup'
    job.value = null
    jobId.value = ''
  } finally {
    starting.value = false
  }
}

async function retryItems() {
  if (!jobId.value) return
  stopPolling()
  error.value = ''
  resetApplyState()
  phase.value = 'running'
  try {
    const response = await http.post<{ jobId: string; job: EnrichmentJob }>(
      `/api/catalog/enrichment/jobs/${jobId.value}/retry`,
      { includeSkipped: true },
    )
    if (response.data?.job) {
      job.value = response.data.job
      syncSelection(job.value)
    }
    await pollJob()
  } catch (e) {
    error.value = `重试失败：${(e as Error).message}`
    phase.value = 'review'
  }
}

function buildApplyItems() {
  const items: Array<{
    productId: string
    baseHash: string
    selections: Array<{ key: string; value: unknown }>
    allowReplaceRichContent?: boolean
  }> = []
  const jobAllowsReplace = Boolean(job.value?.options?.allowReplaceRichContent)
  for (const item of job.value?.items || []) {
    const chosen = (item.suggestions || []).filter(s => isSelected(item.productId, s.key))
    if (!chosen.length) continue
    const entry: {
      productId: string
      baseHash: string
      selections: Array<{ key: string; value: unknown }>
      allowReplaceRichContent?: boolean
    } = {
      productId: item.productId,
      baseHash: item.baseHash || '',
      selections: chosen.map(s => ({ key: s.key, value: s.value })),
    }
    // 仅当本次选中的富内容建议确为“允许替换”生成时，才在应用请求中携带替换授权。
    const replacesRich = chosen.some(s => isRichSuggestion(s) && Boolean(s.replacement || s.richMeta?.replacement))
    if (jobAllowsReplace && replacesRich) entry.allowReplaceRichContent = true
    items.push(entry)
  }
  return items
}

const pendingApplyItems = computed(() => buildApplyItems())
const pendingReplaceCount = computed(() => (
  pendingApplyItems.value.filter(item => item.allowReplaceRichContent).length
))
const batchApplySummary = computed(() => ({
  productCount: pendingApplyItems.value.length,
  suggestionCount: pendingApplyItems.value.reduce((sum, item) => sum + item.selections.length, 0),
  replaceCount: pendingReplaceCount.value,
}))
const resultByProductId = computed(() => {
  const map: Record<string, EnrichmentApplyResult> = {}
  for (const result of applyResults.value || []) map[result.productId] = result
  return map
})
const submittedIdSet = computed(() => new Set(lastApplySubmittedIds.value))

function isConflictResult(result: EnrichmentApplyResult | null | undefined): boolean {
  return Boolean(
    result
    && !result.ok
    && (result.status === 'conflict' || result.code === 'conflict' || result.httpStatus === 409),
  )
}
function isFailedResult(result: EnrichmentApplyResult | null | undefined): boolean {
  return Boolean(result && !result.ok && !isConflictResult(result))
}
const applySummary = computed(() => {
  const results = applyResults.value || []
  const ok = results.filter(result => result.ok).length
  const conflict = results.filter(result => isConflictResult(result)).length
  const failed = results.filter(result => isFailedResult(result)).length
  const submitted = submittedIdSet.value
  const skipped = applyResults.value
    ? (job.value?.items || []).filter(item => !submitted.has(item.productId)).length
    : 0
  return { ok, conflict, failed, skipped }
})
function itemSelectedCount(item: EnrichmentJobItem): number {
  return (item.suggestions || []).filter(suggestion => isSelected(item.productId, suggestion.key)).length
}
function itemSafeCount(item: EnrichmentJobItem): number {
  return (item.suggestions || []).filter(suggestion => suggestion.safe).length
}
function itemResult(productId: string): EnrichmentApplyResult | null {
  return resultByProductId.value[productId] || null
}
function itemResultKind(productId: string): 'ok' | 'conflict' | 'failed' | 'unsubmitted' | '' {
  const result = itemResult(productId)
  if (result) return result.ok ? 'ok' : isConflictResult(result) ? 'conflict' : 'failed'
  if (applyResults.value && !submittedIdSet.value.has(productId) && itemStatusById(productId) === 'success') {
    return 'unsubmitted'
  }
  return ''
}
function itemStatusById(productId: string): string {
  return (job.value?.items || []).find(item => item.productId === productId)?.status || ''
}
function overviewStatusLabel(item: EnrichmentJobItem): string {
  const kind = itemResultKind(item.productId)
  if (kind === 'ok') return '已应用'
  if (kind === 'conflict') return '冲突'
  if (kind === 'failed') return '应用失败'
  if (kind === 'unsubmitted') return '未提交'
  return statusLabel(item.status)
}
function overviewStatusClass(item: EnrichmentJobItem): string {
  const kind = itemResultKind(item.productId)
  if (kind === 'ok') return 'status-applied'
  if (kind === 'conflict') return 'status-conflict'
  if (kind === 'failed') return 'status-failed'
  if (kind === 'unsubmitted') return 'status-skipped'
  return `status-${item.status}`
}
function isProblemItem(item: EnrichmentJobItem): boolean {
  return item.status === 'failed'
    || item.status === 'interrupted'
    || ['conflict', 'failed'].includes(itemResultKind(item.productId))
}
const overviewCounts = computed(() => {
  const items = job.value?.items || []
  return {
    all: items.length,
    selected: items.filter(item => itemSelectedCount(item) > 0).length,
    unselected: items.filter(item => itemSelectedCount(item) === 0).length,
    problem: items.filter(isProblemItem).length,
    conflict: items.filter(item => itemResultKind(item.productId) === 'conflict').length,
  }
})
const overviewItems = computed(() => {
  const items = job.value?.items || []
  if (overviewFilter.value === 'selected') return items.filter(item => itemSelectedCount(item) > 0)
  if (overviewFilter.value === 'unselected') return items.filter(item => itemSelectedCount(item) === 0)
  if (overviewFilter.value === 'conflict') return items.filter(item => itemResultKind(item.productId) === 'conflict')
  if (overviewFilter.value === 'problem') return items.filter(isProblemItem)
  return items
})
const displayedItems = computed(() => (
  isBatch.value && phase.value === 'review' ? overviewItems.value : (job.value?.items || [])
))

async function focusItem(productId: string) {
  focusedProductId.value = productId
  if (!displayedItems.value.some(item => item.productId === productId)) {
    overviewFilter.value = 'all'
  }
  await nextTick()
  const nodes = itemsSection.value?.querySelectorAll<HTMLElement>('.enrich-item') || []
  for (const node of Array.from(nodes)) {
    if (node.dataset.productId === productId) {
      node.scrollIntoView?.({ behavior: 'smooth', block: 'center' })
      break
    }
  }
}

function onApplyClick() {
  if (applying.value) return
  if (!pendingApplyItems.value.length) {
    toast('请先勾选要应用的建议', 'info')
    return
  }
  if (isBatch.value) {
    confirmApplyOpen.value = true
    return
  }
  void applySelected()
}

async function applySelected() {
  if (applying.value) return
  const items = buildApplyItems()
  if (!items.length) {
    toast('请先勾选要应用的建议', 'info')
    return
  }
  confirmApplyOpen.value = false
  applying.value = true
  error.value = ''
  applyProgress.value = ''
  applyResults.value = null
  lastApplySubmittedIds.value = items.map(item => item.productId)
  const total = items.reduce((sum, item) => sum + item.selections.length, 0)
  const results: EnrichmentApplyResult[] = []
  try {
    // 后端 apply 逐项 savepoint 隔离；这里按批分片提交，避免单请求体过大并让已完成分片独立落库。
    for (let start = 0; start < items.length; start += APPLY_CHUNK_SIZE) {
      const chunk = items.slice(start, start + APPLY_CHUNK_SIZE)
      applyProgress.value = items.length > APPLY_CHUNK_SIZE
        ? `正在应用 ${Math.min(start + chunk.length, items.length)}/${items.length} 个商品…`
        : '正在应用…'
      try {
        const response = await http.post<{ results: EnrichmentApplyResult[]; applied: number }>(
          '/api/catalog/enrichment/apply',
          { items: chunk },
        )
        const chunkResults = Array.isArray(response.data?.results) ? response.data.results : []
        const returned = new Set(chunkResults.map(result => result.productId))
        results.push(...chunkResults)
        for (const item of chunk) {
          if (!returned.has(item.productId)) {
            results.push({
              productId: item.productId,
              ok: false,
              status: 'error',
              code: 'missing_result',
              error: '后端未返回该商品的应用结果',
            })
          }
        }
      } catch (e) {
        const message = (e as Error).message
        for (let index = start; index < items.length; index += 1) {
          results.push({
            productId: items[index].productId,
            ok: false,
            status: 'error',
            code: 'request_failed',
            error: `批量应用请求失败：${message}`,
          })
        }
        break
      }
    }
    applyResults.value = results
    const okCount = results.filter(result => result.ok).length
    const failCount = results.length - okCount
    if (okCount > 0) {
      toast(
        failCount > 0
          ? `已应用 ${okCount} 个商品（${total} 项建议），${failCount} 个未成功`
          : `已应用 ${okCount} 个商品（${total} 项建议）`,
        failCount > 0 ? 'info' : 'success',
      )
      emit('applied')
    } else if (results.length) {
      toast('应用未成功，请查看失败原因', 'error')
    } else {
      toast('后端未返回应用结果', 'error')
    }
  } finally {
    applying.value = false
    applyProgress.value = ''
  }
}

function statusLabel(status: string): string {
  return STATUS_LABELS[status] || status
}
function suggestionBefore(s: EnrichmentSuggestion): string {
  return displaySuggestionValue(s.before, s.field)
}
function suggestionAfter(s: EnrichmentSuggestion): string {
  return displaySuggestionValue(s.after, s.field)
}
function isRichSuggestion(s: EnrichmentSuggestion): boolean {
  return s.field === 'richContent' || s.key === 'richContent'
}
function isRichReplacement(s: EnrichmentSuggestion): boolean {
  return isRichSuggestion(s) && Boolean(s.replacement || s.richMeta?.replacement)
}
function richBlockUrl(url: string | undefined): string {
  const trimmed = (url || '').trim()
  return /^https?:\/\//i.test(trimmed) ? trimmed : ''
}
function richModelText(s: EnrichmentSuggestion): string {
  const model = s.richMeta?.model
  if (!model) return ''
  return [model.provider, model.model, model.protocol].filter(Boolean).join(' / ')
}
function richDegradeText(s: EnrichmentSuggestion): string {
  return String(s.richMeta?.degradeReason || s.richMeta?.model?.degradeReason || '')
}
function richBlockCount(s: EnrichmentSuggestion): number {
  return Number(s.richMeta?.blockCount ?? s.preview?.blocks?.length ?? 0) || 0
}
function richImageCount(s: EnrichmentSuggestion): number {
  return Number(s.richMeta?.imageCount ?? s.preview?.imageCount ?? 0) || 0
}
function richDigestShort(s: EnrichmentSuggestion): string {
  const digest = String(s.preview?.documentDigest || '')
  return digest ? `${digest.slice(0, 16)}…` : ''
}
function scoreBefore(item: EnrichmentJobItem): string {
  return formatCollectScore(item.scoreBefore)
}
function scoreAfter(item: EnrichmentJobItem): string {
  return formatCollectScore(item.scoreAfterEstimate)
}
const canRetry = computed(() => {
  const current = job.value
  if (!current) return false
  const summary = current.summary || ({} as EnrichmentJob['summary'])
  return Boolean(
    (summary.failed || 0) > 0
    || (summary.interrupted || 0) > 0
    || current.status === 'interrupted'
    || current.items.some(item => item.status === 'interrupted' || item.status === 'failed'),
  )
})
function jobStatusText(status: string): string {
  if (status === 'completed') return '生成完成'
  if (status === 'running') return '正在生成…'
  if (status === 'interrupted') return '已中断（可重试）'
  return '排队中'
}
function close() {
  stopPolling()
  emit('close')
}
</script>

<template>
  <div
    v-if="visible"
    class="enrich-overlay"
    @click.self="close"
    @keydown.esc="close"
  >
    <section
      class="enrichment-dialog"
      role="dialog"
      aria-modal="true"
      :aria-label="dialogTitle"
      tabindex="-1"
    >
      <header class="dialog-head">
        <div class="head-text">
          <h2>{{ dialogTitle }}</h2>
          <p class="dialog-sub">
            已选 {{ productCount }} 个采集箱商品 · 默认仅补全缺失项 · 评分预估只读，审核后才写入，不自动发布、不写线上商品<template v-if="isBatch"> · 完成后可一键应用全部</template>
          </p>
        </div>
        <button type="button" class="icon-close" aria-label="关闭" title="关闭" @click="close">×</button>
      </header>

      <div class="dialog-body">
        <div v-if="error" class="dialog-error" role="alert">
          {{ error }}
          <button
            v-if="jobId && phase === 'running'"
            type="button"
            class="mini-btn"
            @click="pollJob"
          >重试查询</button>
        </div>

        <section v-if="phase === 'setup' && !job" class="enrich-options">
          <div class="option-note">
            默认只补全缺失内容：不会覆盖已有有效标题、描述和属性值；营销词标签会被清理且绝不写回。
            AI 建议会校验原文引用、本地字典值与类型，缺少证据时跳过；所有变更需你勾选后才会应用。
          </div>
          <label class="option-row">
            <input
              v-model="allowRewriteTitle"
              type="checkbox"
              class="rewrite-title-toggle"
              @change="onOptionsChanged"
            />
            <span>
              <strong>允许改写已有标题</strong>
              <small>默认关闭；开启后仅为已有正常标题生成改写草稿，仍需人工审核勾选。</small>
            </span>
          </label>
          <label class="option-row">
            <input
              v-model="allowRewriteDescription"
              type="checkbox"
              class="rewrite-desc-toggle"
              @change="onOptionsChanged"
            />
            <span>
              <strong>允许改写已有描述</strong>
              <small>默认关闭；开启后仅为已达标的描述生成改写草稿，仍需人工审核勾选。</small>
            </span>
          </label>
          <label class="option-row">
            <input
              v-model="allowRichContent"
              type="checkbox"
              class="allow-rich-toggle"
              @change="onOptionsChanged"
            />
            <span>
              <strong>生成富内容（图文描述）</strong>
              <small>无富内容时用商品原图与俄语卖点生成 Ozon V03 图文；已有有效富内容不覆盖。</small>
            </span>
          </label>
          <label class="option-row replace-rich-option" :class="{ disabled: !allowRichContent }">
            <input
              v-model="allowReplaceRichContent"
              type="checkbox"
              class="replace-rich-toggle"
              :disabled="!allowRichContent"
              @change="onOptionsChanged"
            />
            <span>
              <strong>已有副内容也替换（不为空也能替换）</strong>
              <small>默认关闭；开启后即使商品已有有效副内容，也按所选模板生成新的富内容建议（标记为替换）；需人工审核并勾选应用后才会覆盖旧副内容。</small>
            </span>
          </label>
          <div v-if="allowRichContent" class="rich-template-field manual-rich-template-field">
            <label class="rich-template-label" for="manual-rich-template-select">副内容生成模板</label>
            <div class="rich-template-control">
              <select
                id="manual-rich-template-select"
                v-model="selectedRichTemplateId"
                class="rich-template-select"
                aria-label="副内容生成模板"
                @change="onTemplateChange"
              >
                <option v-for="tpl in richTemplates" :key="tpl.id" :value="tpl.id">
                  {{ tpl.name }}{{ tpl.builtin ? '' : '（自定义）' }}
                </option>
              </select>
              <button type="button" class="mini-btn manage-templates-btn" @click="openTemplateManager">管理模板</button>
            </div>
            <p v-if="selectedRichTemplateSummary" class="rich-template-desc">{{ selectedRichTemplateSummary }}</p>
            <p v-if="selectedRichTemplateIsTextOnly" class="rich-template-hint text-only-hint">
              纯文字模板：不选图、不调用视觉模型（vision），无图商品也可生成。
            </p>
            <p v-if="richTemplatesError" class="rich-template-error">
              模板列表加载失败：{{ richTemplatesError }}（已使用内置模板兜底）
            </p>
          </div>
          <section class="score-plan unified-plan" aria-label="评分缺口优化预估">
            <div class="plan-title">评分缺口预估（只读摘要）</div>
            <div v-if="planError" class="plan-error" role="status">{{ planError }}</div>
            <div v-else-if="planLoading" class="plan-loading">正在计算评分缺口与预计增益…</div>
            <template v-else-if="plan">
              <div class="option-note">
                {{ plan.note || '预计增益按采集箱内容评分规则本地估算（未上架预估，非 Ozon 官方评分）；生成后需人工审核应用。' }}
              </div>
              <div class="plan-summary">
                <span>预计总增益 <strong class="plan-gain">+{{ formatCollectScore(plan.expectedGain) }} 分</strong></span>
                <span>可优化 {{ plan.runnable }} / {{ plan.total }} 个商品</span>
                <span v-if="plan.skippedCount">跳过 {{ plan.skippedCount }}</span>
                <span v-if="plan.blockedCount">阻断/需人工 {{ plan.blockedCount }} 项</span>
                <span v-if="(plan.optionalAttributeCount || 0) > 0" class="plan-optional-count">
                  可选/信息完善 {{ plan.optionalAttributeCount }} 项（非计分，不计入提分）
                </span>
                <span class="plan-official">officialScoring: false（未上架预估）</span>
              </div>
              <div v-if="notice" class="plan-notice" role="status">{{ notice }}</div>
              <div v-if="plan.missingIds && plan.missingIds.length" class="plan-missing">
                未找到商品：{{ plan.missingIds.join('、') }}
              </div>
              <article
                v-for="item in plan.items"
                :key="item.productId"
                class="plan-item"
                :data-product-id="item.productId"
                :data-skipped="item.skipped ? 'true' : 'false'"
              >
                <div class="item-head">
                  <span class="status-badge" :class="item.skipped ? 'status-skipped' : 'status-success'">
                    {{ item.skipped ? '已跳过' : '可优化' }}
                  </span>
                  <span class="item-title" :title="item.title || item.productId">{{ item.title || item.productId }}</span>
                  <span class="item-id">{{ item.productId }}</span>
                  <span class="item-score">
                    预估分 {{ formatCollectScore(item.scoreBefore) }} → {{ formatCollectScore(item.scoreAfterEstimate) }}
                    <em v-if="Number(item.plannedGain) > 0" class="gain">+{{ formatCollectScore(item.plannedGain) }}</em>
                  </span>
                </div>
                <div v-if="item.actions.length" class="plan-actions">
                  <span v-for="action in item.actions" :key="action" class="action-chip">{{ scoreOptimizeActionLabel(action) }}</span>
                </div>
                <div v-if="item.skipped" class="item-reason">
                  已跳过：{{ item.reason || '暂无可自动执行的评分缺口' }}
                </div>
                <div v-if="item.scoringSource || item.estimated !== undefined" class="plan-item-basis">
                  <span v-if="item.officialGroupsUsed" class="basis-tag official">其他属性：官方评分缓存</span>
                  <span v-else class="basis-tag">{{ item.estimated ? '未上架预估（校准）' : '本地估算' }}</span>
                </div>
                <details v-if="item.optionalAttributes && item.optionalAttributes.length" class="plan-optional">
                  <summary>可选 / 信息完善（非计分，{{ item.optionalAttributeCount ?? item.optionalAttributes.length }} 项）</summary>
                  <div class="optional-chips">
                    <span
                      v-for="attr in item.optionalAttributes"
                      :key="`opt-${item.productId}-${attr.id}`"
                      class="optional-chip"
                      :title="attr.reason || `属性 ID ${attr.id}`"
                    >{{ attr.name }}</span>
                  </div>
                </details>
                <details
                  v-if="(item.blocked && item.blocked.length) || (item.blockers && item.blockers.length)"
                  class="plan-blocked"
                >
                  <summary>阻断 / 需人工项（{{ (item.blocked?.length || 0) + (item.blockers?.length || 0) }}）</summary>
                  <ul>
                    <li v-for="(reason, idx) in item.blockers || []" :key="`blocker-${idx}`">{{ reason }}</li>
                    <li v-for="gap in item.blocked || []" :key="gap.id">
                      {{ gap.label || gap.id }}
                      <span v-if="Number(gap.deltaPoints) > 0">（+{{ formatCollectScore(gap.deltaPoints) }} 分）</span>
                      — {{ gap.reason }}
                    </li>
                  </ul>
                </details>
              </article>
            </template>
          </section>
          <div class="option-tips">
            <p>属性补全：按本地类目字典、原文特征与 1688 规格/包装证据精确匹配；配套/重量/每包数量/含包装重量需带原文引用才补填（含包装重量仅用包装毛重证据）；品牌/原产国/型号/类型仅在空值且无相反证据时使用确定性默认；HS 编码、保修及未列入白名单的受保护字段不自动补全。</p>
            <p>描述目标：缺失或不足 101 字符时生成 101–500 字符俄语描述；富内容（richContent）按需生成 Ozon V03 图文草稿（已有有效富内容默认保留不覆盖，勾选“已有副内容也替换”后可生成替换草稿），需人工审核后应用。</p>
            <p>图片/视频生成待接入影策，本功能不生成媒体。</p>
          </div>
        </section>

        <template v-if="job">
          <section class="job-progress" aria-label="任务进度">
            <div class="progress-head">
              <span class="job-status" :class="`job-${job.status}`">
                {{ jobStatusText(job.status) }}
              </span>
              <span class="progress-text">共 {{ job.summary.total }} 项：成功 {{ job.summary.success }} · 跳过 {{ job.summary.skipped }} · 失败 {{ job.summary.failed }}<template v-if="(job.summary.interrupted || 0) > 0"> · 中断 {{ job.summary.interrupted }}</template><template v-if="job.summary.pending || job.summary.running"> · 处理中 {{ job.summary.pending + job.summary.running }}</template></span>
              <button
                v-if="phase === 'review' && canRetry"
                type="button"
                class="mini-btn enrich-retry"
                @click="retryItems"
              >重试失败/中断项</button>
            </div>
            <div class="progress-bar">
              <span
                class="progress-fill"
                :style="{ width: Math.round(((job.summary.total - job.summary.pending - job.summary.running) / Math.max(1, job.summary.total)) * 100) + '%' }"
              ></span>
            </div>
            <div v-if="job.persistence === 'db'" class="progress-hint">
              任务与建议草稿已持久化到数据库；服务重启时未完成任务会如实标记为中断，可点击重试继续；已应用内容写回采集箱商品，未自动发布。
            </div>
            <div v-else-if="job.persistence === 'memory'" class="progress-hint">
              任务与草稿保存在当前服务进程内存，服务重启会丢失；离开本页后任务仍会在后台继续，重新打开可再次生成。
            </div>
          </section>

          <section
            v-if="isBatch && phase === 'review'"
            class="review-overview"
            aria-label="批量结果总览"
          >
            <div class="overview-head">
              <strong>批量结果总览</strong>
              <span>共 {{ job.items.length }} 个商品 · 生成成功 {{ job.summary.success }} · 跳过 {{ job.summary.skipped }} · 失败 {{ job.summary.failed }}</span>
              <span class="overview-selected">
                待应用 {{ batchApplySummary.productCount }} 个商品 / {{ batchApplySummary.suggestionCount }} 条建议
              </span>
            </div>
            <div class="overview-filters" role="group" aria-label="商品筛选">
              <button
                type="button"
                class="overview-filter"
                :class="{ active: overviewFilter === 'all' }"
                @click="overviewFilter = 'all'"
              >全部（{{ overviewCounts.all }}）</button>
              <button
                type="button"
                class="overview-filter"
                :class="{ active: overviewFilter === 'selected' }"
                @click="overviewFilter = 'selected'"
              >有勾选（{{ overviewCounts.selected }}）</button>
              <button
                type="button"
                class="overview-filter"
                :class="{ active: overviewFilter === 'unselected' }"
                @click="overviewFilter = 'unselected'"
              >无勾选（{{ overviewCounts.unselected }}）</button>
              <button
                type="button"
                class="overview-filter"
                :class="{ active: overviewFilter === 'problem' }"
                @click="overviewFilter = 'problem'"
              >失败/冲突（{{ overviewCounts.problem }}）</button>
              <button
                v-if="overviewCounts.conflict > 0"
                type="button"
                class="overview-filter"
                :class="{ active: overviewFilter === 'conflict' }"
                @click="overviewFilter = 'conflict'"
              >仅冲突（{{ overviewCounts.conflict }}）</button>
            </div>
            <ul class="overview-list">
              <li v-for="item in overviewItems" :key="`overview-${item.productId}`">
                <button
                  type="button"
                  class="overview-row"
                  :class="{ focused: focusedProductId === item.productId }"
                  :title="item.title || item.productId"
                  @click="focusItem(item.productId)"
                >
                  <span class="status-badge" :class="overviewStatusClass(item)">{{ overviewStatusLabel(item) }}</span>
                  <span class="overview-title">{{ item.title || item.productId }}</span>
                  <span class="overview-counts">
                    建议 {{ (item.suggestions || []).length }} 条（安全 {{ itemSafeCount(item) }}）· 已选 {{ itemSelectedCount(item) }} 条
                  </span>
                  <span
                    v-if="itemResult(item.productId)"
                    class="overview-result"
                    :class="itemResultKind(item.productId)"
                  >{{ itemResult(item.productId)?.error || '已写回采集箱草稿' }}</span>
                </button>
              </li>
            </ul>
            <div v-if="!overviewItems.length" class="overview-empty">当前筛选没有商品</div>
            <div class="overview-hint">
              点击商品可跳转到下方建议详情；逐个商品审核勾选后，可一键应用全部（仅应用已勾选建议，无勾选商品自动跳过）。
            </div>
          </section>

          <section ref="itemsSection" class="enrich-items" aria-label="商品与建议列表">
            <div v-if="isBatch && phase === 'review' && !displayedItems.length" class="overview-empty">
              当前筛选没有商品
            </div>
            <article
              v-for="item in displayedItems"
              :key="item.productId"
              class="enrich-item"
              :class="{ focused: focusedProductId === item.productId }"
              :data-status="item.status"
              :data-product-id="item.productId"
            >
              <div class="item-head">
                <span class="status-badge" :class="`status-${item.status}`">{{ statusLabel(item.status) }}</span>
                <span
                  v-if="itemResult(item.productId)"
                  class="status-badge"
                  :class="overviewStatusClass(item)"
                >{{ overviewStatusLabel(item) }}</span>
                <span class="item-title" :title="item.title || item.productId">{{ item.title || item.productId }}</span>
                <span class="item-id">{{ item.productId }}</span>
                <span v-for="action in item.actions || []" :key="action" class="action-chip">{{ scoreOptimizeActionLabel(action) }}</span>
                <span v-if="item.status === 'success' && phase === 'review'" class="item-score">
                  预估分 {{ scoreBefore(item) }} → {{ scoreAfter(item) }}
                  <em v-if="Number(item.estimatedGain) > 0" class="gain">+{{ formatCollectScore(item.estimatedGain) }}</em>
                </span>
              </div>

              <div v-if="item.status === 'failed'" class="item-reason error">
                失败原因：{{ item.error || item.reason || '未知错误' }}
              </div>
              <div v-else-if="item.status === 'skipped'" class="item-reason">
                已跳过：{{ item.reason || '未发现可安全补全的内容' }}
              </div>
              <div v-else-if="item.status === 'interrupted'" class="item-reason warn">
                已中断：{{ item.reason || '任务执行中断，可点击重试继续' }}
              </div>
              <div v-else-if="item.status === 'pending' || item.status === 'running'" class="item-reason">
                {{ job?.options?.optimizeAttributes !== false && job?.options?.allowAi !== false
                  ? '正在先分析商品原图，再生成标题、描述和属性候选…'
                  : '正在分析商品数据并生成建议…' }}
              </div>

              <section v-if="phase === 'review' && item.visualAnalysis" class="vision-analysis" :data-status="item.visualAnalysis.status">
                <div class="vision-head"><b>商品原图视觉分析</b>
                  <span>{{ item.visualAnalysis.message || item.visualAnalysis.status }}</span>
                  <small v-if="item.visualAnalysis.cached">复用了相同图片的分析结果</small>
                </div>
                <div v-if="item.visualAnalysis.images?.length" class="vision-images">
                  已送达 {{ item.visualAnalysis.images.length }} 张图片
                  <span v-if="item.visualAnalysis.excludedCount"> · {{ item.visualAnalysis.excludedCount }} 张未送达</span>
                </div>
                <ul v-if="item.visualAnalysis.facts?.length" class="vision-facts">
                  <li v-for="fact in item.visualAnalysis.facts" :key="fact.id">
                    <b>{{ fact.kind }}</b> {{ fact.value }}
                    <small>· 商品图 {{ fact.imageIndex }} · 置信度 {{ Math.round(fact.confidence * 100) }}% · {{ fact.usableForAttributes ? '已作为属性候选依据' : '供人工核对' }}</small>
                    <span>{{ fact.evidence }}</span>
                  </li>
                </ul>
                <p v-else-if="item.visualAnalysis.unknown?.length" class="vision-empty">
                  没有可供属性审阅的视觉事实。未识别项：{{ item.visualAnalysis.unknown.join('、') }}
                </p>
              </section>

              <div
                v-if="itemResult(item.productId) && !itemResult(item.productId)?.ok"
                class="item-apply-result"
                :class="itemResultKind(item.productId)"
              >
                <strong>应用结果：</strong>
                {{ itemResult(item.productId)?.error || '应用失败' }}
                <span v-if="itemResult(item.productId)?.currentBaseHash" class="conflict-hash">
                  最新 baseHash：{{ itemResult(item.productId)?.currentBaseHash }}；请重新生成建议后再应用（未覆盖该商品）
                </span>
              </div>

              <template v-if="item.status === 'success' && phase === 'review'">
                <div v-if="item.schemaStatus && item.schemaStatus !== 'ready'" class="schema-inline">
                  {{ item.schemaNote || '待补类目：本地缺少类目属性定义' }}
                </div>
                <div v-if="!(item.suggestions && item.suggestions.length)" class="item-reason">
                  未生成可审核建议：{{ item.reason || '未发现可安全补全的内容' }}
                </div>
                <div
                  v-for="s in item.suggestions"
                  :key="s.key"
                  class="suggestion-item"
                  :data-key="s.key"
                  :data-safe="s.safe ? 'true' : 'false'"
                >
                  <div class="suggestion-head">
                    <label class="suggestion-check">
                      <input
                        type="checkbox"
                        :checked="isSelected(item.productId, s.key)"
                        :aria-label="`选择 ${s.label} 建议`"
                        @change="setSelected(item.productId, s.key, ($event.target as HTMLInputElement).checked)"
                      />
                      <span class="suggestion-label">{{ s.label }}</span>
                    </label>
                    <span class="source-badge" :class="`source-${s.source}`">{{ enrichmentSourceLabel(s.source) }}</span>
                    <span v-if="s.default" class="default-badge">发布默认</span>
                    <span v-if="s.optional" class="optional-badge">可选 / 信息完善</span>
                    <span class="safe-badge" :class="{ safe: s.safe }">{{ s.safe ? '安全项' : '需人工复核' }}</span>
                    <span v-if="isRichReplacement(s)" class="replace-badge">将替换已有副内容</span>
                    <span v-if="s.key.startsWith('attribute:')" class="attr-id">{{ s.key.replace('attribute:', '属性 #') }}</span>
                  </div>
                  <div class="suggestion-diff">
                    <div class="diff-col before">
                      <span class="diff-tag">原值</span>
                      <span class="diff-text">{{ suggestionBefore(s) }}</span>
                    </div>
                    <span class="diff-arrow">→</span>
                    <div class="diff-col after">
                      <span class="diff-tag">建议</span>
                      <span class="diff-text">{{ suggestionAfter(s) }}</span>
                    </div>
                  </div>
                  <div v-if="isRichSuggestion(s)" class="rich-preview" :data-layout="s.preview?.layout || s.richMeta?.layout || 'text'">
                    <div class="rich-meta">
                      <span class="rich-tag">Ozon V03 · {{ richLayoutLabel(s.preview?.layout || s.richMeta?.layout) }}</span>
                      <span>块数 {{ richBlockCount(s) }}</span>
                      <span>原图 {{ richImageCount(s) }} 张</span>
                      <span v-if="isRichReplacement(s)" class="rich-replace-tag">替换已有副内容</span>
                      <span v-if="richModelText(s)" class="rich-model">模型 {{ richModelText(s) }}</span>
                    </div>
                    <div v-if="richDegradeText(s)" class="rich-degrade">降级原因：{{ richDegradeText(s) }}</div>
                    <div v-if="isRichReplacement(s)" class="rich-replace-hint">
                      应用并确认后将覆盖商品已有有效富内容<template v-if="s.richMeta?.replaced?.digest">（原摘要 {{ String(s.richMeta.replaced.digest).slice(0, 12) }}…）</template>；需人工勾选后才会应用。
                    </div>
                    <ol v-if="s.preview?.blocks?.length" class="rich-blocks">
                      <li v-for="(block, idx) in s.preview.blocks" :key="idx" class="rich-block">
                        <div v-if="richBlockUrl(block.url)" class="rich-thumb">
                          <img
                            :src="richBlockUrl(block.url)"
                            :alt="block.title || (block.image_id ? `原图 ${block.image_id}` : '富内容原图')"
                            loading="lazy"
                          />
                        </div>
                        <div class="rich-block-body">
                          <div class="rich-block-title">{{ block.title || '（无标题）' }}</div>
                          <div v-if="block.text" class="rich-block-text">{{ block.text }}</div>
                          <div class="rich-block-meta">
                            <span v-if="block.image_id">图片 {{ block.image_id }}</span>
                            <span v-if="!richBlockUrl(block.url) && block.url" class="rich-url">{{ block.url }}</span>
                            <span v-if="block.fact_ids && block.fact_ids.length" class="rich-facts">
                              依据：{{ block.fact_ids.join('、') }}
                            </span>
                          </div>
                        </div>
                      </li>
                    </ol>
                    <div v-else class="rich-empty">预览块不可用，请以摘要与富内容值为准。</div>
                    <ul v-if="s.preview?.omitted?.length" class="rich-omitted">
                      <li v-for="(row, idx) in s.preview.omitted" :key="idx">
                        未使用原图 {{ row.image_id || '未知' }}：{{ row.reason || '未通过校验' }}
                      </li>
                    </ul>
                    <ul v-if="(s.preview?.warnings || []).length || s.preview?.omitted?.length" class="rich-warnings">
                      <li v-for="(warning, idx) in s.preview?.warnings || []" :key="idx">{{ warning }}</li>
                      <li v-if="s.preview?.omitted?.length && !(s.preview?.warnings || []).length">
                        部分原图未使用，详见上方说明
                      </li>
                    </ul>
                    <div v-if="richDigestShort(s)" class="rich-digest" :title="s.preview?.documentDigest">
                      文档摘要：{{ richDigestShort(s) }}
                    </div>
                  </div>
                  <div class="suggestion-reason">{{ s.reason }}</div>
                  <ul v-if="s.evidence && s.evidence.length" class="evidence-list">
                    <li v-for="(ev, idx) in s.evidence" :key="idx">
                      <span class="evidence-source">{{ ev.sourceType ? `${ev.source || '原文'} · ${ev.sourceType}` : (ev.source || '原文') }}</span>
                      <span class="evidence-quote">{{ ev.quote }}</span>
                    </li>
                  </ul>
                </div>
                <details v-if="item.notes && item.notes.length" class="item-notes">
                  <summary>提示与跳过原因（{{ item.notes.length }}）</summary>
                  <ul>
                    <li v-for="(note, idx) in item.notes" :key="idx">
                      <span v-if="note.scope" class="note-scope">{{ note.scope }}</span>
                      {{ note.reason }}
                    </li>
                  </ul>
                </details>
              </template>

              <details v-else-if="item.status === 'skipped' && item.notes && item.notes.length" class="item-notes">
                <summary>提示与跳过原因（{{ item.notes.length }}）</summary>
                <ul>
                  <li v-for="(note, idx) in item.notes" :key="idx">
                    <span v-if="note.scope" class="note-scope">{{ note.scope }}</span>
                    {{ note.reason }}
                  </li>
                </ul>
              </details>
            </article>
          </section>

          <section v-if="applyResults" class="apply-results" aria-label="应用结果">
            <h3>应用结果</h3>
            <div class="apply-summary">
              <span class="ok">成功 {{ applySummary.ok }} 个</span>
              <span v-if="applySummary.conflict > 0" class="conflict">冲突 {{ applySummary.conflict }} 个</span>
              <span v-if="applySummary.failed > 0" class="failed">失败 {{ applySummary.failed }} 个</span>
              <span v-if="isBatch && applySummary.skipped > 0" class="muted">未提交 {{ applySummary.skipped }} 个（无已选建议，保持原样）</span>
            </div>
            <div
              v-for="(result, index) in applyResults"
              :key="`${result.productId}-${index}`"
              class="apply-result"
              :class="{ ok: result.ok, failed: !result.ok }"
            >
              <template v-if="result.ok">
                <strong>{{ result.productId }}</strong>
                已应用 {{ (result.appliedKeys || []).length }} 项（{{ (result.appliedKeys || []).join('、') }}）；
                预估分 {{ formatCollectScore(result.scoreBefore) }} → {{ formatCollectScore(result.scoreAfter) }}
                <span v-if="result.replacedRichContent" class="replace-note">（已替换已有副内容）</span>
              </template>
              <template v-else>
                <strong>{{ result.productId }}</strong>
                应用失败（{{ result.code || result.status || 'error' }}）：{{ result.error }}
                <span v-if="result.currentBaseHash" class="conflict-hash">
                  最新 baseHash：{{ result.currentBaseHash }}；请重新生成建议后再应用（未覆盖该商品）
                </span>
              </template>
            </div>
            <div v-if="applySummary.conflict > 0" class="apply-note conflict-note">
              冲突商品未写入、保持原样；可在弹窗内点击「重新生成」后重新审核，或关闭后手动编辑。
            </div>
            <div v-if="applyResults.some(r => r.ok)" class="apply-note">
              已写回采集箱商品并记录审计日志；未自动发布，未写入线上商品；列表评分环已刷新。
            </div>
          </section>
        </template>
      </div>

      <footer class="dialog-foot">
        <template v-if="phase === 'setup' && !job">
          <span class="foot-hint">评分预估只读，不调用 AI、不写库；开始后生成草稿，仍需审核确认应用</span>
          <button type="button" class="btn" @click="close">取消</button>
          <button
            type="button"
            class="btn primary enrich-start"
            :disabled="starting || !productCount"
            @click="start"
          >{{ starting ? '正在创建任务…' : plan && Number(plan.expectedGain) > 0 ? `开始生成（预计 +${formatCollectScore(plan.expectedGain)} 分）` : '开始生成' }}</button>
        </template>
        <template v-else-if="phase === 'running'">
          <span class="foot-hint">任务在后台运行，关闭窗口不会终止任务</span>
          <button type="button" class="btn" @click="close">关闭</button>
        </template>
        <template v-else>
          <span v-if="isBatch" class="foot-hint">
            待应用 {{ batchApplySummary.productCount }} 个商品 / {{ batchApplySummary.suggestionCount }} 条建议 · 仅写回采集箱草稿，不自动发布
          </span>
          <button type="button" class="btn" :disabled="applying" @click="start">重新生成</button>
          <button type="button" class="btn" @click="close">关闭</button>
          <button
            v-if="!applyResults"
            type="button"
            class="btn primary enrich-apply"
            :disabled="applying || (isBatch ? batchApplySummary.productCount === 0 : selectedTotal === 0)"
            @click="onApplyClick"
          >{{ applying ? (applyProgress || '正在应用…') : isBatch ? `一键应用全部（${batchApplySummary.productCount} 个商品）` : `应用选中项（${selectedTotal} 项）` }}</button>
        </template>
      </footer>

      <div
        v-if="confirmApplyOpen"
        class="apply-confirm-overlay"
        role="presentation"
        @click.self="confirmApplyOpen = false"
      >
        <div class="apply-confirm" role="alertdialog" aria-modal="true" aria-label="确认批量应用">
          <h3>确认一键应用全部？</h3>
          <p>
            将应用 <strong>{{ batchApplySummary.productCount }}</strong> 个商品，共
            <strong>{{ batchApplySummary.suggestionCount }}</strong> 条建议。
          </p>
          <p v-if="pendingReplaceCount > 0" class="confirm-replace">
            其中 <strong>{{ pendingReplaceCount }}</strong> 个商品将替换已有副内容：应用后将用本次审核通过的新 V03 富内容覆盖商品已有有效富内容。
          </p>
          <p class="confirm-warning">
            仅写回采集箱草稿，不自动发布、不改线上商品；每个商品按各自 baseHash 校验，冲突或失败不影响其他商品。
          </p>
          <p class="confirm-muted">
            沿用当前逐项勾选（默认仅安全项，富内容等未勾选的不应用）。
            <template v-if="batchApplySummary.productCount < productCount">
              另有 {{ productCount - batchApplySummary.productCount }} 个商品未勾选建议，将跳过且保持原样。
            </template>
          </p>
          <div class="confirm-actions">
            <button type="button" class="btn" :disabled="applying" @click="confirmApplyOpen = false">取消</button>
            <button
              type="button"
              class="btn primary enrich-apply-confirm"
              :disabled="applying || batchApplySummary.productCount === 0"
              @click="applySelected"
            >{{ applying ? '正在应用…' : `确认应用 ${batchApplySummary.productCount} 个商品` }}</button>
          </div>
        </div>
      </div>
    </section>
    <RichTemplateManager
      :visible="templateManagerOpen"
      :templates="richTemplates"
      @close="templateManagerOpen = false"
      @updated="onTemplatesUpdated"
    />
  </div>
</template>

<style scoped>
.enrich-overlay{position:fixed;inset:0;z-index:1200;background:rgba(15,23,42,.42);display:flex;align-items:center;justify-content:center;padding:20px}
.enrichment-dialog{position:relative;width:min(980px,96vw);max-height:90vh;background:#fff;border-radius:10px;box-shadow:0 18px 48px rgba(15,23,42,.22);display:flex;flex-direction:column;overflow:hidden;outline:none}
.dialog-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;padding:15px 20px;border-bottom:1px solid #ebeef5}
.head-text{min-width:0}
.dialog-head h2{margin:0;font-size:17px;font-weight:700;color:#1f2d3d}
.dialog-sub{margin:5px 0 0;font-size:12px;color:#8492a6;line-height:1.5}
.icon-close{border:0;background:transparent;color:#8492a6;cursor:pointer;font-size:22px;line-height:1;padding:0 4px;border-radius:4px}
.icon-close:hover{background:#f2f4f7;color:#1f2d3d}
.dialog-body{padding:16px 20px;overflow:auto;flex:1;min-height:0}
.dialog-error{padding:9px 12px;border-radius:6px;background:#fef0f0;color:#c73535;font-size:12.5px;border:1px solid #fde2e2;margin-bottom:10px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.enrich-options{display:flex;flex-direction:column;gap:10px}
.option-note{padding:10px 12px;border-radius:6px;background:#f4f8ff;border:1px solid #e1ecff;color:#365a8f;font-size:12.5px;line-height:1.65}
.option-row{display:flex;align-items:flex-start;gap:9px;padding:10px 12px;border:1px solid #e4e8ee;border-radius:7px;background:#fafbfc;cursor:pointer}
.option-row input{margin-top:2px;cursor:pointer}
.option-row strong{display:block;font-size:13px;color:#1f2d3d;font-weight:600}
.option-row small{display:block;margin-top:3px;font-size:12px;color:#8492a6;line-height:1.5}
.option-row.disabled{background:#f5f6f8;cursor:not-allowed;opacity:.72}
.option-row.disabled input{cursor:not-allowed}
.replace-rich-option{border-color:#f3dfc4;background:#fffcf7}
.replace-rich-option.disabled{background:#f5f6f8;border-color:#e4e8ee}
.unified-plan{margin-top:4px;padding-top:10px;border-top:1px dashed #e4e8ee}
.plan-title{font-size:13px;font-weight:700;color:#1f2d3d}
.plan-error{padding:9px 12px;border-radius:6px;background:#fdf6ec;border:1px solid #faecd8;color:#9a5b00;font-size:12.5px;line-height:1.6}
.option-tips{font-size:12px;color:#8492a6;line-height:1.7;padding:2px 2px 0}
.option-tips p{margin:0}
.rich-template-field{border:1px solid #dbe7f7;border-radius:7px;padding:9px 11px;background:#f7fbff;display:flex;flex-direction:column;gap:5px}
.rich-template-label{font-size:12.5px;font-weight:600;color:#1f2d3d}
.rich-template-control{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.rich-template-select{flex:1;min-width:190px;border:1px solid #dcdfe6;border-radius:4px;padding:6px 8px;font-size:12.5px;color:#1f2d3d;background:#fff}
.rich-template-select:disabled{background:#f4f4f5;color:#909399}
.rich-template-desc{margin:0;font-size:11.5px;color:#5a6a7d;line-height:1.5}
.rich-template-hint{margin:0;font-size:11.5px;color:#365a8f;background:#eef4fe;border:1px solid #dbe7f7;border-radius:4px;padding:4px 7px;line-height:1.5}
.rich-template-error{margin:0;font-size:11.5px;color:#c73535;line-height:1.5}
.job-progress{border:1px solid #e4e8ee;border-radius:8px;padding:11px 13px;background:#fafbfc;margin-bottom:12px}
.progress-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:12.5px}
.job-status{font-weight:700;color:#1a73e8}
.job-completed{color:#16803c}
.progress-text{color:#5a6a7d}
.progress-bar{height:6px;border-radius:3px;background:#e8edf5;overflow:hidden;margin:9px 0 6px}
.progress-fill{display:block;height:100%;background:#4b8bf5;transition:width .25s ease}
.progress-hint{font-size:11.5px;color:#94a3b8;line-height:1.5}
.enrich-items{display:flex;flex-direction:column;gap:10px}
.enrich-item{border:1px solid #e4e8ee;border-radius:8px;padding:12px;background:#fff}
.enrich-item[data-status="failed"]{border-color:#f3c4c4;background:#fffafa}
.item-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.status-badge{display:inline-flex;align-items:center;padding:1px 8px;border-radius:9px;font-size:11.5px;font-weight:600;background:#f4f4f5;color:#909399}
.status-success{background:#f0f9eb;color:#16803c}
.status-failed{background:#fef0f0;color:#c73535}
.status-skipped{background:#f4f4f5;color:#8492a6}
.status-running,.status-pending{background:#ecf5ff;color:#1a73e8}
.item-title{font-weight:600;font-size:13px;color:#1f2d3d;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:420px}
.item-id{font-size:11.5px;color:#a3aebd}
.item-score{margin-left:auto;font-size:12px;color:#5a6a7d;font-variant-numeric:tabular-nums;white-space:nowrap}
.item-score .gain{color:#16803c;font-style:normal;font-weight:700;margin-left:4px}
.item-reason{font-size:12px;color:#8492a6;margin-top:6px;line-height:1.5}
.vision-analysis{margin-top:8px;padding:9px 11px;border:1px solid #d7e3f2;border-radius:8px;background:#f6f9fd;color:#2f4259;font-size:12px}
.vision-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.vision-head span{color:#536984}.vision-head small,.vision-facts small{color:#70839b}
.vision-images{margin-top:5px;color:#596d86}.vision-facts{display:grid;gap:4px;margin:7px 0 0;padding-left:17px}.vision-facts li{line-height:1.5}.vision-facts span{display:block;padding-left:3px;color:#62758c}.vision-empty{margin:7px 0 0;color:#64778e}
.item-reason.error{color:#c73535}
.schema-inline{margin-top:7px;padding:6px 9px;border-radius:5px;background:#fdf6ec;color:#9a5b00;font-size:11.5px}
.suggestion-item{margin-top:9px;border:1px solid #ebeef5;border-radius:7px;padding:9px 10px;background:#fafbfc}
.suggestion-head{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.suggestion-check{display:inline-flex;align-items:center;gap:6px;cursor:pointer}
.suggestion-check input{cursor:pointer}
.suggestion-label{font-size:12.5px;font-weight:600;color:#1f2d3d}
.source-badge{padding:1px 7px;border-radius:8px;font-size:11px;background:#eef4fe;color:#365a8f}
.source-badge.source-ai{background:#f3efff;color:#5b3fb5}
.source-badge.source-cleanup{background:#fdf6ec;color:#8a5a00}
.safe-badge{padding:1px 7px;border-radius:8px;font-size:11px;background:#f4f4f5;color:#909399}
.safe-badge.safe{background:#f0f9eb;color:#16803c}
.replace-badge{padding:1px 7px;border-radius:8px;font-size:11px;font-weight:600;background:#fdf6ec;color:#b36b00;border:1px solid #f3dfc4}
.attr-id{font-size:11px;color:#a3aebd}
.suggestion-diff{display:flex;align-items:stretch;gap:8px;margin-top:7px}
.diff-col{flex:1;min-width:0;border-radius:5px;padding:6px 8px;background:#fff;border:1px solid #ebeef5}
.diff-col.after{border-color:#cfe3ff;background:#f7fbff}
.diff-tag{display:block;font-size:10.5px;color:#a3aebd;margin-bottom:3px}
.diff-text{display:block;font-size:12.5px;color:#1f2d3d;line-height:1.55;white-space:pre-wrap;word-break:break-word;max-height:150px;overflow:auto}
.diff-arrow{align-self:center;color:#a3aebd;font-size:14px;flex-shrink:0}
.suggestion-reason{margin-top:6px;font-size:12px;color:#5a6a7d;line-height:1.5}
.rich-preview{margin-top:8px;border:1px solid #e1eaf7;border-radius:6px;background:#fff;padding:8px 10px}
.rich-meta{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:11.5px;color:#5a6a7d}
.rich-tag{padding:1px 7px;border-radius:8px;background:#eef4fe;color:#365a8f;font-weight:600}
.rich-model{color:#8492a6}
.rich-replace-tag{padding:1px 7px;border-radius:8px;background:#fdf6ec;color:#b36b00;font-weight:600;border:1px solid #f3dfc4}
.rich-degrade{margin-top:5px;font-size:11.5px;color:#9a5b00;background:#fdf6ec;border-radius:4px;padding:4px 7px;line-height:1.5}
.rich-replace-hint{margin-top:6px;font-size:11.5px;color:#9a5b00;background:#fff8ee;border:1px solid #f3dfc4;border-radius:4px;padding:4px 7px;line-height:1.55}
.replace-note{color:#b36b00;font-weight:600}
.rich-blocks{list-style:decimal;margin:8px 0 0;padding-left:18px;display:flex;flex-direction:column;gap:7px}
.rich-block{display:flex;gap:8px;align-items:flex-start;min-width:0}
.rich-thumb{width:58px;height:58px;flex-shrink:0;border-radius:4px;overflow:hidden;background:#f5f7fa;border:1px solid #e4e8ee}
.rich-thumb img{width:100%;height:100%;object-fit:cover;display:block}
.rich-block-body{min-width:0;flex:1}
.rich-block-title{font-size:12.5px;font-weight:600;color:#1f2d3d;line-height:1.45;word-break:break-word}
.rich-block-text{margin-top:2px;font-size:12px;color:#5a6a7d;line-height:1.5;white-space:pre-wrap;word-break:break-word}
.rich-block-meta{margin-top:3px;display:flex;gap:8px;flex-wrap:wrap;font-size:11px;color:#94a3b8}
.rich-url{word-break:break-all}
.rich-facts{color:#8492a6}
.rich-empty{margin-top:6px;font-size:11.5px;color:#94a3b8}
.rich-omitted,.rich-warnings{list-style:none;margin:6px 0 0;padding:0;display:flex;flex-direction:column;gap:2px;font-size:11.5px;line-height:1.5}
.rich-omitted{color:#8492a6}
.rich-warnings{color:#9a5b00}
.rich-digest{margin-top:5px;font-size:11px;color:#a3aebd;word-break:break-all}
.evidence-list{list-style:none;margin:6px 0 0;padding:0;display:flex;flex-direction:column;gap:3px}
.evidence-list li{font-size:11.5px;color:#8492a6;line-height:1.5;display:flex;gap:6px}
.evidence-source{flex-shrink:0;padding:0 5px;border-radius:4px;background:#f1f3f6;color:#606266;height:fit-content}
.evidence-quote{word-break:break-word}
.item-notes{margin-top:8px;font-size:11.5px;color:#8492a6}
.item-notes summary{cursor:pointer;padding:2px 0;color:#6b7a8d}
.item-notes ul{margin:4px 0 0;padding-left:18px;line-height:1.65}
.note-scope{font-weight:600;color:#6b7a8d;margin-right:4px}
.apply-results{margin-top:14px;border:1px solid #e4e8ee;border-radius:8px;padding:11px 13px;background:#fafbfc}
.apply-results h3{margin:0 0 8px;font-size:13px;font-weight:700;color:#1f2d3d}
.apply-result{font-size:12.5px;line-height:1.65;padding:5px 0;border-top:1px dashed #e4e8ee}
.apply-result:first-of-type{border-top:0}
.apply-result.ok{color:#16803c}
.apply-result.failed{color:#c73535}
.conflict-hash{display:block;font-size:11.5px;color:#9a5b00;word-break:break-all}
.item-apply-result{margin-top:6px;padding:6px 9px;border-radius:5px;font-size:12px;line-height:1.55}
.item-apply-result.conflict{background:#fdf6ec;border:1px solid #faecd8;color:#9a5b00}
.item-apply-result.failed{background:#fef0f0;border:1px solid #fde2e2;color:#c73535}
.apply-note{margin-top:6px;font-size:11.5px;color:#8492a6;line-height:1.5}
.mini-btn{border:1px solid #dcdfe6;background:#fff;border-radius:4px;padding:3px 8px;font-size:11.5px;color:#5a6a7d;cursor:pointer}
.mini-btn:hover{color:#1a73e8;border-color:#b9d4f5}
.dialog-foot{display:flex;align-items:center;justify-content:flex-end;gap:8px;padding:12px 20px;border-top:1px solid #ebeef5;background:#fafbfc;flex-wrap:wrap}
.foot-hint{font-size:11.5px;color:#94a3b8;margin-right:auto}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;border:1px solid #dcdfe6;background:#fff;border-radius:4px;padding:7px 14px;font-size:13px;color:#5a6a7d;cursor:pointer;white-space:nowrap}
.btn:hover:not(:disabled){color:#1a73e8;border-color:#b9d4f5}
.btn:disabled{opacity:.5;cursor:default}
.btn.primary{background:#1a73e8;border-color:#1a73e8;color:#fff}
.btn.primary:hover:not(:disabled){background:#1558b0;border-color:#1558b0;color:#fff}

.score-plan{display:flex;flex-direction:column;gap:10px}
.plan-loading{padding:26px 10px;text-align:center;color:#8492a6;font-size:13px}
.plan-summary{display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:9px 12px;border:1px solid #e4e8ee;border-radius:6px;background:#fafbfc;font-size:12.5px;color:#5a6a7d}
.plan-gain{color:#16803c;font-variant-numeric:tabular-nums}
.plan-official{margin-left:auto;font-size:11px;color:#94a3b8}
.plan-optional-count{font-size:11px;color:#6b7a8d}
.plan-item-basis{margin:4px 0;display:flex;gap:6px;flex-wrap:wrap}
.basis-tag{font-size:11px;padding:1px 6px;border-radius:8px;background:#f4f4f5;color:#606266}
.basis-tag.official{background:#f0f9eb;color:#16803c}
.plan-optional{margin-top:6px;font-size:11.5px;color:#6b7a8d}
.plan-optional summary{cursor:pointer}
.optional-chips{display:flex;flex-wrap:wrap;gap:4px;margin-top:4px}
.optional-chip{padding:1px 6px;border-radius:4px;background:#f4f8ff;color:#5a6a7d;font-size:11px}
.default-badge{padding:1px 7px;border-radius:8px;font-size:11px;background:#f0f9eb;color:#16803c}
.optional-badge{padding:1px 7px;border-radius:8px;font-size:11px;background:#f4f8ff;color:#365a8f}
.plan-empty{padding:12px;border-radius:6px;background:#fdf6ec;border:1px solid #faecd8;color:#9a5b00;font-size:12.5px;line-height:1.6;display:flex;flex-direction:column;gap:4px}
.plan-notice{padding:9px 12px;border-radius:6px;background:#f4f8ff;border:1px solid #e1ecff;color:#365a8f;font-size:12.5px;line-height:1.6}
.plan-missing{font-size:12px;color:#8492a6}
.plan-item{border:1px solid #e4e8ee;border-radius:8px;padding:11px 12px;background:#fff}
.plan-item[data-skipped="true"]{background:#fafbfc}
.plan-actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:7px}
.action-chip{display:inline-flex;align-items:center;padding:1px 8px;border-radius:9px;font-size:11px;font-weight:600;background:#eef4fe;color:#365a8f;border:1px solid #dbe7f7}
.plan-blocked{margin-top:8px;font-size:11.5px;color:#8492a6}
.plan-blocked summary{cursor:pointer;color:#6b7a8d;padding:2px 0}
.plan-blocked ul{margin:4px 0 0;padding-left:18px;line-height:1.65}
.item-reason.warn{color:#9a5b00}
.status-interrupted{background:#fdf6ec;color:#b36b00}
.status-conflict{background:#fdf6ec;color:#b36b00}
.status-applied{background:#f0f9eb;color:#16803c}
.job-interrupted{color:#b36b00}
.review-overview{margin-bottom:12px;border:1px solid #dbe7f7;border-radius:8px;background:#f7fbff;padding:10px 12px}
.overview-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:12.5px;color:#5a6a7d}
.overview-head strong{font-size:13px;color:#1f2d3d}
.overview-selected{margin-left:auto;color:#1a73e8;font-weight:600;font-variant-numeric:tabular-nums}
.overview-filters{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0 6px}
.overview-filter{border:1px solid #dcdfe6;background:#fff;border-radius:999px;padding:2px 9px;font-size:11.5px;color:#5a6a7d;cursor:pointer}
.overview-filter:hover{color:#1a73e8;border-color:#b9d4f5}
.overview-filter.active{border-color:#1a73e8;color:#1a73e8;font-weight:600}
.overview-list{list-style:none;margin:0;padding:0;max-height:190px;overflow:auto;display:flex;flex-direction:column;gap:4px}
.overview-row{display:flex;align-items:center;gap:8px;width:100%;border:1px solid #e4e8ee;border-radius:6px;background:#fff;padding:5px 8px;cursor:pointer;text-align:left;font-size:12px;color:#1f2d3d}
.overview-row:hover{border-color:#b9d4f5;background:#fbfdff}
.overview-row.focused{border-color:#1a73e8;box-shadow:0 0 0 2px rgba(26,115,232,.12)}
.overview-title{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600}
.overview-counts{font-size:11.5px;color:#5a6a7d;font-variant-numeric:tabular-nums;white-space:nowrap}
.overview-result{font-size:11px;padding:1px 7px;border-radius:8px;white-space:nowrap;max-width:220px;overflow:hidden;text-overflow:ellipsis;background:#f4f4f5;color:#8492a6}
.overview-result.ok{background:#f0f9eb;color:#16803c}
.overview-result.conflict{background:#fdf6ec;color:#b36b00}
.overview-result.failed{background:#fef0f0;color:#c73535}
.overview-hint{margin-top:7px;font-size:11.5px;color:#8492a6;line-height:1.5}
.overview-empty{padding:10px;font-size:12px;color:#8492a6;text-align:center}
.enrich-item.focused{border-color:#1a73e8;box-shadow:0 0 0 2px rgba(26,115,232,.12)}
.apply-summary{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:6px;font-size:12.5px;font-weight:600}
.apply-summary .ok{color:#16803c}
.apply-summary .conflict{color:#b36b00}
.apply-summary .failed{color:#c73535}
.apply-summary .muted{color:#8492a6;font-weight:400}
.apply-note.conflict-note{color:#9a5b00}
.apply-confirm-overlay{position:absolute;inset:0;z-index:5;background:rgba(15,23,42,.32);display:flex;align-items:center;justify-content:center;padding:20px}
.apply-confirm{width:min(460px,100%);background:#fff;border-radius:10px;box-shadow:0 18px 48px rgba(15,23,42,.24);padding:16px 18px}
.apply-confirm h3{margin:0 0 8px;font-size:15px;color:#1f2d3d}
.apply-confirm p{margin:0 0 8px;font-size:12.5px;color:#5a6a7d;line-height:1.6}
.apply-confirm .confirm-warning{padding:8px 10px;border-radius:6px;background:#fdf6ec;border:1px solid #faecd8;color:#9a5b00}
.apply-confirm .confirm-replace{padding:8px 10px;border-radius:6px;background:#fff4e5;border:1px solid #f3c98b;color:#9a5200;font-weight:600}
.apply-confirm .confirm-replace strong{color:#b45300}
.apply-confirm .confirm-muted{color:#8492a6;font-size:12px}
.confirm-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:12px}
</style>
