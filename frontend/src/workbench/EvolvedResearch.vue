<template><section v-if="data?.ready" class="wb-panel"><h3>独立候选 · 热点回踩承接 v1</h3><p class="wb-notice">{{data.decision}}</p>
 <p class="wb-footnote">{{data.universe}}个历史重建股票日期 → 仅承接{{data.selected_counts.entry_only}}笔 → 市场与题材{{data.selected_counts.context}}笔 → 完整策略{{data.selected_counts.complete}}笔。三组分别排名筛选，并非逐层包含；不因未来亏损或缺数据补位。</p>
 <details><summary>这套策略如何选、如何退出</summary><p v-for="s in data.rules" :key="s">{{s}}</p><p class="wb-footnote">退出研究：T+1／3／5日收盘，或止盈5%／8%与止损5%，最长五日。{{data.training_exit?'训练段选中 '+label(data.training_exit):'训练段没有合格退出方案，因此没有生产策略升级。'}}</p></details>
 <div class="wb-mode"><button v-for="(s,i) in data.splits" :key="s.label" :class="{active:index===i}" @click="index=i">{{s.label}}</button></div>
 <PagedList :items="comparisonRows" :reset-key="index" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>策略分组</th><th>退出方案</th><th>入选 / 有效</th><th>平均净变化</th><th>盈利占比</th><th>成本加倍</th><th>未核验</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.variant+r.policy"><td>{{r.groupLabel}}</td><td>{{label(r.policy)}}</td><td>{{r.selected}} / {{r.count}}</td><td>{{pct(r.mean_net_pct)}}</td><td>{{pctPoint(r.win_rate)}}</td><td>{{pct(r.cost_double_mean)}}</td><td :title="JSON.stringify(r.statuses)">{{r.unresolved}}</td></tr></tbody></table></div></PagedList>
 <p class="wb-footnote">逐笔历史价格参考，成本0.4个百分点；非组合或真实成交收益。不同退出有效样本可能不同，不能直接按最高均值挑卖点。完整策略在训练期未通过，后段结果仅作诊断。</p>
 <details><summary>最近入选样本与当时特征</summary><PagedList :items="data.examples" :reset-key="index" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>日期 / 股票</th><th>题材</th><th>跳空</th><th>首5分钟</th><th>追价偏离</th><th>均线偏离</th><th>题材涨停 / 变化</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.day+r.code"><td>{{r.day}} · {{r.name}} {{r.code}}</td><td>{{r.features.theme}}</td><td>{{pct(r.features.gap)}}</td><td>{{pct(r.features.body_pct)}}</td><td>{{pct(r.features.chase)}}</td><td>{{pct(r.features.bias)}}</td><td>{{r.features.sector_count}} / {{r.features.sector_delta}}</td></tr></tbody></table></div></PagedList></details>
 <details><summary>排除原因与研究限制</summary><p class="wb-footnote">同一候选可同时触发多项排除，不可把下列次数相加当作股票数量。</p><p v-for="(v,k) in data.rejections" :key="k">{{k}}：{{v}}</p><p v-for="s in data.limitations" :key="s" class="wb-footnote">{{s}}</p></details>
</section></template>
<script setup>
import {pctPoint} from './displayText.js'
import PagedList from './PagedList.vue'
import {ref,computed,onMounted} from 'vue'
import axios from 'axios'
const data=ref(null),index=ref(2),active=computed(()=>data.value?.splits[index.value]),pct=v=>v==null?'—':Number(v).toFixed(2)+'%',label=k=>k.startsWith('close')?'第'+k.slice(5)+'日收盘':k.replace(/^tp(\d+)_sl(\d+)$/,'止盈$1% / 止损$2%')
const comparisonRows=computed(()=>(active.value?.comparisons||[]).flatMap(group=>group.rows.map(row=>({...row,variant:group.variant,groupLabel:group.label}))))
onMounted(async()=>{try{data.value=(await axios.get('/api/workbench/evolved-research')).data}catch{data.value=null}})
</script>
