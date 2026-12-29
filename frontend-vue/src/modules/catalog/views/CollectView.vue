<script setup lang="ts">
/**
 * 采集箱页（列表页纯 Vue 重写；重交互按需复用 legacy 编辑器）。
 *
 * 背景：老版 collect.js 有 8949 行、213 函数、111 处内联 onclick，核心是完整商品编辑器。
 * 为保证「界面与交互与老版完全一致」，编辑器暂不重写，改为**按需加载 legacy**后调用其全局函数；
 * 列表页本身（列表/筛选/勾选/删除/备注/跳转）用 Vue 实现，减少 legacy 的常驻面积。
 *
 * 价格统一人民币（loader 的 injectScriptCny 已把 ₽ 替换为 ¥）。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { Plus, RefreshCw, Search, Trash2 } from 'lucide-vue-next'
import { http } from '@/shared/api/http'
import { toast } from '@/shared/toast'
import { installLegacyApi } from '@/legacy/collect/adapter'
import { loadLegacyCollect } from '@/legacy/collect/loader'
import ScoreRing from '../components/ScoreRing.vue'
import ContentScoreDialog from '../components/ContentScoreDialog.vue'
import EnrichmentDialog from '../components/EnrichmentDialog.vue'
import { formatCollectScore, type CollectScoreCard } from '../utils/contentScore'

interface Product {
  id: string; title: string; sku: string; status: string; group: string
  category: string; categoryPath?: string; price: number; currency: string
  store: string; sourcePrice: number | null; sourceId: string; sourceName: string; sourceLink: string
  domesticFreight?: number | null; internationalFreight?: number | null
  assignee: string; claimedAt: string | null; createdAt: string; note: string
  publishStatus: string | null; images: string[]; videos?: string[]; coverVideoUrl?: string
  attributeStatus?: string; attributeStatusLabel?: string; attributeStatusReasons?: string[]
}

const TABS = [
  { value: '', label: '全部' },
  { value: 'unpublished', label: '未发布' },
  { value: 'scheduled', label: '定时发布' },
  { value: 'published', label: '已发布' },
]
const ATTR_STATUS_OPTIONS = [
  { value: '', label: '全部' },
  { value: 'complete', label: '已补全' },
  { value: 'supplement', label: '待补充' },
  { value: 'action', label: '需处理' },
]
const ATTR_STATUS_META: Record<string, { label: string; hint: string }> = {
  complete: { label: '已补全', hint: '必填项齐全，标准属性均已补入 attributes，可直接发布' },
  supplement: { label: '待补充', hint: '必填项齐全，但标准属性或来源特征尚未补全' },
  action: { label: '需处理', hint: '存在阻断项（类目/标题/图片/详情/必填属性等），需先处理' },
}
const route = useRoute()
const rows = ref<Product[]>([])
const stats = ref<Record<string, number>>({})
const total = ref(0)
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const selected = ref<Set<string>>(new Set())
const activeStatus = ref('')
const activeAttributeStatus = ref(String(route.query.attributeStatus || ''))
const keyword = ref(String(route.query.keyword || ''))
const legacyReady = ref(false)
const scoreCards = ref<Record<string, CollectScoreCard>>({})
const activeScoreProduct = ref<Product | null>(null)
const enrichmentVisible = ref(false)
const enrichmentProductIds = ref<string[]>([])
const enrichmentMode = ref<'manual' | 'score'>('manual')
const activeScoreCard = computed(() => (
  activeScoreProduct.value ? scoreCards.value[activeScoreProduct.value.id] || null : null
))

const allSelected = computed(() => rows.value.length > 0 && rows.value.every(r => selected.value.has(r.id)))
const tabCounts = computed<Record<string, number>>(() => ({ ...stats.value, '': total.value }))

function attrStatusLabel(row: Product) {
  if (row.attributeStatusLabel) return row.attributeStatusLabel
  if (row.attributeStatus && ATTR_STATUS_META[row.attributeStatus]) return ATTR_STATUS_META[row.attributeStatus].label
  return row.attributeStatus || ''
}
function attrStatusTitle(row: Product) {
  if (!row.attributeStatus) return '属性状态未提供'
  const meta = ATTR_STATUS_META[row.attributeStatus]
  const lines: string[] = []
  if (meta) lines.push(`${meta.label}：${meta.hint}`)
  else lines.push(row.attributeStatusLabel || row.attributeStatus)
  const reasons = Array.isArray(row.attributeStatusReasons)
    ? row.attributeStatusReasons.filter(reason => Boolean(reason))
    : []
  lines.push(...reasons)
  return lines.join('\n')
}

function money(v: number | null | undefined) {
  return v == null ? '-' : Number(v).toLocaleString('zh-CN', { maximumFractionDigits: 2 })
}
/** 金额字段是否可展示（空串/非数字/Infinity 视为缺失；运费允许为 0） */
function hasAmount(v: number | string | null | undefined) {
  if (v === null || v === undefined || v === '') return false
  return Number.isFinite(Number(v)) && Number(v) >= 0
}
/** 货源价 0 视为未填写（与旧版列表 `v-if="row.sourcePrice"` 语义一致） */
function hasSourcePrice(v: number | string | null | undefined) {
  return hasAmount(v) && Number(v) > 0
}
function time(v: string | null) {
  if (!v) return '-'
  const d = new Date(v)
  return Number.isNaN(d.getTime()) ? '-' : d.toLocaleString('zh-CN')
}

