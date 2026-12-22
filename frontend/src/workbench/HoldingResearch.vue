<template><section class="wb-panel"><div class="wb-panel-title"><h3>多持有几天：同样本收益比较</h3><span>研究参考 · 不修改执行规则</span></div><p v-if="error" class="wb-notice">{{error}}</p><template v-if="data?.ready">
 <p class="wb-notice">这4笔未完成综合策略入场确认。下表是假设09:40买入后的扣费价格路径，不是实际模拟成交收益。</p>
 <PagedList :items="data.samples" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>标的</th><th>原承接条件</th><th>参考买价</th><th v-for="h in holds" :key="h">T+{{h}}</th></tr></thead><tbody><tr v-for="s in pageRows" :key="s.day+s.code"><td>{{s.name}}<small>{{s.day}} · {{s.code}}</small></td><td>{{s.original_gate?.state==='confirmed'?'通过个股承接':s.original_gate?.state==='rejected'?'原规则已拒绝':'待核验'}}</td><td>{{s.entry_price??'缺失'}}</td><td v-for="p in s.paths" :key="p.hold" :title="p.reason">{{p.status==='reference'?pct(p.net_pct):labels[p.status]||p.status}}</td></tr></tbody></table></div></PagedList>
 <div class="wb-tags"><span v-for="r in data.common[0].rows" :key="r.hold">同4只 T+{{r.hold}}：均值 {{pct(r.mean_net_pct)}} / 盈利 {{pctPoint(r.win_rate)}}</span></div>
 <details><summary>较长持有期可比样本与口径</summary><p>{{data.note}}</p><p v-for="r in data.common[1].rows" :key="r.hold">同{{r.count}}只完整子样本 T+{{r.hold}}：平均 {{pct(r.mean_net_pct)}}，最差 {{pct(r.worst_net_pct)}}。卖出受阻与未到期样本未计入，不能代表全部候选。</p></details>
 <template v-if="data.historical"><h4>2025—2026年涨停＋龙虎榜对照</h4><p class="wb-footnote">固定“涨停＋龙虎榜净买入”方案，同一阶段使用全部持有期均可评估的相同股票/日期。与上方综合策略不同；次日开盘参考、假设往返成本0.4个百分点。剔除了缺失、阻塞及跨阶段样本，存在筛选偏差，不能当作完整策略收益。</p>
 <div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>区间 / 样本</th><th v-for="h in holds" :key="h">T+{{h}}均值</th></tr></thead><tbody><tr v-for="split in splits" :key="split.id"><td>{{split.name}}<small>{{group(split.id)[0]?.count??0}}笔同样本</small></td><td v-for="r in group(split.id)" :key="r.hold">{{pct(r.mean_net_pct)}}<small>盈利 {{pctPoint(r.win_rate)}}</small></td></tr></tbody></table></div></template>
 </template></section></template>
<script setup>
import {pctPoint} from './displayText.js'
import PagedList from './PagedList.vue'
import {ref,onMounted} from 'vue'
import axios from 'axios'
const data=ref(null),error=ref(''),holds=[1,2,3,5,10],labels={pending:'未到期',blocked:'卖出受阻',unknown:'缺数据',unaffordable:'金额不足'}
const splits=[{id:'train',name:'2025全年'},{id:'validation',name:'2026年1—3月'},{id:'test',name:'2026年4月—6月5日'}]
const pct=v=>v==null?'—':Number(v).toFixed(2)+'%'
const group=s=>(data.value?.historical?.common_cohorts||[]).filter(r=>r.split===s&&r.shape==='lhb'&&r.holds.length===5)
onMounted(async()=>{try{data.value=(await axios.get('/api/workbench/context-hold-study')).data}catch{error.value='持有期研究读取失败'}})
</script>
