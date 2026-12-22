<template>
  <div class="chart-module-error" role="alert">
    <span>{{ updating ? '版本已更新，正在重新加载…' : '图表组件未能加载' }}</span>
    <button v-if="!updating" type="button" class="wb-button small" @click="reload">重新加载页面</button>
  </div>
</template>
<script setup>
import {onBeforeUnmount, onMounted, ref} from 'vue'
import {newChartRelease} from './chartModuleRecovery.js'

const updating = ref(false)
let active = true
let timer
function reload() { window.location.reload() }
onMounted(async () => {
  if (await newChartRelease() && active) {
    updating.value = true
    timer = setTimeout(reload, 250)
  }
})
onBeforeUnmount(() => { active = false; clearTimeout(timer) })
</script>
<style scoped>
.chart-module-error{display:flex;align-items:center;gap:12px;padding:16px;color:var(--text-2);background:var(--surface-2);border-radius:10px}
</style>