async function ensureLegacy() {
  if (legacyReady.value) return true
  installLegacyApi()
  await loadLegacyCollect()
  legacyReady.value = true
  return true
}

async function load() {
  loading.value = true
  error.value = ''
  selected.value = new Set()
  try {
    const params: Record<string, string | number> = { page: 1, pageSize: 200 }
    if (activeStatus.value) params.status = activeStatus.value
    if (activeAttributeStatus.value) params.attributeStatus = activeAttributeStatus.value
    if (keyword.value.trim()) params.keyword = keyword.value.trim()
    const response = await http.get<{ list: Product[]; total: number }>('/api/products', { params })
    rows.value = response.data.list || []
    total.value = response.data.total
    try {
      (window as any).allProducts = rows.value
    } catch {}
    const stat = await http.get<{ stats: Record<string, number>; total: number }>('/api/products/stats')
    stats.value = stat.data.stats || {}
    const ids = rows.value.map(row => row.id)
    if (ids.length) {
      try {
        const scoreResponse = await http.post<{ items: CollectScoreCard[]; missingIds: string[]; previewVersion: string }>(
          '/api/catalog/content-scores',
          { productIds: ids },
        )
        const items = scoreResponse?.data?.items
        if (Array.isArray(items)) {
          const nextCards: Record<string, CollectScoreCard> = {}
          for (const card of items) {
            if (card && card.productId) nextCards[card.productId] = card
          }
          scoreCards.value = nextCards
        } else {
          scoreCards.value = {}
        }
      } catch {
        scoreCards.value = {}
      }
    } else {
      scoreCards.value = {}
    }
  } catch (e) { error.value = (e as Error).message; rows.value = [] }
  finally { loading.value = false }
}
function applyStatus(value: string) { activeStatus.value = value; void load() }
function applyAttributeStatus(value: string) { activeAttributeStatus.value = value; void load() }
function reset() { keyword.value = ''; activeStatus.value = ''; activeAttributeStatus.value = ''; void load() }
function toggleAll() { selected.value = allSelected.value ? new Set() : new Set(rows.value.map(r => r.id)) }
function toggle(id: string) {
  const next = new Set(selected.value)
  next.has(id) ? next.delete(id) : next.add(id)
  selected.value = next
}

async function batchDelete() {
  const ids = [...selected.value]
  if (!ids.length) { toast('请先选择商品', 'info'); return }
  if (!window.confirm(`确定删除选中的 ${ids.length} 个商品？`)) return
  busy.value = true
  try {
    await http.post('/api/products/batch/delete', { ids })
    toast(`已删除 ${ids.length} 个商品`, 'success')
    await load()
  } catch (e) { toast('批量删除失败：' + (e as Error).message, 'error') }
  finally { busy.value = false }
}
async function deleteOne(item: Product) {
  if (!window.confirm('确定要删除该商品吗？')) return
  try {
    await http.delete(`/api/products/${item.id}`)
    toast('已删除', 'success')
    await load()
  } catch (e) { toast('删除失败：' + (e as Error).message, 'error') }
}

