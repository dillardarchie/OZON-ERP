<script setup lang="ts">
/**
 * 评分优化共用弹窗宿主（入口线重构版）。
 *
 * - 列表/中心/单条重试共用：打开只展示配置，不调用 /score，不自动恢复旧任务。
 * - 范围在打开时冻结为只读快照（ids/items/flags，含 storeId），提交时按逐件 items 下发。
 * - 配置按官方三模块 45/25/30 排列：图片和视频 / 描述和富文本描述 / 其他属性，执行策略单独分组。
 * - 标题改写默认关闭（单条重试同样关闭），主动勾选后确认区明示“将修改 N 件线上标题”。
 * - 任务进度来自任务注册表（按 taskId 键控），收起仅隐藏面板不销毁流程；
 *   finished_pending 显示待平台确认且不计 100%，不清任务；终态展示摘要并通知宿主刷新。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { Loader2, Sparkles, X } from 'lucide-vue-next'
import { http } from '@/shared/api/http'
import { toast } from '@/shared/toast'
import AttributeCompletionDetails, { type AttributeCompletionReport } from './AttributeCompletionDetails.vue'
import AttributeGroupRating, { type AttributeGroupResult, type AttributeWriteResult } from './AttributeGroupRating.vue'
import MediaOptimizationDetails, { type MediaResults, type ScoreGroups } from './MediaOptimizationDetails.vue'
import RichContentDraftDialog from './RichContentDraftDialog.vue'
import { refreshHistoryOzonResult, type HistoryRefreshResult, type PreflightCheck } from '../api/contentOptimizer'
import { useScoreOptimizeFlow } from '../composables/useScoreOptimizeFlow'
import { extractRichDraftRef, isRichDraftPending } from '../utils/richDraft'
import {
  ACTION_FLAG_KEYS,
  buildScopeSnapshot,
  getTask,
  loadTaskRegistry,
} from '../composables/scoreTaskStore'
import type {
  BatchItemAction,
  BatchOptimizeFlags,
  BatchProgressItem,
  OptimizeScopeItem,
} from '../types'
import { formatPoints, num, scoreSyncStateOf } from '../utils/scoreFormat'

const props = withDefaults(defineProps<{
  ids?: number[]
  retry?: boolean
  items?: OptimizeScopeItem[]
  taskId?: string
  source?: string
}>(), {
  ids: () => [],
  items: () => [],
})

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'finished', taskId?: string): void
  (e: 'refreshed', payload: HistoryRefreshResult): void
  (e: 'draft-confirmed', payload: { draftId: number; status: string; taskId: string }): void
}>()

/* ── 冻结范围快照（打开即冻结，后续父组件选择变化不影响本次任务） ── */
const viewTaskMode = computed(() => Boolean(props.taskId))
const frozenSnapshot = (() => {
  if (props.taskId) {
    loadTaskRegistry()
    const existing = getTask(props.taskId)
    const sourceItems: OptimizeScopeItem[] = existing?.items?.length
      ? existing.items
      : props.items.filter((item) => !props.ids.length || props.ids.includes(item.id))
    return buildScopeSnapshot('list', sourceItems, { retry: false })
  }
  const wanted = new Set((props.ids ?? []).map((id) => Number(id)))
  const fromProps = props.items
    .filter((item) => wanted.has(Number(item.id)))
    .map((item) => ({ ...item, id: Number(item.id) }))
  const seen = new Set(fromProps.map((item) => item.id))
  for (const id of props.ids ?? []) {
    const numeric = Number(id)
    if (Number.isInteger(numeric) && numeric > 0 && !seen.has(numeric)) {
      seen.add(numeric)
      fromProps.push({ id: numeric, sku: '', title: '', offerId: '' })
    }
  }
  const source: 'single' | 'retry' | 'list' | 'center' =
    props.retry ? 'retry' : fromProps.length === 1 ? 'single' : (props.source as 'list' | 'center') || 'list'
  return buildScopeSnapshot(source, fromProps as OptimizeScopeItem[], { retry: props.retry === true })
})()
const frozenIds: number[] = [...frozenSnapshot.ids]
const frozenItems: OptimizeScopeItem[] = frozenSnapshot.items.map((item) => ({ ...item }))

/* ── 三模块配置（按官方 45/25/30 排列；保留全部现有选项） ───────── */
const OPT_MODULES = [
  {
    key: '01',
    flag: 'media',
    label: '图片和视频（45 分）',
    options: [
      {
        flag: 'optimizeImages',
        label: '优化图片（4–7 张）',
        tip: '生成成品图并按水印模板合成水印后追加到 8 张，不替换主图与附图。',
        checked: true,
      },
      {
        flag: 'completeImageSet',
        label: '使用 AI 补全套图（1–3 张）',
        tip: '使用「生图」用途的模型和同款原图补图。没有原图或已满 8 张时跳过。',
        checked: false,
      },
      {
        flag: 'generateVideo',
        label: '生成视频',
        tip: '有 1 张原图即可合成 MP4；已有视频保留不改。',
        checked: true,
      },
    ],
  },
  {
    key: '02',
    flag: 'text',
    label: '描述和富文本描述（25 分）',
    options: [
      {
        flag: 'optimizeDescription',
        label: '补全商品描述（俄语）',
        tip: '按内容评级缺口补全描述，保留商品事实。',
        checked: true,
      },
      {
        flag: 'optimizeRichContent',
        label: '生成富内容（图文描述）',
        tip: '无富内容时用同款原图和俄语卖点生成图文；已有内容不覆盖。',
        checked: true,
      },
      {
        flag: 'optimizeTitle',
        label: '改写线上标题（俄语，默认关闭）',
        tip: '主动勾选后才会生成并替换 Ozon 线上标题（≤200 字符），将修改所选商品的线上标题。',
        checked: false,
      },
    ],
  },
  {
    key: '03',
    flag: 'other_attributes',
    label: '其他属性（30 分）',
    options: [
      {
        flag: 'optimizeAttributes',
        label: '智能补全特征属性',
        tip: '结合商品原始资料和 Ozon 官方字典，让 AI 找出有依据的空属性值；提交后回读验证。',
        checked: true,
      },
    ],
  },
] as const

const flags = reactive<Record<string, boolean>>({ skipOptimized: !props.retry })
for (const group of OPT_MODULES) for (const option of group.options) flags[option.flag] = option.checked

/* ── 水印/套图模板：默认 / 关闭 / 指定模板；异步加载不覆盖用户已选 ── */
interface RetouchTemplate { id: number; name: string; isDefault?: boolean }
type TemplateChoice = 'default' | 'off' | number
const templates = ref<RetouchTemplate[]>([])
const templatesError = ref(false)
const templateChoice = ref<TemplateChoice>('default')
const templateTouched = ref(false)
let loadingTemplates = false
let loadedTemplates = false

