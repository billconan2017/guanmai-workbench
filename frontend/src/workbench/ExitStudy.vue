<template>
<section class="wb-panel"><div class="wb-panel-title"><div><h3>持有多久 · 冲高如何退出</h3><small>完整日行情截至 {{data?.asof||'—'}} · 费用后参考，不是已验证成交收益</small><small>历史主策略为原5只池；当前30只观察池v2尚无完整五日样本。</small></div><button class="wb-button" @click="load">刷新研究</button></div>
<p v-if="error" class="wb-notice error">{{error}}</p><p v-if="!data?.complete" class="wb-notice">研究尚未完成，请勿用部分结果挑选参数。</p>
<div class="wb-mode"><button v-for="g in groups" :key="g" :class="{active:group===g}" @click="group=g">{{g}}</button></div>
<p class="wb-notice">五日窗口共同样本 {{rows[0]?.common_count||0}} 笔 / 入场候选 {{rows[0]?.total||0}} 笔。样本不足以确定最佳持有期或止盈点；未到期、缺数据及卖出受阻分别保留。共同样本中有卖出受阻时不显示该方案均值。</p>
<PagedList :items="fixed" :reset-key="[group,hold].join('|')" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>固定退出</th><th>参考均值（扣费）</th><th>共同样本卖出受阻</th><th>全部样本未到期 / 待核验</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.policy"><td>买入后第{{policy(r).hold}}交易日收盘</td><td>{{pct(r.reference_mean_net_pct)}}</td><td>{{r.blocked_count}}</td><td>{{r.statuses.pending||0}} / {{r.statuses.unknown||0}}</td></tr></tbody></table></div></PagedList>
<div class="wb-panel-title"><h3>触价退出对照 · 止损 −3%</h3><select v-model.number="hold" aria-label="退出研究最长持有期"><option v-for="h in [1,2,3,5]" :value="h" :key="h">最长{{h}}个交易日</option></select></div>
<PagedList :items="targets" :reset-key="[group,hold].join('|')" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>止盈阈值</th><th>参考均值（扣费）</th><th>最差已定价样本</th><th>同根先后不明 / 涨跌停证据缺失</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.policy"><td>{{policy(r).target==null?'不设止盈': '+'+policy(r).target+'%'}}</td><td>{{pct(r.reference_mean_net_pct)}}</td><td>{{pct(r.worst_reference_pct)}}</td><td>{{r.ambiguous}} / {{r.missing_limit_checks}}</td></tr></tbody></table></div></PagedList>
<p class="wb-footnote">阈值相对买入参考价；持有1日表示下一交易日。当天涨到目标也不卖；隔夜低开可能使损失超过3%。同根5分钟线同时碰止盈止损时按止损优先。参考均值不是组合收益。</p>
<details><summary>逐只核对 · {{samples.length}} 条</summary><PagedList :items="samples" :reset-key="[group,hold].join('|')" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>日期 / 标的</th><th>买入参考价</th><th>最长{{hold}}日、止盈5%、止损3%</th></tr></thead><tbody><tr v-for="s in pageRows" :key="s.day+s.code"><td>{{s.day}} {{s.name}}<small>{{s.code}}</small></td><td>{{s.entry_price??'—'}}</td><td>{{s.excluded||state(path(s)?.status)}}<small v-if="path(s)">{{path(s).exit_date||''}} {{path(s).exit_time||''}} {{pct(path(s).net_pct)}} · {{path(s).reason}}</small></td></tr></tbody></table></div></PagedList></details>
<details><summary>研究边界与换股条件</summary><p>{{data?.note}}</p><p>每笔独立1万元、100股整数手；双向佣金万三最低5元、过户费各0.001%、卖出印花税0.05%、双向滑点各0.1%。退出时间为5分钟区间结束标记，并非逐笔成交时间。未核验涨跌停或特殊交易状态的结果仅作条件参考。</p><p>卖出后资金回到待选状态，下一标的仍须通过竞价、开盘承接与成交条件核验；超过早盘入场窗口则等待下一交易日。这里没有假定每次卖出都能无缝换入，也未修改实时执行规则。</p></details>
</section>
</template>
<script setup>
import PagedList from './PagedList.vue'
import {ref,computed,onMounted} from 'vue'
import axios from 'axios'
const data=ref(null),error=ref(''),group=ref('主策略历史重建'),hold=ref(2)
const groups=computed(()=>[...new Set((data.value?.summary||[]).map(r=>r.group))])
const rows=computed(()=>(data.value?.summary||[]).filter(r=>r.group===group.value))
const policy=r=>(data.value?.policies||[]).find(p=>p.id===r.policy)||{}
const fixed=computed(()=>rows.value.filter(r=>r.policy.startsWith('close_')))
const targets=computed(()=>rows.value.filter(r=>r.policy.startsWith('h'+hold.value+'_')))
const samples=computed(()=>(data.value?.samples||[]).filter(s=>s.groups.includes(group.value)))
const path=s=>s.paths?.find(p=>p.policy==='h'+hold.value+'_tp5_sl3')
const pct=n=>n==null?'—':(n>0?'+':'')+Number(n).toFixed(2)+'%'
const state=s=>({reference:'条件参考',blocked:'卖出受阻',unknown:'待核验',pending:'未到期',unaffordable:'预算不足100股'}[s]||'—')
async function load(){error.value='';try{data.value=(await axios.get('/api/workbench/exit-study')).data}catch{error.value='退出研究读取失败'}}
onMounted(load)
</script>
