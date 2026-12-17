<script setup lang="ts">
/**
 * 促销活动详情弹窗：价格明细 + 已参与活动卡片 + 退出二次确认。
 *
 * 数据源：GET /api/online-products/{id}/promotions?refresh=true
 * 退出：POST /api/online-products/{id}/promotions/exit（二次确认、单次提交、超时回读）
 * 视觉语言对齐 PriceDetailDialog.vue。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Loader2, RefreshCw } from 'lucide-vue-next'
import { toast } from '@/shared/toast'
import { exitPromotion, generatePromotionRequestId, getPromotions } from '../api/promotions'
import type { ExitPromotionResponse, Promotion, PromotionDetail } from '../types'

interface PromotionDialogItem {
  id: number
  title: string
  sku?: string
  ozonOfferId?: string
  ozonProductId?: string
  productId?: string
  store?: string
  storeId?: string | number
  price?: number
  originalPrice?: number
}

const props = defineProps<{ item: PromotionDialogItem }>()
const emit = defineEmits<{
  (e: 'close'): void
  (e: 'exited', payload: ExitPromotionResponse): void
}>()

const loading = ref(true)
const refreshing = ref(false)
const data = ref<PromotionDetail | null>(null)
const error = ref('')

const confirmPromo = ref<Promotion | null>(null)
const exiting = ref(false)
const exitError = ref('')
let activeRequestId = ''

const STATUS_META: Record<string, { label: string; cls: string }> = {
  active: { label: '进行中', cls: 'st-active' },
  planned: { label: '未开始', cls: 'st-planned' },
  ended: { label: '已结束', cls: 'st-ended' },
  frozen: { label: '冻结中', cls: 'st-frozen' },
}

const INDEX_META: Record<string, { label: string; cls: string }> = {
  RED: { label: '不利', cls: 'idx-red' },
  YELLOW: { label: '一般', cls: 'idx-amber' },
  GREEN: { label: '有利', cls: 'idx-green' },
  SUPER: { label: '超有利', cls: 'idx-super' },
  WITHOUT_INDEX: { label: '暂无指数', cls: 'idx-grey' },
}

function statusOf(err: unknown): number | undefined {
  const e = err as { status?: number; response?: { status?: number } } | undefined
  return e?.status ?? e?.response?.status
}

function errorMessage(err: unknown, fallback: string): string {
  const status = statusOf(err)
  if (status === 401) return '未配置 Ozon API 凭证：请在店铺管理填写 Client ID 与 API Key'
  if (status === 403) return '当前店铺 API 密钥无促销管理权限，请在 Ozon 卖家后台操作或更换密钥'
  if (status === 429) return '操作过于频繁，请稍后重试'
  const message = (err as { message?: string } | undefined)?.message
  return message || fallback
}

function isTimeoutUnknown(err: unknown): boolean {
  const status = statusOf(err)
  if (status === 504) return true
  if (status !== undefined) return false
  const message = String((err as { message?: string } | undefined)?.message || '')
  return /timeout|超时|network error|网络/i.test(message)
}

function numberText(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === '') return '--'
  const num = Number(value)
  if (Number.isNaN(num)) return '--'
  return num.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

/** 按字段自带币种展示；缺失时标注币种未知，不默认回落到 CNY。 */
function money(value: number | string | null | undefined, currency?: string | null): string {
  if (value === null || value === undefined || value === '') return '--'
  const num = Number(value)
  if (Number.isNaN(num)) return '--'
  const text = num.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  const cur = String(currency || '').trim().toUpperCase()
  return cur ? `${text} ${cur}` : `${text}（币种未知）`
}

function optionalMoney(value: number | string | null | undefined, currency?: string | null): string {
  if (value === null || value === undefined || value === '') return '--'
  const num = Number(value)
  if (Number.isNaN(num) || num <= 0) return '--'
  return money(num, currency)
}

function normalizeIndex(raw?: string | null): string {
  let value = String(raw || '').trim().toUpperCase()
  if (value.startsWith('COLOR_INDEX_')) value = value.slice('COLOR_INDEX_'.length)
  return value
}

