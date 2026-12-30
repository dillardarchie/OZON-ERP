<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { http } from '@/shared/api/http'
import { toast } from '@/shared/toast'

const root = '/api/templates/listing'
const labels = { sku: '货号规则', image: '水印与改图', video: '视频模板' }
type Kind = keyof typeof labels
interface Shop { id: number; name: string; bindings: Record<Kind, number | null> }
interface Row {
  id: number; name: string; kind?: string; isDefault: boolean; enabled?: boolean
  config: { mode?: string; prefix?: string; suffix?: string; separator?: string; preset?: string
    durationSec?: number; maxImages?: number; enabled?: boolean; kind?: string }
}
const modes: Record<string, string> = {
  system_default: '系统默认', custom_prefix: '前缀 + 系统货号',
  custom_prefix_source_sku: '前缀 + 来源 SKU', custom_suffix: '系统货号 + 后缀',
}
const kind = ref<Kind>('sku')
const stores = ref<Shop[]>([])
const rows = ref<Row[]>([])
const busy = ref(false)
const error = ref('')
const library = computed(() => root + '/library/' + kind.value)
const fallback = computed(() => {
  const enabled = rows.value.filter(row => row.enabled !== false && row.config.enabled !== false)
  const retouch = enabled.filter(row => (row.kind ?? row.config.kind) === 'retouch')
  const pool = kind.value === 'image' && retouch.length ? retouch : enabled
  return pool.find(row => row.isDefault)?.name ?? '系统默认'
})
const editing = ref(false)
const preview = ref('')
let previewToken: string | undefined
const form = ref(draft())

function draft(row?: Row) {
  const cfg = row?.config
  return { id: row?.id, name: row?.name ?? '', enabled: row?.enabled ?? true, isDefault: row?.isDefault ?? false,
    mode: cfg?.mode ?? 'system_default', prefix: cfg?.prefix ?? '', suffix: cfg?.suffix ?? '',
    separator: cfg?.separator ?? '-', preset: cfg?.preset ?? '9:16', durationSec: cfg?.durationSec ?? 10,
    maxImages: cfg?.maxImages ?? 8, sample: 'ABC123', productId: '' }
}
function edit(row?: Row) {
  previewToken = undefined
  form.value = draft(row)
  editing.value = true
  error.value = ''
}
watch(form, () => { preview.value = '' }, { deep: true })
function config() {
  const { mode, prefix, suffix, separator, preset, durationSec, maxImages } = form.value
  if (kind.value === 'video') return { mode: 'slideshow', preset, durationSec, maxImages }
  return { mode, separator, prefix: mode.startsWith('custom_prefix') ? prefix : '', suffix: mode === 'custom_suffix' ? suffix : '' }
}
async function run(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try { await action() } catch (e) { error.value = (e as Error).message }
  finally { busy.value = false }
}
async function load() {
  const url = kind.value === 'image' ? '/api/media/watermark/templates' : library.value
  const [templates, shops] = await Promise.all([
    http.get<{ list: Row[] }>(url), http.get<{ list: Shop[] }>(root + '/stores'),
  ])
  rows.value = templates.data.list
  stores.value = shops.data.list
}
function select(next: Kind) {
  kind.value = next
  rows.value = []
  stores.value = []
  editing.value = false
  void run(load)
}
async function save() {
  const { id, name, enabled, isDefault } = form.value
  const body = { name, enabled, isDefault, config: config() }
  if (id) await http.put(library.value + '/' + id, body)
  else await http.post(library.value, body)
  editing.value = false
  toast('已保存', 'success')
  await load()
}
async function showPreview() {
  const { productId, sample } = form.value
  const context = productId ? { productId } : {
    previewToken, skus: ['a', 'b'].map(variantId => ({ variantId, sourceSku: sample })),
  }
  const { data } = await http.post<{ skus: { offerId: string }[], previewToken?: string }>(
    root + '/sku/preview', { config: config(), ...context },
  )
  if (!productId) previewToken = data.previewToken
  preview.value = data.skus.map(row => row.offerId).join(' · ')
}
async function remove(row: Row) {
  if (!window.confirm('删除「' + row.name + '」？')) return
  await http.delete(library.value + '/' + row.id)
  await load()
}
function name(id: number) { return rows.value.find(row => row.id === id)?.name ?? '失效绑定 #' + id }
function change(shop: Shop, event: Event) {
  const input = event.target as HTMLSelectElement
  const next = Number(input.value)
  const old = shop.bindings[kind.value]
  input.value = String(old ?? '')
  if (old && !window.confirm(shop.name + ' 将从「' + name(old) + '」切换到「' + (next ? name(next) : fallback.value) + '」，确认？')) return
  const url = root + '/stores/' + shop.id + '/' + kind.value
  void run(async () => {
    if (next) await http.put(url, { templateId: next, replace: Boolean(old), expectedId: old })
    else await http.delete(url, { params: { expectedId: old } })
    await load()
  })
}
function summary(row: Row) {
  const cfg = row.config
  if (kind.value === 'image') return (row.kind ?? cfg.kind) === 'retouch' ? '改图' : '水印'
  if (kind.value === 'video') return cfg.preset + ' · ' + cfg.durationSec + ' 秒 · 最多 ' + cfg.maxImages + ' 张'
  return [modes[cfg.mode ?? ''], cfg.prefix || cfg.suffix].filter(Boolean).join(' · ')
}
onMounted(() => run(load))
</script>

