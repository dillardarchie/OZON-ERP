<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Loader2, X } from 'lucide-vue-next'
import { getProductDetail, getProductOffers } from '../api/patrol'
import type { PatrolOffer, PatrolProductDetailResponse, PatrolProductRow } from '../types'
import { copyText, extractErrorText, formatPatrolPriceCny } from '../utils'
import { toast } from '@/shared/toast'

const props = withDefaults(
  defineProps<{
    visible: boolean
    row: PatrolProductRow | null
    rubPerCny?: number | null
  }>(),
  { rubPerCny: null },
)

const emit = defineEmits<{
  (e: 'update:visible', value: boolean): void
  (e: 'complaint', payload: { sku: string; offers: PatrolOffer[]; proofUrl: string }): void
}>()

const offers = ref<PatrolOffer[]>([])
const loading = ref(false)
const detail = ref<PatrolProductDetailResponse | null>(null)
const proofUrl = ref('')
let seq = 0

const sku = computed(() => (props.row?.sku == null ? '' : String(props.row.sku)))
const detailProduct = computed<PatrolProductRow | null>(() => detail.value?.product ?? null)

const image = computed(() => props.row?.image || detailProduct.value?.image || '')
const name = computed(() => props.row?.name || detailProduct.value?.name || '—')
const priceText = computed(() => {
  const price = props.row?.price ?? detailProduct.value?.price
  const currency = props.row?.currencyCode ?? detailProduct.value?.currencyCode ?? ''
  if (price == null || price === '') return '—'
  return currency ? `${price} ${currency}` : String(price)
})
const ozonUrl = computed(() => (sku.value ? `https://www.ozon.ru/product/${sku.value}` : ''))
const shopName = computed(() => props.row?.shopName || '—')
const offerId = computed(() => props.row?.offerId || detailProduct.value?.offerId || '')
const xh = computed(() => props.row?.xh || detailProduct.value?.xh || '')
const color = computed(() => props.row?.color || detailProduct.value?.color || '')
const createdAt = computed(() => {
  const snapshot = detail.value?.latestSnapshot as Record<string, unknown> | null | undefined
  return (
    props.row?.createdAt ||
    detailProduct.value?.createdAt ||
    (snapshot && typeof snapshot.createdAt === 'string' ? snapshot.createdAt : '') ||
    '—'
  )
})
const createdPatrol = computed(() => props.row?.createdPatrol || '暂无记录')
const patrolNumber = computed(() => props.row?.patrolNumber ?? 0)

async function load() {
  const row = props.row
  if (!row) return
  const mySeq = ++seq
  offers.value = []
  detail.value = null
  loading.value = true
  proofUrl.value = row.psdDiskUrl || row.psdOssUrl || ''
  const [offersRes, detailRes] = await Promise.allSettled([
    getProductOffers(row.id),
    getProductDetail(row.id),
  ])
  if (mySeq !== seq) return
  if (offersRes.status === 'fulfilled') {
    offers.value = offersRes.value.items || []
  } else {
    toast(extractErrorText(offersRes.reason, '获取跟卖店铺失败'), 'error')
  }
  if (detailRes.status === 'fulfilled') {
    detail.value = detailRes.value
    const proof = detailRes.value?.proof
    if (proof) proofUrl.value = proof.psdDiskUrl || proof.psdOssUrl || proofUrl.value
  }
  loading.value = false
}

watch(
  () => [props.visible, props.row?.id] as const,
  ([visible]) => {
    if (visible) load()
  },
)

function close() {
  emit('update:visible', false)
}

function offerCny(offer: PatrolOffer): string {
  const raw = offer.priceCny
  if (raw != null && raw !== '') {
    const n = parseFloat(String(raw).replace(/[^\d.]/g, ''))
    if (Number.isFinite(n)) return `¥${n.toFixed(2)}`
  }
  return formatPatrolPriceCny(offer.price, props.rubPerCny)
}

function display(value: unknown): string {
  if (value == null || value === '') return '—'
  return String(value)
}

async function copySingleSku(offer: PatrolOffer) {
  const text = display(offer.sku)
  if (text === '—') return
  const ok = await copyText(text)
  if (ok) toast('复制成功', 'success')
  else toast('复制失败，请手动复制', 'error')
}

async function copyAllSkus() {
  const skus = offers.value
    .map((offer) => (offer.sku == null ? '' : String(offer.sku).trim()))
    .filter(Boolean)
  if (!skus.length) {
    toast('暂无SKU可复制', 'warning')
    return
  }
  const ok = await copyText(skus.join('\n'))
  if (ok) toast(`已复制 ${skus.length} 个SKU`, 'success')
  else toast('复制失败，请手动复制', 'error')
}

function openComplaint() {
  emit('complaint', {
    sku: sku.value,
    offers: offers.value.slice(),
    proofUrl: proofUrl.value,
  })
}
</script>