const breakdown = computed(() => data.value?.priceBreakdown || null)
const indexInfo = computed(() => {
  const b = breakdown.value
  if (!b) return INDEX_META.WITHOUT_INDEX
  const key = normalizeIndex(b.priceIndexKey || b.priceIndexColor)
  if (INDEX_META[key]) return INDEX_META[key]
  if (b.priceIndexLabel) {
    return { label: b.priceIndexLabel, cls: key === 'SUPER' ? 'idx-super' : 'idx-grey' }
  }
  return INDEX_META.WITHOUT_INDEX
})

function statusMeta(promo: Promotion) {
  return STATUS_META[String(promo.status || '')] || { label: promo.status || '未知', cls: 'st-ended' }
}

function actionTypeLabel(promo: Promotion): string {
  const type = String(promo.actionType || '').toUpperCase()
  const title = String(promo.title || '').toLowerCase()
  if (promo.isVoucher || type.includes('VOUCHER') || type.includes('PROMO_CODE') || type.includes('COUPON')) return '优惠码'
  if (type.includes('ELASTIC') && type.includes('BOOST')) return '弹性加速'
  if (type.includes('MAX') && type.includes('BOOST')) return '最大加速'
  if (type.includes('BOOST')) return '加速活动'
  if (type.includes('STOCK_DISCOUNT') && (title.includes('бустинг') || title.includes('boost'))) return '加速活动'
  if (type.includes('DISCOUNT')) return '折扣'
  if (type === '') return '促销活动'
  return promo.actionType || '其他'
}

function discountText(promo: Promotion): string {
  const value = promo.discountValue
  if (value === null || value === undefined || value === '') return '--'
  const type = String(promo.discountType || '').toUpperCase()
  if (type.includes('PERCENT')) return `${value}%`
  if (type.includes('CURRENCY')) {
    const cur = String(promo.currency || '').trim().toUpperCase()
    return `${numberText(value)}${cur ? ' ' + cur : '（币种未知）'}`
  }
  return `${value}${promo.currency ? ' ' + promo.currency : ''}`
}

function dateText(value?: string | null): string {
  const text = String(value || '').trim()
  if (!text) return '--'
  return text.replace('T', ' ').replace(/\.\d+/, '').replace(/Z$/, '').slice(0, 16)
}

async function load(refresh = true) {
  if (refresh) refreshing.value = true
  else loading.value = true
  error.value = ''
  try {
    data.value = await getPromotions(props.item.id, refresh)
  } catch (err) {
    error.value = errorMessage(err, '获取促销信息失败')
    if (refresh && data.value) toast('刷新失败：' + error.value, 'error')
  } finally {
    loading.value = false
    refreshing.value = false
  }
}

function openExitConfirm(promo: Promotion) {
  if (!promo.exitable || exiting.value) return
  confirmPromo.value = promo
  exitError.value = ''
  activeRequestId = generatePromotionRequestId()
}

function cancelExit() {
  if (exiting.value) return
  confirmPromo.value = null
  exitError.value = ''
  activeRequestId = ''
}

function applyLocalRemoval(actionId: string | null, title: string) {
  if (!data.value) return
  const remaining = (data.value.promotions || []).filter(
    (item) => !(actionId && String(item.actionId) === String(actionId)) && item.title !== title,
  )
  data.value = {
    ...data.value,
    promotions: remaining,
    participating: remaining.length > 0,
    participatingCount: remaining.length,
  }
  if (remaining.length === 0) {
    data.value.priceBreakdown = { ...data.value.priceBreakdown, promo: null }
  }
}

