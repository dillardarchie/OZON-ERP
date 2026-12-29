<script setup lang="ts">
/**
 * 采集箱未上架内容评分详情弹窗（只读预估）。
 * 展示总分/等级、三模块拆分、缺口明细、发布阻断项、待补类目提示与媒体生成限制说明；
 * 不提供虚假的图片/视频生成按钮。
 */
import { computed } from 'vue'
import { X } from 'lucide-vue-next'
import ScoreRing from './ScoreRing.vue'
import {
  collectScoreTone,
  formatCollectScore,
  type CollectScoreCard,
  type CollectScoreGap,
} from '../utils/contentScore'

const props = withDefaults(defineProps<{
  visible: boolean
  product: { id: string; title?: string } | null
  card: CollectScoreCard | null
}>(), {
  product: null,
  card: null,
})
const emit = defineEmits<{
  (e: 'close'): void
  (e: 'open-enrichment', productId: string): void
}>()

const tone = computed(() => collectScoreTone(props.card?.score))
const scoreText = computed(() => formatCollectScore(props.card?.score))
const gradeLabel = computed(() => props.card?.grade?.label || ({ low: '低', basic: '基础', high: '高' } as Record<string, string>)[tone.value] || '待评估')
const groups = computed(() => props.card?.groups || [])
const gaps = computed(() => props.card?.gaps || [])
const blockers = computed(() => props.card?.blockers || [])
const attributes = computed(() => props.card?.attributes)
const media = computed(() => props.card?.media)
const officialUsed = computed(() => Boolean(props.card?.officialGroupsUsed || attributes.value?.scoringSource === 'official_groups'))
const calibrated = computed(() => (
  !officialUsed.value
  && (
    Boolean(attributes.value?.estimated)
    || props.card?.scoringSource === 'calibrated_estimate'
    || Boolean(props.card?.schemaStatus === 'ready' && attributes.value)
  )
))
const optionalAttributes = computed(() => props.card?.optionalAttributes || [])
const missingBaseline = computed(() => attributes.value?.missingBaseline || [])
const schemaPending = computed(() => Boolean(props.card && props.card.schemaStatus && props.card.schemaStatus !== 'ready'))
const descriptionLength = computed(() => Number(props.card?.text?.descriptionLength ?? 0))
const hasRichContent = computed(() => Boolean(props.card?.text?.hasRichContent))

function isRichGap(gap: CollectScoreGap): boolean {
  return gap.code === 'text.rich_or_length' || gap.id === 'text.rich_or_length'
}
const richGap = computed(() => gaps.value.find(isRichGap) || null)
const showMidRangeTextNote = computed(() => {
  if (!props.card?.text) return false
  if (richGap.value || hasRichContent.value) return false
  return descriptionLength.value >= 101 && descriptionLength.value <= 500
})
function openRichEnrichment() {
  if (!props.product) return
  emit('open-enrichment', props.product.id)
}

function groupGaps(key: string): CollectScoreGap[] {
  return gaps.value.filter(gap => gap.module === key)
}
function deltaText(delta: number | undefined | null): string {
  const n = Number(delta)
  if (!Number.isFinite(n) || n <= 0) return ''
  return `+${Number.isInteger(n) ? n : n.toFixed(1)} 分`
}
function gapClass(gap: CollectScoreGap): string[] {
  return [gap.module, gap.auto === false ? 'manual' : 'auto']
}
</script>

