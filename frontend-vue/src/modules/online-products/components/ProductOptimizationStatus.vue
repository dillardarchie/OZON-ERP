<script lang="ts">
export interface ListingOptimizationStatus {
  status: string
  at: string | null
  recordId: number | null
  /** Official Ozon content total when this attempt started. */
  scoreBefore?: number | null
  /** Projected total shown as 预计 only while pending/failed; cleared once settled. */
  scoreExpected?: number | null
  /** True once the official readback settled (synced or confirmed unchanged). */
  scoreSynced?: boolean
  scoreActual?: number | null
  scoreSyncState?: string | null
  scoreSyncDueAt?: string | null
  scoreSyncLastAt?: string | null
  scoreSyncError?: string
}
</script>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { formatSyncClock, scoreSyncStateOf } from '../utils/scoreFormat'

const props = defineProps<{ result?: ListingOptimizationStatus; retryDisabled?: boolean }>()
const emit = defineEmits<{ retry: []; refresh: [] }>()
const states: Record<string, { label: string; tone: string; retry?: boolean; hint?: string }> = {
  not_run: { label: '未优化', tone: 'muted', hint: 'ERP 暂无此商品的优化记录' },
  queued: { label: '等待优化', tone: 'active' },
  running: { label: '优化中', tone: 'active' },
  cancelling: { label: '正在取消', tone: 'active' },
  done: { label: '已优化', tone: 'ok', retry: true, hint: 'ERP 已完成回写，Ozon 约 5 分钟后同步内容评级' },
  partial: { label: '部分完成', tone: 'pending', retry: true },
  pending_submission: { label: '待平台确认', tone: 'pending', hint: '等待 Ozon 确认，可在优化记录里刷新回读' },
  pending_review: { label: '富内容草稿待确认', tone: 'pending', hint: '富内容草稿待人工核对确认后单次提交 Ozon 11254（未确认不写线上）' },
  pending_readback: { label: '富内容待回读', tone: 'pending', hint: '富内容已提交 Ozon，等待回读核对' },
  skipped: { label: '已跳过', tone: 'muted', retry: true },
  failed: { label: '优化失败', tone: 'error', retry: true },
  cancelled: { label: '已取消', tone: 'muted', retry: true },
  interrupted: { label: '已中断', tone: 'error', retry: true },
}
const state = computed(() => states[props.result?.status ?? ''] ?? { label: '—', tone: 'muted', hint: '暂无可关联的 ERP 优化状态' })
const time = computed(() => props.result?.at?.slice(5, 16) ?? '')
const fullTime = computed(() => props.result?.at ?? '')
function score(value?: number | null): string {
  if (value == null) return '—'
  return Number(value).toFixed(Number(value) % 1 ? 1 : 0)
}
const syncState = computed(() => scoreSyncStateOf(props.result))
const settled = computed(() => props.result?.scoreSynced === true || syncState.value === 'synced' || syncState.value === 'unchanged')
const syncFailed = computed(() => syncState.value === 'failed')
const projected = computed<number | null>(() => {
  if (settled.value || !props.result || props.result.scoreExpected == null) return null
  return props.result.scoreExpected
})
const lastQuery = computed(() => formatSyncClock(props.result?.scoreSyncLastAt))
const hasScores = computed(() => props.result?.scoreBefore != null || props.result?.scoreExpected != null || props.result?.scoreActual != null)
// 老记录可能没存到评分（rating_before/report_after 为空），但只要有回写时间或可重提，仍应给出悬浮说明。
const hasPop = computed(() => hasScores.value || (state.value.retry === true && !!fullTime.value))
// 表格 td 有 overflow:hidden，卡片必须 Teleport 到 body 才能不被裁切。
const anchor = ref<{ x: number; y: number } | null>(null)
function openPop(event: Event) {
  if (!hasPop.value) return
  const rect = (event.currentTarget as HTMLElement).getBoundingClientRect()
  anchor.value = { x: rect.left + rect.width / 2, y: rect.top }
}
function closePop() { anchor.value = null }
</script>

