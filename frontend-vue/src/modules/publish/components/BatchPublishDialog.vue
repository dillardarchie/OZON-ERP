<script setup lang="ts">
/**
 * 共享「多店铺智能发布」弹窗（智选商品 / 采集箱共用）。
 *
 * 打开时实时拉取 `GET /api/publish/stores-publish-options`（无缓存，带刷新按钮）；
 * 支持配额上满 / 平均分配 / 全量铺货 / 手动微调 4 种分配模式、逐店仓库与初始库存。
 * 实际发布 API 由父组件通过 `submitHandler` 注入（智选走 /api/selection/assets/publish，
 * 采集箱按 target 走 /api/publish），弹窗只负责收集/校验/构造 targets 与展示结果。
 */
import { computed, ref, watch } from 'vue'
import { AlertTriangle, Layers, RefreshCw, SlidersHorizontal, UploadCloud, X, Zap } from 'lucide-vue-next'
import { toast } from '@/shared/toast'
import {
  buildPublishTargets,
  computeTotalPlanned,
  computeUnallocatedRemaining,
  countCheckedStores,
  fetchPublishStoreOptions,
  hasOverQuotaWarning,
  isOverAllocated,
  mapStorePublishOptions,
  normalizeStockValue,
  recalculateAllocation,
  validatePublishAllocation,
  type AllocationMode,
  type BatchPublishOutcome,
  type BatchPublishPayload,
  type StorePublishOption,
} from '../composables/usePublishStores'

const props = withDefaults(defineProps<{
  visible: boolean
  itemIds: string[]
  title?: string
  badge?: string
  submitText?: string
  submitHandler: (payload: BatchPublishPayload) => Promise<BatchPublishOutcome | void> | BatchPublishOutcome | void
}>(), {
  itemIds: () => [],
  title: '批量发布至 Ozon',
  badge: '多店铺智能上架',
  submitText: '确定上架',
})

const emit = defineEmits<{
  (e: 'update:visible', value: boolean): void
  (e: 'submitted', outcome: BatchPublishOutcome): void
  (e: 'close'): void
  (e: 'submit-error', error: unknown): void
}>()

const publishMode = ref<AllocationMode>('quota_fill')
const storeOptions = ref<StorePublishOption[]>([])
const loadingOptions = ref(false)
const optionsError = ref('')
const submitting = ref(false)
let loadSeq = 0

const ids = computed(() => (props.itemIds || []).filter(Boolean))
const itemCount = computed(() => ids.value.length)

const allStoresChecked = computed({
  get: () => storeOptions.value.length > 0 && storeOptions.value.every((s) => s.checked),
  set: (val: boolean) => {
    storeOptions.value.forEach((s) => { s.checked = val })
    recalculateAllocation(storeOptions.value, publishMode.value, itemCount.value)
  },
})

const checkedStoreCount = computed(() => countCheckedStores(storeOptions.value))
const totalPlanned = computed(() => computeTotalPlanned(storeOptions.value, publishMode.value, itemCount.value))
const unallocatedRemaining = computed(() => computeUnallocatedRemaining(storeOptions.value, publishMode.value, itemCount.value))
const overAllocated = computed(() => isOverAllocated(storeOptions.value, publishMode.value, itemCount.value))
const overQuotaWarning = computed(() => hasOverQuotaWarning(storeOptions.value))
const submitButtonText = computed(() => `${props.submitText} (${totalPlanned.value} 款 · ${checkedStoreCount.value} 店)`)
const submitDisabled = computed(() => (
  submitting.value || loadingOptions.value || !checkedStoreCount.value || totalPlanned.value === 0 || overAllocated.value
))

function allocate() {
  recalculateAllocation(storeOptions.value, publishMode.value, itemCount.value)
}

async function loadOptions() {
  const seq = ++loadSeq
  loadingOptions.value = true
  optionsError.value = ''
  try {
    const raw = await fetchPublishStoreOptions()
    if (seq !== loadSeq) return
    storeOptions.value = mapStorePublishOptions(raw)
    allocate()
  } catch (e) {
    if (seq !== loadSeq) return
    storeOptions.value = []
    optionsError.value = (e as Error).message || '拉取店铺信息失败'
  } finally {
    if (seq === loadSeq) loadingOptions.value = false
  }
}

