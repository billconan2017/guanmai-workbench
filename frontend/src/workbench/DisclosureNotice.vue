<template>
  <details v-if="warnings.length" class="disclosure-notice">
    <summary :title="warnings[0].detail">{{annotate?'公告风险':'观察隔离'}} · {{warnings[0].name}} {{warnings[0].code}} · {{warnings[0].reason}}{{warnings.length>1?' 等 '+warnings.length+' 只':''}}
      <span>首条收件 {{warnings[0].first}} · {{annotate?'保留原始决策':'已移出观察列表'}}{{status}}</span>
    </summary>
    <div class="disclosure-list">
      <div v-for="r in warnings" :key="r.code" class="disclosure-item">
        <button type="button" class="wb-text-button" @click="$emit('stock',r.code)">{{r.name}} {{r.code}} ↗</button>
        <span :title="r.detail">{{r.reason}}</span>
        <small>最新消息收于 {{r.received}}</small>
        <div v-if="r.detail && r.detail!==r.reason" class="disclosure-detail">{{r.detail}}</div>
      </div>
    </div>
  </details>
  <small v-else-if="notice" role="status" class="disclosure-note">{{notice}}</small>
</template>

<script setup>
import {computed} from 'vue'
import {useWorkbenchContext} from './workbenchContext.js'
const props=defineProps({rows:Array,annotate:Boolean})
defineEmits(['stock'])
const {disclosure}=useWorkbenchContext()
const warnings=computed(()=>{
  const map=disclosure?.value.byCode
  if(!map?.size)return []
  const hits=new Map()
  for(const row of props.rows||[]){
    const risk=map.get(row.code)
    if(risk && !hits.has(row.code))hits.set(row.code,{...risk,name:row.name||risk.name})
  }
  return [...hits.values()]
})
const status=computed(()=>disclosure.value.stale?' · 清单待更新':
  disclosure.value.status==='partial'?' · 清单不完整':'')
const notice=computed(()=>{
  const data=disclosure?.value
  if(!data||data.status==='off')return ''
  if(data.status==='loading')return '正在核对公告风险…'
  if(data.status==='missing')return '公告风险清单暂缺 · 原名单待核'
  if(data.stale)return '公告风险清单未更新 · 等待重试'
  if(data.status==='partial')return '公告风险清单不完整 · 仍有待核项'
  return data.byCode.size?'':'公告风险清单为空 · 待核'
})
</script>

<style scoped>
.disclosure-notice,.disclosure-note{display:block;grid-column:1/-1;min-width:0;color:var(--warn);font-size:13px;line-height:1.55;margin:6px 0}
.disclosure-notice{background:var(--warn-soft);border:1px solid color-mix(in srgb,var(--warn) 35%,transparent);border-radius:8px;padding:0 10px}
.disclosure-notice summary{line-height:20px;padding:8px 0;font-weight:600;cursor:pointer}
.disclosure-notice summary span,.disclosure-item small,.disclosure-detail{color:var(--text-2);font-weight:400;font-size:12px}
.disclosure-notice summary span{margin-left:8px}
.disclosure-list{max-height:240px;overflow:auto}
.disclosure-item{display:flex;align-items:center;gap:4px 12px;flex-wrap:wrap;border-top:1px solid var(--line);padding:4px 0;overflow-wrap:anywhere}
.disclosure-item small{margin-left:auto;font-variant-numeric:tabular-nums}
.disclosure-detail{flex:1 1 100%;padding-bottom:4px}
</style>
