<template>
  <OverviewTape :day="day" @open="open" @stock="emit('stock',$event)"/>
  <div class="wb-overview-grid overview-dashboard">
    <AccountSummary :day="day" @open="open" @stock="emit('stock',$event)"/>
    <ExecutionDesk compact :day="day" @open="open" @stock="emit('stock',{code:$event,day})"/>
    <MarketMood compact :day="day" @open="open"/>
  </div>
  <SessionHistory kind="market" :day="day"/>
</template>
<script setup>
import OverviewTape from './OverviewTape.vue'
import SessionHistory from './SessionHistory.vue'
import AccountSummary from './AccountSummary.vue'
import ExecutionDesk from './ExecutionDesk.vue'
import MarketMood from './MarketMood.vue'
import './overviewDashboard.css'
defineProps({day:{type:String,required:true}})
const emit=defineEmits(['open','stock'])
function open(page,section){emit('open',page,section)}
</script>