// 重交互：按需加载 legacy 后调用其全局函数，保证与老版一致。
async function callLegacy(fn: string, ...args: unknown[]) {
  busy.value = true
  try {
    await ensureLegacy()
    const target = (window as unknown as Record<string, unknown>)[fn]
    if (typeof target !== 'function') { toast(`老版功能 ${fn} 未就绪`, 'error'); return }
    await (target as (...a: unknown[]) => unknown)(...args)
    if (fn !== 'editProduct') {
      await load()
    }
  } catch (e) { toast((e as Error).message, 'error') }
  finally { busy.value = false }
}
async function editProduct(item: Product) {
  busy.value = true
  try {
    const res = await http.get<any>(`/api/products/${item.id}`)
    const fullProduct = (res.data && res.data.id) ? res.data : item
    void callLegacy('editProduct', item.id, { product: fullProduct })
  } catch {
    void callLegacy('editProduct', item.id, { product: item })
  } finally {
    busy.value = false
  }
}
function addProduct() { void callLegacy('showAddProductDialog') }
function publishOne(item: Product) { void callLegacy('publishProduct', item.id) }
function batchPublish() {
  if (!selected.value.size) { toast('请先选择商品', 'info'); return }
  void callLegacy('batchPublish')
}
function openScore(row: Product) {
  if (!scoreCards.value[row.id]) return
  activeScoreProduct.value = row
}
function closeScore() { activeScoreProduct.value = null }
function openScoreEnrichment(productId: string) {
  activeScoreProduct.value = null
  openEnrichment([productId])
}
function openEnrichment(ids: string[], mode: 'manual' | 'score' = 'manual') {
  const unique = [...new Set(ids.filter(Boolean))]
  if (!unique.length) { toast('请先选择商品', 'info'); return }
  enrichmentMode.value = mode
  enrichmentProductIds.value = unique
  enrichmentVisible.value = true
}
function openRowEnrichment(item: Product) { openEnrichment([item.id]) }
function openBatchEnrichment() { openEnrichment([...selected.value]) }
function openBatchScoreOptimize() { openEnrichment([...selected.value], 'score') }
function openScoreOptimize(productId: string) {
  activeScoreProduct.value = null
  openEnrichment([productId], 'score')
}
function closeEnrichment() { enrichmentVisible.value = false }
async function handleEnrichmentApplied() {
  await load()
}
function search1688(item: Product) {
  if (item.sourceLink) {
    window.open(item.sourceLink, '_blank')
  } else if (item.sourceId) {
    window.open(`https://detail.1688.com/offer/${item.sourceId}.html`, '_blank')
  } else {
    window.open(`https://s.1688.com/youyuan/index.htm?tab=imageSearch&imageAddress=${encodeURIComponent(item.images?.[0] || '')}`, '_blank')
  }
}
function addNote(item: Product) { void callLegacy('addNote', item.id) }

// 让整页固定在可视区域内：页头/工具栏/页脚常驻，只有表格内部滚动（对齐智选商品）。
const shellHeight = ref<number | null>(null)
function syncHeight() {
  const page = document.querySelector('.collect-page') as HTMLElement | null
  const scroller = page?.closest('main') as HTMLElement | null
  if (!scroller) return
  const style = getComputedStyle(scroller)
  const available = scroller.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom)
  if (available > 240) shellHeight.value = available
}
function onCollectUpdated() {
  void load()
}
onMounted(() => {
  void load()
  syncHeight()
  window.addEventListener('resize', syncHeight)
  window.addEventListener('geekozon:collect-updated', onCollectUpdated)
})
onBeforeUnmount(() => {
  window.removeEventListener('resize', syncHeight)
  window.removeEventListener('geekozon:collect-updated', onCollectUpdated)
  selected.value = new Set()
})
</script>

