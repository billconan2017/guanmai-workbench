<template>
  <section class="market-panel sector-live" data-view="sector-intraday" aria-label="板块与竞价盘中对照">
    <IndustryHeatmap @stock="emit('stock',$event)" :day="day" live :auto-refresh="autoRefresh" @detail="detail=$event"/>
    <section v-for="block in blocks" :key="block.id" class="mp-table-section" :data-section="block.id">
      <header class="mp-toolrow">
        <h3>{{ block.title }} <small v-if="block.pager.total" class="count-badge">{{ block.pager.total }} 个</small></h3>
        <MarketFreshness :at="block.at" :day="day" :interval="block.interval" :sector-clock="block.id==='quote'"
          :open-day="true" archive-label="竞价定格" :archive="block.id==='auction' && !!block.at" :loading="pending[block.id]" :gaps="block.gaps" @refresh="load(block.id)"/>
      </header>
      <p class="sector-scope">{{ block.note }}</p>
      <LoadingSkeleton v-if="pending[block.id] && !block.pager.total" label="正在读取板块数据…"/>
      <div v-else-if="block.pager.total" class="mp-scroll page-scroll">
        <table class="mp-table" :aria-label="block.title">
          <thead><tr><th v-for="col in block.columns" :key="col.key" scope="col" :class="{numeric:col.key!=='name'}"
            :aria-sort="sort[block.id].key === col.key ? (sort[block.id].desc?'descending':'ascending') : undefined">
            <button type="button" class="mp-sort" @click="change(block,col)">{{ col.label }} {{ sort[block.id].key===col.key ? (sort[block.id].desc?'↓':'↑'):'' }}</button>
          </th></tr></thead>
          <tbody>
            <tr v-for="row in block.pager.rows" :key="row.code || row.name">
              <td v-for="col in block.columns" :key="col.key"
                :class="[{numeric:col.key!=='name'},col.format==='pct'?signed(row[col.key]):'']">
                <button v-if="col.key==='name'" type="button" class="live-sector-name" aria-haspopup="dialog"
                  @click="detail=sectorFacts(block.id,row,day,block.at)">
                  <span :class="sectorTone(row.code||row.name)">{{ row.name }}</span>
                  <span class="sector-chevron" aria-hidden="true">›</span>
                </button>
                <button v-if="col.key==='name'" type="button" class="overlay-pick"
                  :aria-pressed="pickedSector===row.name"
                  :title="'在个股分时图上叠加「'+row.name+'」成分等权中位线'"
                  @click.stop="toggleOverlay({kind:'sector',name:row.name})">＋线</button>
                <template v-else>{{ row[col.key] == null ? '—（盘中未采）' : display(row[col.key],col.format) }}</template>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <EmptyState v-else compact :title="block.id==='auction'?'竞价板块 —（盘中未采）':'暂无带行业的当日全市场报价'">
        <button class="wb-button" type="button" @click="load(block.id)">重新读取</button>
      </EmptyState>
      <PagerBar v-if="block.pager.total" :pager="block.pager"/>
    </section>
    <SectorDetailDialog :detail="detail" @close="detail=null" @stock="emit('stock',$event)"/>
  </section>
</template>

<script setup>
import {computed, onUnmounted, reactive, shallowRef, watch} from 'vue'
import axios from 'axios'
import {unpackScreen} from './screenViews.js'
import {aggregateIndustries} from './intradayViews.js'
import {display,sectorFacts,signed} from './marketPanelModel.js'
import {compareColumn,initialDescending} from './marketSort.js'
import {sectorTone} from './semanticColors.js'
import {usePager} from './pager.js'
import {useLiveInterval, useChartOverlay} from './workbenchContext.js'
import MarketFreshness from './MarketFreshness.vue'
import IndustryHeatmap from './IndustryHeatmap.vue'
import EmptyState from './EmptyState.vue'
import LoadingSkeleton from './LoadingSkeleton.vue'
import PagerBar from './PagerBar.vue'
import SectorDetailDialog from './SectorDetailDialog.vue'

