<script setup lang="ts">
/**
 * 副内容（richContent）生成模板管理弹窗。
 * 内置模板只读（仅可复制为新模板），自定义模板支持新建/编辑/删除；支持恢复默认
 * （清除全部自定义模板）。字段校验与后端 enrichment_templates 保持一致。
 */
import { computed, ref, watch } from 'vue'
import { X } from 'lucide-vue-next'
import { http } from '@/shared/api/http'
import {
  FALLBACK_RICH_TEMPLATES,
  RICH_TEMPLATE_IMAGE_SOURCE_OPTIONS,
  RICH_TEMPLATE_KIND_OPTIONS,
  RICH_TEMPLATE_LAYOUT_OPTIONS,
  richTemplateImageSourceLabel,
  richTemplateKindLabel,
  richTemplateLayoutLabel,
  type RichTemplate,
  type RichTemplateListResponse,
  type RichTemplateResponse,
} from '../utils/contentScore'

const MAX_PROMPT_HINT_CHARS = 300

const props = withDefaults(defineProps<{
  visible: boolean
  templates?: RichTemplate[]
}>(), {
  templates: () => [],
})
const emit = defineEmits<{
  (e: 'close'): void
  (e: 'updated', list: RichTemplate[]): void
}>()

const rows = ref<RichTemplate[]>([])
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const formError = ref('')
const formOpen = ref(false)
const editingId = ref('')
const copyingBuiltin = ref(false)

const form = ref({
  name: '',
  kind: 'image_text',
  imageSource: 'main',
  maxImages: 4 as number | string,
  layout: 'auto',
  promptHint: '',
})

const formTitle = computed(() => {
  if (editingId.value) return '编辑自定义模板'
  if (copyingBuiltin.value) return '复制内置模板为新模板'
  return '新建自定义模板'
})
const sourceOptions = computed(() => (
  form.value.kind === 'text_only'
    ? RICH_TEMPLATE_IMAGE_SOURCE_OPTIONS.filter(opt => opt.value === 'none')
    : RICH_TEMPLATE_IMAGE_SOURCE_OPTIONS.filter(opt => opt.value !== 'none')
))
const layoutOptions = computed(() => (
  form.value.kind === 'text_only'
    ? [{ value: 'text', label: '纯文字（text）' }]
    : RICH_TEMPLATE_LAYOUT_OPTIONS.filter(opt => opt.value !== 'text')
))

function sortedRows(list: RichTemplate[]): RichTemplate[] {
  return [...list].sort((a, b) => {
    const builtinDiff = Number(Boolean(b.builtin)) - Number(Boolean(a.builtin))
    if (builtinDiff !== 0) return builtinDiff
    const sortDiff = Number(a.sortOrder ?? 100) - Number(b.sortOrder ?? 100)
    if (sortDiff !== 0) return sortDiff
    return 0
  })
}

function fallbackRows(): RichTemplate[] {
  return FALLBACK_RICH_TEMPLATES.map(row => ({ ...row }))
}

async function loadTemplates() {
  loading.value = true
  error.value = ''
  try {
    const response = await http.get<RichTemplateListResponse>('/api/catalog/rich-templates')
    const data = response.data
    if (!data || !Array.isArray(data.list) || !data.list.length) {
      throw new Error('模板列表响应格式无效')
    }
    rows.value = sortedRows(data.list)
    emit('updated', rows.value)
  } catch (e) {
    error.value = `加载模板列表失败：${(e as Error).message}`
    if (!rows.value.length) rows.value = fallbackRows()
  } finally {
    loading.value = false
  }
}

function resetForm() {
  editingId.value = ''
  copyingBuiltin.value = false
  formError.value = ''
  form.value = {
    name: '',
    kind: 'image_text',
    imageSource: 'main',
    maxImages: 4,
    layout: 'auto',
    promptHint: '',
  }
}

function closeForm() {
  formOpen.value = false
  resetForm()
}

function openCreate() {
  resetForm()
  formOpen.value = true
}

