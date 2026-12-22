<template>
  <nav v-if="choices.length" class="decision-filters" aria-label="按决策结果筛选">
    <button type="button" :aria-pressed="!modelValue" @click="emit('update:modelValue','')">全部 <b>{{rows.length}}</b></button>
    <button v-for="item in choices" :key="item.key" type="button" :data-outcome="item.key"
      :aria-pressed="modelValue===item.key" @click="emit('update:modelValue',modelValue===item.key?'':item.key)">
      {{item.label}} <b>{{item.count}}</b>
    </button>
  </nav>
</template>
<script setup>
import {computed} from 'vue'
import {outcomeLabels} from './executionStatus.js'
const props=defineProps({rows:{type:Array,required:true},modelValue:String})
const emit=defineEmits(['update:modelValue'])
const choices=computed(()=>{
  const counts=new Map()
  for(const row of props.rows){
    const key=row.decision_outcome?.kind
    if(key)counts.set(key,(counts.get(key)||0)+1)
  }
  return Object.entries(outcomeLabels)
    .filter(([key])=>counts.has(key)||props.modelValue===key)
    .map(([key,label])=>({key,label,count:counts.get(key)||0}))
})
</script>
<style scoped>
.decision-filters{display:flex;flex-wrap:wrap;gap:6px;margin:4px 0 10px;grid-column:1/-1}
.decision-filters button{display:inline-flex;align-items:center;gap:7px;background:var(--surface-2);color:var(--text-2);padding:5px 10px;min-height:36px;border-radius:7px;border:1px solid var(--line);font-size:13px;cursor:pointer}
.decision-filters b{color:var(--text);font-variant-numeric:tabular-nums}
.decision-filters [data-outcome="data_gap"] b{color:var(--warn)}
.decision-filters [data-outcome="bought"] b{color:var(--teal)}
.decision-filters button:is(:hover,[aria-pressed="true"]){border-color:var(--accent);background:var(--accent-soft);color:var(--accent)}
</style>
