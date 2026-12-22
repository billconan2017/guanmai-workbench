<template>
  <form class="stock-lookup" role="search" aria-label="查股票行情" @submit.prevent="choose(activeItem)" @focusout="onBlur">
    <input v-model="term" type="search" maxlength="32" autocomplete="off" placeholder="股票代码 / 名称"
      aria-label="股票代码或名称" role="combobox" aria-autocomplete="list" :aria-expanded="expanded"
      aria-controls="stock-lookup-results" :aria-activedescendant="expanded && activeItem ? 'quote-choice-'+index : undefined"
      @focus="focused=true" @keydown.down.prevent="move(1)" @keydown.up.prevent="move(-1)"
      @keydown.esc="focused=false"/>
    <button type="submit" :disabled="!activeItem">看行情</button>
    <div v-if="expanded" class="lookup-dropdown">
      <ul id="stock-lookup-results" role="listbox" aria-label="匹配股票">
        <li v-for="(s,i) in choices" :id="'quote-choice-'+i" :key="s.code" role="option"
          :aria-selected="i===index" @mousedown.prevent @click="choose(s)">
          <strong>{{s.name}}</strong><span>{{s.code}}</span>
        </li>
      </ul>
      <span v-if="!choices.length" role="status">{{message}}</span>
    </div>
  </form>
</template>
<script setup>
import {computed,ref,watch} from 'vue'
import axios from 'axios'
const props=defineProps({day:{type:String,required:true}})
const emit=defineEmits(['stock'])
const term=ref(''), found=ref([]), focused=ref(false), index=ref(0), message=ref('')
const choices=computed(()=>found.value.length ? found.value : /^\d{6}$/.test(term.value.trim())
  ? [{code:term.value.trim(),name:term.value.trim()}] : [])
const expanded=computed(()=>focused.value && Boolean(term.value.trim()))
const activeItem=computed(()=>choices.value[index.value])
function move(delta){
  focused.value=true
  if(choices.value.length)index.value=(index.value+delta+choices.value.length)%choices.value.length
}
function choose(item){
  if(!item)return
  focused.value=false
  term.value=''
  emit('stock',item)
}
function onBlur(event){if(!event.currentTarget.contains(event.relatedTarget))focused.value=false}
watch([term,()=>props.day],([input,day],_,onCleanup)=>{
  const q=input.trim()
  found.value=[];index.value=0
  if(!q)return
  focused.value=true;message.value='正在查股票…'
  const controller=new AbortController()
  const timer=setTimeout(async()=>{
    try{
      const {data}=await axios.get('/api/workbench/quote-search',{params:{q,day},signal:controller.signal,timeout:4000})
      if(!controller.signal.aborted){found.value=data.items;message.value='所选日期的名册里没有匹配股票'}
    }catch{if(!controller.signal.aborted)message.value='名册暂时无法读取，可输入六位代码查看'}
  },130)
  onCleanup(()=>{clearTimeout(timer);controller.abort()})
})
</script>
<style scoped>
.stock-lookup{position:relative;display:flex;align-items:center;gap:4px;flex:0 1 230px;color:var(--text)}
.stock-lookup input{width:100%;min-width:0;height:36px;border:1px solid var(--line);border-radius:7px;background:var(--surface);color:var(--text);padding:0 8px;font:inherit}
.stock-lookup button{min-height:36px;white-space:nowrap;background:var(--accent-soft);color:var(--accent);border:1px solid var(--line);border-radius:7px;cursor:pointer}
.stock-lookup button:disabled{color:var(--text-3);cursor:default}
.lookup-dropdown{position:absolute;z-index:65;inset:calc(100% + 4px) 0 auto;background:var(--surface);border:1px solid var(--line);border-radius:8px;box-shadow:var(--card-shadow);overflow:hidden}
.lookup-dropdown ul{margin:0;padding:0;list-style:none}.lookup-dropdown li,.lookup-dropdown>span{padding:8px 12px;min-height:36px;display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:13px}
.lookup-dropdown li{cursor:pointer}.lookup-dropdown li[aria-selected=true],.lookup-dropdown li:hover{background:var(--accent-soft)}.lookup-dropdown li span,.lookup-dropdown>span{color:var(--text-2)}
@media(max-width:700px){.stock-lookup{flex:1 1 180px;max-width:100%}}
</style>
