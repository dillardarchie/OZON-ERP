<script setup lang="ts">
import { ExternalLink, MonitorSmartphone, X } from 'lucide-vue-next'

defineProps<{ visible: boolean }>()

const emit = defineEmits<{
  (e: 'update:visible', value: boolean): void
  (e: 'select', mode: 'popup' | 'tab'): void
}>()

function close() {
  emit('update:visible', false)
}
</script>

<template>
  <div v-if="visible" class="pt-modal-mask" style="z-index: 2300" @click.self="close">
    <div class="pt-modal pt-mode-dialog" style="width: 480px" role="dialog" aria-modal="true">
      <div class="pt-modal__header pt-mode-dialog__header">
        <div class="pt-modal__title">选择巡查方式</div>
        <button type="button" class="pt-modal__close" aria-label="关闭" @click="close">
          <X :size="18" />
        </button>
      </div>
      <div class="pt-mode-dialog__body">
        <p class="pt-mode-dialog__desc">请选择本次巡查跟卖的打开方式，两种方式都会抓取跟卖数量和价格。</p>
        <button type="button" class="pt-mode-option" @click="emit('select', 'popup')">
          <span class="pt-mode-option__icon"><MonitorSmartphone :size="22" /></span>
          <span class="pt-mode-option__text">
            <span class="pt-mode-option__title">小窗口弹窗</span>
            <span class="pt-mode-option__sub">由插件弹出很小的独立窗口抓取，请确认插件已开启。</span>
          </span>
        </button>
        <button type="button" class="pt-mode-option" @click="emit('select', 'tab')">
          <span class="pt-mode-option__icon"><ExternalLink :size="22" /></span>
          <span class="pt-mode-option__text">
            <span class="pt-mode-option__title">独立浏览器查询</span>
            <span class="pt-mode-option__sub">使用 ERP 自带的独立浏览器（后台）打开 Ozon 商品页查询报价，无需人工操作。</span>
          </span>
        </button>
      </div>
    </div>
  </div>
</template>