function refreshOptions() {
  if (loadingOptions.value || submitting.value) return
  void loadOptions()
}

function handleModeChange(mode: AllocationMode) {
  publishMode.value = mode
  allocate()
}

function onStoreCheckChanged() {
  allocate()
}

function requestClose() {
  if (submitting.value) return
  emit('update:visible', false)
  emit('close')
}

watch(
  () => props.visible,
  (visible) => {
    if (!visible) return
    publishMode.value = 'quota_fill'
    storeOptions.value = []
    optionsError.value = ''
    void loadOptions()
  },
  { immediate: true },
)

watch(itemCount, () => {
  if (props.visible) allocate()
})

async function confirmPublish() {
  if (submitting.value) return
  const currentIds = ids.value
  if (!currentIds.length) return
  const validation = validatePublishAllocation(storeOptions.value, publishMode.value, currentIds)
  if (validation) {
    toast(validation, 'error')
    return
  }
  const targets = buildPublishTargets(storeOptions.value, publishMode.value, currentIds)
  submitting.value = true
  try {
    const outcome = (await props.submitHandler({ mode: publishMode.value, targets })) || { ok: true }
    if (outcome.message) {
      const level = outcome.level || (outcome.ok ? (outcome.partial ? 'warning' : 'success') : 'error')
      toast(outcome.message, level)
    }
    emit('submitted', outcome)
    if (outcome.close ?? outcome.ok) {
      emit('update:visible', false)
    }
  } catch (e) {
    const error = e as Error
    toast(error?.message || '提交失败', 'error')
    emit('submit-error', e)
  } finally {
    submitting.value = false
  }
}

/** 行内库存 input 高亮：填了库存但该店没有可用仓库。 */
function stockNeedsWarehouse(store: StorePublishOption) {
  return normalizeStockValue(store.stock) !== null && store.warehouseId === ''
}
</script>