function openCopy(template: RichTemplate) {
  resetForm()
  copyingBuiltin.value = Boolean(template.builtin)
  form.value = {
    name: `${template.name} 副本`.slice(0, 80),
    kind: template.kind || 'image_text',
    imageSource: template.imageSource || (template.kind === 'text_only' ? 'none' : 'main'),
    maxImages: Number(template.maxImages) || (template.kind === 'text_only' ? 1 : 4),
    layout: template.layout || (template.kind === 'text_only' ? 'text' : 'auto'),
    promptHint: template.promptHint || '',
  }
  formOpen.value = true
}

function openEdit(template: RichTemplate) {
  if (template.builtin) return
  resetForm()
  editingId.value = template.id
  form.value = {
    name: template.name,
    kind: template.kind || 'image_text',
    imageSource: template.imageSource || 'main',
    maxImages: Number(template.maxImages) || 4,
    layout: template.layout || 'auto',
    promptHint: template.promptHint || '',
  }
  formOpen.value = true
}

function onKindChange() {
  if (form.value.kind === 'text_only') {
    form.value.imageSource = 'none'
    form.value.maxImages = 1
    form.value.layout = 'text'
  } else {
    if (form.value.imageSource === 'none') form.value.imageSource = 'main'
    if (form.value.layout === 'text') form.value.layout = 'auto'
    if (Number(form.value.maxImages) === 1) form.value.maxImages = 4
  }
}

function normalizedHint(): string {
  return String(form.value.promptHint || '').trim().replace(/\s+/g, ' ')
}

function validateForm(): string {
  const name = String(form.value.name || '').trim()
  if (!name) return '请填写模板名称'
  if (name.length > 80) return '模板名称不能超过 80 个字符'
  if (form.value.kind === 'text_only') {
    if (form.value.imageSource !== 'none') return '纯文字模板不取图，图片来源必须为 none'
    if (form.value.layout !== 'text' && form.value.layout !== 'auto') {
      return '纯文字模板不支持图文布局，布局需为 text'
    }
    if (Number(form.value.maxImages) !== 1) return '纯文字模板不使用图片，最多图片数必须为 1'
  } else if (form.value.kind === 'image_text') {
    if (!['main', 'detail', 'all'].includes(String(form.value.imageSource))) {
      return '图文模板需要选择图片来源（主图 / 细节图 / 全部图片）'
    }
    if (!['auto', 'chess', 'roll'].includes(String(form.value.layout))) {
      return '图文模板不支持纯文字布局，请选择 auto / chess / roll'
    }
    const maxImages = Number(form.value.maxImages)
    if (!Number.isInteger(maxImages) || maxImages < 1 || maxImages > 8) {
      return '最多图片数必须是 1–8 的整数'
    }
  } else {
    return '模板类型必须是 image_text（图文）或 text_only（纯文字）'
  }
  if (normalizedHint().length > MAX_PROMPT_HINT_CHARS) {
    return `附加风格提示不能超过 ${MAX_PROMPT_HINT_CHARS} 个字符`
  }
  return ''
}

async function saveTemplate() {
  if (saving.value) return
  const message = validateForm()
  if (message) {
    formError.value = message
    return
  }
  formError.value = ''
  saving.value = true
  const payload = {
    name: String(form.value.name || '').trim(),
    kind: form.value.kind,
    imageSource: form.value.kind === 'text_only' ? 'none' : form.value.imageSource,
    maxImages: form.value.kind === 'text_only' ? 1 : Number(form.value.maxImages),
    layout: form.value.kind === 'text_only' ? 'text' : form.value.layout,
    promptHint: normalizedHint(),
  }
  try {
    let saved: RichTemplate | null = null
    if (editingId.value) {
      const response = await http.put<RichTemplateResponse>(
        `/api/catalog/rich-templates/${editingId.value}`,
        payload,
      )
      saved = response.data?.template || null
      if (!saved) throw new Error('后端未返回模板信息')
      rows.value = sortedRows(rows.value.map(row => (row.id === saved!.id ? saved! : row)))
    } else {
      const response = await http.post<RichTemplateResponse>('/api/catalog/rich-templates', payload)
      saved = response.data?.template || null
      if (!saved) throw new Error('后端未返回模板信息')
      rows.value = sortedRows([...rows.value, saved])
    }
    emit('updated', rows.value)
    closeForm()
  } catch (e) {
    formError.value = `保存失败：${(e as Error).message}`
  } finally {
    saving.value = false
  }
}

