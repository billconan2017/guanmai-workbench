<template>
  <div v-if="scroll" class="page-scroll paged-records"><slot :rows="pager.rows" :offset="pager.offset" :pager="pager"/></div>
  <slot v-else :rows="pager.rows" :offset="pager.offset" :pager="pager"/>
  <PagerBar :pager="pager"/>
</template>
<script setup>
import PagerBar from './PagerBar.vue'
import {usePager} from './pager.js'
const props = defineProps({
  items: {type:Array, default:()=>[]}, size: {type:Number, default:10},
  scroll:Boolean,
  resetKey: {type:[String, Number, Boolean], default:''},
})
const pager = usePager(() => props.items, props.size, {resetOn:[() => props.resetKey]})
</script>
