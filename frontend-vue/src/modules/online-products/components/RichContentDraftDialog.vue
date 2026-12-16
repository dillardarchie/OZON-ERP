<script setup lang="ts">
/**
 * 富内容（副内容 11254）草稿预览与人工确认弹窗。
 *
 * - 打开按 draftId 调 GET /api/content-optimizer/drafts/{id}，展示加载/错误/重试。
 * - 只读预览：商品信息、状态/版本/哈希/校验、实际送模图清单、逐图俄语块、
 *   omitted/降级、桌面/移动简化版式、最终 JSON、模型与 usage。
 * - 确认调 POST /api/content-optimizer/drafts/{id}/confirm，带 version/contentHash/
 *   requestId/overwriteExisting；每次确认尝试只生成一次 requestId；禁止自动重发。
 * - 409 重新 GET 最新草稿且不重试；超时/未知提示人工刷新核对；取消/关闭不写线上。
 * - 线上已有 11254 时必须显式勾选确认覆盖（confirm 传 overwriteExisting=true）。
 */
import { computed, ref, watch } from 'vue'
import { Image as ImageIcon, Loader2, RefreshCw, X } from 'lucide-vue-next'

import {
  confirmRichContentDraft,
  fetchRichContentDraft,
  generateDraftRequestId,
  type RichContentDraftConfirmRequest,
  type RichContentDraftConfirmResult,
  type RichContentDraftDetail,
} from '../api/drafts'
import { buildRichDraftView } from '../utils/richDraft'

const props = defineProps<{ draftId: number | string }>()
const emit = defineEmits<{
  (e: 'close'): void
  (e: 'confirmed', payload: {
    draftId: number
    status: string
    taskId: string
    result: RichContentDraftConfirmResult
  }): void
}>()

const STATUS_TEXT: Record<string, string> = {
  pending_review: '富内容草稿待确认',
  pending_submission: '待平台确认',
  pending_readback: '已提交，待回读确认',
  submitted: '已提交，待回读确认',
  verified: '回读已确认',
  platform_normalized: '平台已改写，待人工核对',
  unknown: '提交结果未知',
  failed: '提交失败',
}

const loading = ref(false)
const loadError = ref('')
const detail = ref<RichContentDraftDetail | null>(null)
const previewMode = ref<'desktop' | 'mobile'>('desktop')
const overwriteAck = ref(false)
const submitting = ref(false)
const submitState = ref<'idle' | 'submitted' | 'unknown' | 'failed'>('idle')
const submitError = ref('')
const submitMessage = ref('')
const submitResult = ref<RichContentDraftConfirmResult | null>(null)
const conflictMessage = ref('')

const numericDraftId = computed(() => Number(props.draftId))
const view = computed(() => (detail.value ? buildRichDraftView(detail.value) : null))
const statusLabel = computed(() => {
  const status = view.value?.status || ''
  return STATUS_TEXT[status] || status || '未知状态'
})
const jsonText = computed(() => JSON.stringify(view.value?.document ?? null, null, 2))
const overwriteWarning = computed(() => {
  const current = view.value
  if (!current?.needsOverwrite) return ''
  const rich = current.originalRich
  const state = rich.exists
    ? `线上已有 11254 富内容（状态：${rich.status || '存在'}${rich.valid ? '，有效' : '，无效或损坏'}）`
    : '当前草稿标记需要显式覆盖线上已有 11254 富内容'
  return `${state}，默认保护不覆盖。确认提交会显式覆盖线上 11254，普通描述 4191 等其它字段保持不变。`
})
const confirmLocked = computed(() => submitState.value === 'submitted' || submitState.value === 'unknown')
const canConfirmNow = computed(() => {
  if (!view.value || loading.value || submitting.value) return false
  if (!view.value.canConfirm || confirmLocked.value) return false
  if (!view.value.validation.valid) return false
  if (view.value.needsOverwrite && !overwriteAck.value) return false
  return true
})
const confirmButtonText = computed(() => {
  if (submitting.value) return '提交中…'
  if (submitState.value === 'submitted') return '已提交，待回读确认'
  if (submitState.value === 'unknown') return '提交结果未知'
  if (!view.value) return '确认并提交'
  if (!view.value.canConfirm) return '当前状态不可确认'
  if (view.value.needsOverwrite && !overwriteAck.value) return '请先勾选确认覆盖 11254'
  return '确认并提交 Ozon（仅富内容 11254）'
})

