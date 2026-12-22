<template>
  <section v-if="stats?.rounds" class="decision-rounds" aria-label="早盘市场检查">
    <div class="round-title">
      <strong>市场检查 · {{ stats.rounds }} 轮</strong>
      <HelpTip label="市场检查口径">每轮按当时全市场行情判定。通过后，个股仍需满足入场与风控要求。曾触发按股票去重，末轮确认只统计最后一轮。</HelpTip>
    </div>
    <div class="round-track" aria-hidden="true">
      <i v-for="part in parts" :key="part.name" :style="{ flexGrow:part.value, background:part.color }"/>
    </div>
    <div class="round-labels">
      <span v-for="part in parts" :key="part.name">
        <i :style="{background:part.color}"/>{{part.name}} <b>{{part.value}}</b>
      </span>
    </div>
  </section>
</template>
<script setup>
import {computed} from 'vue'
import HelpTip from './HelpTip.vue'
const props=defineProps({stats:Object})
const parts=computed(()=>{
  const row=props.stats
  const values=[
    {name:'行情不足',value:row.market_data_rounds,color:'var(--warn)'},
    {name:'市场偏弱',value:row.market_weak_rounds,color:'var(--violet)'},
    {name:'通过',value:row.market_pass_rounds,color:'var(--teal)'},
  ].filter(item=>Number.isInteger(item.value) && item.value>=0)
  const rest=row.rounds-values.reduce((total,item)=>total+item.value,0)
  if(rest>0)values.push({name:'未分类',value:rest,color:'var(--text-3)'})
  return values
})
</script>
<style scoped>
.decision-rounds{min-width:0;font-size:13px;font-variant-numeric:tabular-nums;margin-block:4px 12px}
.round-title,.round-labels,.round-labels span{display:flex;align-items:center}
.round-title,.round-labels{justify-content:space-between;flex-wrap:wrap;gap:4px 10px}
.round-title strong,.round-labels b{color:var(--text)}
.round-labels span{gap:5px;color:var(--text-2)}
.round-labels i{height:7px;width:7px;border-radius:50%}
.round-track{height:6px;background:var(--surface-3);display:flex;border-radius:5px;overflow:hidden;margin-bottom:8px}
.round-track i{flex-basis:0}
</style>
