<!--
  ScorePlanDrawer —— 提拉计划抽屉（生成 → 勾选 → 执行 → 复评）。

  契约消费：
    POST /api/content-optimizer/plan   → items[].actions / expectedGainTotal / byModule
    POST /api/content-optimizer/recheck → items[].before|after|delta|byModule
  执行路径（契约里没有独立的执行端点，因此复用既有批量编排接口）：
    action.type → flags（见 api/contentOptimizer.ts 的 ACTION_TO_FLAGS）
    POST /api/content-optimizer/preflight → POST /api/content-optimizer/batch
    → GET /api/content-optimizer/batch/progress/{groupId} 轮询 → POST /recheck
  动作 type 与模块的归属由 ACTION_MODULE 推导：契约的 Action 不带 module 字段。
-->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { RefreshCw, XCircle } from 'lucide-vue-next'

import { toast } from '@/shared/toast'

import {
  fetchPlan,
  recheckScores,
  SCORE_REQUEST_CHUNK_SIZE,
} from '../api/contentOptimizer'
import { useScoreOptimizeFlow } from '../composables/useScoreOptimizeFlow'
import { buildPlanExecutionPayload } from '../utils/planExecution'
import type {
  GapActionType,
  RecheckResponse,
  ScoreAction,
  ScoreModuleKey,
  ScorePlanItem,
  ScorePlanResponse,
} from '../types'
import { deltaClass, formatPoints, moduleName, num } from '../utils/scoreFormat'

interface PlanTarget {
  id: number
  title?: string
  sku?: string
}

const props = withDefaults(
  defineProps<{
    modelValue: boolean
    ids: number[]
    items?: PlanTarget[]
  }>(),
  { items: () => [] },
)

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  rechecked: [payload: RecheckResponse]
}>()

const visible = computed({
  get: () => props.modelValue,
  set: (value: boolean) => emit('update:modelValue', value),
})

type GroupKey = ScoreModuleKey | 'misc'

interface PlanRow {
  key: string
  id: number
  action: ScoreAction
}

interface PlanGroup {
  key: GroupKey
  title: string
  rows: PlanRow[]
  gain: number
}

/** Action 类型 → 归属模块（契约 Action 不含 module 字段，按类型推）。 */
const ACTION_MODULE: Record<GapActionType, GroupKey> = {
  add_images: 'media',
  add_video: 'media',
  extend_description: 'text',
  add_rich_content: 'text',
  rewrite_title: 'misc',
  fill_attributes: 'other_attributes',
  sync_rating: 'misc',
}

const GROUP_ORDER: GroupKey[] = ['media', 'text', 'other_attributes', 'misc']

const loading = ref(false)
const executing = ref(false)
const errorText = ref('')
const chunkErrors = ref<string[]>([])
const confirmCancel = ref(false)
const planData = ref<ScorePlanResponse | null>(null)
const selected = ref<Set<string>>(new Set())
const recheck = ref<RecheckResponse | null>(null)
const flow = useScoreOptimizeFlow()

function rowKey(id: number, index: number, type: GapActionType): string {
  return `${id}-${index}-${type}`
}

const groups = computed<PlanGroup[]>(() => {
  const plan = planData.value
  if (!plan) return []
  const bucket = new Map<GroupKey, PlanRow[]>()
  for (const item of plan.items) {
    item.actions.forEach((action, index) => {
      const groupKey = ACTION_MODULE[action.type] ?? 'misc'
      const rows = bucket.get(groupKey) ?? []
      rows.push({ key: rowKey(item.id, index, action.type), id: item.id, action })
      bucket.set(groupKey, rows)
    })
  }
  return GROUP_ORDER.filter((key) => bucket.has(key)).map((key) => {
    const rows = bucket.get(key) ?? []
    return {
      key,
      title: key === 'misc' ? '标题与评级同步' : moduleName(key),
      rows,
      gain: rows.reduce((sum, row) => sum + num(row.action.deltaPoints), 0),
    }
  })
})

const allRows = computed(() => groups.value.flatMap((group) => group.rows))
const selectedRows = computed(() => allRows.value.filter((row) => selected.value.has(row.key)))
const selectedGain = computed(() => selectedRows.value.reduce((sum, row) => sum + num(row.action.deltaPoints), 0))
const allSelected = computed(() => allRows.value.length > 0 && selectedRows.value.length === allRows.value.length)