<template>
  <teleport to="body">
    <div v-if="visible" class="mask" @click.self="requestClose">
      <section class="dialog publish-dialog-pro" role="dialog" aria-modal="true" :aria-label="title">
        <header class="pub-header">
          <div class="pub-title-group">
            <span class="pub-badge">{{ badge }}</span>
            <h2>{{ title }}</h2>
          </div>
          <div class="pub-header-actions">
            <button
              type="button"
              class="button pub-refresh-btn"
              :disabled="loadingOptions || submitting"
              @click="refreshOptions"
            >
              <RefreshCw :size="14" :class="{ spin: loadingOptions }" />
              <span>刷新</span>
            </button>
            <button type="button" class="button icon-btn" aria-label="关闭" :disabled="submitting" @click="requestClose">
              <X :size="18" />
            </button>
          </div>
        </header>

        <!-- 模式切换 Segmented Control -->
        <div class="mode-tabs">
          <button
            type="button"
            class="mode-tab"
            :class="{ active: publishMode === 'quota_fill' }"
            :disabled="submitting"
            @click="handleModeChange('quota_fill')"
          >
            <Zap :size="14" />
            <span>配额上满</span>
            <span class="tab-tag rec">推荐</span>
          </button>
          <button
            type="button"
            class="mode-tab"
            :class="{ active: publishMode === 'average' }"
            :disabled="submitting"
            @click="handleModeChange('average')"
          >
            <SlidersHorizontal :size="14" />
            <span>平均分配</span>
          </button>
          <button
            type="button"
            class="mode-tab"
            :class="{ active: publishMode === 'full_copy' }"
            :disabled="submitting"
            @click="handleModeChange('full_copy')"
          >
            <Layers :size="14" />
            <span>全量铺货</span>
          </button>
          <button
            type="button"
            class="mode-tab"
            :class="{ active: publishMode === 'manual' }"
            :disabled="submitting"
            @click="handleModeChange('manual')"
          >
            <span>手动微调</span>
          </button>
        </div>

        <!-- 汇总信息卡片 -->
        <div class="pub-summary-banner">
          <div class="sum-item">
            <span class="sum-lbl">已勾选商品</span>
            <span class="sum-val val-primary">{{ itemCount }} <small>款</small></span>
          </div>
          <div class="sum-divider"></div>
          <div class="sum-item">
            <span class="sum-lbl">计划上传</span>
            <span class="sum-val val-success">{{ totalPlanned }} <small>款</small></span>
          </div>
          <div class="sum-divider"></div>
          <div class="sum-item">
            <span class="sum-lbl">参与店铺</span>
            <span class="sum-val">{{ checkedStoreCount }} <small>家</small></span>
          </div>
          <div v-if="publishMode !== 'full_copy'" class="sum-divider"></div>
          <div v-if="publishMode !== 'full_copy'" class="sum-item">
            <span class="sum-lbl">剩余未分</span>
            <span class="sum-val val-muted">{{ unallocatedRemaining }} <small>款</small></span>
          </div>
        </div>

        <!-- 警告提示条 -->
        <div v-if="overAllocated" class="alert-strip danger">
          <AlertTriangle :size="15" />
          <span>分配总数 ({{ totalPlanned }}) 超过了已勾选商品数 ({{ itemCount }})，请减少分配数量。</span>
        </div>
        <div v-else-if="overQuotaWarning" class="alert-strip warning">
          <AlertTriangle :size="15" />
          <span>部分店铺分配数超过了今日剩余额度，提交后可能被 Ozon 官方阻断，建议切换至「配额上满」。</span>
        </div>
        <div v-if="optionsError" class="alert-strip danger" role="alert">
          <AlertTriangle :size="15" />
          <span>拉取店铺信息失败：{{ optionsError }}</span>
          <button type="button" class="link-btn" :disabled="loadingOptions" @click="refreshOptions">重试</button>
        </div>

        <!-- 店铺配置表格 -->
        <div class="pub-table-wrap">
          <table class="pub-table">
            <thead>
              <tr>
                <th style="width: 36px; text-align: center;">
                  <input type="checkbox" aria-label="全选店铺" v-model="allStoresChecked" :disabled="loadingOptions || submitting" />
                </th>
                <th>店铺名称</th>
                <th style="width: 150px;">发货仓库</th>
                <th style="width: 160px;">今日上品额度</th>
                <th style="width: 110px;">分配款数</th>
                <th style="width: 95px;">初始库存</th>
              </tr>
            </thead>
            <tbody>
              <tr v-if="loadingOptions">
                <td colspan="6" style="text-align: center; padding: 24px; color: #64748b;">
                  <span>正在拉取各店铺实时仓库与上品配额…</span>
                </td>
              </tr>
              <tr v-else-if="!storeOptions.length">
                <td colspan="6" style="text-align: center; padding: 24px; color: #94a3b8;">
                  <span>{{ optionsError ? '店铺信息加载失败，请点击刷新重试' : '暂无可用店铺，请前往店铺管理添加并授权' }}</span>
                </td>
              </tr>
              <tr v-for="s in storeOptions" :key="s.id" :class="{ disabled: !s.checked }">
                <td style="text-align: center;">
                  <input type="checkbox" :aria-label="`选择店铺 ${s.name}`" v-model="s.checked" :disabled="submitting" @change="onStoreCheckChanged" />
                </td>
                <td>
                  <div class="store-cell">
                    <span class="store-name">{{ s.name }}</span>
                    <span class="store-id-tag">{{ s.storeId }}</span>
                    <span class="store-cur-tag">{{ s.currency }}</span>
                  </div>
                </td>
                <td>
                  <select v-model="s.warehouseId" :disabled="!s.checked || submitting" class="mini-select" :aria-label="`${s.name} 发货仓库`">
                    <option v-for="w in s.warehouses" :key="w.warehouseId" :value="w.warehouseId">{{ w.name }}</option>
                    <option v-if="!s.warehouses.length" value="">暂无可用仓库</option>
                  </select>
                  <div v-if="s.warehouseError" class="field-err" :title="s.warehouseError">仓库获取失败：{{ s.warehouseError }}</div>
                </td>
                <td>
                  <div v-if="s.limits" class="limit-pill" :class="{ tight: s.limits.dailyRemain < 20, zero: s.limits.dailyRemain === 0 }">
                    <span>今日剩 <strong>{{ s.limits.dailyRemain }}</strong></span>
                    <small>/ 上限 {{ s.limits.dailyLimit }}</small>
                  </div>
                  <span v-else-if="s.limitError" class="limit-err" :title="s.limitError">无法读取额度：{{ s.limitError }}</span>
                  <span v-else class="limit-na">未配置 API 限制</span>
                </td>
                <td>
                  <div class="count-input-wrap">
                    <input
                      type="number"
                      min="0"
                      step="1"
                      v-model.number="s.count"
                      :disabled="!s.checked || publishMode === 'full_copy' || submitting"
                      class="mini-input"
                      :class="{ 'over-quota': s.limits && s.count > s.limits.dailyRemain }"
                      :aria-label="`${s.name} 分配款数`"
                    />
                  </div>
                </td>
                <td>
                  <input
                    type="number"
                    min="0"
                    step="1"
                    v-model.number="s.stock"
                    :disabled="!s.checked || submitting"
                    class="mini-input"
                    :class="{ 'over-quota': stockNeedsWarehouse(s) }"
                    :title="stockNeedsWarehouse(s) ? '填写了初始库存但未选择发货仓库；清空库存表示不设置库存' : '留空 = 不设置库存；数字（含 0）= 明确设置该库存'"
                    :aria-label="`${s.name} 初始库存`"
                  />
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="pub-notes">
          <span>💡 提示：不加水印直接上架将采用 Ozon 原 CDN 直发，零图床成本；已审核入库的商品将自动配置设定的库存件数。初始库存<strong>留空 = 不设置库存</strong>，填 <strong>0</strong> = 明确将库存设为 0（需先选择发货仓库）。</span>
        </div>

        <footer class="dialog-actions">
          <button type="button" class="button" :disabled="submitting" @click="requestClose">取消</button>
          <button
            type="button"
            class="button primary pub-submit-btn"
            :disabled="submitDisabled"
            @click="confirmPublish"
          >
            <UploadCloud :size="16" v-if="!submitting" />
            <span>{{ submitting ? '提交任务中…' : submitButtonText }}</span>
          </button>
        </footer>
      </section>
    </div>
  </teleport>