const props = defineProps({day:{type:String,required:true},autoRefresh:{type:Boolean,default:true}})
const emit = defineEmits(['stock'])
const {overlay:chartOverlay, toggleOverlay} = useChartOverlay()
const pickedSector = computed(()=>chartOverlay.value?.kind==='sector'?chartOverlay.value.name:'')
const industry = shallowRef(aggregateIndustries(null,'')), auction = shallowRef(null)
const detail = shallowRef(null)
const pending=reactive({}),errors=reactive({}), requests=new Map()
let industryIndex,previousQuote,previousIndex
async function readIndustryIndex(signal){
  if(industryIndex?.available)return industryIndex
  try{
    const response=await axios.get('/assets/local-industry-index.json',{signal,timeout:2500})
    if(response.data?.available)industryIndex=response.data
  }catch{ /* The current screener still supplies verified industries for part of the sample. */ }
  return industryIndex
}
const sector={key:'name',label:'板块',format:'text'}, up={key:'up',label:'涨家',format:'num'},down={key:'down',label:'跌家',format:'num'}
const columns={
  quote:[sector,{key:'change',label:'样本均涨幅',format:'pct'},{key:'count',label:'样本数',format:'num'},up,down],
  auction:[sector,{key:'auction_change',label:'竞价涨幅',format:'pct'},up,down],
}
const quoteRows=computed(()=>industry.value.rows), auctionRows=computed(()=>auction.value?.sectors || [])
const sort=reactive({quote:{key:'change',desc:true},auction:{key:'auction_change',desc:true}})
function pagerFor(id,source){
  return usePager(source,20,{resetOn:[()=>props.day], sort:()=>{
    const col=columns[id].find(c=>c.key===sort[id].key)
    return compareColumn(col,sort[id].desc)
  }})
}
const quotePager=pagerFor('quote',quoteRows), auctionPager=pagerFor('auction',auctionRows)
const blocks=computed(()=>[
  {id:'quote',title:'实时行业涨幅',at:industry.value.at,interval:60,columns:columns.quote,pager:quotePager,
   gaps:[errors.quote].filter(Boolean),note:industry.value.total ?
    industry.value.classification+(industry.value.classificationDate?'（'+industry.value.classificationDate+'）':'')+
    ' · 覆盖 '+industry.value.classified+' / '+industry.value.total+' 只有效报价 · 等权平均，未分类股票剔除。'
    :'当日全市场快照 · 仅统计有行业归属与有效涨幅的股票。'},
  {id:'auction',title:'竞价板块',at:auction.value?.auction_captured_at || auction.value?.updated_at,interval:0,columns:columns.auction,pager:auctionPager,
   gaps:[...(auction.value?.gaps || []),errors.auction].filter(Boolean),note:'集合竞价截面 · '+props.day},
])
function change(block,col){
  const current=sort[block.id]
  sort[block.id]={key:col.key,desc:current.key===col.key?!current.desc:initialDescending(col,block.id==='quote'?quoteRows.value:auctionRows.value)}
}
async function load(id){
  // A stale in-flight request must not swallow a newer day/refresh: abort and refetch.
  const day=props.day,controller=new AbortController()
  requests.get(id)?.abort()
  requests.set(id,controller);pending[id]=true
  try{
    const path=id==='auction'?'auction-review':'screen'
    const params=id==='auction'?{day}:{day,phase:'live',mode:'short',view:'industry',since_rows:previousQuote?.rows_version}
    const [{data},index]=await Promise.all([
      axios.get('/api/workbench/'+path,{params,signal:controller.signal,timeout:15000}),
      id==='quote'?readIndustryIndex(controller.signal):null,
    ])
    if(controller.signal.aborted)return
    if((id==='auction'?data.day:data.date)!==day)throw new Error('快照日期不符')
    if(id==='quote'){
      const quote=unpackScreen(data,previousQuote)
      if(quote.rows!==previousQuote?.rows || index!==previousIndex)industry.value=aggregateIndustries(quote,day,index)
      previousQuote=quote
      previousIndex=index
    }
    else auction.value=data
    errors[id]=''
  }catch{
    if(!controller.signal.aborted)errors[id]=(id==='auction'?'竞价快照':'全市场行情')+'读取失败，可重新读取。'
  }finally{
    // Only the newest request may clear the pending flag; an aborted one must not
    // wipe the state of its replacement, and must not leave it stuck either.
    if(requests.get(id)===controller){requests.delete(id);pending[id]=false}
  }
}
function reset(){for(const c of requests.values())c.abort();requests.clear()}
watch(()=>props.day,()=>{reset();detail.value=null;previousQuote=null;auction.value=null;industry.value=aggregateIndustries(null,'');load('quote');load('auction')},{immediate:true})
useLiveInterval(()=>{if(props.autoRefresh){load('quote');if(!auction.value?.sectors?.length)load('auction')}},60000)
onUnmounted(reset)
</script>

<style scoped>
.sector-live{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));align-items:start}
.sector-scope{font-size:13px;color:var(--text-2);padding:8px 12px}
.mp-toolrow h3{font-size:15px}
.sector-live .mp-scroll{min-height:0;max-height:530px}
.sector-live .live-sector-name{display:inline-flex;align-items:center;gap:6px;min-height:36px;max-width:100%;padding:0 2px;border:0;background:transparent;color:var(--text);font:inherit}
.live-sector-name:focus-visible{outline:2px solid var(--accent);outline-offset:1px;border-radius:4px}
.sector-live .overlay-pick{margin-inline-start:4px;min-height:28px;padding:0 6px;border:1px solid var(--line);border-radius:6px;background:transparent;color:var(--text-3);font-size:12px;cursor:pointer;white-space:nowrap}
.sector-live .overlay-pick[aria-pressed=true]{border-color:var(--overlay);color:var(--overlay);font-weight:700}
.sector-live .overlay-pick:hover{border-color:var(--overlay);color:var(--overlay)}
.live-sector-name:hover .sector-chevron,.live-sector-name:focus-visible .sector-chevron{color:var(--accent)}
.sector-chevron{font-size:16px;color:var(--text-3)}
@media(max-width:700px){.sector-live .mp-table :is(td,th){padding-inline:6px}}
@media(max-width:1100px){.sector-live{grid-template-columns:minmax(0,1fr)}}
</style>
