<template>
  <section :class="compact?'summary-card':'session-trades wb-panel'" aria-label="当日模拟成交">
    <div :class="compact?'summary-title':'wb-panel-title'"><h3>当日成交</h3><div class="summary-side"><AccountFreshness :day="day"/><small>{{day}} · {{ready?rows.length+' 笔':'待读取'}}</small></div></div>
    <div v-for="order in (compact?rows.slice(0,4):pager.rows)" :key="order.id || [order.at,order.code,order.side].join('/')" :class="compact?'summary-trade':'trade-row'">
      <b :class="order.side==='buy'?'wb-up':'wb-down'">{{tradeLabel(order)}}</b>
      <button class="summary-symbol" @click="$emit('stock',{code:order.code,day,order})"><b>{{order.name}}</b><small>{{order.code}}</small></button>
      <time>{{order.at.slice(11,compact?16:19)}}</time>
      <span v-if="!compact">{{Number(order.price).toFixed(2)}}元 × {{order.shares}}股</span>
      <template v-if="!compact"><TradeEvidence v-if="order.side==='buy'" class="trade-context" :order="order"/>
        <div v-else class="trade-context">{{order.reason}}<span v-if="order.pnl!=null" :class="{'wb-up':order.pnl>0,'wb-down':order.pnl<0,'pnl-loss':order.pnl<0}"> · 已实现 {{order.pnl>0?'+':''}}{{Number(order.pnl).toFixed(2)}} 元</span></div></template>
    </div>
    <EmptyState v-if="!rows.length" compact :title="ready?'当日暂无模拟成交':'正在读取成交记录'"/>
    <button v-if="compact && ready" class="summary-link" @click="$emit('open')">共 {{rows.length}} 笔 → 模拟账户</button>
    <PagerBar v-if="!compact" :pager="pager"/>
  </section>
</template>
<script setup>
import {computed} from 'vue'
import {tradeLabel} from './tradeMarkers.js'
import AccountFreshness from './AccountFreshness.vue'
import TradeEvidence from './TradeEvidence.vue'
import PagerBar from './PagerBar.vue'
import EmptyState from './EmptyState.vue'
import {usePager} from './pager.js'
const props=defineProps({orders:{type:Array,default:()=>[]},day:{type:String,required:true},compact:Boolean,ready:{type:Boolean,default:true}})
defineEmits(['stock','open'])
const rows=computed(()=>props.orders.filter(order=>order.at?.slice(0,10)===props.day).sort((a,b)=>b.at.localeCompare(a.at)))
const pager=usePager(rows,10,{resetOn:[()=>props.day]})
</script>
<style scoped>
.session-trades .wb-panel-title{margin-bottom:8px}
.trade-row{display:grid;grid-template-columns:3rem minmax(8rem,auto) 5rem 1fr;align-items:center;min-height:44px;gap:8px;padding:8px 0;border-top:1px solid var(--line);font-size:14px;font-variant-numeric:tabular-nums}
.trade-context{grid-column:1/-1}.trade-row button{justify-self:start;border:0;background:transparent;color:var(--accent);cursor:pointer;text-align:left}.trade-row button small{margin-left:8px}.trade-row time,.trade-row small{color:var(--text-2)}
@media(max-width:640px){.trade-row{grid-template-columns:2.5rem minmax(0,1fr) auto}.trade-row>span{grid-column:2/-1}}
</style>
