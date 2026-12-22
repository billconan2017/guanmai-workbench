<template>
 <div ref="root" class="chart-quote">
  <template v-if="enabled && (shown || result?.active || warning)">
   <b v-if="shown">{{shown.price.toFixed(2)}} 元</b>
   <span v-if="Number.isFinite(shown?.pct)" :class="shown.pct>0?'wb-up':shown.pct<0?'wb-down':''">{{shown.pct>0?'+':''}}{{shown.pct.toFixed(2)}}%</span>
   <time v-if="shown?.quote_at">报价 {{quoteTime(shown)}}</time>
   <span v-if="shown">{{phase}}</span>
   <time v-if="warning">市场截面 {{warning.card}}</time>
  </template>
 </div>
</template>
<script setup>
import {useWorkbenchContext} from './workbenchContext.js'
import {computed,onBeforeUnmount,onMounted,ref,watch} from 'vue'
import axios from 'axios'
import {quoteTime} from './liveChart.js'
const props=defineProps({code:String,day:String,enabled:Boolean})
const {marketFeed}=useWorkbenchContext()
const warning=computed(()=>marketFeed?.warning.value)
const emit=defineEmits(['update'])
const root=ref(),result=ref(null),visible=ref(false)
const shown=computed(()=>{
 const q=result.value
 if(q?.day!==props.day || q?.code!==props.code)return null
 const last=q.price>0 && q.quote_at ? q : q.chart_snapshot
 return last?.price>0 && last?.day===props.day && last?.code===props.code ? last : null
})
const phase=computed(()=>{
 if(result.value?.session==='break')return '午间休市'
 if(result.value?.session==='closed')return '休市'
 return shown.value?.state==='fresh'?'交易中':'最近报价'
})
let timer,observer,version=0,controller=null
const today=()=>new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai'}).format(new Date())
function restart(){
 clearTimeout(timer); controller?.abort()
 const id=++version
 if(!visible.value || document.hidden || !props.enabled || !/^\d{6}$/.test(props.code||'') || props.day!==today())return
 async function poll(){
  if(id!==version || props.day!==today())return
  const drawer=document.querySelector('.wb-drawer')
  if(drawer && !drawer.contains(root.value)){timer=setTimeout(poll,10000);return}
  const started=Date.now()
  let delay=10000
  controller=new AbortController()
  try{
   const {data}=await axios.get('/api/workbench/live-quote/'+props.code,{params:{day:props.day},timeout:9000,signal:controller.signal})
   if(id!==version || data.day!==props.day || data.code!==props.code)return
   result.value=data
   emit('update',data)
   delay=Math.max(data.state==='warming'?2:10,Number(data.poll_after_seconds)||(data.active?10:60))*1000
  }catch{
   if(id!==version)return
   result.value={...result.value,active:result.value?.active??true,state:'unavailable'}
   emit('update',result.value)
  }finally{
   if(id===version)timer=setTimeout(poll,Math.max(250,delay-(Date.now()-started)))
  }
 }
 poll()
}
watch(()=>[props.code,props.day,props.enabled],()=>{result.value=null;emit('update',null);restart()})
watch(visible,restart)
onMounted(()=>{
 observer=new IntersectionObserver(entries=>{visible.value=entries[0].isIntersecting},{rootMargin:'100px'})
 observer.observe(root.value.parentElement)
 document.addEventListener('visibilitychange',restart)
})
onBeforeUnmount(()=>{++version;clearTimeout(timer);controller?.abort();observer?.disconnect();document.removeEventListener('visibilitychange',restart)})
</script>
<style scoped>
.chart-quote{min-height:1px;display:flex;align-items:center;gap:10px;flex-wrap:wrap;color:var(--text-2);font-size:12px;font-variant-numeric:tabular-nums}
.chart-quote:not(:empty){margin:3px 0}.chart-quote b{color:var(--text);font-size:16px}
</style>
