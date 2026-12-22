<template><div ref="container" class="history-plot" role="img" :aria-label="kind==='account'?'交易日权益走势图，右侧列出最近五日数据':'交易日涨停、炸板与跌停数量，右侧列出最近五日数据'"/></template>
<script setup>
import {ref,onMounted,onBeforeUnmount,watch} from 'vue'
import * as echarts from 'echarts/core'
import {LineChart,BarChart} from 'echarts/charts'
import {GridComponent,TooltipComponent} from 'echarts/components'
import {CanvasRenderer} from 'echarts/renderers'
echarts.use([LineChart,BarChart,GridComponent,TooltipComponent,CanvasRenderer])
const props=defineProps({rows:Array,series:Array,kind:String})
const container=ref(null)
let chart,observer
function draw(){
  if(!chart)return
  const css=getComputedStyle(container.value)
  const color=name=>css.getPropertyValue('--'+name).trim()
  chart.setOption({
    animation:false,grid:{top:16,bottom:28,left:props.kind==='account'?64:42,right:16},
    tooltip:{trigger:'axis',confine:true,backgroundColor:color('surface'),borderColor:color('line'),textStyle:{color:color('text')}},
    xAxis:{type:'category',data:props.rows.map(r=>r.day.slice(5)),axisLabel:{color:color('text-3'),hideOverlap:true},axisLine:{lineStyle:{color:color('line')}},axisTick:{show:false}},
    yAxis:{type:'value',scale:props.kind==='account',axisLabel:{color:color('text-3')},splitLine:{lineStyle:{color:color('line-soft')||color('line')}}},
    series:props.series.map(s=>({name:s.name,type:props.kind==='account'?'line':'bar',data:props.rows.map(r=>r[s.key]??null),itemStyle:{color:color(s.color)},symbolSize:6,barMaxWidth:22,connectNulls:false}))
  },true)
}
onMounted(()=>{chart=echarts.init(container.value);draw();observer=new ResizeObserver(()=>chart?.resize());observer.observe(container.value)})
watch(()=>[props.rows,props.series,props.kind],draw,{flush:'post'})
onBeforeUnmount(()=>{observer?.disconnect();chart?.dispose();chart=null})
</script>
<style scoped>
.history-plot{height:260px;min-height:260px;min-width:0}
@media(min-height:1000px) and (min-width:951px){.history-plot{height:338px}}
</style>
