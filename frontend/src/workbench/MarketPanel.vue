<template>
  <section class="market-panel" :data-mode="mode" :data-panel="page" :data-view="view" :aria-label="panelTitle" :aria-busy="loading">
    <header class="mp-heading">
      <div><h2>{{ panelTitle }}</h2><span class="mp-day">{{ day }}</span></div>
      <component :is="page==='sector'?'details':'div'" v-if="page!=='mood' || !showOverview" :class="page==='sector'?'sector-sources':'mp-stamps'">
        <summary v-if="page==='sector'">数据时间与缺口</summary>
        <div v-for="api in endpoints" :key="api" class="mp-source-stamp">
          <span v-if="endpoints.length>1">{{apiLabels[api]}}</span>
          <MarketFreshness :at="page==='auction'?auctionStamp.at:feeds[api]?.auction_captured_at || feeds[api]?.source_window?.at || feeds[api]?.updated_at" :day="day"
            :interval="feeds[api]?.source_window?.interval_seconds || intervals[api]" :loading="loading"
            :archive="mode==='review' || ['lhb-daily','auction-review'].includes(api) || feeds[api]?.source_window?.kind==='eod'"
            :archive-label="page==='auction'?auctionStamp.label:archiveLabel(api)"
            :gaps="panelGaps(api)" @refresh="reload([api])"/>
        </div>
        <template v-if="page==='sector'">
          <p v-for="note in archiveJobs" :key="note" class="mp-gapnote">{{ note }}</p>
          <p v-if="updatingDetails" class="mp-gapnote">已显示本地记录，其余明细正在补齐。</p>
          <p v-for="note in archiveNotes" :key="note" class="mp-gapnote">{{ note }}</p>
          <p v-for="note in previewSection?.missingColumns" :key="note" class="mp-gapnote">{{ note }}</p>
        </template>
      </component>
    </header>
    <details v-if="radar" class="mp-radar-origin">
      <summary><strong>量脉原生 · {{radar.count}} / 6 源</strong>
        <span>{{radar.date}} 榜单 · {{radar.received}} 收到</span>
        <b v-if="radar.late">迟到归档 · 仅供事后复盘</b>
      </summary>
      <div v-for="row in radar.details" :key="row.api"><code>{{row.api}}</code> · {{row.rows}} 条 · {{row.at}} 收到</div>
      <small>上游只提供交易日期，收件时间不代表盘中信号时间。成交量倍数按当日量 ÷ 前日量计算。</small>
    </details>
    <MarketMoodSummary v-if="page==='mood' && showOverview" wide/>
    <FuyaoPanel v-if="(page==='auction' && showOverview) || (page==='mood' && ['summary','up'].includes(view))"
      ref="fuyaoPanel" :key="page" :day="day" :page="page" @stock="emit('stock',$event)"/>
    <template v-if="page==='mood' && showOverview">
      <YouziMarketPanel :day="day" @reference="fuyaoPanel?.open($event)"/>
      <slot v-if="mode==='live'" name="mood-wire"/>
    </template>
    <LoadingSkeleton v-if="loading && !hasPayload" label="正在读取本地快照…"/>
    <EmptyState v-for="notice in notices" :key="notice.api" :data-state="notice.detail.includes('重试于')?'retry':'missing'" :title="notice.label" :detail="notice.detail">
      <template v-if="notice.archived">
        <button v-if="notice.dates.length" type="button" class="wb-button" @click="emit('archive-day',notice.dates[0])">切到最近可用日期 {{ notice.dates[0] }}</button>
        <nav class="mp-archive-dates" aria-label="已落盘分区">
          <span v-if="notice.dates.length">已有分区</span>
          <a v-for="d in notice.dates" :key="d" :href="archiveHref(d)" @click.prevent="emit('archive-day',d)">{{ d }}</a>
          <small v-if="!notice.dates.length">{{ indexPending?'读取日期中…':archiveIndex?.available?'暂无其他日期':'日期索引暂不可读' }}</small>
        </nav>
        <nav v-if="page==='monitor' && !notice.dates.length && !indexPending" aria-label="同日行情" class="mp-archive-dates">
          <a :href="'?mode=review&page=mood&day='+day">同日情绪与股池 ↗</a>
          <a :href="'?mode=review&page=sector&day='+day">同日板块与竞价 ↗</a>
        </nav>
      </template>
    </EmptyState>
    <EmptyState v-if="failed.length && !loading" title="本地行情读取失败">
      <button type="button" class="wb-button" @click="reload()">重新读取</button>
    </EmptyState>
    <IndustryHeatmap v-if="page==='sector' && !hasData && !loading" :day="day"
      @stock="emit('stock',$event)" @detail="sectorDetail=$event"/>
    <template v-if="hasData">
      <div v-if="page!=='sector' && !liveMoodSummary && (archiveJobs.length || updatingDetails || archiveNotes.length)" class="mp-context-notes">
      <p v-for="note in archiveJobs" :key="note" class="mp-gapnote" role="status">{{note}}</p>
      <p v-if="updatingDetails" class="mp-gapnote" role="status">已显示本地记录，其余明细正在补齐。</p>
      <p v-for="note in archiveNotes" :key="note" class="mp-gapnote">{{ note }}</p>
      </div>
      <AuctionNavigation v-if="page==='auction'" :sections="sections" :view="view" @select="selectTab"/>
      <YouziAuctionPanel @stock="emit('stock',$event)" v-if="page==='auction' && showOverview" :day="day" @reference="fuyaoPanel?.open($event)"/>
      <nav v-if="splitViews && !['mood','auction'].includes(page)" class="mp-tabs" aria-label="行情栏目">
        <button type="button" data-tab="summary" :aria-pressed="view==='summary'" :class="{selected:view==='summary'}" @click="selectTab('summary')">概览</button>
        <template v-for="(t,i) in sections" :key="t.id">
          <span v-if="t.group && t.group!==sections[i-1]?.group" class="mp-tab-group">{{ t.group }}</span>
          <button type="button" :data-tab="t.id" :aria-pressed="view===t.id" :class="{selected:view===t.id}" @click="selectTab(t.id)">{{t.label}}<small v-if="t.rows.length">{{t.rows.length}}</small></button>
        </template>
      </nav>
      <div v-if="showOverview && indicators.length" class="mp-metrics">
        <div v-for="m in indicators" :key="m.label" :data-tone="m.tone || undefined"><span>{{ m.label }}</span><strong>{{ display(m.value,m.format) }}{{ m.value!=null ? m.unit : '' }}</strong></div>
      </div>
      <IndustryHeatmap @stock="emit('stock',$event)" v-if="page==='sector' && showOverview" :day="day" @detail="sectorDetail=$event"/>

      <p v-if="page==='capital' && feeds['capital-flow']?.stock_ranking?.origin_order_by==='main_net_rate' && feeds['capital-flow']?.stocks?.length" class="mp-gapnote" data-stock-flow-source>
        {{feeds['capital-flow'].stock_ranking.capture==='official_audit_sample'?'主力净流入率榜前 '+feeds['capital-flow'].stock_ranking.source_order_prefix+'（留存样本）':'主力净流入率榜'}} · {{feeds['capital-flow'].stock_ranking.row_count}} 只{{feeds['capital-flow'].stock_ranking.complete?'':'（已核验部分）'}}
        <template v-if="feeds['capital-flow'].stock_ranking.batch_complete && feeds['capital-flow'].stock_ranking.duplicate_rows">· 原始 {{feeds['capital-flow'].stock_ranking.raw_rows}} 条 · {{feeds['capital-flow'].stock_ranking.unique_codes}} 个代码 · 重复 {{feeds['capital-flow'].stock_ranking.duplicate_rows}} 条 · 冲突剔除 {{feeds['capital-flow'].stock_ranking.conflict_codes.length}} 只</template> ·
        {{timestamp(feeds['capital-flow'].stock_ranking.source_at)}} · {{feeds['capital-flow'].stock_ranking.batch_complete?'已核验股票按主力净流入额重新排名':'已核验样本内按主力净流入额排名'}}
      </p>
      <div v-if="showOverview && leaders.length" class="mp-rankings">
        <section v-for="b in leaders" :key="b.title" class="mp-ranking">
          <h3>{{ b.title }}</h3>
          <EmptyState v-if="!b.rows.length" title="暂无可核验排名" compact/>
          <template v-for="(r,i) in b.rows" :key="r.stockCode || r.sector?.code || r.name">
            <button v-if="page==='sector'" type="button" class="mp-rank-row sector-ranking-row"
              aria-haspopup="dialog" @click="openSectorDetail(r.sectorKind,r.sector)">
              <small class="rank-index">{{ i+1 }}</small><span class="rank-name">{{ r.name }}</span>
              <i aria-hidden="true"><b :style="{width:r.width+'%'}" :class="barTone(b,r)"></b></i>
              <strong :class="valueTone(b,r)">{{ display(r.value,r.format) }}</strong>
            </button>
            <div v-else class="mp-rank-row">
            <small>{{ i+1 }}</small>
              <button v-if="r.stockCode" type="button" class="mp-stock-link" @click="emit('stock',{code:r.stockCode,name:r.name})">{{ r.name }} <small>{{ r.stockCode }}</small></button><button v-else type="button" class="mp-sector-link" :class="sectorTone(r.name)" aria-haspopup="dialog" @click="openSectorDetail(r.sectorKind,r.sector)">{{ r.name }}</button>
              <i aria-hidden="true"><b :style="{width:r.width+'%'}" :class="barTone(b,r)"></b></i>
              <strong :class="valueTone(b,r)">{{ display(r.value,r.format) }}</strong>
            </div>
          </template>
        </section>
      </div>

      <section v-if="showOverview && splitViews" class="mp-summary-table mp-table-section">
        <div v-if="page==='sector'" class="sector-preview-heading"><h3>{{ previewTitle }}</h3>
          <button type="button" class="wb-button small" @click="selectTab('auctions')">全部 {{ previewSection.rows.length }} 个板块</button>
        </div>
        <div v-else-if="page==='auction'" class="auction-preview-title"><h3>{{previewTitle}}</h3>
          <button type="button" @click="selectTab('change')">查看全榜 →</button>
        </div><h3 v-else>{{ previewTitle }}</h3>
        <table class="mp-table"><thead><tr><th>{{ previewIsStocks?'标的':'板块' }}</th><th v-for="c in previewColumns" :key="c.key">{{c.label}}</th></tr></thead>
          <tbody><tr v-for="r in previewRows" :key="rowKey(r)">
            <td><button v-if="previewIsStocks && r.code" class="mp-stock-link" type="button" @click="emit('stock',{code:r.code,name:r.name})">{{r.name}} <small>{{r.code}}</small></button><button v-else type="button" class="mp-sector-link" :class="sectorTone(r.code || r.name)" aria-haspopup="dialog" @click="openSectorDetail('auction',r)">{{r.name}}</button></td>
            <td v-for="c in previewColumns" :key="c.key" :data-format="c.format" :class="c.tint?signed(r[c.key]):''">{{display(r[c.key],c.format)}}</td>
          </tr></tbody>
        </table>
        <EmptyState v-if="!previewRows.length" compact title="该日暂无对应的上榜记录"/>
      </section>
      <section v-if="showTable" :key="page==='auction'?table?.id:page" class="mp-table-section" :data-section="table?.id" :aria-label="table?.label">
        <div class="mp-toolrow">
          <div v-if="!splitViews" class="mp-tabs" aria-label="行情明细类别">
            <template v-for="(t,i) in sections" :key="t.id">
              <span v-if="t.group && t.group!==sections[i-1]?.group" class="mp-tab-group">{{ t.group }}</span>
              <button type="button" :data-tab="t.id" :data-pool="t.id" :class="{selected:t.id===table?.id}" :aria-pressed="t.id===table?.id" @click="selectTab(t.id)">
                <span>{{ t.label }}</span><small v-if="t.rows.length">{{ t.rows.length.toLocaleString('zh-CN') }}</small>
                <small v-else-if="t.unavailable || tableMissingReason(t)" class="mp-unavailable">未采</small>
              </button>
            </template>
          </div>
          <h3 v-if="splitViews" :aria-live="page==='auction'?'polite':undefined">{{ page==='sector' ? sectorTableTitle : table?.label }}<small v-if="table && (page==='auction'?table.count!=null:table.rows.length || !table.unavailable)" class="count-badge" :data-pool="table.id"> {{table.rows.length}} 条</small></h3>
          <input v-if="table?.rows.length" v-model.trim="search" type="search" :aria-label="'筛选'+table.label" :placeholder="page==='sector'?'筛选'+table.label+'名称或代码':'查名称或代码'"/>
          <details v-if="page!=='sector' && table?.missingColumns?.length" class="mp-missing-col" :open="false">
            <summary>已隐藏 {{table.missingColumns.length}} 列</summary>
            <ul><li v-for="n in table.missingColumns" :key="n">{{ n }}</li></ul>
          </details>
        </div>
        <SectorFlowLens v-if="hasFlowLens && table.rows.length" :rows="searchedRows"
          :days="flowDays" :has-window-data="table.hasWindowData" :selected="flowGroup"
          :source-label="flowSourceLabel" @select="flowGroup=$event" @period="selectFlowDays"/>
        <SectorHeatmap v-if="page==='sector' && flowTableAvailable && pager.total"
          :rows="pager.rows" :field="hasFlowLens?'change_pct':'auction_change'"
          :title="sectorTableTitle+' · '+(hasFlowLens?'近 '+flowDays+' 日涨跌幅':'竞价涨幅')"
          @select="openSectorDetail(hasFlowLens?'flow':'auction',$event)"/>
        <p v-if="hasAuctionScale" class="auction-scale-note">竞价涨幅 · 全榜同一刻度 ±{{ display(auctionExtent,'ratio') }}</p>
        <div v-if="flowTableAvailable && table?.rows.length && pager.total" class="mp-scroll page-scroll">
          <table class="mp-table" :data-section="table.id" :class="{'ranked-auction':page==='auction' && table.columns.length>1}">
            <thead><tr><th class="mp-index">序</th><th v-for="c in table.columns" :key="c.key" :class="{numeric:c.format!=='text','auction-primary':table.primary===c.key}" :aria-sort="sortKey===c.key ? (descending?'descending':'ascending'):undefined">
              <button v-if="sortable(c,table.rows)" type="button" class="mp-sort" :aria-label="'按'+c.label+'排序'" @click="changeSort(c)"><template v-if="page==='auction'"><span class="auction-long">{{ c.label }}</span><span class="auction-short">{{c.short}}</span></template><template v-else>{{ c.label }}</template> <span v-if="sortKey===c.key">{{ descending?'↓':'↑' }}</span></button><template v-else>{{ c.label }}</template>
            </th></tr></thead>
            <tbody>
              <template v-for="(r,i) in pager.rows" :key="rowKey(r)">
                <tr :class="{'sector-data-row':page==='sector'}" @click="openRowDetail($event,r)">
                  <td class="mp-index">{{ pager.offset+i+1 }}</td>
                  <td v-for="c in table.columns" :key="c.key" :data-format="c.format" :data-label="c.short || c.label" :data-col="c.key"
                      :class="[{numeric:c.format!=='text',reason:c.key==='reason','auction-primary':table.primary===c.key}, c.tint?signed(r[c.key]):'']"
                      :title="c.key==='reason'?r.reason:undefined">
                    <button v-if="c.key==='stock'" type="button" class="mp-stock" @click="emit('stock',{code:r.code,name:r.name})">
                      <strong>{{ r.name||r.code }}</strong><small>{{ r.code }}</small>
                    </button>
                    <button v-else-if="c.key==='seats'" type="button" class="mp-disclosure" :aria-expanded="openCode===r.code" @click="openCode=openCode===r.code?null:r.code">
                      {{ openCode===r.code?'收起':'查看席位' }}
                    </button>
                    <button v-else-if="c.key==='name' && ['auctions','lateBoards','industry','concept'].includes(table.id)" type="button"
                      class="mp-sector-link" aria-haspopup="dialog" :class="sectorTone(r.code||r.name)"
                      @click="openSectorDetail(['auctions','lateBoards'].includes(table.id)?'auction':'flow',r)">{{ r.name }}</button>
                    <span v-else-if="c.key==='sector'" :class="sectorTone(r.sector_code||r.sector)">{{ display(r.sector,c.format) }}</span>
                    <span v-else-if="auctionRankMax && c.key===table.primary && Number.isFinite(r[c.key])" class="auction-rank-value"
                      :class="{'rank-up':c.format==='pct' && r[c.key]>0,'rank-down':c.format==='pct' && r[c.key]<0}">
                      <i aria-hidden="true"><b :style="{width:Math.abs(r[c.key])/auctionRankMax*100+'%'}"/></i>
                      <span>{{ display(r[c.key],c.format) }}</span>
                    </span>
                    <span v-else-if="hasAuctionScale && c.key==='auction_change' && Number.isFinite(r.auction_change)" class="auction-move">
                      <span>{{ display(r.auction_change,'pct') }}</span>
                      <i class="auction-axis" aria-hidden="true"><b :class="{negative:r.auction_change<0}"
                        :style="{width:Math.abs(r.auction_change)/auctionExtent*50+'%'}"></b></i>
                    </span>
                    <template v-else-if="c.key==='window'">{{ r.window==='day'?'单日':'多日' }}</template>
                    <template v-else>{{ display(r[c.key],c.format) }}</template>
                  </td>
                </tr>
                <tr v-if="table.id==='listings' && openCode===r.code" class="mp-detail"><td :colspan="table.columns.length+1">
                  <div class="mp-seat-list">
                    <section v-for="side in ['buy','sell']" :key="side">
                      <h4>{{ side==='buy'?'公开游资买入席位':'公开游资卖出席位' }}</h4>
                      <div v-for="(seat,j) in r[side+'_seats']" :key="j"><span>{{ seat.name }}<em v-if="seat.trader && seat.trader!==seat.name" class="seat-trader" :title="seat.style || seat.trader">{{ seat.trader }}</em></span><b>{{ display(seat.amount,'money') }}</b></div>
                      <p v-if="!r[side+'_seats']?.length">暂无公开记录</p>
                    </section>
                  </div>
                  <p class="mp-seat-scope">{{ feeds['lhb-daily']?.seat_scope }}</p>
                  <ul><li v-for="(l,j) in r.listings" :key="j">{{ l.reason }} · 净额 {{ display(l.net_amount,'money') }}</li></ul>
                </td></tr>
              </template>
            </tbody>
          </table>
        </div>
        <EmptyState v-else-if="flowTableAvailable && !table?.rows.length && tableMissingReason(table)" compact
          :title="table.label+' · '+day+' 无快照'" :detail="tableMissingReason(table)"/>
        <EmptyState v-else-if="flowTableAvailable" compact :title="(search || flowGroup) && table?.rows.length?'没有匹配的记录':(table?.empty || '今日尚未生成')"
          :detail="!table?.rows.length && table?.unavailable ? day+' · 该榜单缺少当日可核验数据' : ''"/>
        <PagerBar v-if="flowTableAvailable" :pager="pager"/>
      </section>
    </template>
    <SectorDetailDialog :detail="sectorDetail" @close="sectorDetail=null" @stock="emit('stock',$event)"/>
  </section>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import axios from 'axios'