const templateEnabled = computed(() => flags.optimizeImages === true || flags.completeImageSet === true)
const defaultTemplate = computed<RetouchTemplate | null>(() =>
  templates.value.find((item) => item.isDefault) ?? templates.value[0] ?? null,
)
const effectiveTemplateId = computed<number>(() => {
  if (templateChoice.value === 'off') return 0
  if (typeof templateChoice.value === 'number') return templateChoice.value
  return defaultTemplate.value?.id ?? 0
})
const templateDisplayName = computed<string>(() => {
  if (templateChoice.value === 'off') return '关闭（不叠加水印，仍裁切放大）'
  if (typeof templateChoice.value === 'number') {
    const hit = templates.value.find((item) => item.id === templateChoice.value)
    return hit?.name || `模板 #${templateChoice.value}`
  }
  const preferred = defaultTemplate.value
  return preferred ? `${preferred.name}（默认）` : (loadedTemplates ? '系统默认' : '加载中…')
})

async function loadTemplates(force = false) {
  if (loadingTemplates || (loadedTemplates && !force)) return
  loadingTemplates = true
  templatesError.value = false
  try {
    const { data } = await http.get<{ list: RetouchTemplate[] }>('/api/media/watermark/templates', {
      params: { kind: 'watermark' },
    })
    const list = Array.isArray(data?.list) ? data.list : []
    templates.value = list
    loadedTemplates = true
    // 异步返回时不得覆盖用户已选：仅当用户未动过且保持默认选项时刷新默认模板 id。
    if (!templateTouched.value && templateChoice.value === 'default') {
      const preferred = list.find((item) => item.isDefault) ?? list[0]
      templateChoice.value = 'default'
      if (!preferred) {
        // 无模板时保持默认（后端按系统默认处理）
      }
    }
  } catch {
    templatesError.value = true
  } finally {
    loadingTemplates = false
  }
}
function onTemplateChange() {
  templateTouched.value = true
  clearChecks()
}

/* ── 实际模型/张数展示（只读配置，不调用 /score） ─────────────────── */
interface PurposeInfo { model?: string; resolved_provider?: string; configured?: boolean; enabled?: boolean; has_key?: boolean }
const purposes = ref<Record<string, PurposeInfo> | null>(null)
const purposesError = ref(false)
let loadedPurposes = false
async function loadPurposes() {
  if (loadedPurposes) return
  loadedPurposes = true
  purposesError.value = false
  try {
    const { data } = await http.get<Record<string, PurposeInfo>>('/api/ai/models/purposes')
    purposes.value = data ?? {}
  } catch {
    purposesError.value = true
  }
}
const textModelLabel = computed(() => {
  if (purposesError.value) return '读取失败（待检查）'
  if (!purposes.value) return '加载中…'
  return purposes.value.text?.model || '未配置文本模型'
})
const imageModelLabel = computed(() => {
  if (purposesError.value) return '读取失败（待检查）'
  if (!purposes.value) return '加载中…'
  return purposes.value.image?.model || '未配置生图模型'
})

/* ── 流程与状态 ─────────────────────────────────────────────────── */
const flow = useScoreOptimizeFlow()
const checks = ref<PreflightCheck[]>([])
const startError = ref('')
const refreshing = reactive(new Set<number>())
const showScopeList = ref(false)
const confirmCancel = ref(false)
const confirmCleanup = ref(false)
const draftDialogId = ref<number | null>(null)

function draftIdOf(item: BatchProgressItem): number | null {
  return extractRichDraftRef(item).draftId
}
function isPendingDraft(item: BatchProgressItem): boolean {
  return isRichDraftPending(item)
}
function displayStatusOf(item: BatchProgressItem): string {
  return isPendingDraft(item) ? 'pending_review' : item.status
}
function openDraft(id: number) {
  draftDialogId.value = id
}
function onDraftConfirmed(payload: { draftId: number; status: string; taskId: string }) {
  emit('draft-confirmed', payload)
  void flow.pollOnce()
}

const activeTask = computed(() => flow.task.value)
const effectiveIds = computed<number[]>(() => {
  if (viewTaskMode.value) return activeTask.value?.ids ?? props.ids
  return frozenIds
})
const effectiveItems = computed<OptimizeScopeItem[]>(() => {
  if (viewTaskMode.value) return activeTask.value?.items ?? frozenItems
  return frozenItems
})
const itemCount = computed(() => effectiveIds.value.length)
const storeBreakdown = computed(() => {
  const source = effectiveItems.value
  const counts = new Map<string, { store: string; count: number }>()
  for (const item of source) {
    const key = item.storeId != null && String(item.storeId).trim()
      ? `id:${item.storeId}`
      : item.store && item.store.trim() ? `name:${item.store}` : 'unknown'
    const label = item.store?.trim() || (item.storeId != null && String(item.storeId).trim() ? `店铺 ${item.storeId}` : '未知店铺')
    const found = counts.get(key)
    if (found) found.count += 1
    else counts.set(key, { store: label, count: 1 })
  }
  return [...counts.values()]
})
const storeSummaryText = computed(() =>
  storeBreakdown.value.map((entry) => `${entry.store} ${entry.count} 件`).join('、') || '未知店铺',
)