<template>
  <div
    v-if="visible && product"
    class="score-overlay"
    @click.self="emit('close')"
    @keydown.esc="emit('close')"
  >
    <section
      class="content-score-dialog"
      role="dialog"
      aria-modal="true"
      aria-label="内容评分预估详情"
      tabindex="-1"
    >
      <header class="dialog-head">
        <div class="head-text">
          <h2>属性评分详情（未上架预估）</h2>
          <p class="product-title" :title="product.title">{{ product.title || product.id }}</p>
        </div>
        <button type="button" class="icon-close" aria-label="关闭" title="关闭" @click="emit('close')">
          <X :size="16" />
        </button>
      </header>

      <div class="dialog-body">
        <div v-if="!card" class="state">暂无评分预估数据，请刷新列表后重试。</div>
        <div v-else-if="card.error" class="state error">{{ card.error }}</div>
        <template v-else>
          <div class="score-hero">
            <ScoreRing :score="card.score" :size="96" :label="`未上架预估 ${scoreText} 分`" />
            <div class="hero-meta">
              <div class="hero-score-line">
                <strong class="hero-score" :class="`tone-${tone}`">{{ scoreText }}</strong>
                <span class="hero-max">/ 100</span>
                <span class="grade-pill" :class="`tone-${tone}`">{{ gradeLabel }}</span>
              </div>
              <div class="hero-sub">预估内容评分 · 三模块拆分</div>
              <div v-if="card.previewVersion" class="preview-version">口径：{{ card.previewVersion }}</div>
            </div>
          </div>

          <div class="score-note" role="note">
            未上架预估，仅按 Ozon 内容评分规则估算（媒体 45 + 文本 25 + 其他属性 30），
            非 Ozon 官方评分；上架后以平台官方评分为准。
            <template v-if="officialUsed">
              其他属性采用本店已同步的 Ozon 官方评分缓存（other_attributes），媒体/文本仍按本地公式估算。
            </template>
            <template v-else-if="calibrated">
              属性计分口径：未上架预估（校准）——按类目属性定义排除系统/媒体/文档/服务/合规等非计分字段，非 Ozon 完整官方评分。
            </template>
          </div>
          <div v-if="schemaPending" class="schema-warning" role="status">
            {{ card.schemaNote || '待补类目：本地缺少类目属性定义' }}
            <span class="schema-hint">属性计分分母未知，当前属性分按 0 计。</span>
          </div>

          <div class="group-grid">
            <article
              v-for="group in groups"
              :key="group.key"
              class="score-group"
              :data-group="group.key"
            >
              <div class="group-head">
                <span class="group-name">{{ group.name }}</span>
                <span class="group-points">
                  <strong>{{ formatCollectScore(group.points) }}</strong> / {{ formatCollectScore(group.maxPoints) }}
                </span>
              </div>
              <div class="group-bar" role="progressbar" :aria-valuenow="group.points" aria-valuemin="0" :aria-valuemax="group.maxPoints">
                <span class="group-bar-fill" :style="{ width: Math.max(0, Math.min(100, Number(group.percent) || 0)) + '%' }"></span>
              </div>
              <div class="group-percent">达成 {{ Number(group.percent) || 0 }}%</div>
              <ul v-if="groupGaps(group.key).length" class="gap-list">
                <li
                  v-for="gap in groupGaps(group.key)"
                  :key="gap.id"
                  class="gap-item"
                  :class="gapClass(gap)"
                >
                  <span class="gap-label">{{ gap.label }}</span>
                  <span v-if="deltaText(gap.deltaPoints)" class="gap-delta">{{ deltaText(gap.deltaPoints) }}</span>
                  <span v-if="gap.blocked" class="gap-blocked">{{ gap.blocked }}</span>
                  <div v-if="isRichGap(gap)" class="gap-rich-entry">
                    <span class="gap-rich-hint">
                      用商品原图与俄语卖点生成 Ozon V03 富内容草稿，审核后应用可补齐此缺口（+12.5 分）；点击下方「AI 丰富信息」生成。
                    </span>
                  </div>
                </li>
              </ul>
              <div v-else class="gap-empty">该模块暂无缺口</div>
            </article>
          </div>

          <div v-if="showMidRangeTextNote" class="text-rich-note" role="note">
            当前描述 {{ descriptionLength }} 字符，处于 101–500 字评分档，文本分已封顶 25；
            生成富内容不会增加本项分数。如需图文详情，可手动打开「AI 丰富信息」生成富内容（默认开启，需审核后应用）。
          </div>

          <section class="detail-section attr-detail">
            <h3>属性填充明细</h3>
            <div class="attr-summary">
              已填 <strong>{{ attributes?.filled ?? 0 }}</strong> / {{ attributes?.total ?? 0 }}
              <span v-if="officialUsed" class="dim">（官方评分缓存 other_attributes）</span>
              <span v-else-if="calibrated" class="dim">（未上架预估（校准），非官方口径）</span>
              <span v-if="schemaPending" class="dim">（待补类目，分母未知）</span>
            </div>
            <div v-if="attributes?.basisNote" class="attr-basis dim">{{ attributes.basisNote }}</div>
            <div v-if="(attributes?.missingRequired?.length || 0) > 0" class="attr-missing">
              <span class="missing-title">缺失必填属性：</span>
              <span
                v-for="attr in attributes?.missingRequired || []"
                :key="attr.id"
                class="missing-chip required"
                :title="`属性 ID ${attr.id}`"
              >{{ attr.name }}</span>
            </div>
            <div v-if="(attributes?.missingScored?.length || 0) > 0" class="attr-missing">
              <span class="missing-title">未填计分属性：</span>
              <span
                v-for="attr in (attributes?.missingScored || []).slice(0, 18)"
                :key="attr.id"
                class="missing-chip"
                :title="`属性 ID ${attr.id}`"
              >{{ attr.name }}</span>
              <span v-if="(attributes?.missingScored?.length || 0) > 18" class="dim">
                等共 {{ attributes?.missingScored?.length }} 项
              </span>
            </div>
            <div v-if="missingBaseline.length > 0" class="attr-missing">
              <span class="missing-title">发布默认 / 系统字段（不计入提分）：</span>
              <span
                v-for="attr in missingBaseline"
                :key="`baseline-${attr.id}`"
                class="missing-chip"
                :title="attr.reason || `属性 ID ${attr.id}`"
              >{{ attr.name }}</span>
            </div>
            <div v-if="!(attributes?.missingRequired?.length) && !(attributes?.missingScored?.length)" class="dim">
              所有计分属性均已填写
            </div>
            <div v-if="optionalAttributes.length > 0" class="attr-optional">
              <span class="missing-title">可选 / 信息完善（非计分，{{ card.optionalAttributeCount ?? optionalAttributes.length }} 项）：</span>
              <span
                v-for="attr in optionalAttributes.slice(0, 12)"
                :key="`optional-${attr.id}`"
                class="missing-chip optional"
                :title="attr.reason || `属性 ID ${attr.id}`"
              >{{ attr.name }}</span>
              <span v-if="optionalAttributes.length > 12" class="dim">等共 {{ optionalAttributes.length }} 项</span>
            </div>
          </section>

          <section class="detail-section blockers">
            <h3>发布阻断项</h3>
            <ul v-if="blockers.length" class="blocker-list">
              <li v-for="(reason, index) in blockers" :key="index" class="blocker-item">{{ reason }}</li>
            </ul>
            <div v-else class="dim">暂无发布阻断项（以发布前预检为准）</div>
          </section>

          <section v-if="media?.limited || card.mediaLimited" class="detail-section media-shortfall">
            <h3>图片 / 视频缺口</h3>
            <div class="media-facts">
              <span>图片：{{ media?.imageCount ?? 0 }} / {{ media?.imageTarget ?? 8 }} 张</span>
              <span v-if="media?.videoMissing ?? !media?.hasVideo">缺少视频</span>
              <span v-else>已有视频</span>
            </div>
            <p class="media-note">
              {{ media?.note || '图片/视频不足：图片/视频生成待接入影策，本次仅提示缺口' }}
            </p>
            <span class="pending-chip" title="当前不支持在采集箱内生成图片或视频">图片/视频生成待接入影策</span>
          </section>
        </template>
      </div>

      <footer class="dialog-foot">
        <button type="button" class="btn" @click="emit('close')">关闭</button>
        <button
          v-if="product"
          type="button"
          class="btn primary score-enrich-btn"
          @click="openRichEnrichment"
        >AI 丰富信息</button>
      </footer>
    </section>
  </div>