<template>
  <div v-if="visible" class="pt-modal-mask" style="z-index: 2200" @click.self="close">
    <div class="pt-modal pt-detail" style="width: 1080px" role="dialog" aria-modal="true">
      <div class="pt-detail__header">
        <div class="pt-detail__title-wrap">
          <span class="pt-detail__title">巡查详情</span>
          <span v-if="sku" class="pt-detail__sub">SKU {{ sku }}</span>
        </div>
        <button type="button" class="pt-modal__close" aria-label="关闭" @click="close">
          <X :size="18" />
        </button>
      </div>

      <div class="pt-detail__body">
        <div class="pt-detail__product">
          <div class="pt-detail__image">
            <img v-if="image" :src="image" :alt="name" />
            <span v-else>无图片</span>
          </div>
          <div class="pt-detail__info">
            <h3 class="pt-detail__name" :title="name">{{ name }}</h3>
            <div class="pt-detail__grid">
              <div class="pt-detail__field">
                <span class="pt-detail__label">价格：</span>
                <span class="pt-detail__price">{{ priceText }}</span>
              </div>
              <div class="pt-detail__field">
                <span class="pt-detail__label">Ozon：</span>
                <a v-if="ozonUrl" class="pt-link" :href="ozonUrl" target="_blank" rel="noopener">打开商品页</a>
                <span v-else>—</span>
              </div>
              <div class="pt-detail__field">
                <span class="pt-detail__label">店铺：</span><span>{{ shopName }}</span>
              </div>
              <div class="pt-detail__field">
                <span class="pt-detail__label">货号：</span><span>{{ offerId || '—' }}</span>
              </div>
              <div class="pt-detail__field">
                <span class="pt-detail__label">型号：</span><span>{{ xh || '—' }}</span>
              </div>
              <div class="pt-detail__field">
                <span class="pt-detail__label">颜色：</span><span>{{ color || '—' }}</span>
              </div>
              <div class="pt-detail__field">
                <span class="pt-detail__label">创建时间：</span><span>{{ createdAt }}</span>
              </div>
            </div>
          </div>
        </div>

        <div class="pt-detail__strip">
          <div class="pt-detail__meta">
            <span class="pt-detail__meta-label">本次巡查</span>
            <span class="pt-detail__meta-value">{{ createdPatrol }}</span>
          </div>
          <span class="pt-detail__dot"></span>
          <div class="pt-detail__meta">
            <span class="pt-detail__meta-label">被跟数量</span>
            <span class="pt-detail__meta-value pt-detail__meta-value--qty">{{ patrolNumber }}</span>
          </div>
          <div v-if="proofUrl" class="pt-detail__meta pt-detail__meta--proof">
            <span class="pt-detail__meta-label">PSD 证明</span>
            <a class="pt-link" :href="proofUrl" target="_blank" rel="noopener">{{ proofUrl }}</a>
          </div>
          <div class="pt-detail__actions">
            <button type="button" class="pt-link-btn" @click="openComplaint">生成投诉文案</button>
            <span class="pt-disabled-wrap" title="PSD 生成后期支持">
              <button type="button" class="pt-link-btn" disabled aria-disabled="true">生成PSD证明</button>
            </span>
          </div>
        </div>

        <div class="pt-detail__table-card">
          <div class="pt-detail__table-head">
            <span class="pt-detail__table-title">跟卖店铺列表</span>
            <button type="button" class="pt-btn pt-btn--small pt-btn--primary-plain" @click="copyAllSkus">
              一键复制跟卖SKU
            </button>
          </div>
          <div class="pt-detail__table-scroll">
            <table class="pt-table pt-detail__table">
              <thead>
                <tr>
                  <th style="min-width: 120px">店铺名称</th>
                  <th style="width: 88px">店铺 logo</th>
                  <th style="width: 96px">价格(₽)</th>
                  <th style="width: 88px">价格(¥)</th>
                  <th style="width: 110px">SKU</th>
                  <th style="min-width: 100px">时效</th>
                  <th style="width: 88px">评论数</th>
                  <th style="width: 72px">评分</th>
                  <th style="min-width: 100px">商品链接</th>
                </tr>
              </thead>
              <tbody v-if="!loading && offers.length">
                <tr v-for="(offer, idx) in offers" :key="`${offer.sku ?? idx}-${idx}`">
                  <td>
                    <div class="pt-cell pt-detail__seller" :title="display(offer.name)">{{ display(offer.name) }}</div>
                  </td>
                  <td>
                    <div class="pt-cell pt-detail__logo">
                      <img v-if="offer.logoImageUrl" :src="offer.logoImageUrl" alt="" />
                      <span v-else class="pt-muted">无图片</span>
                    </div>
                  </td>
                  <td>
                    <div class="pt-cell pt-detail__price-rub">{{ display(offer.price) }}</div>
                  </td>
                  <td>
                    <div class="pt-cell pt-detail__price-cny">{{ offerCny(offer) }}</div>
                  </td>
                  <td>
                    <div class="pt-cell">
                      <button
                        type="button"
                        class="pt-sku-copy"
                        title="点击复制SKU"
                        @click="copySingleSku(offer)"
                      >
                        {{ display(offer.sku) }}
                      </button>
                    </div>
                  </td>
                  <td>
                    <div class="pt-cell" :title="display(offer.content)">{{ display(offer.content) }}</div>
                  </td>
                  <td>
                    <div class="pt-cell">{{ display(offer.reviewsCount) }}</div>
                  </td>
                  <td>
                    <div class="pt-cell">{{ display(offer.totalScore) }}</div>
                  </td>
                  <td>
                    <div class="pt-cell">
                      <a
                        v-if="offer.productLink"
                        class="pt-link"
                        :href="offer.productLink"
                        target="_blank"
                        rel="noopener"
                        title="打开商品链接"
                      >打开</a>
                      <span v-else class="pt-muted">—</span>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
            <div v-if="loading" class="pt-detail__loading">
              <Loader2 :size="18" class="pt-spin" />
              <span>加载中...</span>
            </div>
            <div v-else-if="!offers.length" class="pt-detail__empty">暂无数据</div>
          </div>
        </div>
      </div>

      <div class="pt-detail__footer">
        <button type="button" class="pt-btn pt-btn--default" @click="close">关 闭</button>
      </div>
    </div>
  </div>
</template>