import SectorDetailDialog from './SectorDetailDialog.vue'
import AuctionNavigation from './AuctionNavigation.vue'
import FuyaoPanel from './FuyaoPanel.vue'
import YouziAuctionPanel from './YouziAuctionPanel.vue'
import YouziMarketPanel from './YouziMarketPanel.vue'
import IndustryHeatmap from './IndustryHeatmap.vue'
import SectorHeatmap from './SectorHeatmap.vue'
import {auctionSections,auctionTime} from './auctionNavigation.js'
import SectorFlowLens from './SectorFlowLens.vue'
import {sectorFlowGroup} from './sectorFlowLens.js'
import { radarReceipt, timestamp, sectorFacts, sectorTimeText, display as formatField, highlights, metrics, signed, sourcesFor, tables, titleFor } from './marketPanelModel.js'
import {compareColumn,initialDescending,sortable} from './marketSort.js'
import LoadingSkeleton from './LoadingSkeleton.vue'
import EmptyState from './EmptyState.vue'
import MarketFreshness from './MarketFreshness.vue'
import MarketMoodSummary from './MarketMoodSummary.vue'
import {useWorkbenchContext} from './workbenchContext.js'
import PagerBar from './PagerBar.vue'
import {usePager} from './pager.js'
import {sectorTone} from './semanticColors.js'
import {partitionDates,retryClock,retryNote} from './archiveDates.js'
import {tradingDay} from './contextMode.js'
import './marketPanel.css'
import './sectorPanel.css'
import './auctionPanel.css'