const moduleChips = computed(() =>
  Object.entries(planData.value?.byModule ?? {}).map(([key, value]) => ({
    key: key as ScoreModuleKey,
    value: num(value),
  })),
)

const progressPercent = computed(() => flow.percent.value)

const progressStatus = computed<'warning' | ''>(() =>
  flow.progressList.value.some((item) => num(item.failed) > 0) ? 'warning' : '',
)

const flowProgressText = computed(() => {
  const groups = flow.progressList.value
  if (!groups.length) return ''
  const done = groups.reduce((sum, item) => sum + num(item.done) + num(item.partial), 0)
  const total = groups.reduce((sum, item) => sum + num(item.total), 0)
  const failed = groups.reduce((sum, item) => sum + num(item.failed), 0)
  const running = groups.reduce((sum, item) => sum + num(item.running), 0)
  return `${done}/${total} 完成 · 失败 ${failed}${running > 0 ? ` · 并行处理中 ${running} 件` : ''}`
})

const recheckRows = computed(() =>
  (recheck.value?.items ?? []).map((item) => ({ ...item, label: labelOf(item.id) })),
)

const recheckTotal = computed(() => (recheck.value?.items ?? []).reduce((sum, item) => sum + num(item.delta), 0))

const recheckModules = computed(() => {
  const totals = new Map<ScoreModuleKey, number>()
  for (const item of recheck.value?.items ?? []) {
    for (const [key, value] of Object.entries(item.byModule ?? {})) {
      const moduleKey = key as ScoreModuleKey
      totals.set(moduleKey, (totals.get(moduleKey) ?? 0) + num(value))
    }
  }
  return [...totals.entries()].map(([key, value]) => ({ key, value }))
})

function labelOf(id: number): string {
  const hit = props.items.find((item) => item.id === id)
  return hit?.title || hit?.sku || `#${id}`
}