async function confirmExit() {
  const promo = confirmPromo.value
  if (!promo || exiting.value) return
  if (!promo.exitable || !promo.actionId) return
  exiting.value = true
  exitError.value = ''
  const requestId = activeRequestId || (activeRequestId = generatePromotionRequestId())
  try {
    const resp = await exitPromotion(props.item.id, {
      requestId,
      actionId: String(promo.actionId),
      expectProductId: String(props.item.ozonProductId || props.item.productId || ''),
      expectActionTitle: promo.title,
      confirmed: true,
    })
    if (resp?.promotions) {
      data.value = resp.promotions
    } else {
      applyLocalRemoval(promo.actionId, promo.title)
    }
    const title = resp?.actionTitle || promo.title
    toast(resp?.message || `已退出促销活动：${title}`, 'success')
    confirmPromo.value = null
    activeRequestId = ''
    emit('exited', resp)
  } catch (err) {
    if (isTimeoutUnknown(err)) {
      exitError.value = '退出结果未知，正在回读 Ozon 确认…'
      await load(true)
      const stillPresent = (data.value?.promotions || []).some(
        (item) => String(item.actionId || '') === String(promo.actionId || ''),
      )
      if (data.value && !stillPresent) {
        toast(`已确认退出促销活动：${promo.title}`, 'success')
        confirmPromo.value = null
        exitError.value = ''
        activeRequestId = ''
        emit('exited', {
          requestId,
          status: 'succeeded',
          actionId: String(promo.actionId || ''),
          actionTitle: promo.title,
          exitMode: promo.exitMode,
          message: `已退出促销活动：${promo.title}`,
          alreadyExited: false,
          promotions: data.value,
        })
      } else {
        exitError.value = '暂未确认退出，请稍后刷新'
      }
      return
    }
    const message = errorMessage(err, '退出失败')
    exitError.value = message
    toast('退出失败：' + message, 'error')
  } finally {
    exiting.value = false
  }
}

