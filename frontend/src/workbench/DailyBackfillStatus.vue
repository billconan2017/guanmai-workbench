<template><section v-if="data&&data.state!=='idle'" class="wb-panel daily-fill"><div class="wb-panel-title"><div><h3>全市场日线补齐</h3><span>{{data.start}} — {{data.end}} · {{data.universe}}只股票</span></div><button class="wb-button small" @click="load">刷新进度</button></div><div class="daily-fill-summary"><strong>{{data.counts?.complete||0}}<small> / {{data.universe}} 已核验完整</small></strong><span>{{stateLabel}}</span><span>已检查 {{data.checked??checked}} · 待处理 {{data.pending??'—'}}</span></div><progress :value="data.counts?.complete||0" :max="data.universe||1"/><div class="wb-tags"><span v-for="(n,k) in gaps" :key="k">{{labels[k]||k}} {{n}}</span></div><p v-if="error" class="wb-footnote">{{error}}</p><details><summary>覆盖范围与剩余缺口</summary><p class="wb-footnote">{{data.scope}}。停牌、上市前及未返回日期分开核验；不填造K线。更新时间 {{data.updated_at||data.started_at}}</p><PagedList :items="data.unresolved||[]" v-slot="{rows: pageRows}"><p v-for="r in pageRows" :key="r.code" class="wb-footnote">{{r.code}} · {{labels[r.status]||r.status}} · 缺{{r.detail?.missing?.length??'—'}}个交易日</p></PagedList></details></section></template>
<script setup>
import PagedList from './PagedList.vue'
import {useLiveInterval} from './workbenchContext.js'
import {ref,computed,onMounted,onUnmounted} from 'vue'
import axios from 'axios'
const data=ref(),error=ref('');let active=true
const labels={not_applicable:'区间尚未上市',partial:'部分日期待核验',empty:'接口未返回',error:'调用失败待重试',invalid:'价格异常',conflict:'记录冲突'}
const checked=computed(()=>Object.values(data.value?.counts||{}).reduce((n,v)=>n+v,0))
const gaps=computed(()=>Object.fromEntries(Object.entries(data.value?.counts||{}).filter(([k])=>k!=='complete')))
const stateLabel=computed(()=>({running:'分批采集中',complete:'全部通过',finished_with_gaps:'本轮结束 · 仍有缺口',interrupted_network:'连接中断 · 等待续跑'}[data.value?.state]||'检查中'))
async function load(){try{const r=await axios.get('/api/workbench/daily-backfill-progress');if(active){data.value=r.data;error.value=''}}catch{if(active)error.value='进度暂不可读'}}
onMounted(load);useLiveInterval(load,30000)
onUnmounted(()=>{active=false})
</script>
<style scoped>
.daily-fill-summary{display:flex;gap:20px;align-items:center;font-size:12px;color:#597185}.daily-fill-summary strong{font-size:24px;color:#305571}.daily-fill-summary small{font-weight:400;font-size:12px;color:#597185}.daily-fill progress{width:100%;height:8px;margin:12px 0;accent-color:#557f9e}.daily-fill summary{font-size:12px;color:#58748a;cursor:pointer;margin-top:8px}@media(max-width:700px){.daily-fill-summary{flex-wrap:wrap;gap:8px}}
</style>