function toggle(key: string) {
  const next = new Set(selected.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  selected.value = next
}

function toggleAll(value: unknown) {
  if (!value) {
    selected.value = new Set()
    return
  }
  const next = new Set<string>()
  for (const group of groups.value) {
    for (const row of group.rows) {
      if (row.action.type !== 'sync_rating') next.add(row.key)
    }
  }
  selected.value = next
}

async function load() {
  flow.reset()
  planData.value = null
  recheck.value = null
  selected.value = new Set()
  errorText.value = ''
  chunkErrors.value = []
  confirmCancel.value = false
  if (!props.ids.length) {
    errorText.value = '请先选择商品，再生成提拉计划'
    return
  }
  loading.value = true
  try {
    const ids = [...new Set(props.ids)]
    const chunks: number[][] = []
    for (let i = 0; i < ids.length; i += SCORE_REQUEST_CHUNK_SIZE) chunks.push(ids.slice(i, i + SCORE_REQUEST_CHUNK_SIZE))
    const merged: ScorePlanItem[] = []
    let expectedGainTotal = 0
    const byModule: Partial<Record<ScoreModuleKey, number>> = {}
    const errors: string[] = []
    for (let index = 0; index < chunks.length; index += 1) {
      const chunk = chunks[index]
      try {
        const plan = await fetchPlan({ ids: chunk })
        merged.push(...(plan.items ?? []))
        expectedGainTotal += num(plan.expectedGainTotal)
        for (const [key, value] of Object.entries(plan.byModule ?? {})) {
          const moduleKey = key as ScoreModuleKey
          byModule[moduleKey] = num(byModule[moduleKey]) + num(value)
        }
        if (Array.isArray(plan.errors)) {
          for (const entry of plan.errors) {
            const message = typeof entry === 'string' ? entry : JSON.stringify(entry)
            errors.push(chunks.length > 1 ? `第 ${index + 1}/${chunks.length} 批：${message}` : message)
          }
        }
      } catch (error) {
        const message = (error as Error)?.message || '计划请求失败'
        errors.push(chunks.length > 1 ? `第 ${index + 1}/${chunks.length} 批计划失败：${message}` : message)
      }
    }
    chunkErrors.value = errors
    const plan: ScorePlanResponse = {
      items: merged,
      expectedGainTotal: Math.round(expectedGainTotal * 10) / 10,
      byModule,
    }
    planData.value = plan
    const preselected = new Set<string>()
    plan.items.forEach((item) => {
      item.actions.forEach((action, index) => {
        if (action.type !== 'sync_rating') preselected.add(rowKey(item.id, index, action.type))
      })
    })
    selected.value = preselected
    if (!plan.items.length && errors.length) {
      errorText.value = '计划生成失败：' + errors.join('；')
    } else if (!plan.items.length) {
      errorText.value = '当前商品没有可执行的提拉动作（评分条件已满足，或缺口只能人工处理）'
    }
  } catch (error) {
    errorText.value = '计划生成失败：' + (error as Error).message
  } finally {
    loading.value = false
  }
}

async function execute() {
  if (executing.value) return
  const rows = selectedRows.value
  if (!rows.length) {
    toast('请至少勾选一项动作', 'info')
    return
  }
  // 逐商品汇总选中动作：A 只选视频、B 只选属性时各自只收到自己的 flags；
  // sync_rating 只进入复评集合，不混入带动作 items。
  const payload = buildPlanExecutionPayload(
    rows.map((row) => ({ id: row.id, actionType: row.action.type })),
  )
  const recheckIds = payload.recheckIds
  const batchItems = payload.batchItems
  const batchIds = payload.batchIds
  executing.value = true
  errorText.value = ''
  recheck.value = null
  confirmCancel.value = false
  const startedAt = Date.now()
  try {
    let failed = 0
    let effectiveRecheckIds = recheckIds
    let partialMessage = ''
    let pendingConfirmation = false
    if (batchItems.length) {
      const started = await flow.start(
        { ids: batchIds, flags: payload.flags, items: batchItems },
        { source: 'plan' },
      )
      if (!started) throw new Error('启动失败：没有可提交的商品')
      if (started.partialError) partialMessage = started.partialError
      if (!started.groupIds.length) {
        throw new Error(started.partialError || '提交结果未知，请到任务进度/优化历史核对')
      }
      const waited = await flow.waitForTerminal(started.taskId, 30 * 60 * 1000)
      if (!waited.terminal) {
        throw new Error('任务仍在执行或等待平台确认，未完成复评；请在任务进度中查看，勿重复提交')
      }
      const current = waited.task
      if (current?.unknown) {
        throw new Error(current.error || '提交结果未知，请到任务进度/优化历史核对')
      }
      const createdIds = new Set((current?.groups ?? []).flatMap((group) => group.ids))
      if (current?.incomplete && createdIds.size) {
        effectiveRecheckIds = recheckIds.filter((id) => createdIds.has(id))
      }
      failed = current?.terminalSummary?.failed ?? 0
      pendingConfirmation = current?.status === 'pending_confirmation'
        || (current?.terminalSummary?.pendingSubmission ?? 0) > 0
      if (partialMessage) errorText.value = partialMessage
      if (failed > 0) toast(`${failed} 个商品执行失败，其余已进入复评`, 'warning')
    }

    const result = await recheckScores(effectiveRecheckIds)
    recheck.value = result
    emit('rechecked', result)
    const chunkErrors = result.errors ?? []
    if (chunkErrors.length) {
      const message = '复评部分失败：' + chunkErrors.join('；')
      errorText.value = errorText.value ? `${errorText.value}；${message}` : message
      toast('复评未全部完成，请在任务/优化历史复查后再确认结果', 'error')
      return
    }
    if (partialMessage) {
      toast('部分任务已提交，未创建分组未执行；请在任务进度中查看', 'warning')
      return
    }
    if (pendingConfirmation) {
      const message = '任务本地处理结束，部分商品待平台确认；已触发复评，但官方分可能尚未更新，请在任务进度/优化历史复查。'
      errorText.value = errorText.value ? `${errorText.value}；${message}` : message
      toast(message, 'warning')
      return
    }
    const delta = result.items.reduce((sum, item) => sum + num(item.delta), 0)
    const seconds = Math.max(1, Math.round((Date.now() - startedAt) / 1000))
    toast(
      `复评完成：${result.items.length} 个商品，合计 ${delta > 0 ? '+' : ''}${formatPoints(delta)} 分（${seconds} 秒）`,
      delta > 0 ? 'success' : 'info',
    )
  } catch (error) {
    errorText.value = '执行失败：' + (error as Error).message
    toast(errorText.value, 'error')
  } finally {
    executing.value = false
  }
}

async function cancel() {
  if (flow.cancelling.value) return
  confirmCancel.value = false
  await flow.cancel()
}

watch(
  () => props.modelValue,
  (open) => {
    if (open) void load()
  },
)

watch(
  () => props.ids,
  () => {
    if (props.modelValue) void load()
  },
)
</script>

<template>
  <el-drawer
    v-model="visible"
    size="640px"
    title="提拉计划"
    :close-on-click-modal="false"
    class="score-plan-drawer"
  >
    <div class="plan-body">
      <el-alert
        v-if="errorText"
        :title="errorText"
        type="warning"
        :closable="false"
        show-icon
        class="plan-alert"
      />
      <el-alert
        v-if="chunkErrors.length && planData && planData.items.length"
        :title="`部分批次计划读取失败：${chunkErrors.join('；')}`"
        type="warning"
        :closable="false"
        show-icon
      />

      <div v-if="planData" class="plan-kpis">
        <div class="kpi">
          <span class="kpi-value">{{ formatPoints(planData.expectedGainTotal) }}</span>
          <span class="kpi-label">全计划预计可提分</span>
        </div>
        <div class="kpi">
          <span class="kpi-value accent">+{{ formatPoints(selectedGain) }}</span>
          <span class="kpi-label">已勾选 {{ selectedRows.length }} 项</span>
        </div>
      </div>

      <div v-if="moduleChips.length" class="module-chips">
        <span v-for="chip in moduleChips" :key="chip.key" class="module-chip">
          {{ moduleName(chip.key) }} +{{ formatPoints(chip.value) }}
        </span>
      </div>

      <el-skeleton v-if="loading" :rows="6" animated />

      <template v-else-if="groups.length">
        <div class="plan-tools">
          <el-checkbox :model-value="allSelected" @change="toggleAll">全选可自动执行的动作</el-checkbox>
          <span class="tools-hint">逐商品按所选动作提交；「重新同步官方评级」不写商品，只进入复评</span>
        </div>

        <section v-for="group in groups" :key="group.key" class="plan-group">
          <header class="group-head">
            <span class="group-name">{{ group.title }}</span>
            <span class="group-gain">+{{ formatPoints(group.gain) }} 分</span>
          </header>
          <ul class="group-rows">
            <li
              v-for="row in group.rows"
              :key="row.key"
              class="plan-row"
              :class="{ 'is-checked': selected.has(row.key) }"
            >
              <el-checkbox :model-value="selected.has(row.key)" @change="toggle(row.key)" />
              <div class="row-main">
                <span class="row-label">{{ row.action.label }}</span>
                <span class="row-product">{{ labelOf(row.id) }}</span>
              </div>
              <span class="row-delta">+{{ formatPoints(row.action.deltaPoints) }}</span>
            </li>
          </ul>
        </section>
      </template>

      <el-empty v-else-if="!loading && !errorText" description="没有可执行的提拉动作" />

      <section v-if="executing || flow.progressList.value.length" class="plan-progress">
        <div class="progress-head">
          <span>执行进度 {{ progressPercent }}%</span>
          <span v-if="flow.progressList.value.length" class="progress-num">
            {{ flowProgressText }}
          </span>
        </div>
        <el-progress :percentage="progressPercent" :status="progressStatus || undefined" />
        <div v-if="executing && flow.activeGroupIds.value.length" class="cancel-row">
          <el-button v-if="!confirmCancel" size="small" text type="danger" @click="confirmCancel = true">
            <XCircle :size="13" />
            取消剩余商品
          </el-button>
          <template v-else>
            <span class="tools-hint">确认取消？当前商品完成后停止</span>
            <el-button size="small" text type="danger" :loading="flow.cancelling.value" @click="cancel">确认取消</el-button>
            <el-button size="small" text @click="confirmCancel = false">不取消</el-button>
          </template>
        </div>
      </section>

      <section v-if="recheck" class="plan-recheck">
        <header class="recheck-head">
          <span>复评结果（执行前 → 执行后）</span>
          <el-tag size="small" :type="recheckTotal > 0 ? 'success' : 'info'" effect="plain">
            合计 {{ recheckTotal > 0 ? '+' : '' }}{{ formatPoints(recheckTotal) }} 分
          </el-tag>
        </header>
        <ul class="recheck-rows">
          <li v-for="row in recheckRows" :key="row.id">
            <span class="recheck-label">{{ row.label }}</span>
            <span class="recheck-num">{{ formatPoints(row.before) }} → {{ formatPoints(row.after) }}</span>
            <span :class="deltaClass(row.delta)">{{ row.delta > 0 ? '+' : '' }}{{ formatPoints(row.delta) }}</span>
          </li>
        </ul>
        <div v-if="recheckModules.length" class="recheck-modules">
          <span v-for="entry in recheckModules" :key="entry.key">
            {{ moduleName(entry.key) }} {{ entry.value > 0 ? '+' : '' }}{{ formatPoints(entry.value) }}
          </span>
        </div>
      </section>
    </div>

    <template #footer>
      <div class="plan-footer">
        <el-button :disabled="executing" @click="visible = false">关闭</el-button>
        <el-button
          type="primary"
          :loading="executing"
          :disabled="!planData || !selectedRows.length"
          @click="execute"
        >
          <RefreshCw :size="14" />
          执行并复评
        </el-button>
      </div>
    </template>
  </el-drawer>
</template>

<style scoped>
.plan-body { display: flex; flex-direction: column; gap: 14px; }
.plan-alert { margin-bottom: 2px; }
.plan-kpis { display: flex; gap: 12px; }
.kpi {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 12px 14px;
  border: 1px solid var(--border-color);
  border-radius: 10px;
  background: var(--bg-secondary);
}
.kpi-value { font-size: 22px; font-weight: 700; color: var(--text-primary); font-variant-numeric: tabular-nums; }
.kpi-value.accent { color: #67c23a; }
.kpi-label { font-size: 12px; color: var(--text-tertiary); }
.module-chips { display: flex; flex-wrap: wrap; gap: 6px; }
.module-chip {
  padding: 2px 8px;
  font-size: 12px;
  color: var(--text-secondary);
  background: var(--bg-hover);
  border-radius: 999px;
}
.plan-tools { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.tools-hint { font-size: 12px; color: var(--text-tertiary); }
.plan-group { border: 1px solid var(--border-color); border-radius: 10px; overflow: hidden; }
.group-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 12px;
  background: var(--bg-secondary);
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.group-gain { color: #67c23a; font-variant-numeric: tabular-nums; }
.group-rows { list-style: none; margin: 0; padding: 0; }
.plan-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 12px;
  border-top: 1px solid var(--border-color-light);
}
.plan-row.is-checked { background: rgba(64, 158, 255, 0.04); }
.row-main { flex: 1; display: flex; flex-direction: column; gap: 1px; min-width: 0; }
.row-label { font-size: 13px; color: var(--text-primary); }
.row-product {
  font-size: 12px;
  color: var(--text-tertiary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.row-delta { font-size: 13px; font-weight: 600; color: #67c23a; font-variant-numeric: tabular-nums; }
.cancel-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.plan-progress {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 12px;
  border: 1px solid var(--border-color);
  border-radius: 10px;
  background: var(--bg-secondary);
}
.progress-head { display: flex; justify-content: space-between; font-size: 12px; color: var(--text-secondary); }
.progress-num { color: var(--text-tertiary); font-variant-numeric: tabular-nums; }
.plan-recheck {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px;
  border: 1px solid var(--border-color);
  border-radius: 10px;
}
.recheck-head { display: flex; align-items: center; justify-content: space-between; font-size: 13px; font-weight: 600; }
.recheck-rows { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; }
.recheck-rows li { display: flex; align-items: center; gap: 10px; font-size: 12px; }
.recheck-label { flex: 1; color: var(--text-secondary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.recheck-num { color: var(--text-tertiary); font-variant-numeric: tabular-nums; }
.recheck-modules { display: flex; flex-wrap: wrap; gap: 10px; font-size: 12px; color: var(--text-tertiary); }
.plan-footer { display: flex; justify-content: flex-end; gap: 8px; }
</style>