const hasTaskView = computed(() => {
  if (viewTaskMode.value) return true
  return flow.started.value
})
const progressItems = computed<BatchProgressItem[]>(() => flow.progressList.value.flatMap((group) => group.items ?? []))
const isRunning = computed(() => flow.isRunning.value)
const runningCount = computed(() =>
  flow.progressList.value.reduce((sum, group) => sum + num(group.running), 0),
)
const aggregateTotal = computed(() => flow.aggregateTotal.value || itemCount.value)
const interrupted = computed(() => progressItems.value.filter((item) => item.status === 'interrupted').length)
const pendingPlatform = computed(() => flow.progressList.value.reduce((sum, group) => sum + num(group.pending_submission), 0))
const priorCount = computed(() => {
  const value = flow.progressList.value.reduce((sum, group) => sum + num(group.previouslyOptimized), 0)
  return value || undefined
})
const optimizedCount = computed(() => {
  if (!flow.progressList.value.length) return null
  return progressItems.value.filter((item) => ['done', 'partial', 'pending_submission'].includes(item.status) && !isPendingDraft(item)).length
})
const pendingReviewCount = computed(() => progressItems.value.filter((item) => isPendingDraft(item)).length || 0)
const failedCount = computed(() =>
  progressItems.value.filter((item) => item.status === 'failed' && !isPendingDraft(item)).length,
)
const pendingCount = computed(() => {
  if (!flow.progressList.value.length) return null
  const settled = progressItems.value.filter((item) =>
    ['done', 'partial', 'skipped', 'failed', 'cancelled', 'interrupted', 'pending_submission'].includes(item.status),
  ).length
  return Math.max(aggregateTotal.value - settled, 0)
})
const percent = computed(() => flow.percent.value)
const terminalSummary = computed(() => flow.terminalSummary.value)
const taskFailed = computed(() => {
  const summary = terminalSummary.value
  if (!summary) return false
  return summary.failed > 0 || summary.partial > 0 || summary.interrupted > 0
})
const taskIncomplete = computed(() => activeTask.value?.incomplete === true || activeTask.value?.unknown === true)
const showTerminalBanner = computed(() => !isRunning.value && terminalSummary.value != null)
const progressLabel = computed(() => {
  const status = activeTask.value?.status
  const statuses = flow.progressList.value.map((group) => group.status)
  if (status === 'unknown' && !flow.progressList.value.length) return '提交结果未知 · 待核对'
  if (statuses.some((value) => value.startsWith('finished')) && pendingPlatform.value && pendingReviewCount.value) return '本地处理结束 · 富内容草稿待确认 / 待平台确认'
  if (statuses.some((value) => value.startsWith('finished')) && pendingReviewCount.value) return '本地处理结束 · 富内容草稿待确认'
  if (statuses.some((value) => value.startsWith('finished')) && pendingPlatform.value) return '本地处理结束 · 待平台确认'
  if (statuses.includes('running')) return '处理中'
  if (statuses.includes('pending')) return '等待执行'
  if (statuses.includes('cancelling')) return '正在取消'
  if (statuses.includes('cancelled')) return '已取消'
  if (statuses.includes('interrupted')) return '执行中断'
  if (!isRunning.value && status === 'partial_failed') return '部分任务已创建 · 其余待核对'
  if (!isRunning.value) return '处理结束'
  return '处理中'
})
const stats = computed(() => {
  const groups = flow.progressList.value
  if (!groups.length) return []
  const sum = (key: 'total' | 'done' | 'running' | 'skipped' | 'failed' | 'partial' | 'cancelled') =>
    groups.reduce((acc, group) => acc + num(group[key]), 0)
  return [
    { value: sum('total'), label: '总数', tone: '' },
    { value: sum('done'), label: '成功', tone: 'ok' },
    ...(isRunning.value ? [{ value: sum('running'), label: '进行中', tone: 'running' }] : []),
    { value: sum('partial'), label: '部分完成', tone: 'running' },
    { value: sum('skipped'), label: '跳过', tone: '' },
    { value: failedCount.value, label: '失败', tone: 'err' },
    { value: pendingReviewCount.value, label: '富内容待确认', tone: 'running' },
    { value: pendingPlatform.value, label: '待平台确认', tone: 'running' },
    { value: sum('cancelled'), label: '已取消', tone: '' },
    { value: interrupted.value, label: '已中断', tone: 'err' },
  ].filter((stat, index) => index < (isRunning.value ? 3 : 2) || stat.value > 0)
})
const titleWillChange = computed(() => flags.optimizeTitle === true && itemCount.value > 0)
const anyActionSelected = computed(() =>
  ACTION_FLAG_KEYS.some((key) => flags[key] === true),
)
const attributeOnly = computed(() =>
  flags.optimizeAttributes === true && OPT_MODULES.every((group) =>
    group.options.every((option) => option.flag === 'optimizeAttributes' || !flags[option.flag])),
)

function attributeNote(item: BatchProgressItem): string | null {
  const group = item.attributeGroup as AttributeGroupResult | undefined
  if (!group) return null
  const before = group.before
  const after = group.after ?? group.before
  if (!before || !after) return null
  const from = Number(before.rating ?? 0)
  const to = Number(after.rating ?? from)
  if (to >= 100 || to > from) return null
  const need = Number(after.improveAtLeast ?? before.improveAtLeast ?? 0)
  const written = Number((item.attributes as AttributeWriteResult | undefined)?.verifiedCount ?? 0)
  if (!need && !written) return null
  return `属性组本次未加分：写入 ${written} 项，Ozon 要求至少补 ${need} 项才进入下一档（当前 ${from} 分）`
}

function clearChecks() {
  checks.value = []
  startError.value = ''
}

function onOptionChange(flag: string) {
  clearChecks()
  if ((flag === 'optimizeImages' || flag === 'completeImageSet') && templateEnabled.value) void loadTemplates()
}

function selectOnlyAttributes() {
  for (const group of OPT_MODULES) {
    for (const option of group.options) flags[option.flag] = option.flag === 'optimizeAttributes'
  }
  clearChecks()
}

function handleTaskFinished(task: { taskId: string }) {
  emit('finished', task.taskId)
}

async function refreshItem(item: BatchProgressItem) {
  const id = item.historyId
  if (id == null || refreshing.has(id)) return
  refreshing.add(id)
  try {
    const result = await refreshHistoryOzonResult(id)
    emit('refreshed', result)
    await flow.pollOnce()
  } catch (error) {
    toast('刷新失败：' + ((error as Error)?.message || String(error)), 'error')
  } finally {
    refreshing.delete(id)
  }
}

function itemSyncState(it: BatchProgressItem) {
  return scoreSyncStateOf({
    scoreSynced: it.scoreSynced,
    scoreSyncState: it.scoreSyncState,
    scoreExpected: it.scoreExpected,
    scoreActual: it.scoreActual,
  })
}