const props=defineProps({page:{type:String,required:true},day:{type:String,required:true},mode:{type:String,required:true},autoRefresh:{type:Boolean,default:true},providedFeed:{type:Object,default:null},providedLoading:Boolean,moodView:{type:String,default:'summary'}})
const emit=defineEmits(['stock','archive-day','recheck','sector-view'])
const fuyaoPanel=ref(null)
const radar=computed(()=>props.page==='monitor'?radarReceipt(feeds.value['intraday-monitor']):null)
// A newly listed security can legitimately appear on both the high and low boards.
const rowKey=r=>props.page==='monitor'?[r.code,r.extreme,r.streak].join(':'):(r.code||r.name)
const apiLabels={'lhb-daily':'龙虎榜','capital-flow':'资金','auction-review':'竞价','mood-snapshot':'情绪','intraday-monitor':'监控'}
const intervals={'mood-snapshot':180,'capital-flow':300,'intraday-monitor':600}
const display=(v,format)=>formatField(v,format,props.mode==='review'?'—（归档缺项）':'—（盘中未采）')
const endpoints=computed(()=>sourcesFor(props.page))
const panelTitle=computed(()=>props.page==='auction'?'竞价榜单':titleFor(props.page))
const {moodFeed,calendarReady}=useWorkbenchContext()
const localFeeds=ref({}),localFailed=ref([]),localLoading=ref(false),tab=ref(null),search=ref(''),openCode=ref(null),sectorDetail=ref(null)
const feeds=computed(()=>{
  if(props.page==='mood')return moodFeed.snapshot.value ? {'mood-snapshot':moodFeed.snapshot.value} : {}
  if(props.providedFeed?.day===props.day)return {[endpoints.value[0]]:props.providedFeed}
  return localFeeds.value
})
const failed=computed(()=>props.page==='mood' ? Object.keys(moodFeed.errors.value) : localFailed.value)
const loading=computed(()=>props.page==='mood' ? moodFeed.loading.value : props.providedLoading || localLoading.value)
const hasPayload=computed(()=>Object.keys(feeds.value).length>0)
const hasData=computed(()=>Object.values(feeds.value).some(f=>f.status!=='missing'))
const needsPoll=f=>f && !f.not_backfillable && ['queued','running'].includes(f.backfill?.state)
const archivedApis=['lhb-daily','capital-flow','intraday-monitor']
const archiveIndex=ref(null),indexPending=ref(false),receivedAt=ref({})
let lastIndexRead=0
async function readIndex(){
  if(indexPending.value || Date.now()-lastIndexRead<30000)return
  indexPending.value=true
  try{
    const {data}=await axios.get('/assets/archive-index.json',{params:{v:Math.floor(Date.now()/30000)},timeout:3500})
    if(!data.panels)throw new Error('归档日期索引不可用')
    archiveIndex.value=data
  }catch{archiveIndex.value=null}
  finally{lastIndexRead=Date.now();indexPending.value=false}
}
function archiveHref(day){
  const params=new URLSearchParams(location.search)
  params.set('mode','review');params.set('page',props.page);params.set('day',day)
  return '?'+params
}
const liveMoodSummary=computed(()=>props.mode==='live' && props.page==='mood' && props.moodView==='summary')
const notices=computed(()=>liveMoodSummary.value ? [] : Object.entries(feeds.value).filter(([,f])=>f.status==='missing').map(([api,f])=>{
  const archived=archivedApis.includes(api)
  const dates=archived ? partitionDates(archiveIndex.value,api,props.day):[]
  const label=archived ? props.day+' 尚未落盘' : '今日尚未生成'
  const nonHistorical=f.not_backfillable && api==='intraday-monitor'
  const detail=nonHistorical
    ? '上游只返回最新榜单。次日 08:35 按交易日期核对迟到数据。'
    : [retryNote(f,receivedAt.value[api]),f.reason].filter(Boolean).join(' · ')
  return {api,label,detail,archived,dates}
}))
function archiveMessage(job){
  const retry=retryClock(job)
  return (job.last_error || '部分来源暂时无可核验数据')+(retry?' · 下次重试 '+retry:'')
}
const archiveJobs=computed(()=>Object.values(feeds.value)
  .filter(f=>f.status==='partial' && f.archive_job?.state==='retrying')
  .map(f=>'收盘归档 · '+archiveMessage(f.archive_job)))
