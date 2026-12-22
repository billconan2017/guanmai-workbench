<template>
 <div class="data-workspace">
  <nav class="research-tabs" aria-label="数据视图"><button v-for="t in tabs" :key="t[0]" :class="{active:tab===t[0]}" @click="tab=t[0]">{{t[1]}}</button></nav>
  <template v-if="tab==='current'">
   <section class="wb-panel"><div class="wb-panel-title"><h3>已采集数据 <HelpTip>仅列当前流程已有返回值的数据。条数不代表字段或股票覆盖完整；必需数据的异常保留在入场链路。</HelpTip></h3><span>{{day}}</span><button data-action="write" class="wb-button primary" :disabled="readOnly || busy" :title="readOnly ? '历史记录只读' : undefined" @click="!readOnly && $emit('collect','live')">同步行情</button></div>
    <div class="data-flow-grid"><article v-for="group in groups" :key="group.title"><h4>{{group.title}}</h4><PagedList scroll :items="group.apis" :reset-key="[day,tab].join('|')" v-slot="{rows: pageRows}"><div v-for="api in pageRows" :key="api" class="data-flow-row"><button class="source-link" @click="openSource(api)">{{lookup(api)?.name||names[api]}} ↗</button><b :class="'status-'+lookup(api)?.status">{{status(lookup(api),group)}}</b><small>{{lookup(api)?.rows??'—'}}条</small><HelpTip>{{lookup(api)?.use||'策略基础数据'}}；{{lookup(api)?.fetched_at?'更新 '+stamp(lookup(api).fetched_at):'暂无本日采集'}}{{lookup(api)?.message?'；'+lookup(api).message:''}}</HelpTip></div></PagedList></article></div>
   </section>
   <section class="wb-panel" v-if="accountDay"><div class="wb-panel-title"><h3>入场链路</h3><span>以账户本轮判断为准</span></div><div class="data-execution-strip"><span>市场广度 <b>{{accountDay.market?.active===false?'窗口外':accountDay.market?.allowed?'通过':shortReason(accountDay.market?.reason||'待核验')}}</b></span><span>末轮确认 <b>{{accountDay.confirmed??'—'}}只</b></span><span>买入 <b>{{accountDay.buys??'—'}}只</b></span></div><PagedList scroll :items="accountDay.decisions||[]" :reset-key="[day,tab].join('|')" v-slot="{rows: pageRows}"><div v-for="d in pageRows" :key="d.signal_id||d.code" class="decision-compact-row"><b>{{d.name}}</b><span>{{d.decision_outcome?decisionLabel(d):shortReason(d.reason)}}</span><HelpTip v-if="d.reason">{{d.decision_outcome?.as_of?.slice(11,19)}} {{d.decision_outcome?.reason || d.reason}}</HelpTip></div></PagedList></section>
   <section class="wb-panel"><div class="wb-panel-title"><h3>辅助资料</h3><span>仅展示已有数据</span></div><div class="data-optional-list"><PagedList scroll :items="optional" :reset-key="[day,tab].join('|')" v-slot="{rows: pageRows}"><span v-for="h in pageRows" :key="h.api"><button class="source-link" @click="openSource(h.api)">{{h.name}} ↗</button> <b :class="'status-'+h.status">{{labels[h.status]||h.status}}</b><small>{{h.rows}}条<span v-if="h.api==='stockpool_broken_board'"> · 股池归档{{h.fetched_at?' '+stamp(h.fetched_at):''}}</span></small></span></PagedList></div><EmptyState v-if="!optional.length" compact title="暂无已采集的辅助资料"/></section>
  </template>
  <template v-else-if="tab==='storage'"><StorageManagement/><DailyBackfillStatus/></template>
  <YouziDataPage v-else-if="tab==='youzi'" :day="day"/>
  <DataExplorer v-else :day="day" :initial-api="selectedApi"/>
 </div>
</template>
<script setup>
import {decisionLabel} from './executionStatus.js'
import EmptyState from './EmptyState.vue'
import PagedList from './PagedList.vue'
import {useWorkbenchContext} from './workbenchContext.js'
import {ref,computed} from 'vue'
import DataExplorer from './DataExplorer.vue'
import YouziDataPage from './YouziDataPage.vue'
import StorageManagement from './StorageManagement.vue'
import DailyBackfillStatus from './DailyBackfillStatus.vue'
import HelpTip from './HelpTip.vue'
import {shortReason} from './displayText.js'
const props=defineProps({health:Array,day:String,busy:Boolean,initialApi:String});const emit=defineEmits(['collect','open-source'])
const {readOnly,account}=useWorkbenchContext()
const tab=ref(props.initialApi?'catalog':'current'),selectedApi=ref(props.initialApi||'')
function openSource(api){emit('open-source',api);selectedApi.value=api;tab.value='catalog'}
const tabs=[['current','策略数据'],['storage','数据仓库'],['catalog','接口目录'],['youzi','柚子数据']]
const sourceGroups=[{title:'交易基础',apis:['basic_trade_calendar','market_snapshot_all']},{title:'早盘选股',apis:['auction_morning_grab_amount']},{title:'盘后备选',eod:true,apis:['stockpool_limit_up','stockpool_strong','lhb_daily']}]
const names={basic_trade_calendar:'交易日历',market_snapshot_all:'全市场行情',auction_morning_grab_amount:'竞价合并排行',stockpool_limit_up:'涨停池',stockpool_strong:'强势池',lhb_daily:'龙虎榜'}
const required=new Set(sourceGroups.flatMap(g=>g.apis)),lookup=api=>(props.health||[]).find(h=>h.api===api)
const groups=computed(()=>sourceGroups.map(g=>({...g,apis:g.apis.filter(api=>['ready','local'].includes(lookup(api)?.status)&&lookup(api)?.rows>0)})).filter(g=>g.apis.length))
const labels={ready:'已采集',local:'本地备份',error:'异常',empty:'返回为空',untested:'未采集'}
const optional=computed(()=>(props.health||[]).filter(h=>!required.has(h.api)&&['ready','local'].includes(h.status)&&h.rows>0))
const accountDay=computed(()=>account.value?.days?.find(d=>d.day===props.day))
const stamp=t=>new Date(t).toLocaleTimeString('zh-CN',{hour12:false,timeZone:'Asia/Shanghai'})
function status(h,group){if(!h||h.status==='untested')return group.eod&&props.day===new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai'}).format(new Date())&&new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Shanghai',hour:'2-digit',hourCycle:'h23'}).format(new Date())<'17'?'盘后更新':'待采集';return labels[h.status]||h.status}
</script>
<style scoped>
.source-link {border:0;background:transparent;color:var(--accent);cursor:pointer;text-align:start;font:inherit;padding:0 4px;min-width:0;overflow-wrap:anywhere}
.source-link:hover,.source-link:focus-visible {text-decoration:underline}
</style>
