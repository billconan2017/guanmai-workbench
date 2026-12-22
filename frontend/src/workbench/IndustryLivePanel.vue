<template>
  <div class="industry-page">
    <section class="wb-panel industry-live-panel" aria-label="行业热力">
      <IndustryHeatmap @stock="emit('stock',$event)" :day="day" :live="true" :auto-refresh="autoRefresh" @detail="detail=$event"/>
    </section>
    <SectorDetailDialog :detail="detail" @close="detail=null" @stock="emit('stock',$event)"/>
  </div>
</template>
<script setup>
import { ref } from 'vue'
import IndustryHeatmap from './IndustryHeatmap.vue'
import SectorDetailDialog from './SectorDetailDialog.vue'
const props = defineProps({day:{type:String,required:true},autoRefresh:{type:Boolean,default:true}})
const emit = defineEmits(['stock'])
const detail = ref(null)
</script>
