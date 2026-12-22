<template><section v-if="data?.ready" class="wb-panel"><h3>亏损诊断与过滤代价</h3><p class="wb-notice">候选不等于买点。华天科技、智度股份的首根5分钟线收阴，原规则已拒绝；国轩高科也被同一规则拒绝，不能只统计避免的亏损。</p>
 <p class="wb-footnote">{{data.samples.length}}笔去重候选；下表是全部日期的T+1价格研究。部分缺数据、未到期，非实际执行收益。新增条件仅记录研究分组，未放宽或收紧买入许可。</p>
 <PagedList :items="rows" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>条件</th><th>保留 / 可评估</th><th>平均净变化</th><th>盈利占比</th><th>误删盈利 / 剔除亏损</th><th>未知 / 未到期</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.rule"><td>{{r.label}}</td><td>{{r.candidates}} / {{r.evaluated}}</td><td>{{pct(r.mean_net_pct)}}</td><td>{{pctPoint(r.win_rate)}}</td><td>{{r.removed_winners}} / {{r.removed_losers}}</td><td>{{r.unknown_or_blocked}} / {{r.pending}}</td></tr></tbody></table></div></PagedList>
 <p>{{data.decision}}</p><details><summary>诊断口径</summary><p>{{data.note}}</p></details></section></template>
<script setup>
import {pctPoint} from './displayText.js'
import PagedList from './PagedList.vue'
import {ref,computed,onMounted} from 'vue'
import axios from 'axios'
const data=ref(null),rows=computed(()=>(data.value?.comparisons||[]).filter(r=>r.split==='all'&&r.hold===1)),pct=v=>v==null?'—':Number(v).toFixed(2)+'%'
onMounted(async()=>{try{data.value=(await axios.get('/api/workbench/entry-filter-audit')).data}catch{data.value=null}})
</script>