</template>

<style scoped>
.mask{position:fixed;inset:0;background:#1f2d3d8c;z-index:100;display:grid;place-items:center;padding:24px}
.dialog{width:min(560px,94vw);max-height:88vh;overflow:auto;background:white;border-radius:8px;padding:20px}
.button{display:inline-flex;align-items:center;justify-content:center;gap:6px;border:1px solid #dcdfe6;background:white;border-radius:4px;padding:7px 14px;font-size:13px;color:#5a6a7d;cursor:pointer;white-space:nowrap}
.button:hover:not(:disabled){color:#1a5fb4;border-color:#b9d4f5}
.button:disabled{opacity:.45;cursor:default}
.button.primary{background:#1a73e8;border-color:#1a73e8;color:white}
.button.primary:hover:not(:disabled){background:#1667d1;color:white}
.icon-btn{padding:5px 8px}
.pub-header-actions{display:flex;align-items:center;gap:8px}
.pub-refresh-btn{padding:5px 10px;font-size:12px}
.dialog-actions{display:flex;justify-content:flex-end;gap:10px;margin-top:16px}
.spin{animation:spin 1s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}

/* 多店铺智能上架高级弹窗样式 */
.publish-dialog-pro{width:min(860px,96vw);max-height:90vh;display:flex;flex-direction:column;padding:22px;background:#ffffff;border-radius:12px;box-shadow:0 20px 48px rgba(15,23,42,0.18)}
.pub-header{display:flex;align-items:center;justify-content:space-between;margin-bottom:16px;padding-bottom:12px;border-bottom:1px solid #edf2f7}
.pub-title-group{display:flex;align-items:center;gap:10px}
.pub-badge{background:linear-gradient(135deg,#e0edff,#d1e4ff);color:#1a73e8;font-size:11px;font-weight:600;padding:3px 8px;border-radius:6px;border:1px solid #c2dbff}
.pub-header h2{font-size:18px;font-weight:700;color:#1e293b;margin:0}

/* Segmented Control 模式切换栏 */
.mode-tabs{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;background:#f1f5f9;padding:4px;border-radius:8px;margin-bottom:14px}
.mode-tab{display:flex;align-items:center;justify-content:center;gap:6px;padding:8px 12px;border:none;background:transparent;border-radius:6px;color:#64748b;font-size:13px;font-weight:500;cursor:pointer;transition:all .18s ease}
.mode-tab:hover:not(:disabled){color:#0f172a;background:rgba(255,255,255,0.6)}
.mode-tab:disabled{opacity:.55;cursor:default}
.mode-tab.active{background:#ffffff;color:#1a73e8;font-weight:600;box-shadow:0 2px 6px rgba(0,0,0,0.06)}
.tab-tag.rec{background:#22c55e;color:#ffffff;font-size:10px;padding:1px 5px;border-radius:4px;font-weight:600}

/* 汇总数据卡片 */
.pub-summary-banner{display:flex;align-items:center;justify-content:space-around;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:10px 16px;margin-bottom:12px}
.sum-item{display:flex;flex-direction:column;align-items:center;gap:2px}
.sum-lbl{font-size:12px;color:#64748b}
.sum-val{font-size:18px;font-weight:700;color:#0f172a;background:none;border:none}
.sum-val small{font-size:11px;font-weight:400;color:#94a3b8;margin-left:2px}
.sum-val.val-primary{color:#2563eb}
.sum-val.val-success{color:#16a34a}
.sum-val.val-muted{color:#94a3b8}
.sum-divider{width:1px;height:24px;background:#e2e8f0}

/* 警示条 */
.alert-strip{display:flex;align-items:center;gap:8px;padding:8px 12px;border-radius:6px;font-size:12px;margin-bottom:12px;line-height:1.5}
.alert-strip.warning{background:#fffbeb;color:#b45309;border:1px solid #fef3c7}
.alert-strip.danger{background:#fef2f2;color:#b91c1c;border:1px solid #fee2e2}
.link-btn{border:0;background:none;color:#1a73e8;cursor:pointer;font-size:12px;padding:0;text-decoration:underline}
.link-btn:disabled{opacity:.5;cursor:default}

/* 店铺表格 */
.pub-table-wrap{border:1px solid #e2e8f0;border-radius:8px;overflow-x:auto;max-height:280px;overflow-y:auto;margin-bottom:10px}
.pub-table{width:100%;border-collapse:collapse;font-size:13px;text-align:left}
.pub-table thead{background:#f8fafc;position:sticky;top:0;z-index:2}
.pub-table th{padding:10px 12px;font-weight:600;color:#475569;border-bottom:1px solid #e2e8f0}
.pub-table td{padding:9px 12px;border-bottom:1px solid #f1f5f9;color:#334155;vertical-align:middle}
.pub-table tr:hover td{background:#fafafa}
.pub-table tr.disabled td{opacity:.45;background:#fcfcfc}

.store-cell{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.store-name{font-weight:600;color:#1e293b}
.store-id-tag{font-size:11px;color:#64748b;background:#f1f5f9;padding:1px 5px;border-radius:3px}
.store-cur-tag{font-size:10px;color:#0284c7;background:#e0f2fe;padding:1px 4px;border-radius:3px}

.mini-select,.mini-input{border:1px solid #cbd5e1;border-radius:4px;padding:5px 8px;font-size:12px;color:#1e293b;background:#ffffff;width:100%;box-sizing:border-box}
.mini-select:focus,.mini-input:focus{border-color:#3b82f6;outline:none;box-shadow:0 0 0 2px rgba(59,130,246,0.15)}
.mini-input.over-quota{border-color:#ef4444;color:#b91c1c;background:#fff5f5}
.field-err{font-size:11px;color:#ef4444;margin-top:4px;line-height:1.35;word-break:break-word}

.limit-pill{display:inline-flex;align-items:center;gap:4px;background:#f0fdf4;color:#15803d;border:1px solid #bbf7d0;padding:2px 8px;border-radius:12px;font-size:11px;white-space:nowrap}
.limit-pill strong{color:#16a34a;font-weight:700}
.limit-pill small{color:#64748b}
.limit-pill.tight{background:#fffbeb;color:#b45309;border-color:#fde68a}
.limit-pill.tight strong{color:#d97706}
.limit-pill.zero{background:#fef2f2;color:#b91c1c;border-color:#fecaca}
.limit-pill.zero strong{color:#dc2626}
.limit-err{font-size:11px;color:#ef4444;word-break:break-word}
.limit-na{font-size:11px;color:#94a3b8}

.pub-notes{font-size:12px;color:#64748b;background:#f8fafc;padding:8px 12px;border-radius:6px;line-height:1.5;margin-bottom:12px}
.pub-submit-btn{display:inline-flex;align-items:center;gap:6px;padding:8px 20px;font-weight:600}
</style>
