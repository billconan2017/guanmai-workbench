<template>
  <div v-if="order.side==='buy'" class="trade-evidence">
    <span v-if="ev.selection==='intraday-strength-v1'">盘中新发现</span>
    <strong>{{gate?.setup_name || order.reason || '买入依据未留存'}} <HelpTip v-if="description" label="查看形态定义">{{description}}</HelpTip></strong>
    <span v-if="gate?.bar?.t">确认K线 {{gate.bar.t.slice(11,16)}} · 收 {{gate.bar.c}} 元</span>
    <span v-if="premium!=null">成交较确认收盘 {{premium>=0?'+':''}}{{premium.toFixed(2)}}%</span>
    <span v-if="ev.sector?.sector_count!=null">同行业涨停 {{ev.sector.sector_count}} 家</span>
    <span v-if="ev.sector?.seal_rate!=null">全市场封板率 {{ev.sector.seal_rate}}%</span>
    <span v-if="ev.market?.breadth_pct!=null">市场上涨占比 {{ev.market.breadth_pct}}%</span>
    <span v-if="!ev.sector">板块快照未留存</span>
  </div>
</template>
<script setup>
import HelpTip from './HelpTip.vue'
import {computed} from 'vue'
const props=defineProps({order:{type:Object,required:true}})
const ev=computed(()=>props.order.evidence||{})
const gate=computed(()=>ev.value.gate)
const premium=computed(()=>gate.value?.reference>0 && props.order.price>0 ? (props.order.price/gate.value.reference-1)*100 : null)
const descriptions={breakout:'收破前三根高点，成交量≥前三根均量的1.3倍',reclaim:'回踩后收复前根高点，收盘达到三根均价，量不低于前三根均量',opening:'竞价通过，首根阳线，确认收盘不低于首根收盘'}
const description=computed(()=>ev.value.rule_version==='cash-morning-v2' ? descriptions[gate.value?.setup] : '')
</script>
<style scoped>
.trade-evidence{display:flex;align-items:baseline;flex-wrap:wrap;gap:4px 14px;font-size:13px;line-height:1.6;color:#475d6e}.trade-evidence strong{color:#25495b}
</style>