function resetSubmitState(): void {
  submitState.value = 'idle'
  submitError.value = ''
  submitMessage.value = ''
  submitResult.value = null
}

async function loadDraft(): Promise<void> {
  const id = numericDraftId.value
  if (!Number.isInteger(id) || id <= 0) {
    detail.value = null
    loadError.value = '草稿编号无效，无法读取预览。'
    return
  }
  loading.value = true
  loadError.value = ''
  try {
    const data = await fetchRichContentDraft(id)
    detail.value = data
    overwriteAck.value = false
  } catch (error) {
    detail.value = null
    loadError.value = (error as Error)?.message || '草稿读取失败，请稍后重试。'
  } finally {
    loading.value = false
  }
}

async function refreshLatest(options: { preserveConflict?: boolean } = {}): Promise<void> {
  const preserved = options.preserveConflict ? conflictMessage.value : ''
  if (!options.preserveConflict) conflictMessage.value = ''
  resetSubmitState()
  overwriteAck.value = false
  await loadDraft()
  if (preserved) conflictMessage.value = preserved
}

async function submitDraft(): Promise<void> {
  const current = view.value
  if (!current || !detail.value || submitting.value || !canConfirmNow.value) return
  const draftId = numericDraftId.value
  submitting.value = true
  submitError.value = ''
  conflictMessage.value = ''
  submitMessage.value = ''
  submitResult.value = null
  const payload: RichContentDraftConfirmRequest = {
    version: current.version,
    contentHash: current.contentHash,
    requestId: generateDraftRequestId(),
    overwriteExisting: current.needsOverwrite ? true : false,
  }
  try {
    const result = await confirmRichContentDraft(draftId, payload)
    const status = String(result?.status || '')
    submitResult.value = result
    if (['submitted', 'pending_readback', 'verified', 'platform_normalized'].includes(status)) {
      submitState.value = 'submitted'
      submitMessage.value = result.message || '已提交，待回读确认'
      emit('confirmed', {
        draftId,
        status,
        taskId: String(result.taskId || ''),
        result,
      })
    } else if (status === 'failed') {
      submitState.value = 'failed'
      submitError.value = result.message || '提交失败，未写入 Ozon；请核对后刷新最新草稿。'
    } else if (status === 'unknown' || status === 'submitting') {
      submitState.value = 'unknown'
      submitMessage.value = status === 'unknown'
        ? '提交结果未知，请稍后刷新核对'
        : (result.message || '提交处理中，请稍后刷新核对')
    } else {
      submitState.value = 'unknown'
      submitMessage.value = result.message || '提交结果未知，请稍后刷新核对'
    }
  } catch (error) {
    const err = error as Error & { status?: number }
    const status = typeof err.status === 'number' ? err.status : undefined
    if (status === 409) {
      conflictMessage.value = `草稿冲突：${err.message || '草稿版本或内容摘要已过期'}。已重新加载最新草稿，未自动重试提交。`
      await refreshLatest({ preserveConflict: true })
    } else if (status !== undefined && status >= 400 && status < 500) {
      submitState.value = 'failed'
      submitError.value = err.message || `提交被拒绝（HTTP ${status}）`
    } else {
      // 无 HTTP 状态（超时/断网）或 5xx：结果未知，禁止自动重发。
      submitState.value = 'unknown'
      submitMessage.value = '提交结果未知，请稍后刷新核对'
      submitError.value = err.message ? `详情：${err.message}` : ''
    }
  } finally {
    submitting.value = false
  }
}

function closeDialog(): void {
  if (submitting.value) return
  emit('close')
}

watch(
  () => props.draftId,
  () => {
    conflictMessage.value = ''
    resetSubmitState()
    overwriteAck.value = false
    previewMode.value = 'desktop'
    void loadDraft()
  },
  { immediate: true },
)
</script>