<template>
  <div class="optimization-status" :data-status="result?.status ?? 'unavailable'"
    @mouseenter="openPop" @mouseleave="closePop" @focusin="openPop" @focusout="closePop">
    <span class="opt-status-badge" :class="state.tone">{{ state.label }}</span>
    <time v-if="time" class="opt-status-time" :datetime="result?.at?.replace(' ', 'T')">{{ time }}</time>
    <button v-if="syncFailed" class="opt-status-refresh" type="button"
      title="重新查询 Ozon 官方评分" @click.stop="emit('refresh')">刷新</button>
    <button v-if="state.retry" class="opt-status-retry" type="button" :disabled="retryDisabled"
      :title="retryDisabled ? '请等待本页操作完成' : '优化本商品（打开评分优化选项，确认后提交）'" @click.stop="emit('retry')">优化本商品</button>

    <Teleport to="body">
      <div v-if="anchor" class="opt-status-pop" role="tooltip"
        :style="{ left: `${anchor.x}px`, top: `${anchor.y - 10}px` }">
        <div v-if="result?.scoreBefore != null">优化前评分：{{ score(result.scoreBefore) }}</div>
        <div v-if="!settled && projected != null">预计优化后：{{ score(projected) }}（约 5 分钟同步官方）<template v-if="syncFailed">，同步失败，可点击刷新重试</template></div>
        <div v-if="syncFailed && result?.scoreSyncError" class="opt-status-error">同步失败：{{ result.scoreSyncError }}</div>
        <div v-if="fullTime">时间：{{ fullTime }}<template v-if="!settled && lastQuery">（上次查询 {{ lastQuery }}）</template></div>
        <div v-if="state.retry">可再次优化本商品（以当前缺口重新生成选项）</div>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.optimization-status{display:flex;flex-direction:column;align-items:center;gap:4px;line-height:1.2;white-space:nowrap}
.opt-status-badge{padding:2px 5px;border-radius:4px;border:1px solid var(--badge-border);background:var(--badge-bg);color:var(--badge-color);font-size:12px;line-height:1.15}
.opt-status-badge.ok{--badge-border:#a8d7b8;--badge-bg:#eef9f1;--badge-color:#257b46}
.opt-status-badge.active{--badge-border:#b9d4ff;--badge-bg:#eff6ff;--badge-color:#1559a5}
.opt-status-badge.pending{--badge-border:#edd29e;--badge-bg:#fff7e5;--badge-color:#8a5308}
.opt-status-badge.error{--badge-border:#efc0c0;--badge-bg:#fff1f1;--badge-color:#a82b2b}
.opt-status-badge.muted{--badge-border:#e2e6ec;--badge-bg:#f5f7fa;--badge-color:#626b78}
.opt-status-time{color:#525b66;font-size:12px;font-variant-numeric:tabular-nums}
.opt-status-retry,.opt-status-refresh{border:0;background:transparent;color:#1766c1;font:inherit;font-size:12px;cursor:pointer;padding:0 2px}
.opt-status-refresh{color:#a82b2b}
.opt-status-retry:hover:not(:disabled),.opt-status-refresh:hover{text-decoration:underline}
.opt-status-retry:disabled{color:#858c97;cursor:not-allowed}
</style>

<style>
/* Teleport 到 body 的卡片不在组件作用域内，需要全局样式。 */
.opt-status-pop{position:fixed;transform:translate(-50%,-100%);z-index:3000;padding:7px 10px;border-radius:5px;background:#3d3d3d;color:#fff;box-shadow:0 6px 18px rgba(0,0,0,.24);text-align:left;white-space:nowrap;pointer-events:none;font-size:12px;line-height:20px}
.opt-status-pop .opt-status-error{color:#ffd2d2}
.opt-status-pop::after{content:"";position:absolute;left:50%;top:100%;margin-left:-5px;border:5px solid transparent;border-top-color:#3d3d3d}
</style>
