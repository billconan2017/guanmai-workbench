<template>
 <button type="button" class="wb-button small watch-export" :disabled="!codes.length"
   :title="codes.length?'下载每行一个六位代码的 TXT，供核对或添加自选，不发送委托':'当前没有可导出的股票代码'"
   @click="save">导出自选{{ codes.length ? ' · '+codes.length : '' }}</button>
</template>
<script setup>
import {computed} from 'vue'
const props=defineProps({rows:{type:Array,default:()=>[]},day:{type:String,required:true}})
const codes=computed(()=>[...new Set(props.rows.map(r=>r.code).filter(k=>typeof k==='string' && /^\d{6}$/.test(k)))])
function save(){
 if(!codes.value.length)return
 const link=document.createElement('a')
 link.download='观脉自选-'+props.day+'.txt'
 link.href=URL.createObjectURL(new Blob([codes.value.join('\r\n')+'\r\n'],{type:'text/plain;charset=utf-8'}))
 link.click()
 setTimeout(()=>URL.revokeObjectURL(link.href),1000)
}
</script>