<template>
  <div class="draft-mask" @click.self="closeDialog">
    <section class="draft-dialog" role="dialog" aria-modal="true" aria-label="富内容草稿预览与确认">
      <header class="draft-head">
        <div class="draft-head-icon" aria-hidden="true"><ImageIcon :size="17" /></div>
        <div class="draft-head-copy">
          <h2>富内容草稿预览与确认</h2>
          <p>草稿 #{{ draftId }} · 仅预览，不会自动写入 Ozon 线上 11254</p>
        </div>
        <button type="button" class="draft-close" aria-label="关闭草稿预览" :disabled="submitting" @click="closeDialog">
          <X :size="16" />
        </button>
      </header>

      <div class="draft-body">
        <div v-if="loading" class="draft-loading" role="status">
          <Loader2 :size="16" class="spin" />
          <span>正在加载草稿…</span>
        </div>

        <div v-else-if="loadError" class="draft-load-error" role="alert">
          <p v-if="conflictMessage" class="notice conflict">{{ conflictMessage }}</p>
          <p>{{ loadError }}</p>
          <button type="button" class="btn" data-action="retry-load" :disabled="loading" @click="refreshLatest()">重试</button>
        </div>

        <template v-else-if="view">
          <section class="draft-section draft-summary">
            <div class="meta-grid">
              <div class="meta-item">
                <span>商品</span>
                <b>{{ view.productTitle }}</b>
                <small v-if="view.item.id">商品 ID：{{ view.item.id }}</small>
                <small v-if="view.item.offerId || view.item.sku">货号 {{ view.item.offerId || '—' }} · SKU {{ view.item.sku || '—' }}</small>
              </div>
              <div class="meta-item">
                <span>草稿状态</span>
                <b data-test="draft-status">{{ statusLabel }}</b>
                <small>{{ view.status }}</small>
              </div>
              <div class="meta-item">
                <span>版本</span>
                <b data-test="draft-version">v{{ view.version }}</b>
                <small v-if="detail?.createdAt">创建：{{ detail.createdAt }}</small>
              </div>
              <div class="meta-item">
                <span>contentHash</span>
                <code class="hash-code" data-test="content-hash">{{ view.contentHash || '—' }}</code>
                <small v-if="view.sourceHash">sourceHash：{{ view.sourceHash }}</small>
              </div>
            </div>
          </section>

          <section class="draft-section validation-section">
            <h3>校验结果</h3>
            <div class="validation-line">
              <span class="tag" :class="view.validation.valid ? 'valid' : 'invalid'">
                {{ view.validation.valid ? '校验通过' : '校验未通过' }}
              </span>
              <span>布局：{{ view.validation.layout }}</span>
              <span v-if="view.validation.schema">Schema：{{ view.validation.schema }}</span>
              <span>图文块：{{ view.validation.blockCount }}</span>
            </div>
            <ul v-if="view.validation.messages.length" class="validation-list">
              <li v-for="(message, index) in view.validation.messages" :key="index">{{ message }}</li>
            </ul>
            <p v-else-if="!view.validation.valid" class="muted">
              校验未通过：草稿存在无效内容或缺口，请核对说明后重新生成。
            </p>
            <p v-if="!view.confirmed && !view.canConfirm && view.status !== 'pending_review'" class="muted">
              当前草稿状态为 {{ statusLabel }}，不可再次确认提交。
            </p>
          </section>

          <section v-if="view.needsOverwrite" class="draft-section overwrite-warning" role="alert" data-test="overwrite-warning">
            <h3>已有 11254 保护 / 显式覆盖</h3>
            <p>{{ overwriteWarning }}</p>
            <p v-if="view.originalRich.reason"><b>线上状态说明：</b>{{ view.originalRich.reason }}</p>
            <p v-if="view.overwriteRequested" class="muted">此草稿生成时已记录 overwriteRequested=true；确认提交仍会覆盖线上 11254。</p>
            <label class="overwrite-ack">
              <input
                v-model="overwriteAck"
                type="checkbox"
                data-test="overwrite-ack"
                :disabled="submitting || confirmLocked"
              />
              <span>我已知晓：确认提交将显式覆盖线上已有 11254 富内容（overwriteExisting=true），请先备份且不可自动撤销。</span>
            </label>
          </section>

          <section class="draft-section delivered-section">
            <h3>实际送模图清单（{{ view.deliveredImages.length }} 张）</h3>
            <p v-if="!view.deliveredImages.length" class="muted">未实际送模图片（使用文本降级生成）。</p>
            <ol v-else class="delivered-list">
              <li v-for="image in view.deliveredImages" :key="image.imageId" class="delivered-item">
                <span class="delivered-order">#{{ image.index }}</span>
                <img v-if="image.previewUrl" class="delivered-thumb" :src="image.previewUrl" :alt="`送模图 ${image.index}`" />
                <div class="delivered-meta">
                  <b>{{ image.imageId }}</b>
                  <small class="break-all">{{ image.originalUrl || '—' }}</small>
                  <small v-if="image.mime || image.bytes">{{ image.mime || 'unknown' }}<template v-if="image.bytes"> · {{ image.bytes }} B</template></small>
                </div>
              </li>
            </ol>
            <div v-if="view.excludedImages.length" class="excluded-list">
              <small>未送入模型的原图 {{ view.excludedImages.length }} 张：</small>
              <ul>
                <li v-for="(item, index) in view.excludedImages" :key="index">
                  {{ item.reason || '未说明原因' }}<template v-if="item.originalUrl"> · {{ item.originalUrl }}</template>
                </li>
              </ul>
            </div>
            <p v-if="view.selection.notes.length" class="selection-notes">{{ view.selection.notes.join('；') }}</p>
          </section>

          <section class="draft-section blocks-section">
            <h3>逐图图文块（{{ view.blocks.length }}）</h3>
            <article v-for="block in view.blocks" :key="block.index" class="draft-block">
              <img v-if="block.imageUrl" class="block-image" :src="block.imageUrl" :alt="block.title || `图文块 ${block.index}`" />
              <div class="block-copy">
                <div class="block-head">
                  <span>#{{ block.index }}<template v-if="block.imageId"> · 图片 {{ block.imageId }}</template></span>
                  <span v-if="block.role">{{ block.role }}</span>
                </div>
                <h4 class="block-title">{{ block.title || '（缺少标题）' }}</h4>
                <p class="block-text">{{ block.text || '（缺少正文）' }}</p>
                <small v-if="block.factIds.length">依据：{{ block.factIds.join(', ') }}</small>
              </div>
            </article>
            <p v-if="!view.blocks.length" class="muted">草稿没有可展示的图文块（可能未生成或已被省略）。</p>
            <div v-if="view.omitted.length" class="omitted-list">
              <h4>被模型省略的送模图（{{ view.omitted.length }}）</h4>
              <ul>
                <li v-for="item in view.omitted" :key="item.imageId">{{ item.imageId }}：{{ item.reason || '未说明原因' }}</li>
              </ul>
            </div>
          </section>

          <section class="draft-section model-section">
            <h3>模型与用量</h3>
            <div class="kv-grid">
              <span>Provider</span><b>{{ view.model.provider || '—' }}</b>
              <span>模型</span><b>{{ view.model.model || '—' }}</b>
              <span>协议 / 提示词版本</span><b>{{ view.model.protocol || '—' }} / {{ view.model.promptVersion || '—' }}</b>
              <span>实际送模图数</span><b data-test="actual-image-count">{{ view.model.actualImageCount }}</b>
              <span>Token / Usage</span><b data-test="model-usage">{{ view.model.usageText }}</b>
              <span>是否降级</span>
              <b data-test="model-degraded">{{ view.model.degraded ? `是（${view.model.degradeReason}）` : '否' }}</b>
              <template v-if="view.model.fallbackCalls > 0">
                <span>回退调用次数</span><b>{{ view.model.fallbackCalls }}</b>
              </template>
              <template v-if="view.template.id || view.template.name">
                <span>水印模板</span><b>{{ view.template.name || `#${view.template.id}` }} {{ view.template.version }}</b>
              </template>
            </div>
          </section>

          <section class="draft-section preview-section">
            <div class="preview-head">
              <h3>简化版式预览</h3>
              <div class="preview-switch">
                <button
                  type="button"
                  :class="{ active: previewMode === 'desktop' }"
                  :aria-pressed="previewMode === 'desktop'"
                  data-action="preview-desktop"
                  @click="previewMode = 'desktop'"
                >桌面端预览</button>
                <button
                  type="button"
                  :class="{ active: previewMode === 'mobile' }"
                  :aria-pressed="previewMode === 'mobile'"
                  data-action="preview-mobile"
                  @click="previewMode = 'mobile'"
                >移动端预览</button>
              </div>
            </div>
            <p class="preview-note">预览效果，非 Ozon 最终渲染（{{ view.validation.layout }} 布局）</p>
            <div class="draft-preview" :class="[previewMode, view.validation.layout]" :data-preview-mode="previewMode">
              <div
                v-for="block in view.blocks"
                :key="block.index"
                class="preview-block"
                :class="{ reverse: previewMode === 'desktop' && (block.reverse ?? (block.index % 2 === 0)) }"
              >
                <div v-if="block.imageUrl" class="preview-image">
                  <img
                    :src="previewMode === 'mobile' ? (block.mobileUrl || block.imageUrl) : block.imageUrl"
                    :alt="block.title || `预览图 ${block.index}`"
                  />
                </div>
                <div class="preview-copy">
                  <h4>{{ block.title }}</h4>
                  <p>{{ block.text }}</p>
                </div>
              </div>
              <p v-if="!view.blocks.length" class="muted">没有可预览的图文块。</p>
            </div>
          </section>

          <section class="draft-section json-section">
            <details>
              <summary>最终富内容 JSON（只读）</summary>
              <pre class="draft-json" data-test="draft-json">{{ jsonText }}</pre>
            </details>
          </section>

          <div v-if="conflictMessage" class="notice conflict" role="alert" data-notice="conflict">{{ conflictMessage }}</div>
          <div v-if="submitState === 'submitted'" class="notice success" role="status" data-notice="submitted">
            已提交，待回读确认<template v-if="submitMessage"> · {{ submitMessage }}</template>
            <small v-if="submitResult?.taskId">Ozon 任务号：{{ submitResult.taskId }}</small>
          </div>
          <div v-else-if="submitState === 'unknown'" class="notice unknown" role="alert" data-notice="unknown">
            {{ submitMessage || '提交结果未知，请稍后刷新核对' }}
            <small v-if="submitError">{{ submitError }}</small>
          </div>
          <div v-else-if="submitState === 'failed' && submitError" class="notice error" role="alert" data-notice="error">
            {{ submitError }}
          </div>
        </template>
      </div>

      <footer class="draft-foot">
        <span class="draft-foot-note">取消或关闭不会调用确认接口，也不会修改线上 11254。</span>
        <button type="button" class="btn" data-action="cancel" :disabled="submitting" @click="closeDialog">取消</button>
        <button
          type="button"
          class="btn"
          data-action="refresh"
          :disabled="loading || submitting"
          @click="refreshLatest()"
        >
          <RefreshCw :size="13" :class="{ spin: loading }" /> 刷新最新草稿
        </button>
        <button
          type="button"
          class="btn primary"
          data-action="confirm"
          :disabled="!canConfirmNow"
          @click="submitDraft"
        >
          <Loader2 v-if="submitting" :size="13" class="spin" />
          {{ confirmButtonText }}
        </button>
      </footer>
    </section>
  </div>
