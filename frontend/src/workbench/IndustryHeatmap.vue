<template>
  <SectorDirections @detail="emit('detail',$event)" :day="day" :live="live" @stock="emit('stock',$event)">
  <SectorHeatmap v-if="rows.length" class="industry-heat" :title="query?'行业热力 · '+query:'行业热力图 · 当日涨幅中位'" :rows="visible"
     :ranking="sortBy==='成交额'?'':sortBy" field="median_change_pct" @select="openPeers($event)">
    <MarketFreshness :day="day" :at="packet.updated_at" :archive="!live" archive-label="分钟截面"
      :sector-clock="live" :gaps="failed?[...(packet.gaps || []),'刷新失败，保留上次截面']:packet.gaps" :loading="loading" @refresh="load"/>
  </SectorHeatmap>
  <div v-else-if="!loading" class="industry-heat-note">
    <span>当日行业截面{{failed?'读取失败':'未核验'}}</span>
    <button v-if="failed" type="button" @click="load">重试</button>
  </div>
  <section v-if="rows.length" class="wb-panel industry-full-list" aria-label="全部行业明细">
    <div class="wb-panel-title industry-list-head">
      <div><h3>行业排行 · {{ visible.length }} / {{ rows.length }}</h3><span>同一行情截面 · 净额按个股归集</span></div>
      <div class="ind-tools">
        <input v-model.trim="query" type="search" class="ind-search" placeholder="筛选行业名称" aria-label="筛选行业名称" />
        <nav class="ind-sort" aria-label="行业排序">
          <button v-for="s in sortOptions" :key="s" type="button" :aria-pressed="sortBy===s" :class="{active:sortBy===s}" @click="sortBy=s">{{ s }}</button>
        </nav>
      </div>
    </div>
    <div v-if="visible.length" class="wb-table-scroll ind-scroll">
      <table class="wb-table industry-table">
        <thead><tr>
          <th>行业</th>
          <th class="num"><button type="button" class="ind-th" @click="sortBy='涨幅'" :aria-pressed="sortBy==='涨幅'">涨幅中位</button></th>
          <th class="num">上涨 / 样本</th>
          <th><button type="button" class="ind-th" @click="sortBy='上涨占比'" :aria-pressed="sortBy==='上涨占比'">上涨占比</button></th>
          <th class="num"><button type="button" class="ind-th" @click="sortBy='成交额'" :aria-pressed="sortBy==='成交额'">成交额</button></th>
          <th class="num">归集净额<small class="ind-th-note">亿</small></th>
        </tr></thead>
        <tbody>
          <tr v-for="row in visible" :key="row.name" @click="openPeers(row)">
            <td><button type="button" class="ind-th" aria-haspopup="dialog" @click.stop="openPeers(row)"><strong>{{ row.name }}</strong></button></td>
            <td class="num"><span :class="row.median_change_pct>0?'wb-up':row.median_change_pct<0?'wb-down':''">{{ fmtPct(row.median_change_pct) }}</span></td>
            <td class="num">{{ row.up }} / {{ row.count }}</td>
            <td class="ind-ratio">
              <i aria-hidden="true" :style="{width: ratio(row)+'%', background: row.median_change_pct>=0 ? 'var(--up)' : 'var(--down)'}"></i>
              <span>{{ row.count ? ratio(row) : '—' }}%</span>
            </td>
            <td class="num amount-value">{{ row.turnover!=null ? (row.turnover/1e8).toFixed(1)+' 亿' : '样本不全' }}</td>
            <td class="num" :class="youziNet[row.name]>0?'wb-up':youziNet[row.name]<0?'wb-down':''">{{ youziFlow(row.name) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <p v-else class="wb-footnote">没有匹配「{{ query }}」的行业</p>
  </section>
  </SectorDirections>
</template>
<script setup>
import {computed,onBeforeUnmount,ref,shallowRef,watch} from 'vue'
import axios from 'axios'
import SectorDirections from './SectorDirections.vue'
import {industryFacts,industrySnapshot} from './sectorHeatmap.js'
import {useLiveInterval} from './workbenchContext.js'
import MarketFreshness from './MarketFreshness.vue'
import SectorHeatmap from './SectorHeatmap.vue'
const props=defineProps({day:{type:String,required:true},live:Boolean,autoRefresh:{type:Boolean,default:true}})
const emit=defineEmits(['detail','stock'])
const packet=shallowRef(null),loading=ref(false),failed=ref(false)
function openPeers(row){
  emit('detail',{...industryFacts(row,packet.value),peerQuery:{day:props.day,name:row.name}})
}
const query=ref(''),sortBy=ref('成交额')
const sortOptions=['成交额','涨幅','上涨占比']
const rows=computed(()=>industrySnapshot(packet.value,props.day))
const ratio=row=>row.count?Math.round(row.up/row.count*100):0
const youziNet=computed(()=>{
  const m={}
  const feed=packet.value?.youzi_industry_net
  if(feed?.source_date!==props.day||feed.unit!=='亿')return m
  for(const it of (feed.items||[]))if(Number.isFinite(it.net_inflow))m[it.name]=it.net_inflow
  return m
})
const youziFlow=name=>{const v=youziNet.value[name];return v==null?'—':(v>0?'+':'')+v.toFixed(2)}
const visible=computed(()=>{
  const q=query.value.trim()
  const list=q?rows.value.filter(r=>r.name.includes(q)):[...rows.value]
  const key=sortBy.value
  if(key==='涨幅')return list.sort((a,b)=>(b.median_change_pct??-999)-(a.median_change_pct??-999))
  if(key==='上涨占比')return list.sort((a,b)=>ratio(b)-ratio(a)||(b.count||0)-(a.count||0))
  return list.sort((a,b)=>(b.turnover??-1)-(a.turnover??-1))
})
const fmtPct=v=>Number.isFinite(v)?(v>0?'+':'')+v.toFixed(2)+'%':'—'
let pending
async function load(){
  const day=props.day,request=new AbortController()
  pending?.abort()
  pending=request
  loading.value=true
  try{
    const {data}=await axios.get('/api/workbench/market-minute-industries',{params:{day},signal:request.signal,timeout:4000})
    if(pending!==request)return
    if(data?.day!==day)throw new Error('行业截面日期不符')
    packet.value=data
    failed.value=false
  }catch{
    if(pending===request)failed.value=true
  }finally{
    if(pending===request){pending=null;loading.value=false}
  }
}
watch(()=>props.day,()=>{packet.value=null;load()},{immediate:true})
useLiveInterval(()=>{if(props.live && props.autoRefresh && !loading.value)load()},60000)
onBeforeUnmount(()=>{pending?.abort();pending=null})
</script>
<style scoped>
.industry-heat,.industry-heat-note,.industry-full-list {grid-column:1/-1}
.industry-full-list {margin-top:0}
.industry-list-head{align-items:flex-end;flex-wrap:wrap;gap:8px 12px}
.ind-tools{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-left:auto}
.ind-search{width:150px;border:1px solid var(--line);border-radius:6px;padding:4px 8px;font-size:12px;background:var(--surface);color:var(--text)}
.ind-sort{display:flex;gap:4px}
.ind-sort button{border:1px solid var(--line);background:var(--surface-2);color:var(--text-2);border-radius:6px;padding:3px 9px;font-size:12px;line-height:1.5}
.ind-sort button.active{background:var(--accent-soft);color:var(--accent);border-color:var(--accent);font-weight:600}
.industry-full-list .wb-table-scroll.ind-scroll{max-height:430px;overflow:auto}
.industry-table tbody tr {cursor:pointer}
.industry-table {table-layout:fixed;width:100%}
.industry-table th:nth-child(1){width:22%}
.industry-table th:nth-child(2){width:14%}
.industry-table th:nth-child(3){width:16%}
.industry-table th:nth-child(4){width:14%;text-align:right}
.industry-table th:nth-child(5){width:18%}
.industry-table th:nth-child(6){width:16%}
.industry-table td,.industry-table th {white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.industry-table td.ind-ratio{text-align:right}
.industry-table th.num,.industry-table td.num {text-align:right;font-variant-numeric:tabular-nums}
.ind-th{border:0;background:transparent;padding:0;font:inherit;color:inherit;cursor:pointer}
.ind-th[aria-pressed=true]{color:var(--accent);font-weight:600}
.ind-th-note{color:var(--text-3);font-weight:400;font-size:12px;margin-left:2px}
.ind-ratio{position:relative;min-width:92px;font-variant-numeric:tabular-nums}
.ind-ratio span{position:relative;z-index:1}
.ind-ratio i{position:absolute;left:0;top:16%;height:68%;border-radius:3px;opacity:.16}
.industry-heat {border:1px solid var(--line);border-radius:var(--corner);box-shadow:var(--card-shadow)}
.industry-heat :deep(.market-freshness){margin-left:auto}
.industry-heat-note {display:flex;align-items:center;gap:8px;color:var(--text-2);font-size:13px}
.industry-heat-note button {color:var(--accent);background:var(--surface-2);border:1px solid var(--line);border-radius:6px}
@media(max-width:670px){
 .industry-full-list .industry-table :is(th,td):nth-child(3),.industry-full-list .industry-table :is(th,td):nth-child(4){display:none}
 .industry-full-list .industry-table :is(th,td) {padding:4px 3px;font-size:12px}
 .ind-tools{margin-left:0}
}
</style>