const updatingDetails=computed(()=>Object.values(feeds.value).some(f=>f.status==='partial' && needsPoll(f)))
const flowSources={industry:'flow_csrc_industry',concept:'flow_sector_map',stocks:'flow_main_inflow_rank',
  consecutive:'flow_main_consecutive',stage:'flow_stock_stage_overview',netInflowRank:'flow_net_inflow_rank'}
function tableMissingReason(section){
  if(props.page!=='capital' || !section || section.rows.length)return ''
  const feed=feeds.value['capital-flow']
  const api=section.id==='stocks' && feed?.stock_ranking?.source_api || flowSources[section.id]
  const state=feed?.source_availability?.[api]
  if(!state || state.present)return ''
  if(!state.not_backfillable)return state.reason || ''
  return state.available_from ? '自 '+state.available_from+' 起记录，缺失日期无法回补。' : '上游仅提供实时截面，未留存的历史数据无法补采。'
}
const archiveNotes=computed(()=>props.page==='capital'?[]:[...new Set(Object.values(feeds.value)
  .filter(f=>f.status==='partial').flatMap(f=>Object.values(f.source_availability||{}))
  .filter(s=>!s.present&&s.not_backfillable&&s.reason).map(s=>s.reason))])
function archiveLabel(api){
  const feed=feeds.value[api]
  if(feed?.radar?.late)return '迟到归档 · 实际收件'
  if(feed?.snapshot_scope==='last_available')return '最后可核验截面 · 归档时间'
  if(api==='auction-review')return feed?.auction_captured_at?'09:25 集合竞价 · 现场采集':'09:25 集合竞价 · 归档时间'
  if(props.day===tradingDay() && feed?.source_window?.kind!=='eod' && api!=='lhb-daily')return '当日快照'
  return '收盘归档'
}
function panelGaps(api){
  const rows=feeds.value[api]?.gaps || []
  return failed.value.includes(api) ? [...rows,{source:apiLabels[api],reason:'本地快照读取失败',action:'点击重新读取，核对连接'}] : rows
}

