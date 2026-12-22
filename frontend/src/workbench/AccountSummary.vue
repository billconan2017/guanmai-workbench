<template>
  <section class="overview-positions">
    <header class="summary-card equity-strip">
      <div><button class="wb-text-button" title="拆解毛盈亏、费用和逐笔成交" @click="$emit('open','execution','attribution')">累计净变化 · 归因 ↗</button><strong :class="tone(change)">{{change==null?'—':signed(change)+'%'}}</strong></div>
      <div class="summary-side"><AccountFreshness :day="period.day"/><button class="wb-text-button" @click="$emit('open','execution','holdings')">模拟账户 →</button></div>
    </header>
    <section class="summary-card" aria-label="持仓摘要">
      <div class="summary-title"><h3>{{readOnly?'当日持仓':data?.rules?.allocation==='single-cash-v1'?'当前持仓 · 单仓':'当前持仓'}}</h3><div class="summary-side"><AccountFreshness :day="period.day"/><small>{{holdingCount==null?'待核对':holdingCount+' 只'}}</small></div></div>
      <div v-for="p in positions.slice(0,5)" :key="p.code" class="summary-position">
        <button class="summary-symbol" @click="$emit('stock',{code:p.code,day})"><b>{{p.name||p.code}}</b><small v-if="p.name">{{p.code}}</small></button>
        <div><b :class="[tone(p.pnl),{'pnl-loss':p.pnl<0}]">{{readOnly?'¥'+fmt(p.price):signed(p.pnl)+' 元'}}</b>
          <small>{{readOnly?'核对':'报价'}} {{marketFeed?.stampQuote(p.quoteTime) || p.quoteTime?.replace('T',' ').slice(5,19)||'待更新'}}</small></div>
      </div>
      <EmptyState v-if="!positions.length" compact :title="holdingCount===0?'当日空仓':data?'当日持仓明细待核对':'正在读取持仓'"/>
      <button v-if="holdingCount>5" class="summary-link" @click="$emit('open','execution','holdings')">全部 {{holdingCount}} 只 → 模拟账户</button>
    </section>
    <SessionTrades :orders="data?.orders||[]" :day="period.day" compact :ready="Boolean(data?.ready)" @stock="$emit('stock',$event)" @open="$emit('open','execution','trades')"/>
  </section>
</template>
<script setup>
import {computed} from 'vue'
import AccountFreshness from './AccountFreshness.vue'
import SessionTrades from './SessionTrades.vue'
import EmptyState from './EmptyState.vue'
import {archiveMarks} from './archiveAccount.js'
import {accountPeriod} from './accountPeriod.js'
import {useWorkbenchContext} from './workbenchContext.js'
const props=defineProps({day:String})
defineEmits(['open','stock'])
const {account:data,readOnly,marketFeed}=useWorkbenchContext()
const period=computed(()=>accountPeriod(data.value,props.day,readOnly.value))
const current=computed(()=>data.value?.days?.find(d=>d.day===period.value.day))
const change=computed(()=>readOnly.value?current.value?.return_pct:data.value?.return_pct)
const holdingCount=computed(()=>readOnly.value?current.value?.positions:data.value?.positions?.length)
const positions=computed(()=>readOnly.value
  ?archiveMarks(current.value).map(p=>({...p,quoteTime:p.quote_at||p.bar_at}))
  :(data.value?.positions||[]).map(p=>({...p,pnl:p.mark!=null&&p.cost!=null&&p.shares!=null?p.mark*p.shares-p.cost:null,quoteTime:p.mark_at})))
const fmt=v=>v==null?'—':Number(v).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2})
const signed=v=>(v>0?'+':'')+fmt(v)
const tone=v=>v>0?'wb-up':v<0?'wb-down':''
</script>
