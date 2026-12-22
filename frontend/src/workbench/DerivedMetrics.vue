<template><div v-if="metrics"><div class="wb-formula-grid"><div v-for="m in metrics.values" :key="m.label" :title="m.formula"><small>{{m.label}} · 计算</small><b :class="m.signed && m.value!=null ? m.value>=0?'wb-price-up':'wb-price-down':''">{{m.value==null?'—':m.value.toFixed(2)+'%'}}</b></div></div><details class="wb-formula-note"><summary>计算区间 {{metrics.start.slice(11,16)}}—{{metrics.end.slice(11,16)}} · {{metrics.count}}根已采集K线</summary><p>使用已采集的完整区间，缩放图表不会改变计算范围；缺根不补值，不代表逐笔成交或当时可买入。</p><p v-for="m in metrics.values" :key="m.label">{{m.label}} = {{m.formula}}</p></details></div></template>
<script setup>
import {computed} from 'vue'
import {intervalMetrics} from './derived'
const props=defineProps({chart:Object})
const metrics=computed(()=>intervalMetrics(props.chart?.items,props.chart?.previous_close))
</script>