<template>
  <section class="collect-page" :style="shellHeight ? { height: shellHeight + 'px' } : {}">
    <header class="page-heading">
      <div><h1>商品采集</h1><p>从 Ozon 等平台快速采集商品数据</p></div>
      <button class="btn primary" :disabled="busy" @click="addProduct"><Plus :size="15" />手动添加</button>
    </header>

    <div class="toolbar">
      <label class="search"><Search :size="14" /><input v-model="keyword" placeholder="搜索标题 / SKU / 备注" @keydown.enter="load" /></label>
      <label class="attr-filter">
        <span>属性状态</span>
        <select
          :value="activeAttributeStatus"
          aria-label="按属性状态筛选"
          @change="applyAttributeStatus(($event.target as HTMLSelectElement).value)"
        >
          <option v-for="option in ATTR_STATUS_OPTIONS" :key="option.value" :value="option.value">{{ option.label }}</option>
        </select>
      </label>
      <button class="btn" @click="load">搜索</button>
      <button class="btn" @click="reset">重置</button>
      <button class="btn" :disabled="loading" @click="load"><RefreshCw :size="13" />刷新</button>
    </div>

    <div class="tabs">
      <button v-for="tab in TABS" :key="tab.value" class="tab" :class="{ active: activeStatus === tab.value }" @click="applyStatus(tab.value)">
        {{ tab.label }}<span class="tab-count">({{ tabCounts[tab.value] ?? 0 }})</span>
      </button>
    </div>

    <div v-if="error" class="error" role="alert">{{ error }} <button @click="load">重试</button></div>

    <div class="table-scroll" :aria-busy="loading">
      <table>
        <colgroup>
          <col style="width:38px" />
          <col style="width:320px" />
          <col style="width:100px" />
          <col style="width:110px" />
          <col style="width:90px" />
          <col style="width:85px" />
          <col style="width:132px" />
          <col style="width:80px" />
          <col style="width:140px" />
          <col style="width:80px" />
          <col style="width:260px" />
        </colgroup>
        <thead>
          <tr>
            <th class="col-center"><input type="checkbox" :checked="allSelected" aria-label="全选" @change="toggleAll" /></th>
            <th>产品信息</th>
            <th class="col-center" title="属性评分：未上架预估分数（<40 红、40–79.9 橙、≥80 绿），点击评分环查看三模块拆分、缺口与阻断项。下方徽章为属性状态：已补全=必填齐全且标准属性已补齐；待补充=必填齐全但有标准属性或来源特征未补齐；需处理=类目、标题、图片、详情或必填属性存在阻断项">属性评分</th>
            <th>类目</th>
            <th class="col-right">售价</th>
            <th class="col-center">发布店铺</th>
            <th class="col-right">货源价格</th>
            <th class="col-center">所属人员</th>
            <th class="col-center">认领时间</th>
            <th>备注</th>
            <th class="actions-col">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in rows" :key="row.id">
            <td class="col-center"><input type="checkbox" :checked="selected.has(row.id)" :aria-label="`选择 ${row.sku}`" @change="toggle(row.id)" /></td>
            <td>
              <div class="product-cell">
                <div class="thumb-wrapper">
                  <img v-if="row.images && row.images[0]" :src="row.images[0]" alt="" loading="lazy" referrerpolicy="no-referrer" />
                  <span v-if="row.videos && row.videos.length" class="video-badge" :title="`含 ${row.videos.length} 个视频`">
                    ▶ 视频
                  </span>
                </div>
                <div class="product-meta">
                  <div class="product-name" :title="row.title">{{ row.title }}</div>
                  <div class="product-sub">
                    <span class="sku-text">SKU {{ row.sku }}</span>
                    <a v-if="row.sourceLink" :href="row.sourceLink" target="_blank" class="source-tag-badge" :title="row.sourceName || '打开1688货源商品页'" @click.stop>
                      <span>1688: {{ row.sourceId }} ↗</span>
                    </a>
                    <span v-else-if="row.sourceId" class="source-tag-badge plain">1688: {{ row.sourceId }}</span>
                    <button type="button" class="link-search1688" title="1688搜同款" @click.stop="search1688(row)">搜同款</button>
                  </div>
                </div>
              </div>
            </td>
            <td class="col-center attr-score-cell">
              <div class="score-cell">
                <ScoreRing
                  v-if="scoreCards[row.id]"
                  :score="scoreCards[row.id].score"
                  clickable
                  :label="`属性评分预估 ${formatCollectScore(scoreCards[row.id].score)} 分`"
                  :title="`未上架预估 ${formatCollectScore(scoreCards[row.id].score)} 分，点击查看评分详情与缺口`"
                  @click="openScore(row)"
                />
                <span
                  v-if="row.attributeStatus"
                  class="attr-badge attr-badge-mini"
                  :class="`attr-${row.attributeStatus}`"
                  :title="attrStatusTitle(row)"
                >{{ attrStatusLabel(row) }}</span>
                <span
                  v-if="!scoreCards[row.id] && !row.attributeStatus"
                  class="dim"
                  title="暂无属性评分与属性状态"
                >-</span>
              </div>
            </td>
            <td><span class="cat" :title="row.categoryPath || row.category">{{ (row.categoryPath || row.category || '').split('/').pop() || '未分类' }}</span></td>
            <td class="col-right numeric">¥{{ money(row.price) }}</td>
            <td class="col-center"><span class="badge">{{ row.store || 'Ozon' }}</span></td>
            <td class="col-right numeric freight-cell">
              <div class="price-line">
                <span class="price-label">货源价格</span>
                <span v-if="hasSourcePrice(row.sourcePrice)" class="price-value" :title="row.sourceName || '1688采购价（CNY）'">¥{{ money(row.sourcePrice) }}</span>
                <span v-else class="price-value dim" title="暂无货源价格">—</span>
              </div>
              <div class="price-line">
                <span class="price-label">国内运费</span>
                <span v-if="hasAmount(row.domesticFreight)" class="price-value" title="国内运费（CNY）">¥{{ money(row.domesticFreight) }}</span>
                <span v-else class="price-value dim" title="暂无国内运费">—</span>
              </div>
              <div class="price-line">
                <span class="price-label">国际运费</span>
                <span v-if="hasAmount(row.internationalFreight)" class="price-value" title="国际运费（CNY）">¥{{ money(row.internationalFreight) }}</span>
                <span v-else class="price-value dim" title="暂无国际运费">—</span>
              </div>
            </td>
            <td class="col-center">{{ row.assignee || '未认领' }}</td>
            <td class="col-center time">{{ time(row.claimedAt || row.createdAt) }}</td>
            <td class="note" :title="row.note">{{ row.note || '-' }}</td>
            <td class="actions-col">
              <div class="actions">
                <span v-if="row.publishStatus && row.publishStatus !== 'pending'" class="pub-badge" :class="`pub-${row.publishStatus}`">{{ ({processing:'发布中',published:'已发布',published_with_errors:'有警告',failed:'失败',skipped:'已跳过'} as Record<string,string>)[row.publishStatus] || row.publishStatus }}</span>
                <button class="link" @click="openRowEnrichment(row)">AI丰富信息</button>
                <button class="link" @click="editProduct(row)">编辑</button>
                <button class="link" @click="publishOne(row)">发布</button>
                <button class="link danger" @click="deleteOne(row)">删除</button>
                <button class="link" @click="addNote(row)">备注</button>
              </div>
            </td>
          </tr>
          <tr v-if="!rows.length"><td colspan="11" class="empty">{{ loading ? '正在加载…' : '暂无采集的商品。' }}</td></tr>
        </tbody>
      </table>
    </div>

    <footer class="footer">
      <div class="footer-left">
        <span>已选 <strong>{{ selected.size }}</strong> 个商品</span>
        <button
          class="btn sm"
          :disabled="busy || !selected.size"
          :title="selected.size ? `已选 ${selected.size} 个商品：批量生成建议，审核后可一键应用` : '请先勾选商品'"
          @click="openBatchEnrichment"
        >批量 AI 丰富信息</button>
        <button class="btn sm score-optimize-entry" :disabled="busy || !selected.size" @click="openBatchScoreOptimize">一键优化评分缺口</button>
        <button class="btn sm" :disabled="busy || !selected.size" @click="batchPublish">批量发布</button>
        <button class="btn sm danger" :disabled="busy || !selected.size" @click="batchDelete"><Trash2 :size="12" /> 批量删除</button>
      </div>
      <span class="footer-right">共 <strong>{{ total }}</strong> 条数据</span>
    </footer>

    <ContentScoreDialog
      :visible="Boolean(activeScoreProduct)"
      :product="activeScoreProduct"
      :card="activeScoreCard"
      @close="closeScore"
      @open-enrichment="openScoreEnrichment"
      @optimize-score="openScoreOptimize"
    />
    <EnrichmentDialog
      :visible="enrichmentVisible"
      :product-ids="enrichmentProductIds"
      :mode="enrichmentMode"
      @close="closeEnrichment"
      @applied="handleEnrichmentApplied"
    />
  </section>
