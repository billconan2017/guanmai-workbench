<template><section v-if="value" class="wb-panel context-strategy">
 <div class="wb-panel-title"><h3>市场 × 板块 × 涨停梯队 × 龙虎榜</h3><span>综合对照 v1 <HelpTip>{{value.note}}；独立研究，不计入账户。</HelpTip></span></div>
 <div class="context-strip"><b>{{value.regime}}</b><span>上涨面 {{value.mood.breadth??'—'}}%</span><span>封板占比 {{value.mood.seal_rate??'—'}}%</span><span>观察 {{value.rows.length}} / {{value.capacity}}</span><span>{{value.day}} 对比 {{value.previous_day||'日历缺失'}}</span></div>
 <p v-if="value.gaps.length" class="wb-notice">等待证据：{{value.gaps.join('；')}}</p>
 <div class="wb-tags"><span v-for="s in value.sectors" :key="s.name">{{s.name}} {{s.count??'—'}}只涨停 / 较前日 {{s.delta==null?'待核验':s.delta>0?'+'+s.delta:s.delta}}</span></div>
 <PagedList v-if="value.rows.length" :items="value.rows" :reset-key="value?.day" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>候选</th><th>板块 / 梯队</th><th>综合分</th><th>依据</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.code"><td><button class="wb-text-button" @click="$emit('stock',r.code)">{{r.name}} {{r.code}} ↗</button></td><td><span :class="sectorTone(r.industry_code || r.industry)">{{r.industry}}</span> · {{r.board_count}}板</td><td>{{r.context_score}}</td><td class="wb-row-ellipsis" :title="Object.entries(r.context_parts || {}).map(([k,v])=>k+' '+v).join('　')"><span v-for="(v,k) in r.context_parts" :key="k">{{k}} {{v}}　</span></td></tr></tbody></table></div></PagedList>

 <details><summary>筛选原因与研究纪律</summary><p>{{value.note}}</p><p>学习旧原文：先看环境再选股；跟随共振方向；放量不等于买点；退出后可择强再入。数值阈值为待检验的工程假设，并非博主原始公式。原文核对：2026-07-15、07-16、07-18保存稿。</p><PagedList :items="value.decisions" :reset-key="value?.day" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><tbody><tr v-for="r in pageRows" :key="r.code"><td>{{r.name}}</td><td>{{r.selected?'观察':'排除'}}</td><td>{{r.reason}}</td></tr></tbody></table></div></PagedList></details>
 </section></template>
<script setup>
import {sectorTone} from './semanticColors.js'
import PagedList from './PagedList.vue'
import HelpTip from './HelpTip.vue'
defineProps({value:Object});defineEmits(['stock'])
</script>
<style scoped>.context-strip{display:flex;flex-wrap:wrap;gap:8px 18px;align-items:center;font-size:12px;margin-bottom:10px}.context-strip b{font-size:17px;color:#365d7c}.context-strategy .wb-tags{margin:8px 0}.context-strategy details{font-size:12px}.context-strategy td{font-size:12px;padding:7px}.context-strategy summary{cursor:pointer}</style>
