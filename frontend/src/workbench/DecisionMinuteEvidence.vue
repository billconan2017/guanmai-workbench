<template>
  <details v-if="evidence" class="decision-minute-evidence">
    <summary>{{ evidence.summary }}</summary>
    <ul><li v-for="row in evidence.items" :key="row.time">
      <b>{{ row.time }} {{ row.label }}</b>
      <span v-if="row.received">收到 {{ row.received }}</span>
      <span v-if="row.gaps.length">快照缺 {{ row.gaps.join('、') }}</span>
      <span v-if="row.volumeSource">同桶原生量可核对</span>
      <small v-if="row.source">{{ row.source }}</small>
    </li></ul>
  </details>
  <TickPulseEvidence :decision="decision"/>
</template>
<script setup>
import {computed} from 'vue'
import {decisionMinuteEvidence} from './minuteEvidence.js'
import TickPulseEvidence from './TickPulseEvidence.vue'
const props=defineProps({decision:{type:Object,required:true}})
const evidence=computed(()=>decisionMinuteEvidence(props.decision))
</script>
<style scoped>
.decision-minute-evidence summary{color:var(--info);cursor:pointer;font-size:12px;line-height:1.6}
.decision-minute-evidence ul{padding:4px 0;list-style:none;margin:0}
.decision-minute-evidence li{display:flex;gap:3px 8px;flex-wrap:wrap;align-items:baseline;white-space:normal}
.decision-minute-evidence small{color:var(--text-2);overflow-wrap:anywhere}
</style>
