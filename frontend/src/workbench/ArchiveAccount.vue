<template>
  <section class="account-space" aria-label="历史账户结算">
    <div class="wb-panel-title"><h3>{{marksOnly?'持仓核对报价':'账户结算'}}</h3><span>{{ day }} · 历史记录只读</span></div>
    <template v-if="row">
      <div v-if="!marksOnly" class="account-summary">
        <div v-if="!compact"><small>日末权益</small><b>{{ money(row.equity) }}</b></div>
        <div><small>可用现金</small><b>{{ money(row.cash) }}</b></div>
        <div><small>持仓市值</small><b>{{ money(row.market_value) }}</b></div>
        <div><small>持仓数</small><b>{{ row.positions ?? '—' }}</b></div>
      </div>
      <div v-if="marks.length && !compact" class="wb-panel">
        <div v-if="!marksOnly" class="wb-panel-title"><h3>持仓核对报价</h3></div>
        <div class="wb-table-scroll page-scroll"><table class="wb-table">
          <thead><tr><th>代码</th><th>价格</th><th>行情时间</th><th>核对时点</th></tr></thead>
          <tbody><tr v-for="mark in markPager.rows" :key="mark.code">
            <td><button class="wb-text-button" @click="$emit('stock',{code:mark.code,day})">{{ mark.code }}</button></td>
            <td>{{ money(mark.price) }}</td><td>{{ mark.quote_at || mark.bar_at || '—' }}</td><td>{{ mark.session }}</td>
          </tr></tbody>
        </table></div><PagerBar :pager="markPager"/>
      </div>
      <EmptyState v-if="marksOnly && !marks.length" compact :title="row.positions===0?'当日空仓':'当日持仓核对报价尚未记录'"/>
    </template>
    <EmptyState v-else compact :title="account ? '当日没有账户结算记录' : '账户记录待读取'"/>
    <SessionTrades v-if="account?.ready && !marksOnly" :orders="account.orders || []" :day="day" @stock="$emit('stock',$event)"/>
  </section>
</template>
<script setup>
import {computed} from 'vue'
import EmptyState from './EmptyState.vue'
import PagerBar from './PagerBar.vue'
import {usePager} from './pager.js'
import SessionTrades from './SessionTrades.vue'
import {archiveMarks} from './archiveAccount.js'
const props=defineProps({day:String,account:Object,compact:Boolean,marksOnly:Boolean})
defineEmits(['stock'])
const row=computed(()=>props.account?.days?.find(d=>d.day===props.day))
const marks=computed(()=>archiveMarks(row.value))
const markPager=usePager(marks,10,{resetOn:[()=>props.day]})
const money=value=>value==null?'—':Number(value).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2})
</script>