<template>
  <section class="listing" :aria-busy="busy">
    <header><h1>店铺上架设置</h1><button :disabled="busy" @click="run(load)">刷新</button></header>
    <nav><button v-for="(label, key) in labels" :key="key" :class="{ primary: key === kind }"
      :disabled="busy" @click="select(key)">{{ label }}</button></nav>
    <p v-if="kind === 'sku'">上架时按店铺为每个变体生成货号，保留手工及来源未知的历史货号。生成结果为 ASCII，最多 50 个字符。来源 SKU 为空时使用系统货号。</p>
    <p v-else-if="kind === 'video'">仅在评分优化勾选生成视频且商品缺少视频时使用。系统默认使用 9:16、10 秒、最多 8 张原图。</p>
    <p v-else>每店可绑定一个水印或改图模板。上架时需要公网素材托管，绑定失效会阻止发布。</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <form v-if="editing" @submit.prevent="run(save)">
      <fieldset :disabled="busy">
        <label>名称<input v-model.trim="form.name" maxlength="120" required /></label>
        <template v-if="kind === 'sku'">
          <label>生成方式<select v-model="form.mode"><option v-for="(label, key) in modes" :key="key" :value="key">{{ label }}</option></select></label>
          <label v-if="form.mode.startsWith('custom_prefix')">前缀<input v-model="form.prefix" required maxlength="24" /></label>
          <label v-if="form.mode === 'custom_suffix'">后缀<input v-model="form.suffix" required maxlength="24" /></label>
          <label v-if="form.mode !== 'system_default'">分隔符<select v-model="form.separator"><option>-</option><option>_</option><option>.</option><option value="">无</option></select></label>
          <label>商品 ID<input v-model.trim="form.productId" placeholder="留空使用示例" /></label>
          <label v-if="!form.productId">来源 SKU 示例<input v-model="form.sample" /></label>
          <small>{{ form.productId ? '按已保存的商品和变体试算，保留手工货号。' : '示例使用本次临时商品标识。实际货号取决于商品和变体标识。' }}</small>
          <button type="button" @click="run(showPreview)">预览货号</button><output>{{ preview }}</output>
        </template>
        <template v-else>
          <label>画面比例<select v-model="form.preset"><option>9:16</option><option>1:1</option><option>16:9</option></select></label>
          <label>时长（秒）<input v-model.number="form.durationSec" type="number" min="5" max="30" required /></label>
          <label>最多图片数<input v-model.number="form.maxImages" type="number" min="1" max="8" required /></label>
        </template>
        <label><input v-model="form.enabled" type="checkbox" /> 启用</label>
        <label><input v-model="form.isDefault" type="checkbox" /> 全局默认</label>
        <button class="primary">保存</button><button type="button" @click="editing = false">取消</button>
      </fieldset>
    </form>
    <div class="columns" v-else>
      <article>
        <header><h2>{{ labels[kind] }}</h2>
          <RouterLink v-if="kind === 'image'" to="/watermark-templates">管理水印模板</RouterLink>
          <button v-else class="primary" :disabled="busy" @click="edit()">新建{{ labels[kind] }}</button>
        </header>
        <p v-if="!busy && !rows.length">暂无模板</p>
        <div v-for="row in rows" :key="row.id" class="line">
          <div><strong>{{ row.name }}</strong> <b v-if="row.isDefault">全局默认</b>
            <span v-if="row.enabled === false || row.config.enabled === false">已停用</span>
            <small>{{ summary(row) }} · 已绑定 {{ stores.filter(s => s.bindings[kind] === row.id).length }} 家店铺</small></div>
          <template v-if="kind !== 'image'"><button :disabled="busy" @click="edit(row)">编辑</button><button :disabled="busy" @click="run(() => remove(row))">删除</button></template>
        </div>
      </article>
      <article>
        <header><h2>绑定店铺</h2><span>未绑定时使用 {{ fallback }}</span></header>
        <p v-if="!busy && !stores.length">暂无店铺</p>
        <label v-for="shop in stores" :key="shop.id" class="line">{{ shop.name }}
          <select :value="shop.bindings[kind] ?? ''" :disabled="busy" @change="change(shop, $event)">
            <option value="">未绑定 · {{ fallback }}</option>
            <option v-if="shop.bindings[kind] && !rows.some(r => r.id === shop.bindings[kind])" :value="shop.bindings[kind]" disabled>绑定失效，请切换或解绑</option>
            <option v-for="row in rows" :key="row.id" :value="row.id" :disabled="row.enabled === false || row.config.enabled === false">{{ row.name }}</option>
          </select>
        </label>
      </article>
    </div>
  </section>
</template>

<style scoped>
.listing { padding: 22px; color: #243649; font-size: 14px; overflow: auto; }
header, nav, fieldset, .line { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
header, .line { justify-content: space-between; }
h1 { font-size: 21px; } h2 { font-size: 16px; }
p, small, span { color: #536980; } small { display: block; margin-top: 5px; }
[role=alert] { color: #b42318; } b, a { color: #087c72; }
.columns { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(390px, 100%), 1fr)); gap: 18px; }
article, fieldset { background: white; border: 1px solid #dae3ec; border-radius: 10px; padding: 16px; }
.line { border-top: 1px solid #edf1f4; padding: 14px 0; overflow-wrap: anywhere; }
.line div { flex: 1; } fieldset { gap: 18px; } input, select { margin-left: 6px; max-width: 100%; }
button, select, input:not([type=checkbox]) { background: white; color: inherit; border: 1px solid #ccd7e0; border-radius: 6px; padding: 7px 11px; }
button { cursor: pointer; } button:hover { border-color: #087c72; } button.primary { background: #087c72; color: white; border-color: #087c72; }
button:disabled { cursor: wait; opacity: .65; }
</style>
