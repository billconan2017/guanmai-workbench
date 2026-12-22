<template>
  <section v-if="visible" class="wb-panel">
    <div class="wb-panel-title"><h3>历史信号审计</h3><button class="wb-button" :disabled="loading" @click="load">刷新</button></div>
    <EmptyState v-if="!data" compact :title="error||'正在读取历史信号'"/>
    <template v-else>
      <p v-if="error" class="wb-notice">{{error}}</p>
      <p class="wb-footnote">账户启用前的信号独立留存。</p>
      <div class="wb-tags" v-if="!through">
        <span>{{data.first||'—'}} — {{data.last||'—'}} · {{data.days}}个信号日</span><span>策略信号 {{data.signals}}</span>
        <span>实时确认模拟买入 {{data.entry_confirmed}}</span><span>1/2/3日共同成熟 {{data.mature_common}}</span>
      </div>
      <details v-if="!through"><summary>执行为何没有形成成交样本</summary>
        <PagedList :items="data.obstacles" v-slot="{rows}"><p v-for="r in rows" :key="r.reason" class="wb-footnote">{{r.reason}} · {{r.events}}次诊断</p></PagedList>
      </details>
      <div class="wb-mode">
        <select v-model="day" aria-label="筛选模拟日期"><option value="">全部日期</option><option v-for="d in days" :key="d">{{d}}</option></select>
        <select v-model="filter" aria-label="筛选模拟状态"><option value="all">全部信号</option><option value="confirmed">仅已确认买入</option><option value="missing">未形成买入</option></select>
      </div>
      <div v-if="pager.total" class="wb-table-scroll"><table class="wb-table">
        <thead><tr><th>日期 / 标的</th><th>策略</th><th>执行状态 / 原因</th><th>已确认模拟买入后的结果</th></tr></thead>
        <tbody><tr v-for="r in pager.rows" :key="r.id">
          <td>{{r.day}}<br><button class="wb-text-button" @click="$emit('stock',{code:r.code,day:r.day})">{{r.name}} {{r.code}} ↗</button></td>
          <td>{{names[r.strategy]||r.strategy}}</td>
          <td><b>{{r.confirmed?'模拟买入已核验':states[r.state]||r.state}}</b><p class="ledger-reason" :title="r.reason">{{r.reason}}</p><small v-if="r.diagnostic" :title="r.diagnostic">{{r.diagnostic}}</small></td>
          <td>
            <div v-for="p in availablePaths(r.paths)" :key="p.hold">T+{{p.hold}} · {{p.exit_date||'—'}} · {{p.status==='evaluated'?pct(p.net_pct):p.reason||p.status}}</div>
            <span v-if="!availablePaths(r.paths).length">{{r.confirmed?'退出尚待核验':'未确认买入'}}</span>
            <details v-if="availablePaths(r.reconstructed_paths).length"><summary>盘后重建参考</summary><p v-for="p in availablePaths(r.reconstructed_paths)" :key="p.hold">T+{{p.hold}} · {{p.exit_date||'—'}} · {{p.status==='evaluated'?pct(p.net_pct):p.reason||p.status}}</p></details>
          </td>
        </tr></tbody>
      </table></div>
      <PagerBar :pager="pager"/><EmptyState v-if="!pager.total" compact title="当前筛选下没有记录"/>
      <p class="wb-footnote">{{data.note}} {{data.scope}}</p>
    </template>
  </section>
</template>
<script setup>
import {ref,computed,onMounted,onUnmounted,watch} from 'vue'
import axios from 'axios'
import {usePager} from './pager.js'
import PagerBar from './PagerBar.vue'
import PagedList from './PagedList.vue'
import EmptyState from './EmptyState.vue'
const props=defineProps({visible:{type:Boolean,default:true},through:String})
defineEmits(['stock'])
const data=ref(null),error=ref(''),loading=ref(false),day=ref(''),filter=ref('all')
let alive=true,seq=0
const pct=v=>v==null?'—':Number(v).toFixed(2)+'%',names={close_auction_v2:'逐层精选v2',close_auction_v1:'精选v1',hot_auction_v1:'热点对照',context_limit_v1:'市场板块综合'},states={missed:'错过窗口',confirmed:'仅承接通过',rejected:'未通过',not_entered:'未触发',pending:'等待事件',unknown:'数据待核验'}
const source=computed(()=>(data.value?.items||[]).filter(r=>!props.through||r.day<=props.through))
const days=computed(()=>[...new Set(source.value.map(r=>r.day))])
const pager=usePager(source,10,{filter:()=>{
  const selectedDate=day.value,state=filter.value
  return r=>(!selectedDate||r.day===selectedDate)&&(state==='all'||(state==='confirmed'?r.confirmed:!r.confirmed))
},resetOn:[()=>props.through]})
function availablePaths(paths){return (paths||[]).filter(p=>!props.through||!p.exit_date||p.exit_date<=props.through)}
watch(()=>props.through,()=>{day.value=''})
async function load(){
  const id=++seq;loading.value=true
  try{const r=await axios.get('/api/workbench/execution-ledger');if(alive&&id===seq){data.value=r.data;error.value=''}}
  catch{if(alive&&id===seq)error.value='执行记录读取失败，请重试'}
  finally{if(alive&&id===seq)loading.value=false}
}
onMounted(load)
onUnmounted(()=>{alive=false;++seq})
</script>
<style scoped>
.ledger-reason{max-width:24em;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
</style>