</template>

<style scoped>
.collect-page{padding:0;color:#1f2d3d;background:#f5f7fa;height:100%;display:flex;flex-direction:column;overflow:hidden}
.page-heading{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px;flex-shrink:0}
h1{font-size:22px;font-weight:700;margin:0;color:#1f2d3d}
.page-heading p{color:#8492a6;font-size:12px;margin-top:4px}
.toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px;flex-shrink:0}
.search{display:flex;align-items:center;gap:6px;background:white;border:1px solid #dcdfe6;border-radius:4px;padding:0 10px;color:#a3aebd}
.search input{border:0;width:240px;padding:7px 0;font-size:13px}
.attr-filter{display:inline-flex;align-items:center;gap:6px;font-size:13px;color:#5a6a7d;background:white;border:1px solid #dcdfe6;border-radius:4px;padding:0 8px}
.attr-filter select{border:0;background:transparent;padding:7px 2px;font-size:13px;color:#1f2d3d;cursor:pointer}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;border:1px solid #dcdfe6;background:white;border-radius:4px;padding:7px 12px;font-size:13px;color:#5a6a7d;cursor:pointer;white-space:nowrap}
.btn:hover:not(:disabled){color:#1a73e8;border-color:#b9d4f5}
.btn:disabled{opacity:.5;cursor:default}
.btn.primary{background:#1a73e8;border-color:#1a73e8;color:white}
.btn.sm{padding:5px 10px;font-size:12px}
.btn.danger{color:#e64545;border-color:#f3b7b7}
.tabs{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px;flex-shrink:0}
.tab{border:1px solid #dcdfe6;background:white;border-radius:16px;padding:5px 14px;font-size:13px;color:#5a6a7d;cursor:pointer}
.tab.active{background:#1a73e8;border-color:#1a73e8;color:white}
.tab-count{font-size:12px;opacity:.8;margin-left:2px}
.error{padding:10px;background:#fef0f0;color:#e64545;margin-bottom:8px;border-radius:4px;flex-shrink:0}
.error button{text-decoration:underline}
.table-scroll{overflow:auto;border:1px solid #e4e8ee;border-radius:4px;background:white;flex:1;min-height:0}
table{border-collapse:separate;border-spacing:0;width:100%;font-size:13px;table-layout:fixed}
th,td{padding:10px 12px;border-bottom:1px solid #ebeef5;vertical-align:middle;text-align:left}
th{font-weight:600;background:#fafbfc;color:#606266;position:sticky;top:0;z-index:2}
td{overflow:hidden;text-overflow:ellipsis}
.col-center{text-align:center}
.col-right{text-align:right}
.product-cell{display:flex;gap:10px;align-items:flex-start;overflow:visible}
.thumb-wrapper{position:relative;width:54px;height:54px;flex-shrink:0}
.thumb-wrapper img{width:100%;height:100%;object-fit:contain;border-radius:4px;background:#f5f7fa;display:block}
.video-badge{position:absolute;bottom:2px;left:2px;right:2px;background:rgba(15,23,42,0.85);color:#fff;font-size:10px;line-height:14px;border-radius:2px;text-align:center;font-weight:600;padding:1px 2px;letter-spacing:-0.2px}
.product-meta{min-width:0;display:flex;flex-direction:column;gap:4px}
.product-name{font-weight:500;line-height:1.4;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.product-sub{font-size:12px;color:#8492a6;display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.sku-text{color:#64748b;font-weight:500}
.source-tag-badge{display:inline-flex;align-items:center;gap:3px;font-size:11px;font-weight:600;color:#ea580c;background:#fff7ed;border:1px solid #fed7aa;padding:1px 7px;border-radius:4px;text-decoration:none;line-height:1.4;transition:all .15s ease}
.source-tag-badge:hover{background:#ffedd5;color:#c2410c;border-color:#fdba74}
.source-tag-badge.plain{color:#94a3b8;background:#f8fafc;border-color:#e2e8f0}
.link-search1688{border:0;background:none;color:#64748b;font-size:11px;cursor:pointer;padding:0;text-decoration:none}
.link-search1688:hover{color:#ea580c;text-decoration:underline}
.dim{color:#94a3b8}
.badge{display:inline-block;background:#f4f4f5;color:#909399;border:1px solid #ececf0;border-radius:3px;padding:2px 8px;font-size:12px}
.cat{color:#5a6a7d}
.numeric{font-variant-numeric:tabular-nums}
.freight-cell{line-height:1.35;white-space:normal}
.price-line{display:flex;align-items:baseline;justify-content:space-between;gap:6px;white-space:nowrap}
.price-label{color:#8492a6;font-size:11px;flex-shrink:0}
.price-value{color:#1f2d3d;font-size:12px;overflow:hidden;text-overflow:ellipsis}
.price-value.dim{color:#94a3b8}
.time{color:#8492a6;font-size:12px}
.note{color:#8492a6;font-size:12px}
th.actions-col,td.actions-col{text-align:center;overflow:visible;min-width:260px}
.actions{display:flex;align-items:center;justify-content:center;gap:4px;flex-wrap:nowrap;white-space:nowrap}
.link{border:0;background:none;color:#1a73e8;cursor:pointer;font-size:12.5px;line-height:1.4;padding:2px 5px;border-radius:3px;white-space:nowrap;transition:background-color .15s ease,color .15s ease}
.link:hover{background:#eef5fe;color:#1558b0;text-decoration:none}
.link.danger{color:#e64545}
.link.danger:hover{background:#fef0f0;color:#c53030}
.pub-badge{display:inline-block;flex-shrink:0;padding:1px 6px;border-radius:8px;font-size:11px;line-height:1.5;white-space:nowrap;background:#f4f4f5;color:#909399}
.pub-published{background:#f0f9eb;color:#4caf50}
.pub-failed{background:#fef0f0;color:#e64545}
.pub-processing{background:#ecf5ff;color:#1a73e8}
.pub-published_with_errors{background:#fdf6ec;color:#e6a23c}
.attr-badge{display:inline-block;flex-shrink:0;padding:2px 8px;border-radius:8px;font-size:11px;line-height:1.5;white-space:nowrap;background:#f4f4f5;color:#909399;cursor:help}
.attr-complete{background:#f0f9eb;color:#4caf50}
.attr-supplement{background:#fdf6ec;color:#e6a23c}
.attr-action{background:#fef0f0;color:#e64545}
.score-cell{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;line-height:1.2;min-height:44px}
.attr-badge-mini{font-size:10.5px;padding:1px 6px;line-height:1.4;max-width:82px;overflow:hidden;text-overflow:ellipsis}
.empty{text-align:center;padding:55px 20px;color:#909399}
.footer{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 0 0;flex-shrink:0}
.footer-left{display:flex;align-items:center;gap:10px}
.footer-left span,.footer-right{font-size:13px;color:#5a6a7d}
input:focus,select:focus{outline:none;border-color:#1a73e8;box-shadow:0 0 0 2px #1a73e81f}
</style>
