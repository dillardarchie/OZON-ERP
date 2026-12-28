<script setup lang="ts">
/**
 * 采集箱评分环：视觉结构与线上商品页内容评分环保持一致
 * （44×44 viewBox、r=18 轨道环、粗体数字居中、旋转 -90° 进度弧）。
 * 颜色档位按采集箱预估口径：<40 红 / 40–79.9 橙 / ≥80 绿。
 */
import { computed } from 'vue'
import {
  collectScoreColor,
  collectScoreTone,
  formatCollectScore,
} from '../utils/contentScore'

const props = withDefaults(defineProps<{
  score: number | null | undefined
  size?: number
  clickable?: boolean
  label?: string
  title?: string
}>(), {
  size: 42,
  clickable: false,
  label: '',
  title: '',
})

const emit = defineEmits<{ (e: 'click'): void }>()

const RING_LENGTH = 2 * Math.PI * 18
const numeric = computed(() => {
  const n = Number(props.score)
  return Number.isFinite(n) ? n : null
})
const text = computed(() => formatCollectScore(numeric.value))
const color = computed(() => collectScoreColor(numeric.value))
const tone = computed(() => collectScoreTone(numeric.value))
const dashOffset = computed(() => {
  if (numeric.value === null) return RING_LENGTH
  const clamped = Math.max(0, Math.min(100, numeric.value))
  return RING_LENGTH * (1 - clamped / 100)
})
const fontSize = computed(() => `${Math.max(11, Math.round(props.size * 0.31))}px`)
const ariaLabel = computed(() => props.label || (numeric.value !== null ? `内容评分预估 ${text.value}` : '内容评分预估暂无'))
const ringTitle = computed(() => props.title || (numeric.value !== null ? '点击查看评分详情与缺口' : '暂无评分预估'))

function onClick() {
  if (props.clickable) emit('click')
}
</script>

<template>
  <component
    :is="clickable ? 'button' : 'div'"
    :type="clickable ? 'button' : undefined"
    class="ring-btn score-ring"
    :class="{ 'ring-clickable': clickable }"
    :style="{ width: size + 'px', height: size + 'px' }"
    :data-score="numeric ?? ''"
    :data-tone="tone"
    :role="clickable ? undefined : 'img'"
    :aria-label="ariaLabel"
    :title="ringTitle"
    @click="onClick"
  >
    <svg class="rating-gauge-svg" viewBox="0 0 44 44" aria-hidden="true">
      <circle class="ring-track" cx="22" cy="22" r="18" />
      <circle
        v-if="numeric !== null"
        class="ring-value"
        cx="22"
        cy="22"
        r="18"
        :style="{
          stroke: color,
          strokeDasharray: RING_LENGTH,
          strokeDashoffset: dashOffset,
        }"
      />
    </svg>
    <span class="ring-num" :style="{ color: numeric !== null ? color : undefined, fontSize }">{{ text }}</span>
  </component>
</template>

<style scoped>
.ring-btn{position:relative;display:inline-flex;align-items:center;justify-content:center;padding:0;border:0;background:transparent;border-radius:50%;transition:background .15s}
.ring-btn.ring-clickable{cursor:pointer}
.ring-btn.ring-clickable:hover{background:#f2f7ff}
.ring-btn.ring-clickable:focus-visible{outline:2px solid #1a73e8;outline-offset:1px}
.rating-gauge-svg{width:100%;height:100%;transform:rotate(-90deg);display:block}
.ring-track{fill:none;stroke:#e8edf5;stroke-width:3.5}
.ring-value{fill:none;stroke-width:3.5;stroke-linecap:round;transition:stroke-dashoffset .35s ease}
.ring-num{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-weight:700;font-variant-numeric:tabular-nums;color:#a3aebd;pointer-events:none;line-height:1}
</style>
