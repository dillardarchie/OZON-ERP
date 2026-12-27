<script setup lang="ts">
import { computed } from 'vue'
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  Loader2,
  MinusCircle,
  ShieldAlert,
  XCircle,
} from 'lucide-vue-next'
import type { PatrolProgressItem } from '../types'
import { KICK_PROGRESS_STATUS_LABEL } from '../utils'

const props = withDefaults(
  defineProps<{
    visible: boolean
    percent: number
    completed: number
    total: number
    items: PatrolProgressItem[]
    phase: 'running' | 'done' | 'failed' | 'cancelled' | 'aborted'
    alert?: string
    verificationMessage?: string
    stopping?: boolean
  }>(),
  { alert: '', verificationMessage: '', stopping: false },
)

const emit = defineEmits<{
  (e: 'stop'): void
  (e: 'close'): void
}>()

const safePercent = computed(() => {
  const n = Number(props.percent)
  if (!Number.isFinite(n)) return 0
  return Math.min(100, Math.max(0, Math.round(n)))
})

function statusLabel(status: string | null | undefined): string {
  return KICK_PROGRESS_STATUS_LABEL[String(status ?? 'pending')] ?? String(status ?? '')
}

function statusIcon(status: string | null | undefined): string {
  const s = String(status ?? 'pending')
  if (s === 'fetching') return 'fetching'
  if (s === 'success') return 'success'
  if (s === 'failed' || s === 'plugin_missing') return 'failed'
  if (s === 'skipped') return 'skipped'
  if (s === 'waiting_verification') return 'verify'
  return 'pending'
}
</script>

<template>
  <div v-if="visible" class="pt-modal-mask pt-progress-mask" style="z-index: 2350">
    <div class="pt-modal pt-progress-dialog" style="width: 520px" role="dialog" aria-modal="true">
      <div class="pt-modal__header pt-progress-dialog__header">
        <div class="pt-modal__title">巡查跟卖进度</div>
      </div>
      <div class="pt-progress-dialog__body">
        <div class="pt-progress-dialog__summary">
          <span class="pt-progress-dialog__count">已完成 {{ completed }} / {{ total }}</span>
          <span class="pt-progress-dialog__percent">{{ safePercent }}%</span>
        </div>
        <div class="pt-progress-bar">
          <div class="pt-progress-bar__inner" :style="{ width: `${safePercent}%` }"></div>
        </div>
        <div class="pt-progress-dialog__tip">
          巡查期间会使用 ERP 自带的独立浏览器（后台）打开 Ozon 商品页查询报价，无需人工操作
        </div>

        <div v-if="verificationMessage" class="pt-alert pt-alert--warning pt-progress-dialog__verify">
          <ShieldAlert :size="18" class="pt-alert__icon" />
          <div class="pt-alert__content">
            <div class="pt-alert__title">需要人工验证</div>
            <div class="pt-alert__desc">{{ verificationMessage }}</div>
          </div>
        </div>

        <div v-if="alert" class="pt-alert pt-alert--error pt-progress-dialog__alert">
          <AlertTriangle :size="16" class="pt-alert__icon" />
          <div class="pt-alert__content">{{ alert }}</div>
        </div>

        <div class="pt-progress-list">
          <div v-for="(item, idx) in items" :key="`${item.productId ?? idx}-${item.sku}`" class="pt-progress-list__row">
            <span class="pt-progress-list__icon" :class="`is-${statusIcon(item.status)}`">
              <Loader2 v-if="statusIcon(item.status) === 'fetching'" :size="15" class="pt-spin" />
              <CheckCircle2 v-else-if="statusIcon(item.status) === 'success'" :size="15" />
              <XCircle v-else-if="statusIcon(item.status) === 'failed'" :size="15" />
              <MinusCircle v-else-if="statusIcon(item.status) === 'skipped'" :size="15" />
              <AlertTriangle v-else-if="statusIcon(item.status) === 'verify'" :size="15" />
              <Clock v-else :size="15" />
            </span>
            <span class="pt-progress-list__sku" :title="item.sku">{{ item.sku }}</span>
            <span class="pt-progress-list__status" :class="`is-${statusIcon(item.status)}`">
              {{ statusLabel(item.status) }}
            </span>
            <span v-if="item.error" class="pt-progress-list__error" :title="item.error">{{ item.error }}</span>
          </div>
        </div>
      </div>
      <div class="pt-modal__footer">
        <button
          v-if="phase === 'running'"
          type="button"
          class="pt-btn pt-btn--danger-plain"
          :disabled="stopping"
          @click="emit('stop')"
        >
          停 止
        </button>
        <button v-else type="button" class="pt-btn pt-btn--primary" @click="emit('close')">关 闭</button>
      </div>
    </div>
  </div>
</template>
