<template>
  <section class="monitor-card trade-card" aria-labelledby="timeline-heading">
    <div class="monitor-title"><h2 id="timeline-heading">成交时间轴</h2>
      <small v-if="known" title="选定交易日全部模拟订单；补仓计入买单，减仓计入卖单。">买入 <b>{{buys}}</b> · 卖出 <b>{{orders.length-buys}}</b> 笔</small><small v-else>成交记录待核验</small>
    </div>
    <div class="timeline-scroll"><div class="timeline-frame">
      <div v-for="side in ['buy','sell']" :key="side" class="trade-track" :class="side">
        <span class="track-name">{{side==='buy'?'买入':'卖出'}}</span>
        <div class="trade-track-plot" :style="{height: Math.max(32,layout[side].lanes*32)+'px'}">
          <span class="track-line" aria-hidden="true"></span>
          <button v-for="p in layout[side].points" :key="p.order.at+p.order.code" type="button" class="trade-mark"
            :style="{left:p.x+'%',top:(p.lane*32)+'px',transform:'translateX(-'+p.x+'%)'}"
            :aria-label="p.order.name+' '+clock(p.order.at)+' '+actions[p.order.action??p.order.side]+' '+money(p.order.price)+'元'"
            :title="clock(p.order.at)+' · '+p.order.name+' · '+p.order.shares+' 股'"
            @click="openOrder(p.order,$event)"><i></i>{{p.order.name||p.order.code}} <strong>{{money(p.order.price)}}</strong></button>
        </div>
      </div>
      <div class="timeline-ruler trading-ruler"><span>09:30</span><span>10:30</span><span>11:30 / 13:00</span><span>14:00</span><span>15:00</span></div>
    </div></div>
    <PagedList v-if="offHours.length" :items="offHours" :reset-key="day" v-slot="{rows}"><div class="off-session"><span>时段外记录</span><button v-for="o in rows" :key="o.at+o.code" class="action-secondary" @click="openOrder(o,$event)">{{clock(o.at)}} · {{o.name||o.code}} {{money(o.price)}}</button></div></PagedList>
    <EmptyState v-if="!orders.length" compact :title="emptyMessage || '当日尚无成交记录'"/>
    <dialog ref="dialog" class="monitor-dialog" aria-labelledby="fill-heading" @close="closed" @click="backdrop">
      <div v-if="chosen" class="monitor-dialog-body">
        <div class="dialog-top"><span>模拟成交凭证</span><button class="action-secondary" title="关闭成交明细" @click="dialog.close()">关闭 ×</button></div>
        <h2 id="fill-heading">{{chosen.name||chosen.code}} <small>{{chosen.code}}</small></h2>
        <div class="order-price"><span>{{actions[chosen.action]||actions[chosen.side]}}</span> <b>{{money(chosen.price)}}</b> 元</div>
        <p class="dialog-date">{{day}} · {{clock(chosen.at)}}</p>
        <dl class="order-evidence">
          <div><dt>报价源时间</dt><dd>{{localTime(chosen.quote_at || chosen.evidence?.quote?.t) || '未归档'}}</dd></div>
          <div><dt>成交数量 / 费用</dt><dd>{{chosen.shares??'—'}} 股 / {{money(chosen.fees)}} 元</dd></div>
          <div><dt>成交原因</dt><dd>{{chosen.reason || '未归档'}}</dd></div>
          <div><dt>确认 K 线</dt><dd>{{localTime(chosen.evidence?.gate?.bar?.t)||'未归档'}} <template v-if="chosen.evidence?.gate?.setup_name">· {{chosen.evidence.gate.setup_name}}</template></dd></div>
          <div><dt>板块及封板</dt><dd>{{sectorEvidence}}</dd></div>
          <div><dt>市场有效样本</dt><dd>{{marketEvidence}}</dd></div>
          <div><dt>成交后剩余持仓</dt><dd>{{chosen.remainingShares==null?'未归档':chosen.remainingShares+' 股'}}</dd></div>
          <div><dt>{{chosen.versionBasis==='建仓记录'?'建仓规则版本':'成交规则版本'}}</dt><dd>{{chosen.ruleVersion||'未归档'}}<small v-if="chosen.versionBasis==='建仓记录'"> · 建仓记录，本笔{{chosen.side==='sell'?'卖出':'成交'}}版本未归档</small></dd></div>
          <div v-if="chosen.evidence?.management?.version"><dt>仓位管理版本</dt><dd>{{chosen.evidence.management.version}}</dd></div>
        </dl>
        <button class="action-secondary chart-link" @click="jump">在行情图定位此笔成交 →</button>
      </div>
    </dialog>
  </section>
</template>
<script setup>
import EmptyState from '../EmptyState.vue'
import PagedList from '../PagedList.vue'
import {computed,nextTick,ref,watch} from 'vue'
import {localTime} from './inspectionModel.js'
const props=defineProps({orders:{type:Array,required:true},day:{type:String,required:true},emptyMessage:String,known:Boolean})
const emit=defineEmits(['stock'])
const chosen=ref(null),dialog=ref(null)
let trigger
const actions={open:'建仓',add:'补仓',reduce:'减仓',close:'清仓',buy:'买入',sell:'卖出'}
const offHours=computed(()=>props.orders.filter(o=>o.x==null))
const buys=computed(()=>props.orders.filter(o=>o.side==='buy').length)
const money=v=>v==null?'—':Number(v).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2})
const clock=s=>localTime(s).slice(11,19)||'未归档'
const layout=computed(()=>{
 const tracks={}
 for(const side of ['buy','sell']){
   const ends=[],points=[]
   for(const order of props.orders.filter(o=>o.side===side&&o.x!=null).sort((a,b)=>a.at.localeCompare(b.at))){
     const x=Math.max(0,Math.min(100,Number(order.x)||0))
     let lane=ends.findIndex(end=>x-end>=21)
     if(lane<0)lane=ends.length
     ends[lane]=x;points.push({x,lane,order})
   }
   tracks[side]={lanes:ends.length,points}
 }
 return tracks
})
const sectorEvidence=computed(()=>{const s=chosen.value?.evidence?.sector
 if(s?.seal_rate==null)return '未归档'
 return '行业涨停 '+(s.sector_count??'—')+' 只 · 全市场封板率 '+s.seal_rate+'%'
})
const marketEvidence=computed(()=>{const m=chosen.value?.evidence?.market
 return m?.sample==null?'未归档':m.sample.toLocaleString('zh-CN')+' 只'+(m.breadth_pct==null?'':' · 上涨 '+m.breadth_pct+'%')
})
async function openOrder(order,e){trigger=e.currentTarget;chosen.value=order;await nextTick();if(!dialog.value.open)dialog.value.showModal()}
function closed(){chosen.value=null;trigger?.focus({preventScroll:true});trigger=null}
function backdrop(e){if(e.target!==dialog.value)return;const r=dialog.value.getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)dialog.value.close()}
function jump(){const o=chosen.value;dialog.value.close();emit('stock',{code:o.code,day:props.day,order:o})}
watch(()=>props.day,()=>{if(dialog.value?.open)dialog.value.close()})
</script>
