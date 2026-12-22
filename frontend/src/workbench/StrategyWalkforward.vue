<template><section v-if="data?.ready" class="wb-panel">
 <h3>策略反向检验 · 先训练，再验证</h3>
 <p class="wb-notice">{{data.decision}} · 验证通过 {{data.validation_passed_folds}} / {{data.folds.length}} 段</p>
 <p class="wb-footnote">固定12种条件组合 × 持有1／3／5日，共{{data.search_count}}种方案。每次只用前6个月挑规则，再检验后一个季度。清除跨边界的收益标签；已查看过的历史不等于新的独立样本外。</p>
 <PagedList :items="data.folds" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>后续验证</th><th>训练选出的规则</th><th>有效 / 入选</th><th>原基准T+1</th><th>同持有期基准</th><th>优化后净变化</th><th>成本加倍</th><th>结果</th></tr></thead><tbody><tr v-for="f in pageRows" :key="f.name"><td>{{f.name}}</td><td>{{f.selected ? f.selected.label+' · '+f.selected.hold+'日' : '研究空仓'}}</td><td>{{f.selected ? f.selected.count+' / '+f.selected.selected : '—'}}</td><td>{{pct(f.baseline_t1.mean_net_pct)}}</td><td>{{pct(f.baseline_same_hold?.mean_net_pct)}}</td><td>{{pct(f.selected?.mean_net_pct)}}</td><td>{{pct(f.selected?.stress_cost_mean)}}</td><td :title="f.validation_reasons.join('；')">{{f.validation_reasons.length?'未通过':'研究通过'}}</td></tr></tbody></table></div></PagedList>
 <details><summary>未通过原因与风险情景</summary><PagedList :items="data.folds" v-slot="{rows: pageRows}"><div v-for="f in pageRows" :key="f.name"><b>{{f.name}}</b><p>{{f.validation_reasons.join('；')||'通过本轮研究门槛，仍需未来验证'}}</p><p v-if="f.selected" class="wb-footnote">盈利占比 {{pctPoint(f.selected.win_rate)}} · 最差单笔 {{pct(f.selected.worst_trade_pct)}} · 未核验 {{f.selected.unresolved}}笔 · 未核验按−20%情景均值 {{pct(f.selected.unresolved_minus20_scenario)}} · 按日重采样均值区间 {{f.selected.day_block_interval?.map(pct).join(' ~ ')||'样本不足'}}。情景不是实际损失或最坏下界。</p></div></PagedList></details>
 <details><summary>亏损分组诊断 · 仅2025上半年训练数据</summary><p class="wb-footnote">分组相关性不代表亏损的因果解释；龙虎榜净买入不等于下一日必涨。下表沿用首5分钟收阳、T+1参考退出。</p><PagedList :items="data.diagnostics" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>维度</th><th>分组</th><th>有效</th><th>平均净变化</th><th>盈利占比</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.dimension+r.group"><td>{{dims[r.dimension]}}</td><td>{{r.group}}</td><td>{{r.count}}</td><td>{{pct(r.mean_net_pct)}}</td><td>{{pctPoint(r.win_rate)}}</td></tr></tbody></table></div></PagedList></details>
 <details><summary>所有固定方案的后续表现 · 不事后挑冠军</summary><PagedList :items="data.fixed_comparison" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>规则 / 持有期</th><th>有效</th><th>正收益季度</th><th v-for="f in data.folds" :key="f.name">{{f.name}}</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.rule+r.hold"><td>{{r.label}} · {{r.hold}}日</td><td>{{r.count}}</td><td>{{r.positive_folds}} / 4</td><td v-for="f in r.folds" :key="f.fold">{{pct(f.mean_net_pct)}}<small>（{{f.count}}笔）</small></td></tr></tbody></table></div></PagedList></details>
 <details><summary>研究限制与验证口径</summary><p class="wb-footnote" v-for="s in data.limitations" :key="s">{{s}}</p><p class="wb-footnote">方案训练门槛：至少80笔／30日、盈利因子≥1.1、成本加倍后为正、未核验占比≤10%，训练前后半段各20笔且均值为正；验证还要求按日重采样区间下端为正。门槛是研究约束，不保证未来盈利。</p></details>
</section></template>
<script setup>
import {pctPoint} from './displayText.js'
import PagedList from './PagedList.vue'
import {ref,onMounted} from 'vue'
import axios from 'axios'
const data=ref(null),dims={board:'板块类别',body:'首5分钟涨幅',lhb:'龙虎榜',height:'连板高度',sector:'题材聚集',heat:'涨停家数变化'},pct=v=>v==null?'—':Number(v).toFixed(2)+'%'
onMounted(async()=>{try{data.value=(await axios.get('/api/workbench/strategy-walkforward')).data}catch{data.value=null}})
</script>