function onKeydown(event: KeyboardEvent) {
  if (event.key !== 'Escape') return
  if (confirmPromo.value) {
    cancelExit()
  } else {
    emit('close')
  }
}

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  void load(true)
})
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <div class="overlay" @click.self="emit('close')">
    <section class="dialog promo-dialog" role="dialog" aria-modal="true" aria-label="促销活动详情">
      <header>
        <div class="head-text">
          <h2>促销活动详情</h2>
          <p class="sub" :title="item.title">{{ item.title }}</p>
          <p class="meta">
            店铺：{{ item.store || '—' }} · Offer ID：{{ item.ozonOfferId || item.sku || '—' }} · SKU：{{ item.sku || '—' }}
          </p>
        </div>
        <div class="head-actions">
          <button class="icon-btn" :disabled="refreshing || loading || exiting" title="从 Ozon 重新拉取" aria-label="刷新促销信息" @click="load(true)">
            <RefreshCw :size="15" :class="{ spin: refreshing }" />
          </button>
          <button class="x" aria-label="关闭" @click="emit('close')">×</button>
        </div>
      </header>

      <div v-if="loading" class="state"><Loader2 :size="18" class="spin" /> 正在读取 Ozon 促销信息…</div>
      <div v-else-if="error && !data" class="state err">
        <span>获取失败：{{ error }}</span>
        <button class="btn sm" @click="load(true)">重试</button>
      </div>

      <div v-else-if="data" class="dialog-body">
        <div v-if="data.stale" class="stale-bar">
          <span>实时获取失败，当前为 {{ data.syncedAt || '上次同步' }} 的缓存数据{{ data.message ? '（' + data.message + '）' : '' }}</span>
          <button class="btn sm" :disabled="refreshing" @click="load(true)">重试</button>
        </div>
        <div v-else-if="error" class="inline-error">
          {{ error }}
          <button class="btn sm" @click="load(true)">重试</button>
        </div>
        <div v-if="data.message && !data.stale" class="degraded-bar">{{ data.message }}</div>

        <section v-if="breakdown" class="price-section">
          <div class="section-title">价格明细</div>
          <div class="price-grid">
            <div class="p-card">
              <span class="k">销售价</span>
              <strong class="v">{{ money(breakdown.sale, breakdown.currency) }}</strong>
            </div>
            <div class="p-card">
              <span class="k">划线价</span>
              <strong class="v strike">{{ optionalMoney(breakdown.old, breakdown.currency) }}</strong>
            </div>
            <div class="p-card">
              <span class="k">最低价</span>
              <strong class="v">{{ optionalMoney(breakdown.min, breakdown.currency) }}</strong>
              <em v-if="breakdown.minValidUntil" class="note">有效期至 {{ breakdown.minValidUntil }}</em>
            </div>
            <div class="p-card">
              <span class="k">促销上限价</span>
              <strong class="v">{{ optionalMoney(breakdown.promo, breakdown.currency) }}</strong>
              <em class="note">卖家促销上限价，非最终结算价</em>
            </div>
            <div class="p-card index-card">
              <span class="k">价格指数</span>
              <span class="index-badge" :class="indexInfo.cls">{{ indexInfo.label }}</span>
            </div>
          </div>
        </section>

        <section class="promo-section">
          <div class="section-title">已参与促销活动（{{ data.participatingCount ?? data.promotions.length }}）</div>
          <div v-if="!data.promotions.length" class="empty">暂无促销信息</div>
          <div v-else class="promo-list">
            <article v-for="p in data.promotions" :key="p.actionId || p.title" class="promo-card">
              <div class="promo-head">
                <div class="promo-title-wrap">
                  <strong class="promo-title" :title="p.title">{{ p.title }}</strong>
                  <span class="status-badge" :class="statusMeta(p).cls">{{ statusMeta(p).label }}</span>
                </div>
                <button
                  class="btn danger sm exit-btn"
                  :disabled="!p.exitable || exiting"
                  :title="p.exitable ? '退出该促销活动' : (p.exitDisabledReason || '当前不可退出')"
                  @click="openExitConfirm(p)"
                >退出该促销</button>
              </div>
              <div v-if="!p.exitable" class="disabled-reason">{{ p.exitDisabledReason || '当前不可退出' }}</div>
              <div class="promo-meta">
                <span>类型：{{ actionTypeLabel(p) }}（{{ p.actionType || '—' }}）</span>
                <span>折扣：{{ discountText(p) }}</span>
                <span>时间：{{ dateText(p.dateFrom) }} ~ {{ dateText(p.dateTo) }}</span>
                <span v-if="p.freezeDate || p.status === 'frozen'" class="freeze-note">冻结期：{{ dateText(p.freezeDate) }}</span>
              </div>
              <div class="promo-prices">
                <div><span>活动价</span><b>{{ money(p.actionPrice, p.currency) }}</b></div>
                <div><span>最高活动价</span><b>{{ optionalMoney(p.maxActionPrice, p.currency) }}</b></div>
                <div><span>当前售价</span><b>{{ optionalMoney(p.basePrice, p.currency) }}</b></div>
                <div><span>划线价</span><b>{{ optionalMoney(p.oldPrice, p.currency) }}</b></div>
              </div>
              <div v-if="p.alertMaxActionPriceFailed" class="alert-line">活动价高于推荐价，可能被移出活动</div>
              <div v-if="p.exitMode === 'price_raise' && p.exitable" class="hint-line">
                退出方式：调价至活动限价（≥ {{ optionalMoney(p.maxActionPrice, p.currency) }}）
              </div>
            </article>
          </div>
        </section>

        <p class="tip">
          数据来源：{{ data.source === 'cache' ? '缓存' : 'Ozon 实时' }} · 同步于 {{ data.syncedAt || '—' }}
        </p>
      </div>

      <footer class="dialog-foot">
        <button class="btn" :disabled="exiting" @click="emit('close')">关闭</button>
      </footer>
    </section>

    <div v-if="confirmPromo" class="confirm-overlay" @click.self="cancelExit">
      <section class="confirm-box" role="alertdialog" aria-modal="true" aria-label="确认退出促销活动">
        <h3>确认退出促销活动？</h3>
        <div class="confirm-body">
          <p><b>商品：</b>{{ item.title }}（SKU：{{ item.sku || '—' }} · Offer ID：{{ item.ozonOfferId || '—' }}）</p>
          <p><b>活动：</b>{{ confirmPromo.title }}（{{ dateText(confirmPromo.dateFrom) }} ~ {{ dateText(confirmPromo.dateTo) }}）</p>
          <p>
            <b>当前活动价：</b>{{ money(confirmPromo.actionPrice, confirmPromo.currency) }}
            · <b>当前售价：</b>{{ money(confirmPromo.basePrice, confirmPromo.currency) }}
          </p>
          <p class="warn">退出后，该商品将不再参与此促销活动，Ozon 前台可能恢复为销售价/划线价展示，实际成交价以 Ozon 为准。</p>
          <p v-if="confirmPromo.exitMode === 'price_raise'" class="warn boost-warn">
            该活动需通过将活动价调高至活动限价（≥ {{ money(confirmPromo.maxActionPrice, confirmPromo.currency) }}）退出，将同步修改商品价格设置。
          </p>
          <p v-if="exitError" class="exit-error">{{ exitError }}</p>
        </div>
        <div class="confirm-foot">
          <button class="btn" :disabled="exiting" @click="cancelExit">取消</button>
          <button class="btn danger-solid" :disabled="exiting" @click="confirmExit">
            <Loader2 v-if="exiting" :size="14" class="spin" />
            {{ exiting ? '正在退出…' : '确认退出' }}
          </button>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.overlay { position: fixed; inset: 0; background: #1f2d3d8c; z-index: 120; display: grid; place-items: center; padding: 24px; }
.dialog { width: min(620px, 96vw); max-height: 90vh; background: #fff; border-radius: 8px; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 12px 40px #1f2d3d33; }
.dialog > header { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; padding: 16px 20px; border-bottom: 1px solid #ebeef5; }
h2 { font-size: 16px; font-weight: 700; margin: 0; color: #1f2d3d; }
.sub { margin: 4px 0 0; font-size: 12px; color: #5a6a7d; max-width: 440px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.meta { margin: 3px 0 0; font-size: 11px; color: #a3aebd; max-width: 460px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.head-text { min-width: 0; }
.head-actions { display: flex; align-items: center; gap: 6px; }
.icon-btn { display: grid; place-items: center; width: 26px; height: 26px; border: 1px solid #dcdfe6; background: #fff; border-radius: 4px; color: #5a6a7d; cursor: pointer; }
.icon-btn:hover:not(:disabled) { border-color: #1a73e8; color: #1a73e8; }
.icon-btn:disabled { opacity: .5; cursor: default; }
.x { border: 0; background: transparent; font-size: 22px; line-height: 1; color: #8492a6; cursor: pointer; padding: 0 2px; }
.state { display: flex; align-items: center; gap: 8px; padding: 40px 20px; color: #5a6a7d; font-size: 13px; }
.state.err { color: #c73535; justify-content: space-between; }
.dialog-body { padding: 16px 20px; overflow: auto; }
.stale-bar { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 8px 10px; margin-bottom: 12px; border-radius: 6px; background: #fdf6ec; border: 1px solid #f5dab1; color: #8a5a00; font-size: 12px; }
.inline-error { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 8px 10px; margin-bottom: 12px; border-radius: 6px; background: #fef0f0; color: #c73535; font-size: 12px; }
.degraded-bar { padding: 7px 10px; margin-bottom: 12px; border-radius: 6px; background: #fdf6ec; color: #8a5a00; font-size: 12px; }
.section-title { font-size: 13px; font-weight: 600; color: #1f2d3d; margin: 0 0 8px; }
.price-section { margin-bottom: 16px; }
.price-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
@media (max-width: 640px) { .price-grid { grid-template-columns: 1fr 1fr; } }
.p-card { display: flex; flex-direction: column; gap: 4px; padding: 9px 10px; border: 1px solid #ebeef5; border-radius: 6px; background: #fafbfc; min-width: 0; }
.p-card .k { font-size: 11px; color: #8492a6; }
.p-card .v { font-size: 14px; color: #1f2d3d; font-weight: 600; font-variant-numeric: tabular-nums; }
.p-card .v.strike { color: #a3aebd; text-decoration: line-through; font-weight: 500; }
.p-card .note { font-style: normal; font-size: 10px; color: #a3aebd; line-height: 1.35; }
.index-card { justify-content: center; }
.index-badge { display: inline-flex; align-items: center; align-self: flex-start; padding: 3px 8px; border-radius: 4px; font-size: 12px; font-weight: 600; }
.index-badge.idx-red { background: #fdeceb; color: #c73535; }
.index-badge.idx-amber { background: #fdf3e3; color: #b36b00; }
.index-badge.idx-green { background: #e8f5ec; color: #16803c; }
.index-badge.idx-super { background: #d7f2df; color: #0b6b2e; }
.index-badge.idx-grey { background: #f4f4f5; color: #909399; }
.promo-section { margin-bottom: 10px; }
.empty { padding: 24px 12px; text-align: center; color: #909399; font-size: 13px; border: 1px dashed #e4e7ed; border-radius: 6px; }
.promo-list { display: flex; flex-direction: column; gap: 10px; }
.promo-card { border: 1px solid #ebeef5; border-radius: 6px; padding: 12px; background: #fff; }
.promo-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
.promo-title-wrap { display: flex; align-items: center; gap: 8px; min-width: 0; flex-wrap: wrap; }
.promo-title { font-size: 14px; color: #1f2d3d; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 360px; }
.status-badge { display: inline-block; padding: 2px 7px; border-radius: 3px; font-size: 11px; border: 1px solid transparent; white-space: nowrap; }
.status-badge.st-active { background: #e8f5ec; color: #16803c; border-color: #cfe9d8; }
.status-badge.st-planned { background: #ecf5ff; color: #1a73e8; border-color: #d9ecff; }
.status-badge.st-ended { background: #f4f4f5; color: #909399; border-color: #ececf0; }
.status-badge.st-frozen { background: #fdf3e3; color: #b36b00; border-color: #f5dab1; }
.disabled-reason { margin-top: 6px; font-size: 12px; color: #b36b00; }
.promo-meta { display: flex; flex-wrap: wrap; gap: 4px 14px; margin-top: 8px; font-size: 12px; color: #5a6a7d; }
.freeze-note { color: #b36b00; }
.promo-prices { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 6px; margin-top: 8px; }
@media (max-width: 560px) { .promo-prices { grid-template-columns: 1fr 1fr; } }
.promo-prices > div { display: flex; flex-direction: column; gap: 2px; padding: 6px 8px; background: #fafbfc; border-radius: 4px; font-size: 11px; color: #8492a6; min-width: 0; }
.promo-prices b { font-size: 12px; color: #1f2d3d; font-weight: 600; font-variant-numeric: tabular-nums; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.alert-line { margin-top: 8px; padding: 6px 8px; border-radius: 4px; background: #fef0f0; color: #c73535; font-size: 12px; }
.hint-line { margin-top: 6px; font-size: 11px; color: #8492a6; }
.tip { margin: 10px 0 0; font-size: 11px; color: #a3aebd; }
.dialog-foot { display: flex; align-items: center; justify-content: flex-end; gap: 10px; padding: 12px 20px; border-top: 1px solid #ebeef5; }
.btn { display: inline-flex; align-items: center; justify-content: center; gap: 6px; border: 1px solid #dcdfe6; background: #fff; color: #5a6a7d; border-radius: 4px; padding: 7px 12px; font-size: 13px; cursor: pointer; }
.btn:hover:not(:disabled) { border-color: #1a73e8; color: #1a73e8; }
.btn:disabled { opacity: .5; cursor: default; }
.btn.sm { padding: 4px 9px; font-size: 12px; }
.btn.danger { color: #c73535; border-color: #f3b7b7; }
.btn.danger:hover:not(:disabled) { border-color: #c73535; color: #c73535; background: #fef6f6; }
.btn.danger-solid { background: #d93a3a; border-color: #d93a3a; color: #fff; }
.btn.danger-solid:hover:not(:disabled) { background: #c02f2f; border-color: #c02f2f; color: #fff; }
.confirm-overlay { position: fixed; inset: 0; background: #1f2d3d99; z-index: 140; display: grid; place-items: center; padding: 24px; }
.confirm-box { width: min(460px, 94vw); background: #fff; border-radius: 8px; box-shadow: 0 12px 40px #1f2d3d40; overflow: hidden; }
.confirm-box h3 { margin: 0; padding: 15px 18px; font-size: 15px; color: #1f2d3d; border-bottom: 1px solid #ebeef5; }
.confirm-body { padding: 14px 18px; font-size: 13px; color: #3d4a5c; line-height: 1.6; }
.confirm-body p { margin: 0 0 8px; }
.confirm-body b { color: #1f2d3d; font-weight: 600; }
.confirm-body .warn { color: #8a5a00; background: #fdf6ec; border-radius: 5px; padding: 7px 9px; font-size: 12px; }
.confirm-body .exit-error { margin-top: 8px; color: #c73535; background: #fef0f0; border-radius: 5px; padding: 7px 9px; font-size: 12px; }
.confirm-foot { display: flex; justify-content: flex-end; gap: 10px; padding: 12px 18px; border-top: 1px solid #ebeef5; }
.spin { animation: spin 1s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
</style>
