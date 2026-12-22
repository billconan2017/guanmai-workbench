<template>
  <section class="wb-panel review-board">
    <div class="wb-panel-title">
      <h3>盘后研究预览 <small>{{ day }}</small></h3>
      <span>{{ !report ? '等待盘后数据' : report.ready_for_decision ? '盘后更新 · 独立于冻结名单' : '证据未齐 · 临时观察' }}</span>
      <WatchExport v-if="picks.length" :rows="picks" :day="day"/>
      <button class="wb-button small" :disabled="busy" @click="load">刷新</button>
    </div>
    <EmptyState v-if="error" :title="error" compact/>
    <div class="review-sources">
      <div class="wb-tags"><span v-for="s in report?.sources || []" :key="s.api" :title="labels[s.status] || '未采集'">
        {{ s.name }} <b>{{ s.rows ?? '待核验' }}</b>{{s.status==='ready'?'':' · '+(labels[s.status] || '未采集')}}
      </span></div>
      <KronosStatus :factor="factor" scope="watch"/>
    </div>
    <div class="review-linked">
      <div class="review-list">
        <b class="factor-heading"><span>盘后观察 {{ picks.length }} / {{ report?.observation?.limits?.observation || 30 }}</span><small>实验因子</small></b>
        <button v-for="r in pager.rows" :key="r.code" :class="{active:selected?.code===r.code}"
          :aria-pressed="selected?.code===r.code" :title="r.reasons?.join(' / ')" @click="selected=r">
          <strong class="factor-heading">{{ r.name }} <small>{{ r.code }}</small><small :title="factor.title(r.code)">{{factor(r.code)}}</small></strong>
          <span><span :class="sectorTone(r.board_code || r.industry_code || r.industry)">{{r.board || r.industry}}</span> · {{ r.overlap }} 项热点交集</span>
        </button>
        <EmptyState v-if="report && !picks.length" title="暂无符合条件的备选" compact/>
        <PagerBar :pager="pager"/>
        <div class="review-window"><span>计划买入日 <b>{{ report?.window?.buy_date || '日历待核验' }}</b></span><span>最早卖出日 <b>{{ report?.window?.earliest_sell_date || '日历待核验' }}</b></span></div>
      </div>
      <div class="review-chart"><div class="wb-panel-title"><h3>{{ selected?.name || '等待选择标的' }} <small>{{ selected?.code }}</small></h3><button v-if="selected" class="wb-button small" @click="$emit('stock',selected.code)">分时 / 详细证据 ↗</button></div>
        <p v-if="selected?.reasons?.length" class="review-pick-reasons">{{selected.reasons.join(' / ')}}</p>
        <QuoteTerminal v-if="selected" initial="day" :code="selected.code" :day="day"/><EmptyState v-else title="选择标的查看量价结构" compact/>
      </div>
    </div>
    <details class="wb-desk-detail"><summary>候选筛选口径</summary><p>主策略 v2：普通沪深主板、至少两类热点证据、成交额≥1亿、参考价有效；盘后观察容量30只、同行业5只，次晨结合竞价与盘中形态逐只确认。容量不是买入目标。当前列表为研究预览，不等于已冻结计划或买入。</p><p>{{ report?.ready_for_decision?'当前盘后证据满足冻结前置条件，定时任务负责正式留痕。':'当前还不满足正式冻结条件，保留临时观察。' }}</p></details>
  </section>
