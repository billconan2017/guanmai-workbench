<template><section class="wb-panel" v-if="data?.ready"><div class="wb-panel-title"><h3>{{title}} · {{data.version}}</h3><span>{{data.sample_count}}只研究股票 · 固定时间分段</span></div><p class="wb-notice">{{data.decision}}</p><p class="wb-footnote">仅可评估子样本的日线参考路径；未计入缺失/疑似无法成交样本的盈亏，不能视为完整策略收益。假设往返成本0.4个百分点。</p><p class="wb-footnote">训练选中：{{policyName(data.selected_from_training)}} · {{data.rules}}</p><label>查看固定方案 <select v-model="viewPolicy"><option v-for="p in data.policies" :key="p.id" :value="p.id">{{policyName(p.id)}}</option></select></label><PagedList :items="selected" :reset-key="viewPolicy" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>阶段</th><th>样本 / 入场日</th><th>正收益比例</th><th>平均净变化</th><th>盈利因子</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.split"><td>{{labels[r.split]}}<small>{{period(r.split)}}</small></td><td>{{r.count}} / {{r.entry_days}}</td><td>{{pctPoint(r.win_rate)}}</td><td>{{r.mean_net_pct??'—'}}%</td><td>{{r.profit_factor??'—'}}</td></tr></tbody></table></div></PagedList><details><summary>全部实验与限制（不按留出结果重新挑赢家）</summary><PagedList :items="data.rows" :reset-key="viewPolicy" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>阶段 / 方案</th><th>样本</th><th>正收益比例</th><th>平均净变化</th><th>不可评估状态</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.split+r.policy"><td>{{labels[r.split]}} · {{policyName(r.policy)}}</td><td>{{r.count}}</td><td>{{pctPoint(r.win_rate)}}</td><td>{{r.mean_net_pct??'—'}}%</td><td>{{JSON.stringify(r.statuses)}}</td></tr></tbody></table></div></PagedList><p v-for="n in data.limitations" :key="n" class="wb-footnote">{{n}}</p><p class="wb-footnote">实验时间 {{data.generated_at}}；数据指纹 {{data.source_sha256.slice(0,16)}}。本轮结果不会自动修改真实或模拟执行规则。</p></details></section></template>
<script setup>
import {pctPoint} from './displayText.js'
import PagedList from './PagedList.vue'
import {ref,computed,onMounted,onUnmounted} from 'vue'
import axios from 'axios'
const props=defineProps({endpoint:{type:String,default:'/api/workbench/sample-iteration'},title:{type:String,default:'量价基准实验'}})
const data=ref(),viewPolicy=ref('');let alive=true
const policyName=id=>{if(!id)return '无合格方案';const p=data.value?.policies.find(p=>p.id===id);return p?.label|| (p?`${p.shape==='breakout'?'放量突破':'均线回踩'} · 持有${p.hold}交易日${p.target?' · 止盈5%/止损3%':''}`:id)}
const labels={train:'训练',validation:'验证',test:'留出测试'}
const selected=computed(()=>(data.value?.rows||[]).filter(r=>r.policy===viewPolicy.value))
const period=key=>(data.value.splits.find(s=>s[0]===key)||[]).slice(1).join('—')
onMounted(async()=>{try{const r=await axios.get(props.endpoint);if(alive){data.value=r.data;viewPolicy.value=r.data.selected_from_training||r.data.policies?.find(p=>p.shape==='lhb')?.id||r.data.policies?.[0]?.id}}catch{}})
onUnmounted(()=>alive=false)
</script>
