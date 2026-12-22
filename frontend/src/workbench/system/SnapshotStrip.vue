<template>
  <div class="refresh-strip">
    <div class="strip-scroller">
      <div class="strip-frame">
        <div class="strip-cells" role="group" aria-label="按分钟查看账户实际检查；左右方向键查看相邻分钟" @mouseleave="hovered=null">
          <button v-for="(point,i) in minutes" :key="point.label" type="button"
            :class="['strip-cell',point.band,{picked:i===selected}]" :tabindex="active===i?0:-1"
            :title="description(point)" :aria-label="description(point)"
            @focus="active=i" @mouseenter="hovered=i" @click="active=i"
            @keydown.left.prevent="move(i-1,$event)" @keydown.right.prevent="move(i+1,$event)"
            @keydown.home.prevent="move(0,$event)" @keydown.end.prevent="move(minutes.length-1,$event)"></button>
        </div>
        <div class="trading-ruler" aria-hidden="true"><span>09:30</span><span>11:30 / 13:00</span><span>15:00</span></div>
      </div>
    </div>
    <div v-if="shown" class="strip-readout" aria-live="off">
      <time>{{localTime(shown.row?.asof).slice(11,19)||shown.label}}</time>
      <template v-if="shown.row">
        <span>{{shown.row.market?.sample??'未记录'}} 只当轮有效报价</span>
        <span :title="description(shown)">{{auditReason(shown.row.market)}}</span>
      </template>
      <span v-else>该分钟无检查记录</span>
    </div>
    <div class="strip-legend" aria-label="颜色图例">
      <span>账户检查留痕</span><span><i class="pass"></i>≥1,000</span><span><i class="warn"></i>1–999</span>
      <span><i class="block"></i>0 只</span><span><i class="unseen"></i>无记录</span>
    </div>
  </div>
</template>
<script setup>
import {computed,ref,watch} from 'vue'
import {localTime} from './inspectionModel.js'
const props=defineProps({minutes:{type:Array,required:true},day:{type:String,required:true}})
const active=ref(0), hovered=ref(null)
const selected=computed(()=>hovered.value??active.value)
const shown=computed(()=>props.minutes[selected.value])
watch(()=>[props.day,props.minutes.filter(p=>p.row).length],()=>{
 const last=props.minutes.findLastIndex(point=>point.row)
 active.value=last<0?0:last
 hovered.value=null
},{immediate:true})
function auditReason(market){
 if(market?.data_issue && market.sample!=null)return '暂停新增 · 当轮有效 '+market.sample+' 只，原始 '+(market.raw_n??'未记')+' 条'
 return market?.reason||'已留存检查'
}
function description(point){
 const r=point.row,m=r?.market
 if(!m)return point.label+' · 无检查记录'
 const raw=m.raw_n==null?'原始条数未归档':('原始 '+m.raw_n+' 条')
 return [localTime(r.asof)||point.label,'当轮有效 '+(m.sample??'未记录')+' 只',raw,auditReason(m),point.observations.length>1?'本分钟 '+point.observations.length+' 轮，显示末轮':''].filter(Boolean).join(' · ')
}
function move(index,event){
 active.value=Math.max(0,Math.min(index,props.minutes.length-1));hovered.value=null
 event.currentTarget.parentElement.children[active.value]?.focus()
}
</script>