function officialAfterScore(it: BatchProgressItem): number | null {
  if (it.scoreSyncState === 'unchanged') return null
  const value = it.ratingAfter ?? it.platformRating?.value ?? it.scoreActual
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function buildRequestBody(): { ids: number[]; flags: BatchOptimizeFlags; items: BatchItemAction[] } {
  const sharedFlags: BatchOptimizeFlags = { skipOptimized: flags.skipOptimized === true }
  const actionFlags: BatchOptimizeFlags = {}
  for (const key of ACTION_FLAG_KEYS) {
    if (flags[key] === true) (actionFlags as Record<string, unknown>)[key] = true
  }
  // optimizeImages 或 completeImageSet 任一勾选时保留模板选择（套图单选也保留 retouchTemplateId）。
  if (templateEnabled.value) {
    const templateId = effectiveTemplateId.value
    sharedFlags.retouchTemplateId = templateId
    actionFlags.retouchTemplateId = templateId
  }
  const ids = [...frozenIds]
  const items: BatchItemAction[] = ids.map((id) => ({ id, flags: { ...actionFlags } }))
  // 组级 flags 仅共享执行策略（skipOptimized/模板），动作 flags 绝不放组级并集。
  return { ids, flags: sharedFlags, items }
}

async function start() {
  if (flow.starting.value) return
  if (!frozenIds.length) {
    toast('请先勾选商品', 'info')
    return
  }
  if (!anyActionSelected.value) {
    toast('至少勾选一项优化内容', 'info')
    return
  }
  clearChecks()
  confirmCancel.value = false
  const payload = buildRequestBody()
  try {
    const result = await flow.start(payload, {
      source: props.source || (props.retry ? 'retry' : frozenSnapshot.source),
      retry: props.retry === true,
      scopeItems: frozenItems,
      warnIfActive: true,
      onFinish: handleTaskFinished,
    })
    if (result?.partialError) startError.value = result.partialError
  } catch (error) {
    const err = error as Error & {
      checks?: PreflightCheck[]
      missingIds?: number[]
      extraIds?: number[]
      duplicates?: Array<{ id: number; sku?: string; offerId?: string; reason?: string; groupId?: string }>
    }
    if (err.checks) checks.value = err.checks
    if (err.duplicates?.length) {
      const detail = err.duplicates
        .map((row) => row.offerId || row.sku || `#${row.id}`)
        .join(', ')
      checks.value = [
        ...checks.value,
        {
          key: 'duplicate_active',
          label: `${err.duplicates.length} 件正在其他任务中处理`,
          ok: false,
          required: true,
          message: `请等待其他任务完成后再提交：${detail}`,
        },
      ]
    }
    if (err.missingIds?.length || err.extraIds?.length) {
      checks.value = [
        ...checks.value,
        ...(err.missingIds?.length
          ? [{
            key: 'snapshot_missing',
            label: `缺失 ${err.missingIds.length} 件`,
            ok: false,
            required: true,
            message: `预检未解析：ID ${err.missingIds.join(', ')}`,
          }]
          : []),
        ...(err.extraIds?.length
          ? [{
            key: 'snapshot_extra',
            label: `多出 ${err.extraIds.length} 件`,
            ok: false,
            required: true,
            message: `不在本次冻结范围：ID ${err.extraIds.join(', ')}`,
          }]
          : []),
      ]
    }
    startError.value = err.checks?.length
      ? (err.missingIds?.length || err.extraIds?.length
        ? err.message
        : '这次没有启动任务。请处理下方标红项目，或取消勾选缺少条件的优化项。')
      : '启动失败：' + (err.message || '未知错误')
  }
}

async function doCancel() {
  if (flow.cancelling.value) return
  confirmCancel.value = false
  await flow.cancel()
}

function closePanel() {
  // 收起仅隐藏由宿主控制，不销毁任务/控制器、不清任务。
  emit('close')
}

function cleanupTask() {
  if (!confirmCleanup.value) {
    confirmCleanup.value = true
    return
  }
  flow.deleteTask(activeTask.value?.taskId)
  confirmCleanup.value = false
  emit('close')
}

function startNewFromSameScope() {
  // 仅分离当前视图，任务记录保留在注册表；回到配置页可再次提交。
  flow.reset()
  checks.value = []
  startError.value = ''
  confirmCleanup.value = false
}

const STATUS_META: Record<string, { label: string; cls: string }> = {
  pending: { label: '等待中', cls: 'muted' },
  running: { label: '进行中', cls: 'running' },
  done: { label: '已成功', cls: 'ok' },
  partial: { label: '部分完成', cls: 'warn' },
  skipped: { label: '已跳过', cls: 'muted' },
  failed: { label: '失败', cls: 'err' },
  cancelled: { label: '已取消', cls: 'muted' },
  interrupted: { label: '已中断', cls: 'err' },
  pending_submission: { label: '待平台确认', cls: 'warn' },
  pending_review: { label: '富内容草稿待确认', cls: 'warn' },
}

const dialogTitle = computed(() => {
  if (viewTaskMode.value) return '评分优化任务进度'
  if (props.retry) return '重新优化本商品'
  if (frozenSnapshot.source === 'single' || effectiveIds.value.length === 1) {
    return effectiveIds.value.length > 1 ? '评分优化（本页多件）' : '优化本商品'
  }
  return '评分优化（本页多件）'
})
const dialogSubtitle = computed(() => {
  if (viewTaskMode.value) return '查看已提交任务的进度与结果；收起不丢任务'
  if (props.retry) return `仅重新优化 ${effectiveItems.value[0]?.offerId || effectiveItems.value[0]?.sku || ''}；不改变列表原有勾选`
  if (effectiveIds.value.length > 1) {
    return `本页 ${effectiveIds.value.length} 件 · 店铺：${storeSummaryText.value} · AI 补全文案、属性与媒体内容`
  }
  return '仅优化本商品；不改变列表原有勾选'
})

const terminalTitle = computed(() => {
  const current = activeTask.value
  const summary = terminalSummary.value
  if (!current || !summary) return '处理结束'
  if (current.status === 'pending_confirmation') {
    if (pendingReviewCount.value && pendingPlatform.value) return '本地处理结束 · 富内容草稿待确认 / 待平台确认'
    if (pendingReviewCount.value) return '本地处理结束 · 富内容草稿待确认'
    return '本地处理结束 · 待平台确认'
  }
  if (current.unknown) return '提交结果未知 · 需核对'
  if (current.status === 'cancelled') return '任务已取消'
  if (current.incomplete) return '任务部分完成 · 其余需核对'
  if (taskFailed.value) return '处理结束（存在失败/部分完成）'
  return '处理结束'
})
const terminalBannerClass = computed(() => {
  const current = activeTask.value
  if (!current) return 'done-banner'
  if (current.status === 'pending_confirmation' || current.unknown || current.incomplete) return 'done-banner warn-banner'
  if (current.status === 'cancelled') return 'done-banner info-banner'
  if (taskFailed.value) return 'done-banner err-banner'
  return 'done-banner'
})
const terminalBannerMessage = computed(() => {
  const current = activeTask.value
  const summary = terminalSummary.value
  if (!current) return ''
  if (current.error) return current.error
  if (!summary) return ''
  if (current.status === 'pending_confirmation' || summary.pendingReview > 0 || summary.pendingSubmission > 0) {
    const parts: string[] = []
    if (summary.pendingReview > 0) parts.push(`${summary.pendingReview} 件富内容草稿待确认`)
    if (summary.pendingSubmission > 0) parts.push(`${summary.pendingSubmission} 件待平台确认`)
    return `本地处理已结束，${parts.join('，')}，尚未计为成功且未计 100% 完成；富内容草稿请在任务行打开预览并确认，平台回读可在优化历史刷新。`
  }
  return `写入成功 ${summary.done}，部分完成 ${summary.partial}，跳过 ${summary.skipped}，失败 ${summary.failed}`
    + (summary.cancelled ? `，取消 ${summary.cancelled}` : '')
    + (summary.interrupted ? `，中断 ${summary.interrupted}` : '')
})
onMounted(async () => {
  loadTaskRegistry()
  if (viewTaskMode.value && props.taskId) {
    await flow.attach(props.taskId, { onFinish: handleTaskFinished })
    return
  }
  if (templateEnabled.value) void loadTemplates()
  void loadPurposes()
  // 打开配置不调用 /score，也不自动恢复旧任务（查看进度走显式任务入口）。
})
</script>

<template>
  <div class="batch-optimize-root">
  <div class="opt-mask" @click.self="!flow.starting.value && !isRunning && closePanel()">
    <section class="opt-dialog" :class="{ 'has-progress': hasTaskView }" role="dialog" aria-modal="true" :aria-label="dialogTitle">
      <header class="opt-head">
        <div class="head-icon" aria-hidden="true"><Sparkles :size="17" /></div>
        <div class="head-copy">
          <h2>{{ dialogTitle }}</h2>
          <p>{{ dialogSubtitle }}</p>
        </div>
        <span class="quota">{{ hasTaskView ? `本页 ${itemCount} 件 · 任务进度` : `本页 ${itemCount} 件` }}</span>
        <button v-if="!hasTaskView" class="x" :disabled="flow.starting.value" aria-label="关闭优化窗口" @click="closePanel"><X :size="16" /></button>
      </header>
      <div class="body" :class="{ 'progress-body': hasTaskView }">
        <template v-if="!hasTaskView">
          <div class="attribute-mode">
            <button type="button" class="btn" :class="{ chosen: attributeOnly }" :aria-pressed="attributeOnly" :disabled="flow.starting.value" @click="selectOnlyAttributes">仅优化属性</button>
            <span>只补空属性，不改文案、图片、视频和富内容；与工具栏「资料自动填写」是两条不同路径。</span>
          </div>
          <div class="selection-bar">
            <span>
              <b>本页 {{ itemCount }} 件</b>
              <span v-if="priorCount != null && priorCount > 0">，其中 {{ priorCount }} 个已有优化记录</span>；无评分缺口的商品将自动跳过。
            </span>
            <span class="store-line">店铺：{{ storeSummaryText }}</span>
            <button type="button" class="scope-toggle" @click="showScopeList = !showScopeList">{{ showScopeList ? '收起清单' : '展开范围清单' }}</button>
            <span class="selection-note">范围在打开时冻结；提交后逐行回读，无积分体系，耗时受 AI 与 Ozon 接口影响。</span>
          </div>
          <ul v-if="showScopeList" class="scope-list">
            <li v-for="item in effectiveItems" :key="item.id">
              <span class="scope-store">{{ item.store || (item.storeId != null ? `店铺 ${item.storeId}` : '未知店铺') }}</span>
              <span class="scope-offer">{{ item.offerId || item.sku || `#${item.id}` }}</span>
              <span class="scope-title" :title="item.title">{{ item.title || '—' }}</span>
            </li>
          </ul>

          <div v-for="group in OPT_MODULES" :key="group.key" class="opt-group" :data-module="group.flag">
            <div class="group-label">{{ group.key }} {{ group.label }}</div>
            <div class="opt-grid">
              <label v-for="option in group.options" :key="option.flag" class="opt-row" :title="option.tip">
                <input v-model="flags[option.flag]" :disabled="flow.starting.value" type="checkbox" @change="onOptionChange(option.flag)" />
                <span>{{ option.label }}<small>{{ option.tip }}</small></span>
              </label>
            </div>
            <div v-if="group.key === '01'" class="media-config">
              <div class="media-config-row" :class="{ muted: !templateEnabled }">
                <label for="batch-retouch-template">水印/套图模板</label>
                <select
                  id="batch-retouch-template"
                  v-model="templateChoice"
                  :disabled="flow.starting.value || !templateEnabled"
                  @change="onTemplateChange"
                >
                  <option value="default">默认模板（优先使用系统默认）</option>
                  <option value="off">关闭（不叠加水印，仍裁切放大）</option>
                  <option v-for="item in templates" :key="item.id" :value="item.id">{{ item.name }}</option>
                </select>
                <button v-if="templatesError" type="button" class="retry" @click="loadTemplates(true)">重读模板</button>
                <a class="manage" href="/watermark-templates" target="_blank" rel="noopener">管理模板</a>
              </div>
              <p class="media-facts">
                <span>实际模板：{{ templateDisplayName }}</span>
                <span>目标张数：补至 8 张（4–7 张常规改图 / 1–3 张 AI 套图）</span>
                <span>文案模型：{{ textModelLabel }}</span>
                <span>套图模型：{{ imageModelLabel }}</span>
              </p>
              <p class="watermark-tip">勾选「优化图片」或「AI 补全套图」任一都会带上下方所选模板；选「关闭」只是不叠加模板，仍做裁切放大。</p>
            </div>
          </div>

          <div class="opt-group">
            <div class="group-label">04 执行策略</div>
            <label class="opt-row">
              <input v-model="flags.skipOptimized" :disabled="flow.starting.value" type="checkbox" @change="clearChecks" />
              <span>跳过已有成功优化记录的商品（仍检查空属性）</span>
            </label>
          </div>

          <div class="confirm-box">
            <div v-if="titleWillChange" class="title-warning" role="alert">
              将修改 {{ itemCount }} 件线上标题（Ozon 线上标题会被替换）
            </div>
            <div v-else class="title-safe">不改写线上标题（仅主动勾选「改写线上标题」后才会修改）</div>
            <p class="confirm-scope">
              确认范围：<b>本页 {{ itemCount }} 件</b> · 店铺：{{ storeSummaryText }}。按勾选项和实际缺口逐件执行，属性/图片/视频/富内容分别回写。
            </p>
          </div>
          <p class="hint">预览配置不会计算评分；提交后由后端逐件校验动作，未勾选的线上字段不会被改写。</p>
          <p v-if="startError" class="hint error" role="alert">{{ startError }}</p>
          <div v-if="checks.length" class="checks">
            <div v-for="check in checks" :key="check.key" :class="{ error: !check.ok && check.required !== false, advisory: !check.ok && check.required === false }">
              <b>{{ check.ok ? '✓' : check.required !== false ? '缺少依赖 ·' : '提示 ·' }} {{ check.label }}</b>
              <span>{{ check.message || check.detail || '' }}</span>
            </div>
          </div>
        </template>

        <template v-else>
          <div v-if="showTerminalBanner" :class="terminalBannerClass" role="status">
            <span class="done-icon" aria-hidden="true">{{ taskFailed || taskIncomplete ? '!' : '✓' }}</span>
            <div>
              <b>{{ terminalTitle }}</b>
              <p>{{ terminalBannerMessage }}</p>
            </div>
          </div>
          <div v-if="activeTask?.error" class="hint error task-error" role="alert">{{ activeTask.error }}</div>
          <div class="selection-summary">
            <div><b>{{ aggregateTotal }}</b><span>本页已选商品</span></div>
            <div :title="`本批已完成的商品数（启动前已有优化记录 ${priorCount ?? '—'} 个）`"><b>{{ optimizedCount ?? '—' }}</b><span>已优化</span></div>
            <div title="仍在排队或执行中的商品，全部结束后归零"><b>{{ pendingCount ?? '—' }}</b><span>待优化</span></div>
          </div>
          <div class="progress-card">
            <div class="progress-line"><span>批量处理进度</span><span>{{ progressLabel }}<template v-if="isRunning && runningCount > 0"> · 并行处理中 {{ runningCount }} 件</template></span></div>
            <div class="progress-bar" role="progressbar" aria-label="批量处理进度" :aria-valuenow="percent" aria-valuemin="0" aria-valuemax="100">
              <span :style="{ width: `${percent}%` }"></span>
            </div>
            <div class="pct">{{ percent }}%<span v-if="pendingReviewCount || pendingPlatform" class="pending-note"> · <template v-if="pendingReviewCount">富内容草稿待确认 {{ pendingReviewCount }} 件</template><template v-if="pendingReviewCount && pendingPlatform">、</template><template v-if="pendingPlatform">待平台确认 {{ pendingPlatform }} 件</template>，不计入 100%</span></div>
          </div>
          <div class="stats">
            <div v-for="stat in stats" :key="stat.label" class="stat" :class="stat.tone"><b>{{ stat.value }}</b><span>{{ stat.label }}</span></div>
          </div>
          <p v-if="flow.pollError.value" class="hint error" role="alert">
            {{ flow.pollError.value }}<button class="retry" type="button" @click="flow.pollOnce()">立即重试</button>
          </p>
          <div class="item-list">
            <table class="result-table" aria-label="商品优化进度">
              <colgroup><col class="offer-col" /><col class="title-col" /><col class="score-col" /><col class="status-col" /><col /></colgroup>
              <thead><tr><th scope="col">货号</th><th scope="col">商品</th><th scope="col" class="score">Ozon 总分</th><th scope="col" class="row-status">状态</th><th scope="col">说明</th></tr></thead>
              <tbody>
                <template v-for="it in progressItems" :key="it.id">
                  <tr :data-stage="it.stage">
                    <td class="sku" :title="it.sku ? `SKU: ${it.sku}` : ''">{{ it.offerId || '—' }}</td>
                    <td><span class="ititle" :title="it.title">{{ it.title || '—' }}</span></td>
                    <td class="score">
                      {{ it.ratingBefore ?? it.scoreBefore ?? '—' }}
                      <template v-if="itemSyncState(it) === 'unchanged'">
                        <em class="sync-note unchanged" title="已确认 Ozon 官方评分未变化">官方未变化</em>
                      </template>
                      <template v-else-if="officialAfterScore(it) != null"> → {{ formatPoints(officialAfterScore(it)) }}</template>
                      <template v-else-if="it.scoreExpected != null && !it.scoreSynced">
                        → <em class="expect" title="约 5 分钟后同步官方内容评级">预计 {{ formatPoints(it.scoreExpected) }}</em>
                        <em v-if="itemSyncState(it) === 'failed'" class="sync-note failed" :title="it.scoreSyncError || '官方评分同步失败，可点击下方刷新重试'">同步失败</em>
                      </template>
                    </td>
                    <td class="row-status"><span class="badge" :class="STATUS_META[displayStatusOf(it)]?.cls"><Loader2 v-if="it.status === 'running'" :size="11" class="spin" />{{ displayStatusOf(it) === 'pending_review' ? '富内容草稿待确认' : (displayStatusOf(it) === 'done' && (it.attributes as AttributeWriteResult | undefined)?.verifiedCount ? '写入已确认' : STATUS_META[displayStatusOf(it)]?.label || displayStatusOf(it)) }}</span></td>
                    <td class="inote">
                      <div>{{ it.note || '等待执行…' }}</div>
                      <div v-if="it.warning && it.warning !== it.note" class="item-warning">{{ it.warning }}</div>
                      <div v-if="(it.attributes as AttributeWriteResult | undefined)?.verifiedCount != null" class="task-id">属性补 {{ (it.attributes as AttributeWriteResult).verifiedCount }} 项（Ozon 回读确认）</div>
                      <AttributeGroupRating v-if="it.attributeGroup" :result="it.attributeGroup as AttributeGroupResult" />
                      <button
                        v-if="draftIdOf(it) != null"
                        type="button"
                        class="retry row-draft-open"
                        data-action="open-draft"
                        @click="openDraft(draftIdOf(it) as number)"
                      >{{ isPendingDraft(it) ? '查看并确认富内容草稿' : '查看富内容草稿' }}</button>
                      <div v-else-if="isPendingDraft(it)" class="item-warning">富内容草稿待确认，但后端暂未返回 draftId；请刷新任务进度或到优化历史查看。</div>
                      <MediaOptimizationDetails
                        :media="it.media as MediaResults | null"
                        :scores="it.scoreGroups as ScoreGroups | null"
                        :show-draft-action="false"
                        @open-draft="openDraft"
                      />
                      <div v-if="it.platformRating?.status === 'unchanged'" class="task-id">Ozon 总分当前未变</div>
                      <div v-if="(it.attributes as AttributeWriteResult | undefined)?.message" class="task-id">{{ (it.attributes as AttributeWriteResult).message }}</div>
                      <div v-if="attributeNote(it)" class="item-warning">{{ attributeNote(it) }}</div>
                      <div v-if="it.taskId" class="task-id">Ozon 任务号：{{ it.taskId }}</div>
                      <button v-if="it.canRefresh && it.historyId != null" type="button" class="retry row-refresh" :disabled="refreshing.has(it.historyId)" @click="refreshItem(it)">
                        {{ refreshing.has(it.historyId) ? '刷新中…' : '刷新 Ozon 结果' }}
                      </button>
                    </td>
                  </tr>
                  <tr v-if="it.attributeCompletion" class="details-row">
                    <td colspan="5">
                      <AttributeCompletionDetails :report="it.attributeCompletion as AttributeCompletionReport" :history-id="it.historyId"
                        :verified-ids="(it.attributes as AttributeWriteResult | undefined)?.verifiedIds" :preserved-ids="(it.attributes as AttributeWriteResult | undefined)?.preservedIds" />
                    </td>
                  </tr>
                </template>
                <tr v-if="!progressItems.length">
                  <td colspan="5" class="empty">
                    {{ activeTask?.status === 'unknown' && !activeTask?.groups.length ? '提交结果未知，未收到后端回执；请到优化历史核对，勿重复提交。' : '正在读取批次商品…' }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-if="!isRunning && pendingPlatform" class="hint advisory">待确认项尚未计为成功（任务保留，不计 100%），可在该行或在优化历史刷新 Ozon 结果。</p>
          <p v-if="!isRunning && pendingReviewCount" class="hint advisory">富内容草稿待确认 {{ pendingReviewCount }} 件：请点击行内「查看并确认富内容草稿」核对后单次提交，未确认不会写入线上 11254，也不计入 100% 完成。</p>
          <p v-if="activeTask?.groups.length" class="hint">已创建 {{ activeTask.groups.length }} 组 · 任务编号 {{ activeTask.taskId }}（保留在任务注册表，收起后可再次查看）</p>
        </template>
      </div>
      <footer class="foot">
        <template v-if="!hasTaskView">
          <button class="btn" :disabled="flow.starting.value" @click="closePanel">取消</button>
          <button class="btn primary" :disabled="flow.starting.value" @click="start">
            <Loader2 v-if="flow.starting.value" :size="13" class="spin" />
            {{ flow.starting.value ? '检查并提交中…' : `确认并提交 Ozon（${itemCount}）` }}
          </button>
        </template>
        <template v-else-if="isRunning">
          <div class="secondary-actions">
            <button class="subtle" type="button" @click="closePanel">收起窗口</button>
            <template v-if="!confirmCancel">
              <button class="subtle" type="button" :disabled="flow.cancelling.value" @click="confirmCancel = true">
                {{ flow.cancelling.value ? '正在取消…' : '取消任务' }}
              </button>
            </template>
            <template v-else>
              <span class="cancel-ask">当前商品完成后停止？</span>
              <button class="subtle danger" type="button" :disabled="flow.cancelling.value" @click="doCancel">确认取消</button>
              <button class="subtle" type="button" @click="confirmCancel = false">不取消</button>
            </template>
          </div>
          <span class="foot-note">后台执行，收起后可继续查看</span>
          <button class="btn primary running-btn" disabled><Loader2 :size="13" class="spin" /> 优化进行中…</button>
        </template>
        <template v-else>
          <div class="secondary-actions">
            <button class="subtle" type="button" @click="closePanel">收起窗口</button>
            <template v-if="!confirmCleanup">
              <button class="subtle" type="button" data-action="cleanup-task" @click="cleanupTask">清理记录</button>
            </template>
            <template v-else>
              <span class="cancel-ask">清理后无法再次查看?</span>
              <button class="subtle danger" type="button" data-action="confirm-cleanup" @click="cleanupTask">确认清理</button>
              <button class="subtle" type="button" @click="confirmCleanup = false">保留</button>
            </template>
            <button v-if="!viewTaskMode" class="subtle" type="button" title="回到配置页再次提交新任务（旧任务记录保留）" @click="startNewFromSameScope">再优化一次</button>
          </div>
          <span class="foot-note" :title="activeTask?.groups.map((group) => group.groupId).join(', ')">
            {{ pendingPlatform ? '本地处理结束，部分结果待 Ozon 确认' : (activeTask?.error ? '存在待核对项，请查看说明' : '结果保留，可再次查看') }}
          </span>
          <button class="btn primary" type="button" data-action="view-result" @click="handleTaskFinished(activeTask || { taskId: '' })">查看结果</button>
        </template>
      </footer>
    </section>
  </div>
  <RichContentDraftDialog
    v-if="draftDialogId != null"
    :draft-id="draftDialogId"
    @close="draftDialogId = null"
    @confirmed="onDraftConfirmed"
  />
  </div>
</template>

<style scoped>
.attribute-mode{display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;border:1px solid #dce6f4;border-radius:8px;background:#f7faff;padding:8px 10px;margin-bottom:13px;color:#536785;font-size:12px}
.attribute-mode .chosen{border-color:#2464ff;color:#184ace;background:#eaf0ff}
.selection-bar{display:flex;flex-wrap:wrap;align-items:center;gap:4px 10px;border:1px solid #e1e9f3;border-radius:8px;background:#f8fafc;padding:8px 10px;margin-bottom:13px;color:#344766;font-size:12px}
.selection-note{color:#7385a0}
.scope-toggle{color:#2464ff;border:0;background:transparent;padding:0;cursor:pointer;font-size:12px}
.scope-list{list-style:none;margin:-6px 0 12px;padding:8px 10px;border:1px solid #e1e9f3;border-radius:8px;max-height:140px;overflow:auto;background:#fff;font-size:12px}
.scope-list li{display:flex;gap:8px;padding:2px 0;color:#344766}
.scope-store{flex:none;color:#5a6f92;min-width:72px}
.scope-offer{flex:none;color:#2464ff;min-width:90px}
.scope-title{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.media-config{margin:4px 0 6px 22px;color:#43516a;font-size:12px}
.media-config.muted .media-config-row{opacity:.55}
.media-config-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.media-config-row select{padding:5px 7px;border:1px solid #ced7e3;border-radius:6px;background:white}
.media-config-row .manage{color:#2464ff;font-size:12px;text-decoration:none}
.media-facts{display:flex;flex-wrap:wrap;gap:4px 12px;margin:6px 0 2px;color:#536785}
.media-facts span{background:#f4f7fb;border:1px solid #e1e9f3;border-radius:5px;padding:2px 6px}
.watermark-tip{flex-basis:100%;margin:4px 0 0;color:#7385a0;font-size:11px;line-height:1.5}
.confirm-box{border:1px solid #dbe5f5;border-radius:8px;background:#f7faff;padding:9px 11px;margin:4px 0 8px;font-size:12px;color:#344766}
.title-warning{color:#b3261e;font-weight:750;margin-bottom:4px}
.title-safe{color:#2c6e49;margin-bottom:4px}
.confirm-scope{margin:0;color:#536785;line-height:1.6}
.pending-note{color:#8a5308}
.task-error{margin-bottom:8px}
.cancel-ask{font-size:11px;color:#a56810}
.row-refresh{margin-top:6px}
.row-draft-open{margin-top:6px;border:1px solid #b9d0ff;border-radius:6px;background:#f2f7ff;color:#1c56d6;padding:2px 8px;font-size:11px;font-weight:650;cursor:pointer}
.details-row td{background:#fbfdff}
.opt-mask{position:fixed;inset:0;background:#0f172a66;display:flex;align-items:center;justify-content:center;z-index:200;padding:12px}
.opt-dialog{width:min(756px,100%);max-height:calc(100dvh - 24px);overflow:hidden;background:#fff;border-radius:11px;display:flex;flex-direction:column;color:#10192b;font-size:13px;box-shadow:0 12px 36px #13223a1c}
.opt-head{display:flex;align-items:flex-start;gap:12px;padding:18px 22px 16px;border-bottom:1px solid #e7edf6;flex-shrink:0;min-height:70px}
.head-icon{color:#2464ff;background:#e3edff;border-radius:9px;display:grid;place-items:center;width:36px;height:36px;flex:none}
.head-copy{flex:1;min-width:0}.head-copy h2{font-size:15px;font-weight:750;margin:0 0 2px;line-height:19px}.head-copy p{font-size:11px;color:#8b9bb3;margin:0;line-height:14px}
.quota{border:1px solid #e2e9f3;border-radius:7px;background:#f6f8fc;padding:5px 10px;margin-top:1px;white-space:nowrap;color:#536785;font-size:11px}
.x{border:0;background:none;color:#899ab2;cursor:pointer;padding:5px;display:grid;place-items:center}
.body{padding:16px 22px;overflow:auto;min-height:0}.progress-body{background:#f5f8fa;padding:17px 22px 8px}
.opt-group{margin-bottom:14px}.group-label{font-weight:650;color:#273650;margin-bottom:6px}.opt-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 20px}.opt-grid .opt-row{min-width:0}.opt-row{display:flex;align-items:center;gap:8px;padding:6px 0;cursor:pointer;font-size:14px}.opt-row input{accent-color:#2464ff}.opt-row small{display:block;color:#7385a0;font-size:12px;margin-top:2px}
.selection-summary{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));border:1px solid #e1e9f3;background:#fff;border-radius:9px;overflow:hidden;text-align:center;height:61px;margin-bottom:14px}
.done-banner{display:flex;align-items:flex-start;gap:10px;padding:10px 13px;margin-bottom:12px;border:1px solid #b7e2c6;border-radius:9px;background:#eef9f1;color:#1f6b3d}
.done-banner.warn-banner{border-color:#edd29e;background:#fff8e6;color:#8a5308}
.done-banner.err-banner{border-color:#efc0c0;background:#fff1f1;color:#a82b2b}
.done-banner.info-banner{border-color:#d5deea;background:#f5f7fa;color:#536785}
.done-banner .done-icon{display:inline-flex;align-items:center;justify-content:center;width:18px;height:18px;margin-top:1px;border-radius:50%;background:currentColor;color:#fff;font-size:12px;line-height:1;flex:none}
.done-banner b{display:block;font-size:13px;line-height:18px}
.done-banner p{margin:2px 0 0;font-size:12px;line-height:17px;color:inherit;opacity:.85}
.result-table .score .expect{font-style:normal;color:#8a5308;font-weight:700}
.result-table .score .sync-note{display:block;font-style:normal;font-size:11px;font-weight:600;color:#257b46}
.result-table .score .sync-note.failed{color:#a82b2b}
.selection-summary>div{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px}.selection-summary>div+div{border-left:1px solid #e1e9f3}.selection-summary b{font-size:21px;line-height:24px}.selection-summary>div:nth-child(2) b{color:#637993}.selection-summary>div:last-child b{color:#245fff}.selection-summary span,.stat span{font-size:11px;color:#8599b7;line-height:16px}
.progress-card{padding:12px 14px 10px;border:1px solid #e1e9f3;background:#fff;border-radius:9px;margin-bottom:14px;min-height:74px}.progress-line{display:flex;justify-content:space-between;color:#344766;font-size:12px;margin-bottom:7px}.progress-line span:last-child{color:#7286a7}.progress-bar{height:5px;background:#e6edf6;border-radius:8px;overflow:hidden}.progress-bar span{display:block;background:#235fff;height:100%;border-radius:8px;transition:width .22s ease}.pct{color:#2464ff;text-align:right;font-size:11px;margin-top:4px;line-height:15px}
.stats{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:11px}.stat{min-width:64px;padding:6px 9px;min-height:57px;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;border:1px solid #e1e9f3;border-radius:9px;background:#fff}.stat b{font-size:17px;line-height:21px}.ok{color:#008d63}.running,.warn{color:#c27100}.err{color:#be3434}.muted{color:#6f819a}
.item-list{max-height:310px;overflow:auto;border:1px solid #e1e9f3;border-radius:8px;background:#fff}.result-table{width:100%;min-width:535px;table-layout:fixed;border-collapse:collapse;font-size:12px;text-align:left}.offer-col{width:23%}.title-col{width:23%}.score-col{width:17%}.status-col{width:10%}.result-table th,.result-table td{padding:7px 8px;border-bottom:1px solid #e5edf7;vertical-align:top}.result-table th{position:sticky;top:0;background:#edf3f9;font-size:13px;white-space:nowrap}.result-table tr:last-child td{border-bottom:0}.result-table .score,.result-table .row-status{text-align:center}.result-table .score{font-weight:700}.sku,.ititle{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.sku{display:table-cell}.badge{display:inline-flex;align-items:center;gap:3px;border-radius:999px;padding:1px 6px;background:#f3f6fa;font-size:11px;white-space:nowrap}.badge.ok{background:#e7f9f1}.badge.running,.badge.warn{background:#fff5df}.badge.err{background:#fff0ee}.inote{line-height:17px;white-space:pre-wrap;overflow-wrap:anywhere;color:#263951}.task-id{font-size:11px;color:#8293a9;margin-top:3px}.empty{text-align:center;color:#8293a9}
.foot{flex-shrink:0;min-height:60px;padding:12px 22px 14px;border-top:1px solid #e7edf6;display:flex;align-items:center;justify-content:flex-end;gap:12px}.foot-note{font-size:11px;color:#8195b4}.secondary-actions{margin-right:auto;display:flex;gap:10px;align-items:center}.btn,.subtle,.retry{font-family:inherit;cursor:pointer}.subtle,.retry{padding:4px 0;border:0;background:transparent;color:#627ba0;font-size:11px}.subtle.danger{color:#c42b2b}.subtle:disabled{cursor:default;opacity:.65}.retry{margin-left:8px;color:#2464ff}.btn{min-height:32px;padding:5px 15px;border:1px solid #dce5f4;border-radius:8px;background:white;font-size:13px;font-weight:650;display:inline-flex;align-items:center;justify-content:center;gap:5px;white-space:nowrap}.btn.primary{background:#2464ff;border-color:#2464ff;color:white;min-width:104px}.btn:disabled{opacity:.65;cursor:default}.btn.running-btn{min-width:136px}
.hint{font-size:12px;color:#7587a1;margin:8px 0 0}.hint.error,.checks .error{color:#c42b2b}.hint.advisory,.checks .advisory,.item-warning{color:#a56810}.checks{margin-top:12px;padding:10px;background:#f7f9fc;border:1px solid #e4e8ee;border-radius:6px;font-size:12px}.checks>div{padding:4px 0}.checks span{display:block;margin-top:2px}.spin{animation:spin 1s linear infinite}@keyframes spin{to{transform:rotate(360deg)}}
@media(max-width:600px){.opt-head,.body,.foot{padding-left:12px;padding-right:12px}.quota{display:none}.foot-note{display:none}.secondary-actions{gap:8px}}
@media(prefers-reduced-motion:reduce){.spin{animation:none}.progress-bar span{transition:none}}
</style>