async function deleteTemplate(template: RichTemplate) {
  if (template.builtin || saving.value) return
  error.value = ''
  saving.value = true
  try {
    await http.delete(`/api/catalog/rich-templates/${template.id}`)
    rows.value = rows.value.filter(row => row.id !== template.id)
    if (editingId.value === template.id) closeForm()
    emit('updated', rows.value)
  } catch (e) {
    error.value = `删除模板失败：${(e as Error).message}`
  } finally {
    saving.value = false
  }
}

async function resetDefaults() {
  if (saving.value) return
  error.value = ''
  saving.value = true
  try {
    const response = await http.post<RichTemplateListResponse>('/api/catalog/rich-templates/reset', {})
    const list = response.data?.list
    rows.value = Array.isArray(list) && list.length ? sortedRows(list) : fallbackRows()
    emit('updated', rows.value)
    closeForm()
  } catch (e) {
    error.value = `恢复默认失败：${(e as Error).message}`
  } finally {
    saving.value = false
  }
}

watch(
  () => props.visible,
  (visible) => {
    if (!visible) return
    error.value = ''
    closeForm()
    rows.value = props.templates?.length ? sortedRows(props.templates) : fallbackRows()
    void loadTemplates()
  },
  { immediate: true },
)
</script>

<template>
  <div
    v-if="visible"
    class="rich-template-manager-overlay"
    @click.self="emit('close')"
  >
    <section
      class="rich-template-manager"
      role="dialog"
      aria-modal="true"
      aria-label="管理副内容模板"
      tabindex="-1"
    >
      <header class="manager-head">
        <div>
          <h3>管理副内容模板</h3>
          <p class="manager-sub">内置模板只读，可复制为自定义模板；自定义模板可编辑或删除。</p>
        </div>
        <button type="button" class="manager-close" aria-label="关闭模板管理" @click="emit('close')">
          <X :size="16" />
        </button>
      </header>

      <div class="manager-body">
        <div v-if="error" class="manager-error" role="alert">{{ error }}</div>

        <div class="manager-toolbar">
          <button type="button" class="mini-btn new-template-btn" :disabled="saving" @click="openCreate">新建模板</button>
          <button type="button" class="mini-btn reset-templates-btn" :disabled="saving" @click="resetDefaults">恢复默认（清除自定义模板）</button>
          <span class="manager-tip">纯文字模板不选图、不调用视觉模型（vision），无图商品也可生成。</span>
        </div>

        <div v-if="loading" class="manager-loading">正在加载模板…</div>
        <ul v-else class="template-list">
          <li
            v-for="tpl in rows"
            :key="tpl.id"
            class="template-row"
            :data-template-id="tpl.id"
            :data-builtin="tpl.builtin ? 'true' : 'false'"
          >
            <div class="template-row-main">
              <div class="template-row-title">
                <strong class="template-name">{{ tpl.name }}</strong>
                <span class="template-badge" :class="tpl.builtin ? 'builtin' : 'custom'">
                  {{ tpl.builtin ? '内置' : '自定义' }}
                </span>
                <span v-if="tpl.isDefault" class="template-badge default">默认</span>
              </div>
              <div class="template-meta">
                {{ richTemplateKindLabel(tpl.kind) }} · {{ richTemplateImageSourceLabel(tpl.imageSource) }}
                · 最多 {{ tpl.maxImages }} 张 · {{ richTemplateLayoutLabel(tpl.layout) }}
              </div>
              <div v-if="tpl.promptHint" class="template-hint">风格提示：{{ tpl.promptHint }}</div>
            </div>
            <div class="template-row-actions">
              <button
                type="button"
                class="mini-btn template-copy-btn"
                :disabled="saving"
                @click="openCopy(tpl)"
              >复制</button>
              <template v-if="!tpl.builtin">
                <button
                  type="button"
                  class="mini-btn template-edit-btn"
                  :disabled="saving"
                  @click="openEdit(tpl)"
                >编辑</button>
                <button
                  type="button"
                  class="mini-btn danger template-delete-btn"
                  :disabled="saving"
                  @click="deleteTemplate(tpl)"
                >删除</button>
              </template>
            </div>
          </li>
        </ul>

        <form v-if="formOpen" class="template-form" @submit.prevent="saveTemplate">
          <h4 class="form-title">{{ formTitle }}</h4>
          <div class="form-grid">
            <label class="form-field">
              <span>模板名称</span>
              <input
                v-model="form.name"
                type="text"
                class="template-name-input"
                aria-label="模板名称"
                maxlength="80"
                placeholder="例如：细节图优先（口语卖点）"
              />
            </label>
            <label class="form-field">
              <span>模板类型</span>
              <select
                v-model="form.kind"
                class="template-kind-select"
                aria-label="模板类型"
                @change="onKindChange"
              >
                <option v-for="opt in RICH_TEMPLATE_KIND_OPTIONS" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </option>
              </select>
            </label>
            <label class="form-field">
              <span>图片来源</span>
              <select
                v-model="form.imageSource"
                class="template-source-select"
                aria-label="图片来源"
                :disabled="form.kind === 'text_only'"
              >
                <option v-for="opt in sourceOptions" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </option>
              </select>
            </label>
            <label class="form-field">
              <span>最多图片数（1–8）</span>
              <input
                v-model.number="form.maxImages"
                type="number"
                class="template-max-images-input"
                aria-label="最多图片数"
                min="1"
                max="8"
                :disabled="form.kind === 'text_only'"
              />
            </label>
            <label class="form-field">
              <span>布局</span>
              <select
                v-model="form.layout"
                class="template-layout-select"
                aria-label="布局"
                :disabled="form.kind === 'text_only'"
              >
                <option v-for="opt in layoutOptions" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </option>
              </select>
            </label>
            <label class="form-field form-field-wide">
              <span>附加风格提示（可选，≤300 字）</span>
              <textarea
                v-model="form.promptHint"
                class="template-prompt-hint-input"
                aria-label="附加风格提示"
                rows="2"
                maxlength="300"
                placeholder="仅作为风格补充，不会覆盖 V03 结构、俄语要求与安全约束"
              ></textarea>
            </label>
          </div>
          <div v-if="form.kind === 'text_only'" class="template-text-only-hint">
            纯文字模板：不选图、不调用视觉模型（vision），生成 raTextBlock 纯文字富内容。
          </div>
          <div v-if="formError" class="template-form-error" role="alert">{{ formError }}</div>
          <div class="form-actions">
            <button type="button" class="mini-btn template-cancel-btn" :disabled="saving" @click="closeForm">取消</button>
            <button type="submit" class="btn primary template-save-btn" :disabled="saving">
              {{ saving ? '正在保存…' : (editingId ? '保存修改' : '创建模板') }}
            </button>
          </div>
        </form>
      </div>

      <footer class="manager-foot">
        <button type="button" class="btn" @click="emit('close')">关闭</button>
      </footer>
    </section>
  </div>
