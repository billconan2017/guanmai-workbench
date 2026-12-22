<template>
  <MarketFreshness label="账户核对时间" :at="round?.asof" :day="day" :interval="60"
    :archive="readOnly || round?.status==='盘后记录'" archive-label="账户快照"
    :loading="accountLoading" :gaps="gaps"
    @refresh="refresh"/>
</template>
<script setup>
import {computed} from 'vue'
import MarketFreshness from './MarketFreshness.vue'
import {useWorkbenchContext} from './workbenchContext.js'
const props=defineProps({day:{type:String,required:true}})
const {account,readOnly,accountLoading,accountReadError,refreshAccount}=useWorkbenchContext()
const round=computed(()=>account?.value?.days?.find(row=>row.day===props.day))
const gaps=computed(()=>[round.value?.error,accountReadError?.value].filter(Boolean).map(reason=>({source:'账户核对',reason})))
const emit=defineEmits(['refresh'])
function refresh(){refreshAccount?.();emit('refresh')}
</script>
