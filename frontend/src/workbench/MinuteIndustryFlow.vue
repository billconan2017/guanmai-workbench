<template>
  <section class="mp-table-section" aria-label="行业成交与涨跌">
    <header class="mp-toolrow">
      <h3>行业成交与涨跌</h3>
      <MarketFreshness :at="feed?.updated_at" :day="day" sector-clock :gaps="gaps" :loading="loading" @refresh="load"/>
    </header>
    <p v-if="net" class="wb-footnote">行业主力净额 · {{net.first_at.slice(11,19)}} 至 {{net.last_at.slice(11,19)}} · 逐股汇总 {{net.stocks}} / 当日名册 {{net.universe}} 只<span v-if="net.conflict_count"> · 同刻冲突已排除 {{net.conflict_count}} 只</span></p>
    <p v-else-if="feed && !error" class="wb-footnote">当日行业净额待完整个股榜核验</p>
    <p v-if="yzNet" class="wb-footnote">柚子净额列 · 逐股主力净额按当日行业映射归集（{{yzNet.unit}}，源日期 {{yzNet.source_date}}）· 与量脉列口径不同源，只并列不混算</p>
    <template v-if="pager.total">
      <p class="wb-footnote">行业已归类 {{feed.classified}} / {{feed.valid}} 只 · 分类日期 {{feed.classification_day}}</p>
      <div v-if="net || yzNet" class="mp-tabs" aria-label="行业排序"><button v-for="item in sortTabs" :key="item" :aria-pressed="sortBy===item" @click="sortBy=item">{{item}}</button></div>
      <div class="mp-scroll"><table class="mp-table">
        <thead><tr><th>行业</th><th class="numeric">涨幅中位</th><th class="numeric">当日成交额</th><th v-if="net" class="numeric">主力净额（亿）</th><th v-if="yzNet" class="numeric">柚子净额（亿）</th><th class="numeric">上涨占比</th><th class="numeric">报价样本</th></tr></thead>
        <tbody><tr v-for="row in pager.rows" :key="row.name">
          <td><span :class="sectorTone(row.name)">{{row.name}}</span></td>
          <td class="numeric" :class="signed(row.median_change_pct)">{{display(row.median_change_pct,'pct')}}</td>
          <td class="numeric" :title="'已采成交额 '+row.amount_count+' / '+row.count+' 只'">{{row.turnover==null?'—（盘中未采）':(row.turnover/1e8).toFixed(2)+' 亿'}}</td>
          <td v-if="net" class="numeric" :class="signed(row.flow?.net_inflow)" :title="row.flow ? '主力净额覆盖 '+row.flow.priced+' / 行业名册 '+row.flow.members+' 只' : undefined">{{row.flow ? (row.flow.net_inflow/1e8).toFixed(2) : '—（未采）'}}</td>
          <td v-if="yzNet" class="numeric" :class="signed(row.yzFlow?.net_inflow)" :title="row.yzFlow ? '柚子逐股净额归集，覆盖 '+row.yzFlow.priced+' 只' : undefined">{{row.yzFlow ? row.yzFlow.net_inflow.toFixed(2) : '—（无归档）'}}</td>
          <td class="numeric">{{row.up_pct==null?'—（未采）':row.up_pct+'%'}}</td><td class="numeric">{{row.count ?? '—（未采）'}}</td>
        </tr></tbody>
      </table></div>
      <PagerBar :pager="pager"/>
    </template>
    <LoadingSkeleton v-else-if="loading" label="正在读取本地分钟截面…"/>
    <EmptyState v-else compact title="当日行业分钟截面暂无可用样本" :detail="gaps.join(' · ')"/>
  </section>
</template>
<script setup>
import {computed,onUnmounted,ref,shallowRef,watch} from 'vue'
import axios from 'axios'
import {usePager} from './pager.js'
import {useLiveInterval} from './workbenchContext.js'
import {sectorTone} from './semanticColors.js'
import {display,signed} from './marketPanelModel.js'
import MarketFreshness from './MarketFreshness.vue'
import PagerBar from './PagerBar.vue'
import EmptyState from './EmptyState.vue'
import LoadingSkeleton from './LoadingSkeleton.vue'
const props=defineProps({day:{type:String,required:true},autoRefresh:Boolean})
const feed=shallowRef(),loading=ref(false),error=ref(''),controller=shallowRef()
const gaps=computed(()=>[...(feed.value?.gaps||[]),error.value].filter(Boolean))
const sortBy=ref('涨幅')
const net=computed(()=>feed.value?.industry_net)
const yzNet=computed(()=>feed.value?.youzi_industry_net)
const sortTabs=computed(()=>yzNet.value?['涨幅','主力净额','柚子净额']:['涨幅','主力净额'])
const displayRows=computed(()=>{
 const quotes=feed.value?.items||[]
 if(!net.value && !yzNet.value)return quotes
 const flows=new Map((net.value?.items||[]).map(x=>[x.name,x]))
 const yzFlows=new Map((yzNet.value?.items||[]).map(x=>[x.name,x]))
 const all=new Map(quotes.map(r=>[r.name,{...r,flow:flows.get(r.name),yzFlow:yzFlows.get(r.name)}]))
 for(const row of flows.values())if(!all.has(row.name))all.set(row.name,{name:row.name,flow:row,yzFlow:yzFlows.get(row.name)})
 for(const row of yzFlows.values())if(!all.has(row.name))all.set(row.name,{name:row.name,yzFlow:row})
 const list=[...all.values()]
 if(sortBy.value==='主力净额')list.sort((a,b)=>(b.flow?.net_inflow??-Infinity)-(a.flow?.net_inflow??-Infinity)||a.name.localeCompare(b.name))
 if(sortBy.value==='柚子净额')list.sort((a,b)=>(b.yzFlow?.net_inflow??-Infinity)-(a.yzFlow?.net_inflow??-Infinity)||a.name.localeCompare(b.name))
 return list
})
const pager=usePager(displayRows,10,{resetOn:[()=>props.day,sortBy]})
async function load(){
  // Abort a stale in-flight read instead of silently dropping the new one.
  const req=new AbortController(), day=props.day
  controller.value?.abort()
  controller.value=req
  loading.value=true
  try {
    const {data}=await axios.get('/api/workbench/market-minute-industries',{params:{day},signal:req.signal,timeout:4000})
    if(!req.signal.aborted && data.day===day){feed.value=data;error.value=''}
  } catch {
    if(!req.signal.aborted)error.value='本地分钟仓读取失败，可重新读取'
  } finally {
    if(controller.value===req){controller.value=null;loading.value=false}
  }
}
watch(()=>props.day,()=>{controller.value?.abort();controller.value=null;feed.value=null;error.value='';load()},{immediate:true})
useLiveInterval(()=>{if(props.autoRefresh)load()},60000)
onUnmounted(()=>controller.value?.abort())
</script>
