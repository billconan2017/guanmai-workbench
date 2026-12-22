<template>
  <section class="wb-panel session-history" :aria-label="accountView?'账户权益走势':'涨跌停与炸板走势'">
    <div class="wb-panel-title"><h3>{{accountView?'账户权益走势':'涨跌停与炸板走势'}}</h3>
      <span>{{rows.length}} 个有记录的交易日{{accountView?'':' · 情绪周期日统计'}}</span></div>
    <div v-if="rows.length" class="history-grid">
      <div class="history-series">
        <ul class="history-legend" aria-label="图例"><li v-for="s in series" :key="s.key"><i :style="{background:'var(--'+s.color+')'}"/>{{s.name}}</li></ul>
        <HistoryPlot :rows="rows" :series="series" :kind="kind"/>
      </div>
      <div class="history-figures">
        <table class="wb-table"><thead><tr><th>交易日</th><th>{{accountView?'日末权益':'涨停'}}</th><th>{{accountView?'当日盈亏':'炸板 · 情绪日汇总'}}</th><th>{{accountView?'持仓':'跌停'}}</th></tr></thead>
          <tbody><tr v-for="r in recent" :key="r.day"><td>{{r.day.slice(5)}}</td><td :class="{'wb-up':!accountView}">{{format(accountView?r.equity:r.limit_up)}}</td>
            <td :class="accountView ? (r.daily_pnl>0?'wb-up':r.daily_pnl<0?'wb-down':''):'history-warn'">{{format(accountView?r.daily_pnl:r.broken,accountView)}}</td>
            <td :class="{'wb-down':!accountView}">{{format(accountView?r.positions:r.limit_down)}}</td></tr></tbody>
        </table>
      </div>
    </div>
    <EmptyState v-else compact :title="accountView?'暂无这个日期以前的权益记录':'暂无这个日期以前的股池记录'"/>
  </section>
</template>

<script setup>
import {computed, defineAsyncComponent} from 'vue'
import EmptyState from './EmptyState.vue'
import ChartModuleError from './ChartModuleError.vue'
import LoadingSkeleton from './LoadingSkeleton.vue'
import {useWorkbenchContext} from './workbenchContext.js'
const HistoryPlot=defineAsyncComponent({loader:()=>import('./HistoryPlot.vue'),loadingComponent:LoadingSkeleton,errorComponent:ChartModuleError,delay:200,timeout:15000})
const props=defineProps({kind:{type:String,required:true},day:{type:String,required:true}})
const {account,mood}=useWorkbenchContext()
const accountView=computed(()=>props.kind==='account')
const marketSeries=[{key:'limit_up',name:'涨停',color:'up'},{key:'broken',name:'炸板（日汇总）',color:'warn'},{key:'limit_down',name:'跌停',color:'down'}]
const equitySeries=[{key:'equity',name:'日末权益（元）',color:'accent'}]
const series=computed(()=>accountView.value?equitySeries:marketSeries)
const rows=computed(()=>{
  const source=accountView.value?account?.value?.days:mood?.value?.daily
  return (source||[]).filter(r=>r.day<=props.day && series.value.some(s=>Number.isFinite(r[s.key])))
    .sort((a,b)=>a.day.localeCompare(b.day)).slice(-20)
})
const recent=computed(()=>rows.value.slice(-5).reverse())
const format=(value,sign=false)=>value==null?'—':(sign&&value>0?'+':'')+Number(value).toLocaleString('zh-CN',{maximumFractionDigits:2})
</script>
<style scoped>
.history-grid{display:grid;grid-template-columns:minmax(0,1.8fr) minmax(0,1fr);align-items:start;gap:16px}
.history-series,.history-figures{min-width:0}
.history-legend{display:flex;gap:12px;list-style:none;margin:0;padding:0;color:var(--text-2);font-size:12px}
.history-legend li{display:flex;gap:6px;align-items:center}.history-legend i{width:10px;height:4px;border-radius:3px}
.history-grid .wb-table{width:100%;table-layout:fixed}.history-grid .wb-table :is(th,td){text-align:right}
/* The long 炸板 header must wrap: nowrap + auto layout forced a 410px table into a 351px column and overflowed the page. */
.history-grid .wb-table th{white-space:normal}
.history-grid .wb-table :is(th,td):first-child{text-align:left}
.history-warn{color:var(--warn)}
@media(max-width:950px){.history-grid{grid-template-columns:minmax(0,1fr)}}
</style>
