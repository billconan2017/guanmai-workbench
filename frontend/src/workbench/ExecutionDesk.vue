<template>
 <section v-if="compact" class="summary-card decision-summary">
  <div class="summary-title"><h3>{{period.previous?day+' 历史决策':readOnly?'当日决策':'今日决策'}}</h3><AccountFreshness :day="day" @refresh="load"/></div>
  <dl class="summary-funnel">
    <div><dt>前晚观察</dt><dd>{{data?.funnel?.observation??'—'}}</dd></div>
    <div><dt>{{data?.primary==='morning_dynamic_v2'?'早盘跟踪':'竞价入选'}}</dt><dd>{{data?primary.length:'—'}}</dd></div>
    <div v-if="health"><dt>盘中曾触发</dt><dd>{{health.triggered}} 只</dd></div>
    <div><dt>{{confirmationLabel}}</dt><dd>{{accountDay?.confirmed??'—'}}</dd></div>
    <div><dt>模拟买入</dt><dd>{{accountDay?.buys??'—'}}</dd></div>
  </dl>
  <DecisionRounds :stats="health"/>
  <DisclosureNotice :rows="primary" @stock="$emit('stock',$event)"/>
  <div class="summary-title"><h3>候选前三</h3><span>{{hasScores?'按已有评分':'按入池顺序'}}</span></div>
  <button v-for="r in topCandidates" :key="r.id" class="summary-candidate" @click="$emit('stock',r.code)">
    <small>{{r.code}}</small><strong>{{r.name}}</strong><span>{{r.account.label}}</span>
  </button>
  <EmptyState v-if="!topCandidates.length" compact :title="data?(primary.length?'暂无未隔离候选':'当日暂无账户候选'):(error||'正在读取候选')"/>
  <button class="summary-link" @click="$emit('open','screen','live')">{{data?'查看跟踪 '+tracking.length+' 只':'查看候选'}} → 标的工作台</button>
 </section>
 <section v-else class="exec-desk">
  <header class="exec-heading"><h2>{{ period.previous ? day+' 历史决策' : readOnly ? '当日决策' : '今日决策' }}</h2><button class="wb-text-button" @click="load">刷新状态 ↻</button></header>
  <p v-if="error" class="wb-notice error">{{error}}</p>
  <div class="exec-funnel"><span>前晚观察 <b>{{data?.funnel?.observation??'—'}}</b></span><i>›</i><span>{{data?.primary==='morning_dynamic_v2'?'早盘跟踪':'竞价入选'}} <b>{{data?primary.length:'—'}}</b></span><i>›</i><span v-if="health">盘中曾触发 <b>{{health.triggered}}</b></span><span>{{confirmationLabel}} <b>{{accountDay?.confirmed??'—'}}</b></span><i>›</i><span class="exec-funnel-final">模拟买入 <b>{{accountDay?.buys??'—'}}</b></span><button class="wb-text-button" @click="$emit('open','execution')">资金与流水 ↗</button></div>
  <DisclosureNotice :rows="primary" @stock="$emit('stock',$event)"/>
  <DecisionFilters v-if="scope==='account'" v-model="outcome" :rows="tracking"/>
  <div class="exec-bottom">
   <nav class="exec-stage-tabs" aria-label="执行名单"><button :class="{active:scope==='account'}" @click="scope='account'">账户候选 <b>{{data?tracking.length:'—'}}</b></button><button :class="{active:scope==='comparison'}" @click="scope='comparison'">研究对照 <b>{{data?comparison.length:'—'}}</b></button></nav>
   <div class="exec-list-label">{{scope==='account'?'主策略':'研究对照 · 不买入'}}<button class="wb-text-button" @click="$emit('open','strategy')">规则</button></div>
   <button v-for="r in signalPager.rows" :key="r.id" :class="['exec-signal',{chosen:selected?.id===r.id}]" @click="selectSignal(r)">
    <div class="exec-stock-line"><strong>{{r.name}}<small v-if="disclosure?.byCode.has(r.code)" class="wb-amber" :title="disclosure.byCode.get(r.code).title"> 公告风险</small></strong><span :class="['exec-status',r.account.state]">{{r.account.label}}</span></div>
    <div class="exec-stock-meta"><span>{{r.code}}{{r.origin==='intraday-strength-v1'?' · 盘中新发现':''}}</span><span v-if="r.auction_pct!=null">竞价 <b :class="r.auction_pct>=0?'wb-up':'wb-down'">{{r.auction_pct>0?'+':''}}{{r.auction_pct}}%</b></span><span v-else>盘中跟踪</span></div>
    <small class="exec-reason" :title="r.account.reason">{{shortReason(r.account.reason)}}</small>
   </button>
   <PagerBar :pager="signalPager"/><EmptyState v-if="!visibleSignals.length" compact :title="!data?'名单待读取':scope==='account'?(primary.length && !tracking.length?'暂无未隔离候选':'暂无账户候选'):'暂无对照标的'" :detail="!data?(error||'正在核对账户与选股记录…'):(accountDay?.note||'等待竞价名单冻结')"/>
   <details class="exec-next" v-if="data?.funnel"><summary>观察池来源 <small>{{data.primary==='morning_dynamic_v2'?dispositionPager.total+' 条':(data.funnel.excluded||0)+'淘汰 / '+(data.funnel.missing||0)+'待核验'}}</small></summary><div class="exec-dispositions"><button v-for="r in dispositionPager.rows" :key="r.code" @click="$emit('stock',r.code)" :title="r.reason"><strong>{{r.name}}</strong><small>{{data.primary==='morning_dynamic_v2'?(r.reason||'').split('，')[0]:shortReason(r.reason)}}</small></button></div><PagerBar :pager="dispositionPager" /></details>

  </div>
  <section class="exec-linked" v-if="selected">
   <div class="exec-chart-heading"><div><h3>{{selected.name}} <small>{{selected.code}}</small></h3><span :class="['exec-status',selected.account.state]">{{selected.account.scope}} · {{selected.account.label}}</span></div><button class="wb-text-button" @click="$emit('stock',selected.code)">展开详情 ↗</button></div>
   <div :class="['exec-decision',selected.account.state]"><strong>{{selected.account.label}}</strong><span>{{shortReason(selected.account.reason)}} <HelpTip v-if="selected.account.reason">{{selected.account.reason}}</HelpTip></span><small v-if="selected.account.bar">{{selected.account.setup||'确认K线'}} · {{selected.account.bar.t?.slice(11,16)}} · 开 {{selected.account.bar.o}} → 收 {{selected.account.bar.c}}</small><small v-if="selected.account.windowClosed">窗口结束 · {{selected.account.asOf?.slice(11,19) || '判定时间未记录'}}</small></div>
   <div v-if="selected.account.state==='comparison'" class="exec-record">研究承接：{{states[selected.state]||selected.state}} <HelpTip>{{selected.reason}}；{{selected.diagnostic?.reason}}</HelpTip></div>
   <div class="exec-chart"><QuoteTerminal :code="selected.code" :day="day"/></div>
  </section>
  <div v-else class="exec-linked exec-preview">
    <DecisionRounds :stats="health"/>
    <strong>选择标的查看分时与判定依据</strong>
  </div>
 </section>
