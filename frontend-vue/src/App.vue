<script setup lang="ts">
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import TaskMonitor from '@/app/shell/TaskMonitor.vue'
</script>

<template>
  <el-config-provider :locale="zhCn">
    <router-view />
    <TaskMonitor />
  </el-config-provider>
</template>