const indicators=computed(()=>{
  if(props.page==='capital'){
    // A gap may refer to a missing closing cut while a verified intraday window remains usable.
    const measured=sections.value.filter(t=>['industry','concept','stocks'].includes(t.id)).map(t=>{
      const stock=t.id==='stocks'
      const n=stock ? t.rows.length : t.rows.filter(r=>r.net_inflow!=null || r.change_pct!=null).length
      return {label:stock?'当日个股记录':t.label+' · 近'+flowDays.value+'日',value:n || null,format:'num',tone:'teal'}
    })
    return measured.filter(m=>m.value!=null)
  }
  const values=metrics(props.page,feeds.value,props.page==='mood' ? moodFeed.fields.value.ladder : null)
  return props.page==='monitor'?values.filter(m=>m.value!=null):values
})
const leaders=computed(()=>{
  const boards=highlights(props.page,feeds.value)
  return ['capital','monitor'].includes(props.page)?boards.filter(b=>b.rows.length):boards
})
const flowDays=ref(3)
const sections=computed(()=>{
  const items=tables(props.page,feeds.value,flowDays.value)
  return props.page==='auction'?auctionSections(items):items
})
const splitViews=computed(()=>['auction','sector','mood','monitor'].includes(props.page))
const view=computed(()=>{
  if(props.page==='mood')return props.moodView
  if(props.page==='auction' && !sections.value.some(s=>s.id===tab.value))return 'summary'
  return tab.value || (['auction','sector'].includes(props.page) ? 'summary' : (sections.value.find(s=>s.rows.length)||sections.value[0])?.id)
})
const auctionStamp=computed(()=>auctionTime(feeds.value['auction-review'],view.value))
const showOverview=computed(()=>!splitViews.value || view.value==='summary')
const showTable=computed(()=>!splitViews.value || view.value!=='summary')
const previewSection=computed(()=>sections.value.find(s=>s.id===({auction:'change',sector:'auctions',mood:'up',monitor:'extremes'}[props.page])))
// 预览表里究竟是「个股」还是「板块」：以表的列结构（stock 列=个股，name/block 列=板块）判定，
// 绝不按 6 位码或名称推断，避免把板块代码当成股票代码弹出个股抽屉。
const previewIsStocks=computed(()=>!!previewSection.value?.columns?.some(c=>c.key==='stock'))
const previewTitle=computed(()=>({auction:'抢筹涨幅前五',sector:'竞价板块前五',mood:'涨停股池前五',monitor:'创新高 / 新低前五'}[props.page]))
const previewColumns=computed(()=>(previewSection.value?.columns||[]).slice(1,4))
const previewRows=computed(()=>(previewSection.value?.rows||[]).slice(0,5))
const table=computed(()=>sections.value.find(s=>s.id===view.value)||sections.value.find(s=>s.rows.length)||sections.value[0])
const flowGroup=ref(null)
const hasFlowLens=computed(()=>['sector','capital'].includes(props.page) && ['industry','concept'].includes(table.value?.id))
const flowTableAvailable=computed(()=>!hasFlowLens.value || !table.value.rows.length || table.value.hasWindowData)
const flowSourceLabel=computed(()=>{
  const api=table.value?.id==='industry'?'flow_csrc_industry':'flow_sector_map'
  const source=feeds.value['capital-flow']?.source_availability?.[api]
  if(source?.source_at)return '行情 '+sectorTimeText(source.source_at)
  if(Object.keys(source?.source_at_by_code || {}).length)return '行情时间按板块列示'
  return '行情时间未记录'
})
const auctionExtent=computed(()=>{
  if(props.page!=='sector' || !['auctions','lateBoards'].includes(table.value?.id))return 0
  return table.value.rows.reduce((max,row)=>Number.isFinite(row.auction_change)?Math.max(max,Math.abs(row.auction_change)):max,0)
})
const hasAuctionScale=computed(()=>auctionExtent.value>0)
// Keep the scale stable while filtering, sorting and paging the same board.
const auctionRankMax=computed(()=>{
  const board=table.value
  if(props.page!=='auction' || !board?.primary)return 0
  return board.rows.reduce((m,r)=>Number.isFinite(r[board.primary])?Math.max(m,Math.abs(r[board.primary])):m,0)
})
const sortKey=ref(''),descending=ref(false)
const sectorTableTitle=computed(()=>({auctions:'竞价板块',lateBoards:'开盘补录',industry:'行业资金',concept:'概念资金'}[table.value?.id]))
function openRowDetail(event,row){
  if(!['sector','auction'].includes(props.page) || event.target.closest('button, a') || window.getSelection()?.toString())return
  const trigger=event.currentTarget.querySelector('button.mp-sector-link,button.mp-stock')
  if(!trigger)return
  trigger.focus({preventScroll:true})
  trigger.click()
}
function changeSort(column){
  descending.value=sortKey.value===column.key ? !descending.value : initialDescending(column,table.value.rows)
  sortKey.value=column.key
}
const searchedRows=computed(()=>{
  const rows=table.value?.rows || [], q=search.value.toLocaleLowerCase()
  return q ? rows.filter(r=>[r.name,r.code,r.reason,r.sector].some(v=>String(v??'').toLocaleLowerCase().includes(q))) : rows
})
const pager=usePager(searchedRows,10,{
  filter:()=>{
    const group=hasFlowLens.value && flowGroup.value
    const days=flowDays.value
    return group ? row=>sectorFlowGroup(row,days)===group : null
  },
  sort:()=>{
    const column=table.value?.columns.find(c=>c.key===sortKey.value)
    return column ? compareColumn(column,descending.value) : null
  },
  resetOn:[()=>props.day,()=>table.value?.id,search],
})
const barTone=(b,r)=>r.format==='num' || b.title==='抢筹委托额前三'?'neutral':r.value>=0?'positive':'negative'
const valueTone=(b,r)=>barTone(b,r)==='neutral'?'':signed(r.value)

