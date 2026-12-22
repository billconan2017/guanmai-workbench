<template>
  <div class="fund-flow-live">
    <p class="ff-lead">分钟截面的行业主力净额（量脉逐股汇总，未采不补零）· 柚子全市场逐股净额按申万成分股归集成同表一列（亿，源口径）；盘后完整榜单见 复盘 · 资金流向</p>
    <section class="wb-panel ff-main">
      <MinuteIndustryFlow :day="day" :auto-refresh="autoRefresh"/>
    </section>
  </div>
</template>
<script setup>
import MinuteIndustryFlow from './MinuteIndustryFlow.vue'
defineProps({day:{type:String,required:true},autoRefresh:{type:Boolean,default:true}})
</script>
<style scoped>
.fund-flow-live{display:grid;gap:10px;align-items:start}
.ff-lead{margin:0;color:var(--text-2);font-size:12px;line-height:1.5;max-width:1000px}
.ff-main{min-width:0}
</style>