</template>
<script setup>
import {accountPeriod} from './accountPeriod.js'
import {useWorkbenchContext, useLiveInterval} from './workbenchContext.js'
import {ref,computed,watch,onUnmounted} from 'vue'
import axios from 'axios'
import DecisionFilters from './DecisionFilters.vue'
import DisclosureNotice from './DisclosureNotice.vue'
import {visibleRows} from './disclosureWatch.js'
import DecisionRounds from './DecisionRounds.vue'
import AccountFreshness from './AccountFreshness.vue'
import EmptyState from './EmptyState.vue'
import PagerBar from './PagerBar.vue'
import {usePager} from './pager.js'
import QuoteTerminal from './QuoteTerminal.vue'
import HelpTip from './HelpTip.vue'
import {shortReason} from './displayText.js'
import {executionStatus} from './executionStatus.js'
const props=defineProps({day:String,compact:Boolean});defineEmits(['open','stock'])
const {account,readOnly,disclosure}=useWorkbenchContext()
const data=ref(null),error=ref(''),scope=ref('account'),outcome=ref('');let sequence=0,disposed=false
const period=computed(()=>accountPeriod(account.value,props.day,readOnly.value))
const accountDay=computed(()=>account.value?.days?.find(d=>d.day===props.day))
const health=computed(()=>account.value?.execution_health?.find(row=>row.day===props.day))
const confirmationLabel=computed(()=>data.value?.primary==='morning_dynamic_v2'?'末轮确认':'账户承接')
const items=computed(()=>(data.value?.items||[]).map(r=>({...r,account:executionStatus(r,data.value.primary,account.value,props.day)})))
const primary=computed(()=>items.value.filter(r=>r.strategy===data.value?.primary)),comparison=computed(()=>items.value.filter(r=>r.strategy!==data.value?.primary))
const tracking=computed(()=>visibleRows(primary.value,disclosure?.value))
const visibleSignals=computed(()=>{
  if(scope.value!=='account')return comparison.value
  return outcome.value ? tracking.value.filter(row=>row.decision_outcome?.kind===outcome.value) : tracking.value
})
const hasScores=computed(()=>tracking.value.some(r=>r.score!=null && Number.isFinite(Number(r.score))))
const score=r=>r.score!=null && Number.isFinite(Number(r.score))?Number(r.score):-Infinity
const topCandidates=computed(()=>{
  const rows=hasScores.value?[...tracking.value].sort((a,b)=>score(b)-score(a)):tracking.value
  return rows.slice(0,3)
})
const signalPager=usePager(visibleSignals,6,{resetOn:[scope,outcome,()=>props.day]})
const dispositionPager=usePager(()=>data.value?.funnel?.decisions,6,{resetOn:[()=>props.day]})
const selected=ref(null)
const states={waiting:'待确认',confirmed:'承接通过（研究）',simulated:'历史参考价已核验',rejected:'承接未通过',missed:'错过确认',not_entered:'未入场'}
function selectSignal(row){selected.value=row}
function selectVisible(){selectSignal(visibleSignals.value.find(row=>row.id===selected.value?.id)||null)}
async function load(){
 const id=++sequence
 try{
   const response=await axios.get('/api/workbench/execution-desk',{params:{day:props.day},timeout:15000})
   if(id!==sequence||disposed)return
   data.value=response.data;error.value=''
 }catch{if(id===sequence&&!disposed){data.value=null;error.value='执行记录暂不可读'}}
}
watch(visibleSignals,selectVisible)
watch(scope,()=>{outcome.value=''})
watch(()=>props.day,()=>{selected.value=null;data.value=null;outcome.value='';load()},{immediate:true})
useLiveInterval(load,30000)
onUnmounted(()=>{disposed=true;++sequence})
</script>

<style scoped>
.decision-summary .summary-funnel{grid-template-columns:repeat(2,minmax(0,1fr));margin-bottom:4px}
.decision-summary .summary-funnel div{padding:6px 8px;gap:4px;flex-wrap:wrap}
.decision-summary .summary-funnel div:last-child:nth-child(odd){grid-column:1/-1}
.exec-preview strong{font-size:13px;color:var(--text-2)}
.exec-next summary{cursor:pointer}
.context-workbench .exec-desk .exec-reason{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%;margin-top:4px}
@media(min-width:951px){.context-workbench .exec-desk{grid-template-columns:minmax(265px,29%) minmax(0,1fr)}}
@media(max-width:950px){.context-workbench .exec-desk{grid-template-columns:minmax(0,1fr)}}
</style>