</template>

<style scoped>
.draft-mask{position:fixed;inset:0;background:#0f172a66;display:flex;align-items:center;justify-content:center;z-index:260;padding:12px}
.draft-dialog{width:min(960px,100%);max-height:calc(100dvh - 24px);background:#fff;border-radius:12px;display:flex;flex-direction:column;color:#10192b;font-size:13px;box-shadow:0 16px 44px #13223a26;overflow:hidden}
.draft-head{display:flex;align-items:flex-start;gap:12px;padding:16px 20px;border-bottom:1px solid #e7edf6;flex-shrink:0}
.draft-head-icon{color:#2464ff;background:#e3edff;border-radius:9px;display:grid;place-items:center;width:36px;height:36px;flex:none}
.draft-head-copy{flex:1;min-width:0}
.draft-head-copy h2{font-size:15px;font-weight:750;margin:0 0 2px}
.draft-head-copy p{font-size:11px;color:#7e8fa8;margin:0}
.draft-close{border:0;background:none;color:#899ab2;cursor:pointer;padding:5px;display:grid;place-items:center}
.draft-close:disabled{opacity:.45;cursor:default}
.draft-body{padding:14px 20px;overflow:auto;min-height:0;display:flex;flex-direction:column;gap:12px}
.draft-loading,.draft-load-error{display:flex;align-items:center;gap:8px;padding:24px 8px;color:#536785}
.draft-load-error{flex-direction:column;align-items:flex-start;color:#b3261e}
.draft-load-error p{margin:0}
.draft-section{border:1px solid #e4ebf5;border-radius:9px;padding:10px 12px;background:#fbfdff}
.draft-section h3{margin:0 0 8px;font-size:13px;font-weight:700;color:#1c2d48}
.meta-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px 16px}
.meta-item{display:flex;flex-direction:column;gap:2px;min-width:0}
.meta-item span{font-size:11px;color:#7e8fa8}
.meta-item b{font-size:13px;color:#10192b;overflow-wrap:anywhere}
.meta-item small{font-size:11px;color:#6c7f99;overflow-wrap:anywhere}
.hash-code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px;color:#344766;overflow-wrap:anywhere;word-break:break-all}
.validation-line{display:flex;flex-wrap:wrap;gap:6px 12px;align-items:center;color:#3b4d69;font-size:12px}
.tag{display:inline-block;border-radius:4px;padding:1px 6px;font-size:11px;background:#eaf0f7;color:#516079}
.tag.valid{background:#e8f6ee;color:#176641}
.tag.invalid{background:#fff0ec;color:#a8321b}
.validation-list{margin:6px 0 0;padding-left:18px;color:#8a5308;font-size:12px;line-height:1.55}
.muted{color:#7c8da6;font-size:12px;margin:4px 0 0}
.overwrite-warning{border-color:#efc0c0;background:#fff5f2}
.overwrite-warning h3{color:#a8321b}
.overwrite-warning p{margin:0 0 6px;color:#8c3520;line-height:1.55}
.overwrite-ack{display:flex;align-items:flex-start;gap:7px;color:#7a2b18;font-weight:600;line-height:1.5;cursor:pointer}
.overwrite-ack input{margin-top:2px;accent-color:#c42b2b}
.delivered-list{list-style:none;margin:0;padding:0;display:grid;gap:8px}
.delivered-item{display:flex;align-items:flex-start;gap:9px;padding:6px;border:1px solid #e7eef7;border-radius:7px;background:#fff}
.delivered-order{font-weight:700;color:#2464ff;min-width:26px}
.delivered-thumb{width:46px;height:46px;object-fit:cover;border-radius:6px;border:1px solid #dce6f4;background:#f2f6fb;flex:none}
.delivered-meta{display:flex;flex-direction:column;gap:2px;min-width:0}
.delivered-meta b{font-size:12px}
.delivered-meta small{font-size:11px;color:#6c7f99;line-height:1.4}
.break-all{word-break:break-all}
.excluded-list{margin-top:8px;color:#7c8da6;font-size:11px}
.excluded-list ul{margin:4px 0 0;padding-left:18px}
.selection-notes{margin:7px 0 0;color:#536785;font-size:12px}
.draft-block{display:flex;gap:10px;padding:8px;border:1px solid #e7eef7;border-radius:8px;background:#fff}
.draft-block + .draft-block{margin-top:8px}
.block-image{width:76px;height:76px;object-fit:cover;border-radius:6px;border:1px solid #dce6f4;flex:none;background:#f2f6fb}
.block-copy{min-width:0;flex:1}
.block-head{display:flex;justify-content:space-between;gap:8px;color:#7e8fa8;font-size:11px}
.block-title{margin:2px 0 4px;font-size:13px;color:#10192b}
.block-text{margin:0;font-size:12px;line-height:1.55;color:#344766;white-space:pre-wrap;overflow-wrap:anywhere}
.block-copy small{display:block;margin-top:4px;color:#7c8da6}
.omitted-list{margin-top:10px;padding-top:8px;border-top:1px dashed #dbe4f0}
.omitted-list h4{margin:0 0 4px;font-size:12px;color:#a56810}
.omitted-list ul{margin:0;padding-left:18px;color:#7c5a18;font-size:12px}
.kv-grid{display:grid;grid-template-columns:130px minmax(0,1fr);gap:5px 12px;font-size:12px}
.kv-grid span{color:#7e8fa8}
.kv-grid b{font-weight:600;color:#263951;overflow-wrap:anywhere;word-break:break-word}
.preview-head{display:flex;justify-content:space-between;align-items:center;gap:8px}
.preview-head h3{margin:0}
.preview-switch{display:inline-flex;border:1px solid #ced9e8;border-radius:7px;overflow:hidden}
.preview-switch button{border:0;background:#fff;padding:4px 10px;font-size:12px;color:#516079;cursor:pointer}
.preview-switch button.active{background:#2464ff;color:#fff}
.preview-note{margin:6px 0 8px;color:#a56810;font-size:12px;font-weight:600}
.draft-preview{border:1px solid #dbe5f5;border-radius:8px;background:#fff;padding:10px;display:grid;gap:10px}
.draft-preview.mobile{max-width:375px;margin:0 auto;background:#f7f9fd}
.preview-block{display:flex;gap:12px;align-items:center}
.preview-block.reverse{flex-direction:row-reverse}
.draft-preview.mobile .preview-block,.draft-preview.mobile .preview-block.reverse{flex-direction:column;align-items:stretch;gap:6px}
.preview-image{flex:0 0 128px}
.draft-preview.mobile .preview-image{flex:none}
.preview-image img{display:block;width:100%;height:128px;object-fit:cover;border-radius:6px;background:#eef3fa}
.preview-copy{flex:1;min-width:0}
.preview-copy h4{margin:0 0 4px;font-size:13px;color:#10192b}
.preview-copy p{margin:0;font-size:12px;line-height:1.55;color:#344766;white-space:pre-wrap;overflow-wrap:anywhere}
.json-section details summary{cursor:pointer;color:#2464ff;font-size:12px;font-weight:600}
.draft-json{margin:8px 0 0;max-height:220px;overflow:auto;padding:8px;border:1px solid #dce6f4;border-radius:6px;background:#f6f8fc;font-size:11px;line-height:1.5;white-space:pre-wrap;word-break:break-all}
.notice{border:1px solid #d5deea;border-radius:8px;padding:8px 10px;font-size:12px;line-height:1.55}
.notice small{display:block;margin-top:3px;color:inherit;opacity:.85}
.notice.conflict{background:#fff3d8;border-color:#edd29e;color:#83520b}
.notice.success{background:#eef9f1;border-color:#b7e2c6;color:#1f6b3d}
.notice.unknown{background:#fff3d8;border-color:#edd29e;color:#83520b}
.notice.error{background:#fff1f1;border-color:#efc0c0;color:#a82b2b}
.draft-foot{flex-shrink:0;padding:11px 20px 13px;border-top:1px solid #e7edf6;display:flex;align-items:center;justify-content:flex-end;gap:8px;flex-wrap:wrap}
.draft-foot-note{margin-right:auto;color:#7e8fa8;font-size:11px}
.btn{min-height:32px;padding:5px 12px;border:1px solid #dce5f4;border-radius:8px;background:#fff;font-size:12px;font-weight:650;color:#344766;display:inline-flex;align-items:center;justify-content:center;gap:5px;cursor:pointer}
.btn.primary{background:#2464ff;border-color:#2464ff;color:#fff;min-width:126px}
.btn:disabled{opacity:.58;cursor:default}
.spin{animation:spin 1s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
@media(max-width:640px){.draft-head,.draft-body,.draft-foot{padding-left:12px;padding-right:12px}.meta-grid{grid-template-columns:1fr}.kv-grid{grid-template-columns:1fr}.draft-foot-note{flex-basis:100%}}
@media(prefers-reduced-motion:reduce){.spin{animation:none}}
</style>