</template>

<style scoped>
.score-overlay{position:fixed;inset:0;z-index:1200;background:rgba(15,23,42,.42);display:flex;align-items:center;justify-content:center;padding:24px}
.content-score-dialog{width:min(820px,94vw);max-height:88vh;background:#fff;border-radius:10px;box-shadow:0 18px 48px rgba(15,23,42,.22);display:flex;flex-direction:column;overflow:hidden;outline:none}
.dialog-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;padding:16px 20px;border-bottom:1px solid #ebeef5}
.head-text{min-width:0}
.dialog-head h2{margin:0;font-size:17px;font-weight:700;color:#1f2d3d}
.product-title{margin:4px 0 0;font-size:12px;color:#8492a6;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:650px}
.icon-close{border:0;background:transparent;color:#8492a6;cursor:pointer;padding:4px;border-radius:4px;display:inline-flex}
.icon-close:hover{background:#f2f4f7;color:#1f2d3d}
.dialog-body{padding:18px 20px;overflow:auto;flex:1;min-height:0}
.state{padding:28px 8px;text-align:center;color:#8492a6;font-size:13px}
.state.error{color:#e64545}
.score-hero{display:flex;align-items:center;gap:18px;margin-bottom:12px}
.hero-score-line{display:flex;align-items:baseline;gap:6px;flex-wrap:wrap}
.hero-score{font-size:30px;font-weight:800;font-variant-numeric:tabular-nums;line-height:1.1}
.hero-score.tone-low{color:#c73535}
.hero-score.tone-mid{color:#d98200}
.hero-score.tone-high{color:#16803c}
.hero-max{font-size:13px;color:#8492a6}
.grade-pill{margin-left:6px;padding:2px 9px;border-radius:10px;font-size:12px;font-weight:600;background:#f4f4f5;color:#606266}
.grade-pill.tone-low{background:#fef0f0;color:#c73535}
.grade-pill.tone-mid{background:#fdf6ec;color:#b36b00}
.grade-pill.tone-high{background:#f0f9eb;color:#16803c}
.hero-sub{font-size:13px;color:#5a6a7d;margin-top:4px}
.preview-version{font-size:11px;color:#a3aebd;margin-top:3px}
.score-note{padding:9px 12px;border-radius:6px;background:#f4f8ff;color:#365a8f;font-size:12px;line-height:1.6;border:1px solid #e1ecff;margin-bottom:10px}
.schema-warning{padding:9px 12px;border-radius:6px;background:#fdf6ec;color:#9a5b00;font-size:12px;border:1px solid #faecd8;margin-bottom:12px}
.schema-hint{margin-left:6px;color:#b07a26}
.group-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:12px 0}
@media (max-width:700px){.group-grid{grid-template-columns:1fr}}
.score-group{border:1px solid #e4e8ee;border-radius:8px;padding:12px;background:#fafbfc;min-width:0}
.group-head{display:flex;align-items:baseline;justify-content:space-between;gap:8px}
.group-name{font-size:13px;font-weight:600;color:#1f2d3d}
.group-points{font-size:12px;color:#8492a6;white-space:nowrap}
.group-points strong{font-size:15px;color:#1f2d3d;font-variant-numeric:tabular-nums}
.group-bar{height:6px;border-radius:3px;background:#e8edf5;overflow:hidden;margin:8px 0 4px}
.group-bar-fill{display:block;height:100%;border-radius:3px;background:#4b8bf5;transition:width .25s ease}
.group-percent{font-size:11px;color:#8492a6;margin-bottom:8px}
.gap-list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:6px}
.gap-item{font-size:11.5px;line-height:1.5;color:#5a6a7d;background:#fff;border:1px solid #ebeef5;border-radius:5px;padding:6px 7px}
.gap-item.manual{border-style:dashed}
.gap-label{display:block}
.gap-delta{display:inline-block;margin-top:3px;font-weight:700;color:#16803c;font-variant-numeric:tabular-nums}
.gap-blocked{display:block;margin-top:2px;color:#a3aebd;font-size:11px}
.gap-empty{font-size:12px;color:#a3aebd}
.gap-rich-entry{margin-top:6px;padding-top:6px;border-top:1px dashed #dbe7f7;display:flex;flex-direction:column;gap:5px}
.gap-rich-hint{font-size:11px;color:#5a6a7d;line-height:1.5}
.gap-rich-btn{align-self:flex-start;border:1px solid #b9d4f5;background:#f4f8ff;color:#1a73e8;border-radius:4px;padding:4px 9px;font-size:11.5px;cursor:pointer;line-height:1.4}
.gap-rich-btn:hover{background:#e8f1fe;border-color:#8fbaf5}
.text-rich-note{margin:-2px 0 12px;padding:8px 11px;border-radius:6px;background:#f8fafc;border:1px solid #e4e8ee;color:#6b7a8d;font-size:11.5px;line-height:1.6}
.detail-section{border-top:1px solid #f0f2f5;padding-top:12px;margin-top:12px}
.detail-section h3{margin:0 0 8px;font-size:13px;font-weight:700;color:#1f2d3d}
.attr-summary{font-size:12.5px;color:#5a6a7d;margin-bottom:8px}
.attr-summary strong{color:#1f2d3d}
.attr-missing{display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:7px;font-size:12px}
.missing-title{color:#8492a6}
.missing-chip{display:inline-flex;align-items:center;padding:2px 7px;border-radius:4px;background:#f4f4f5;color:#606266;font-size:11.5px}
.missing-chip.required{background:#fef0f0;color:#c73535}
.missing-chip.optional{background:#f4f8ff;color:#5a6a7d}
.attr-basis{margin:-2px 0 8px;line-height:1.5}
.attr-optional{display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin-top:8px;font-size:12px}
.blocker-list{margin:0;padding-left:18px;color:#c73535;font-size:12.5px;line-height:1.7}
.dim{color:#94a3b8;font-size:12px}
.media-facts{display:flex;gap:14px;flex-wrap:wrap;font-size:12.5px;color:#5a6a7d;margin-bottom:6px}
.media-note{margin:0 0 8px;font-size:12px;color:#8492a6;line-height:1.6}
.pending-chip{display:inline-flex;align-items:center;padding:3px 9px;border-radius:10px;background:#f4f4f5;color:#909399;font-size:11.5px;border:1px solid #ececf0}
.dialog-foot{display:flex;justify-content:flex-end;gap:8px;padding:12px 20px;border-top:1px solid #ebeef5;background:#fafbfc}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;border:1px solid #dcdfe6;background:#fff;border-radius:4px;padding:7px 14px;font-size:13px;color:#5a6a7d;cursor:pointer}
.btn:hover:not(:disabled){color:#1a73e8;border-color:#b9d4f5}
.btn.primary{background:#1a73e8;border-color:#1a73e8;color:#fff}
.btn.primary:hover:not(:disabled){background:#1558b0;border-color:#1558b0;color:#fff}
</style>