</template>

<style scoped>
.rich-template-manager-overlay{position:fixed;inset:0;z-index:1300;background:rgba(15,23,42,.42);display:flex;align-items:center;justify-content:center;padding:18px}
.rich-template-manager{width:min(760px,96vw);max-height:88vh;background:#fff;border-radius:10px;box-shadow:0 18px 48px rgba(15,23,42,.24);display:flex;flex-direction:column;overflow:hidden}
.manager-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;padding:14px 18px;border-bottom:1px solid #ebeef5}
.manager-head h3{margin:0;font-size:16px;font-weight:700;color:#1f2d3d}
.manager-sub{margin:4px 0 0;font-size:12px;color:#8492a6;line-height:1.5}
.manager-close{border:0;background:transparent;color:#8492a6;cursor:pointer;padding:4px;border-radius:4px;display:inline-flex}
.manager-close:hover{background:#f2f4f7;color:#1f2d3d}
.manager-body{padding:14px 18px;overflow:auto;flex:1;min-height:0;display:flex;flex-direction:column;gap:10px}
.manager-error{padding:8px 11px;border-radius:6px;background:#fef0f0;color:#c73535;font-size:12.5px;border:1px solid #fde2e2}
.manager-toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.manager-tip{font-size:11.5px;color:#8492a6;line-height:1.5}
.manager-loading{padding:18px;text-align:center;color:#8492a6;font-size:12.5px}
.template-list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:7px}
.template-row{border:1px solid #e4e8ee;border-radius:7px;padding:9px 10px;display:flex;align-items:flex-start;justify-content:space-between;gap:10px;background:#fafbfc}
.template-row[data-builtin="true"]{background:#f7faff;border-color:#dbe7f7}
.template-row-main{min-width:0;flex:1}
.template-row-title{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.template-name{font-size:13px;color:#1f2d3d}
.template-badge{padding:1px 7px;border-radius:8px;font-size:10.5px;background:#f4f4f5;color:#606266}
.template-badge.builtin{background:#eef4fe;color:#365a8f}
.template-badge.custom{background:#f0f9eb;color:#16803c}
.template-badge.default{background:#fdf6ec;color:#9a5b00}
.template-meta{margin-top:3px;font-size:11.5px;color:#5a6a7d;line-height:1.5}
.template-hint{margin-top:2px;font-size:11.5px;color:#8492a6;line-height:1.5;word-break:break-word}
.template-row-actions{display:flex;gap:5px;flex-shrink:0;flex-wrap:wrap;justify-content:flex-end}
.mini-btn{border:1px solid #dcdfe6;background:#fff;border-radius:4px;padding:4px 9px;font-size:11.5px;color:#5a6a7d;cursor:pointer}
.mini-btn:hover:not(:disabled){color:#1a73e8;border-color:#b9d4f5}
.mini-btn:disabled{opacity:.5;cursor:default}
.mini-btn.danger{color:#c73535;border-color:#f3c4c4}
.template-form{border:1px solid #dbe7f7;border-radius:8px;padding:12px;background:#fbfdff}
.form-title{margin:0 0 9px;font-size:13px;color:#1f2d3d}
.form-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}
@media (max-width:640px){.form-grid{grid-template-columns:1fr}}
.form-field{display:flex;flex-direction:column;gap:4px;font-size:12px;color:#5a6a7d}
.form-field-wide{grid-column:1 / -1}
.form-field input,.form-field select,.form-field textarea{border:1px solid #dcdfe6;border-radius:4px;padding:6px 8px;font-size:12.5px;color:#1f2d3d;background:#fff;font-family:inherit}
.form-field input:disabled,.form-field select:disabled{background:#f4f4f5;color:#909399}
.template-text-only-hint{margin-top:7px;font-size:11.5px;color:#365a8f;background:#f4f8ff;border:1px solid #e1ecff;border-radius:5px;padding:6px 8px;line-height:1.5}
.template-form-error{margin-top:7px;font-size:12px;color:#c73535;background:#fef0f0;border:1px solid #fde2e2;border-radius:5px;padding:6px 8px;line-height:1.5}
.form-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:10px}
.manager-foot{display:flex;justify-content:flex-end;padding:10px 18px;border-top:1px solid #ebeef5;background:#fafbfc}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;border:1px solid #dcdfe6;background:#fff;border-radius:4px;padding:6px 12px;font-size:12.5px;color:#5a6a7d;cursor:pointer;white-space:nowrap}
.btn:hover:not(:disabled){color:#1a73e8;border-color:#b9d4f5}
.btn:disabled{opacity:.5;cursor:default}
.btn.primary{background:#1a73e8;border-color:#1a73e8;color:#fff}
.btn.primary:hover:not(:disabled){background:#1558b0;border-color:#1558b0;color:#fff}
</style>
