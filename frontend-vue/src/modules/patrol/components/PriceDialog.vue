<script setup lang="ts">
import { reactive, ref, watch } from 'vue'
import { Loader2, X } from 'lucide-vue-next'
import { getPriceInfo, updateProductPrice } from '../api/patrol'
import type { PatrolId, PatrolProductRow } from '../types'
import { extractErrorText, translatePriceError } from '../utils'
import { toast } from '@/shared/toast'

const props = defineProps<{
  visible: boolean
  row: PatrolProductRow | null
}>()

const emit = defineEmits<{
  (e: 'update:visible', value: boolean): void
  (e: 'saved'): void
}>()

const loading = ref(false)
const submitting = ref(false)
const form = reactive({
  shopId: '' as PatrolId | null,
  offerId: '',
  productId: '',
  currencyCode: '',
  price: '',
  oldPrice: '',
  minPrice: '',
})
let seq = 0

function resetForm() {
  form.shopId = null
  form.offerId = ''
  form.productId = ''
  form.currencyCode = ''
  form.price = ''
  form.oldPrice = ''
  form.minPrice = ''
}

function close() {
  emit('update:visible', false)
}

async function load() {
  const row = props.row
  if (!row) return
  const mySeq = ++seq
  resetForm()
  form.shopId = row.shopId ?? null
  form.offerId = row.offerId == null ? '' : String(row.offerId)
  form.productId = row.productId == null ? '' : String(row.productId)
  form.currencyCode = row.currencyCode ?? ''
  loading.value = true
  try {
    const res = await getPriceInfo(row.shopId ?? '', form.offerId)
    if (mySeq !== seq) return
    const item = res?.items?.[0]
    if (!item || !item.price) {
      toast('未获取到价格信息', 'warning')
      close()
      return
    }
    form.offerId = item.offerId == null ? form.offerId : String(item.offerId)
    form.productId = item.productId == null ? form.productId : String(item.productId)
    form.currencyCode = item.price.currencyCode == null ? form.currencyCode : String(item.price.currencyCode)
    form.price = item.price.price == null ? '' : String(item.price.price)
    form.oldPrice = item.price.oldPrice == null ? '' : String(item.price.oldPrice)
    form.minPrice = item.price.minPrice == null ? '' : String(item.price.minPrice)
  } catch (e) {
    if (mySeq !== seq) return
    const raw = extractErrorText(e, '')
    toast(translatePriceError(raw) || raw || '获取价格信息失败，请稍后重试', 'error')
    close()
  } finally {
    if (mySeq === seq) loading.value = false
  }
}

watch(
  () => [props.visible, props.row?.id] as const,
  ([visible]) => {
    if (visible) load()
  },
)

async function submit() {
  if (submitting.value || loading.value || !props.row) return
  submitting.value = true
  try {
    await updateProductPrice(props.row.id, {
      price: form.price,
      oldPrice: form.oldPrice,
      minPrice: form.minPrice,
      currencyCode: form.currencyCode,
      confirm: true,
    })
    toast('价格修改成功！', 'success')
    emit('saved')
    close()
  } catch (e) {
    const raw = extractErrorText(e, '')
    toast(translatePriceError(raw) || raw || '价格修改失败，请稍后重试', 'error')
  } finally {
    submitting.value = false
  }
}

function cancel() {
  if (submitting.value) return
  close()
}
</script>

<template>
  <div v-if="visible" class="pt-modal-mask" style="z-index: 2300" @click.self="cancel">
    <div class="pt-modal pt-price-dialog" style="width: 720px" role="dialog" aria-modal="true">
      <div class="pt-modal__header">
        <div class="pt-modal__title">修改价格</div>
        <button type="button" class="pt-modal__close" aria-label="关闭" @click="cancel">
          <X :size="18" />
        </button>
      </div>
      <div class="pt-price-dialog__body">
        <div v-if="loading" class="pt-price-dialog__loading">
          <Loader2 :size="20" class="pt-spin" />
          <span>Loading</span>
        </div>
        <div class="pt-price-form">
          <label class="pt-form-item">
            <span class="pt-form-item__label">商品货号</span>
            <input
              v-model="form.offerId"
              class="pt-input is-disabled"
              type="text"
              placeholder="请输入商品货号"
              disabled
            />
          </label>
          <label class="pt-form-item">
            <span class="pt-form-item__label">商品编号</span>
            <input
              v-model="form.productId"
              class="pt-input is-disabled"
              type="text"
              placeholder="请输入商品编号"
              disabled
            />
          </label>
          <label class="pt-form-item">
            <span class="pt-form-item__label">货币类型</span>
            <input
              v-model="form.currencyCode"
              class="pt-input is-disabled"
              type="text"
              placeholder="请输入货币类型"
              disabled
            />
          </label>
          <label class="pt-form-item">
            <span class="pt-form-item__label">商品售价</span>
            <input
              v-model="form.price"
              class="pt-input"
              type="text"
              placeholder="请输入商品售价"
              :disabled="loading || submitting"
            />
          </label>
          <label class="pt-form-item">
            <span class="pt-form-item__label">折扣前的价格</span>
            <input
              v-model="form.oldPrice"
              class="pt-input"
              type="text"
              placeholder="请输入折扣前的价格"
              :disabled="loading || submitting"
            />
          </label>
          <label class="pt-form-item">
            <span class="pt-form-item__label">商品最低价格</span>
            <input
              v-model="form.minPrice"
              class="pt-input"
              type="text"
              placeholder="请输入商品最低价格"
              :disabled="loading || submitting"
            />
          </label>
        </div>
      </div>
      <div class="pt-modal__footer">
        <button type="button" class="pt-btn pt-btn--default" :disabled="submitting" @click="cancel">取 消</button>
        <button
          type="button"
          class="pt-btn pt-btn--primary"
          :disabled="loading || submitting"
          @click="submit"
        >
          确 定
        </button>
      </div>
    </div>
  </div>
</template>