</template>
<script setup>
import {useArchiveRefresh} from './liveArchiveRefresh.js'
import KronosStatus from './KronosStatus.vue'
import WatchExport from './WatchExport.vue'
import {useExperimentalFactor} from "./experimentalFactor.js"
import {sectorTone} from './semanticColors.js'
import {ref,computed,watch,onScopeDispose} from 'vue'
import axios from 'axios'
import QuoteTerminal from './QuoteTerminal.vue'
import EmptyState from './EmptyState.vue'
import PagerBar from './PagerBar.vue'
import {usePager} from './pager.js'
import {useWorkbenchContext} from './workbenchContext.js'
const {calendarReady}=useWorkbenchContext()
const props=defineProps({day:String})
const factor=useExperimentalFactor(()=>props.day)
defineEmits(['stock'])
const report=ref(null),selected=ref(null),error=ref('')
const busy=ref(false)
useArchiveRefresh('preparation',()=>({day:props.day}),{report,busy,error})
let request
const labels={ready:'有数据',local:'本地降级',empty:'为空',error:'失败'}
const picks=computed(()=>report.value?.observation?.rows || [])
const pager=usePager(picks,6,{resetOn:[()=>props.day]})
watch(()=>pager.rows,rows=>{
  selected.value=rows.find(r=>r.code===selected.value?.code) || rows[0] || null
},{immediate:true})
async function load(){
  if(calendarReady&&!calendarReady.value)return
  request?.abort()
  const current=request=new AbortController()
  busy.value=true
  try{
    const {data}=await axios.get('/api/workbench/preparation',{params:{day:props.day},signal:current.signal,timeout:14000})
    if(!current.signal.aborted){
      if(data?.window?.signal_date!==props.day)throw new Error('日期不匹配')
      report.value=data;error.value=''
    }
  }catch{if(!current.signal.aborted)error.value='盘后证据暂不可读'}
  finally{if(request===current)busy.value=false}
}
watch(()=>props.day,()=>{report.value=null;error.value='';load()},{immediate:true})
watch(()=>calendarReady?.value,ready=>{if(ready)load()})
onScopeDispose(()=>request?.abort())
</script>
<style scoped>
.review-board>.wb-panel-title>span {margin-left:auto}
.review-board h3 small {font-size:13px;font-weight:400;color:var(--text-2)}
.review-sources {display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:4px 16px;border-block:1px solid var(--line-soft);padding-block:4px}
.review-sources .wb-tags {display:flex;align-items:center;flex-wrap:wrap;gap:6px}
.review-sources .wb-tags span {font-size:13px;padding:3px 7px}
.review-sources .wb-tags b {color:var(--text);margin-left:4px}
.review-sources .kronos-info {margin:0}
.review-sources .kronos-info :deep(summary) {display:list-item;padding:0;border:0}
.factor-heading{display:flex;align-items:center;gap:4px}.factor-heading>small:last-child{margin-left:auto}
.review-linked{display:grid;grid-template-columns:minmax(200px, .8fr) minmax(0,2fr);gap:12px;margin-top:12px;min-height:0}
.review-list{min-width:0;min-height:0;display:flex;flex-direction:column;gap:8px;border-right:1px solid var(--line);padding-right:12px}
.review-list>b{font-size:13px;color:var(--text-2)}
.review-list>button{display:grid;gap:2px;min-width:0;text-align:left;padding:8px 12px;border:1px solid var(--line);border-radius:var(--corner);background:var(--surface-2);color:var(--text)}
.review-list>button.active{border-color:var(--accent);box-shadow:inset 3px 0 var(--accent)}
.review-list strong{font-size:14px}.review-list small,.review-list span{overflow:hidden;white-space:nowrap;text-overflow:ellipsis;font-size:13px;color:var(--text-2)}
.review-window{display:grid;gap:4px;padding:8px 0}.review-window span{display:flex;gap:8px}
.review-chart{min-width:0}.review-chart h3{font-size:15px}
@media(max-width:900px){.review-linked{grid-template-columns:minmax(0,1fr)}.review-list{border:0;padding:0;display:grid;grid-template-columns:repeat(2,minmax(0,1fr))}.review-list>b,.review-list>:not(button){grid-column:1/-1}}
@media(max-width:600px){
  .review-list .factor-heading {flex-wrap:wrap}
  .review-list button .factor-heading small:first-child {font-size:12px;order:2;flex-basis:100%}
  .review-list button .factor-heading small:last-child {font-size:12px}
  .review-board>.wb-panel-title>span {order:3;flex-basis:100%;margin-left:0}
}
</style>
