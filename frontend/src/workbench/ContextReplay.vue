<template><section class="wb-panel"><div class="wb-panel-title"><h3>综合策略 · 历史逐时回放</h3><button class="wb-button" @click="load">刷新结果</button></div><p v-if="error" class="wb-notice">{{error}}</p><p v-if="!data?.ready">尚无回放报告</p><template v-else>
 <div class="wb-tags"><span>{{data.start}} — {{data.end}}</span><span>{{data.days.length}}个交易日</span><span>竞价通过 {{data.trades.length}}笔</span><span>核验入场 {{data.counts.simulated||0}}笔</span><span>错过 {{data.counts.missed||0}}笔</span></div>
 <p class="wb-footnote">以历史时钟推进，仅使用当时已采集的快照和已完成K线。{{data.policy.close_clock}}盘后试算，{{data.policy.auction_clock}}竞价筛选；早盘每分钟复核。新规则历史重放，不是当时已经执行的推荐。</p>
 <PagedList :items="data.days" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>买入观察日</th><th>前晚环境</th><th>观察 / 竞价</th><th>证据情况</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.day"><td>{{r.day}}</td><td>{{r.regime}}</td><td>{{r.observations}} / {{r.auction_candidates}}</td><td>{{r.gaps.length?r.gaps.join('；'):r.auction_available?'盘后与竞价已覆盖':'竞价窗口缺数据'}}</td></tr></tbody></table></div></PagedList>
 <PagedList :items="data.trades" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>日期 / 标的</th><th>结果</th><th>实际障碍</th></tr></thead><tbody><tr v-for="t in pageRows" :key="t.day+t.code"><td>{{t.day}} · {{t.name}} {{t.code}}</td><td>{{labels[t.state]||t.state}}</td><td>{{t.diagnostics.at(-1)?.reason||t.events.at(-1)?.value.reason||'—'}}</td></tr></tbody></table></div></PagedList>
 <div class="wb-tags"><span v-for="s in data.summary" :key="s.hold">T+{{s.hold}}：{{s.count}}笔可评估 · 盈利占比 {{pctPoint(s.win_rate)}} · 平均净变化 {{s.mean_net_pct==null?'—':s.mean_net_pct+'%'}}</span></div>
 <details><summary>回放范围与口径</summary><p>{{data.note}}</p><p>原始全市场快照存档始于 {{data.coverage.snapshot_start}}。更早的日线不能替代当时全市场情绪、竞价和分钟证据。缺失不算亏损，也不算胜率样本。</p></details>
 </template></section></template>
<script setup>
import {pctPoint} from './displayText.js'
import PagedList from './PagedList.vue'
import {ref,onMounted} from 'vue'
import axios from 'axios'
const data=ref(null),error=ref(''),labels={missed:'错过确认',rejected:'规则淘汰',not_entered:'未入场',simulated:'模拟入场',confirmed:'承接确认',unknown:'无法核验'}
async function load(){try{data.value=(await axios.get('/api/workbench/context-timeline-replay')).data;error.value=''}catch{error.value='回放报告读取失败'}}
onMounted(load)
</script>