let req,timer,backfillTimer,lastRead=0,queuedAt=0
function clearTableControls(){flowGroup.value=null;search.value='';sortKey.value='';openCode.value=null;pager.reset()}
function selectFlowDays(days){
  if(days===flowDays.value)return
  flowGroup.value=null;search.value='';sectorDetail.value=null
  flowDays.value=days
  if(!sortKey.value){sortKey.value='net_inflow';descending.value=true}
  pager.reset()
}
function selectTab(id){
  tab.value=id
  flowDays.value=3
  clearTableControls()
  if(['sector','capital'].includes(props.page) && ['auctions','lateBoards','industry','concept'].includes(id)){
    sortKey.value=['auctions','lateBoards'].includes(id)?'auction_change':'net_inflow'
    descending.value=true
  }
}
function openSectorDetail(kind,row){
  const api={auction:'auction-review',flow:'capital-flow',mood:'mood-snapshot'}[kind]
  const feed=feeds.value[api]
  if(!feed || !row)return
  const at=kind==='auction' ? feed.auction_captured_at : (row.source_at || feed.source_window?.at || feed.updated_at)
  sectorDetail.value=sectorFacts(kind,row,feed.day,at,feed)
}
watch(()=>[props.page,props.day,props.mode,view.value],()=>{
  sectorDetail.value=null
  if(props.page==='sector')emit('sector-view',view.value)
},{immediate:true})
watch(()=>props.moodView,clearTableControls)
function checkBackfill() {
  clearTimeout(backfillTimer)
  if(props.providedFeed)return
  const pending=Object.keys(feeds.value).filter(api=>needsPoll(feeds.value[api]))
  if(!pending.length){queuedAt=0;return}
  if(!queuedAt)queuedAt=Date.now()
  const delay=Date.now()-queuedAt<3000?450:2000
  if(!document.hidden)backfillTimer=setTimeout(()=>reload(pending),delay)
}
async function reload(apis=endpoints.value){
  if(props.providedFeed){emit('recheck');return}
  if(props.page==='mood')return moodFeed.refresh()
  if(calendarReady?.value===false || !props.day || !apis.length)return
  // Abort a stale in-flight batch instead of silently dropping the new request.
  req?.abort()
  const controller=new AbortController(),day=props.day
  req=controller;localLoading.value=true
  try {
    await Promise.all(apis.map(async api=>{
      try {
        const {data}=await axios.get('/api/workbench/'+api,{params:{day},signal:controller.signal,timeout:6000})
        if(req!==controller || controller.signal.aborted)return
        if(data.day!==day)throw new Error('快照日期不匹配')
        receivedAt.value[api]=Date.now()
        localFeeds.value={...localFeeds.value,[api]:data}
        if(data.status==='missing' && archivedApis.includes(api))readIndex()
        localFailed.value=localFailed.value.filter(e=>e!==api)
      }catch{
        if(req===controller && !controller.signal.aborted && !localFailed.value.includes(api))localFailed.value=[...localFailed.value,api]
      }
    }))
  } finally {
    // Unconditional release so an aborted batch can never leave the skeleton stuck.
    if(req===controller){
      req=null;localLoading.value=false;lastRead=Date.now();checkBackfill()
    }
  }
}
function automatic(){
  if(props.page!=='mood' && !document.hidden && props.mode==='live' && props.autoRefresh && Date.now()-lastRead>=60000)reload()
}
function visibility(){checkBackfill();automatic()}
function schedule(){
  clearInterval(timer)
  if(props.mode==='live' && props.autoRefresh)timer=setInterval(automatic,60000)
}
watch(()=>[props.page,props.day,props.mode,calendarReady?.value],()=>{
  clearTimeout(backfillTimer);req?.abort();req=null;localFeeds.value={};localFailed.value=[];localLoading.value=false;lastRead=0;queuedAt=0;selectTab(null);if(props.page!=='mood' && !props.providedFeed)reload()
},{immediate:true})
watch(()=>moodFeed.snapshot.value,()=>{if(props.page==='mood')checkBackfill()})
watch([search,()=>pager.page,sortKey,descending],()=>{openCode.value=null})
watch(()=>[props.mode,props.autoRefresh],schedule)
onMounted(()=>{schedule();document.addEventListener('visibilitychange',visibility)})
onUnmounted(()=>{req?.abort();req=null;clearInterval(timer);clearTimeout(backfillTimer);document.removeEventListener('visibilitychange',visibility)})
</script>

<style scoped>
.mp-radar-origin {color:var(--text-2);font-size:13px;overflow-wrap:anywhere}
.mp-radar-origin summary {cursor:pointer;line-height:24px;padding:8px 12px;border-radius:10px;background:var(--surface-2)}
.mp-radar-origin strong {color:var(--info)}
.mp-radar-origin summary>* {display:inline-block;margin-right:12px}
.mp-radar-origin b {color:var(--warn)}
.mp-radar-origin div,.mp-radar-origin small {display:block;margin:8px 12px;font-size:12px}
</style>
