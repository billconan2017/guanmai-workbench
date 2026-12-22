<template>
  <section ref="root" class="sector-heat" :aria-label="title">
    <header>
      <h4>{{title}}</h4>
      <small v-if="layout.items.length">
        {{ caption }}<template v-if="layout.missing"> · {{layout.missing}} 项缺涨幅</template>
      </small>
      <slot/>
    </header>
    <div v-if="layout.items.length" class="heat-grid" :class="{weighted:layout.weighted}" :style="gridStyle">
      <div v-for="(band,i) in bands" :key="i" class="heat-band"
         :style="layout.weighted?{[layout.vertical?'gridTemplateRows':'gridTemplateColumns']:band.items.map(r=>r.turnover+'fr').join(' ')}:null">
        <button v-for="row in band.items" :key="row.code || row.name" type="button"
          aria-haspopup="dialog" :data-heat-key="row.code || row.name" :title="hint(row)"
          :style="tileStyle(row[field])" @click="emit('select',row)">
          <span>{{row.name}}</span><b>{{display(row[field],'pct')}}</b>
          <small v-if="layout.weighted">{{display(row.turnover,'money')}}</small>
        </button>
      </div>
    </div>
    <p v-else class="heat-empty">该截面暂无可核验涨幅</p>
  </section>
</template>
<script setup>
import {computed,onBeforeUnmount,onMounted,ref} from 'vue'
import {display} from './marketPanelModel.js'
import {heatLayout} from './sectorHeatmap.js'
const props=defineProps({title:String,ranking:String,rows:{type:Array,required:true},field:{type:String,required:true}})
const emit=defineEmits(['select'])
const root=ref(null),width=ref(0)
let resize
let raf=0
onMounted(()=>{
  width.value=root.value?.getBoundingClientRect().width||0
  resize=new ResizeObserver(([entry])=>{
    const w=entry.contentRect.width
    cancelAnimationFrame(raf)
    raf=requestAnimationFrame(()=>{if(Math.abs(width.value-w)>=1)width.value=w})
  })
  resize.observe(root.value)
})
onBeforeUnmount(()=>{cancelAnimationFrame(raf);resize?.disconnect()})
const layout=computed(()=>props.ranking
  ? {weighted:false,items:props.rows.slice(0,10),missing:0}
  : heatLayout(props.rows,props.field,width.value))
const bands=computed(()=>layout.value.bands || [layout.value])
const gridStyle=computed(()=>layout.value.weighted
  ? {[layout.value.vertical?'gridTemplateColumns':'gridTemplateRows']:bands.value.map(b=>b.sum+'fr').join(' ')}
  : {'--cols':Math.min(5,layout.value.items.length)})
const caption=computed(()=>{
  const map=layout.value
  if(props.ranking)return props.ranking+'前 '+map.items.length+' · 等面积'
  if(map.weighted)return '面积按成交额 · 前 '+map.items.length+(map.dropped?' · 尾部 '+map.dropped+' 项略去':'')
  const basis=map.narrow?'窄屏':map.skewed?'成交额分布偏斜':'成交额未齐'
  const scope=map.narrow?'成交额前 '+map.items.length:props.field==='median_change_pct'?'涨幅前 '+map.items.length:'本页 '+map.items.length+' 个'
  return basis+' · 等面积 · '+scope
})
function hint(row) {
  return [row.name,display(row[props.field],'pct'),layout.value.weighted?display(row.turnover,'money'):''].filter(Boolean).join(' · ')
}
function tileStyle(change) {
  return {'--tint':change>0?'var(--up)':change<0?'var(--down)':'var(--text-3)',
    '--heat':(8+Math.min(32,Math.round(12*Math.abs(change))))+'%'}
}
</script>
<style scoped>
.sector-heat {container-type:inline-size;min-width:0;padding:8px 12px 12px;background:var(--surface);border-top:1px solid var(--line-soft)}
.sector-heat header {display:flex;align-items:center;flex-wrap:wrap;gap:4px 12px;margin-bottom:8px}
.sector-heat h4 {font-size:14px;font-weight:650;color:var(--text)}
.sector-heat header small,.heat-empty {font-size:12px;color:var(--text-2)}
.heat-grid,.heat-band {display:grid;min-width:0;gap:4px}
.heat-grid.weighted {height:224px}
.heat-grid:not(.weighted) .heat-band {grid-template-columns:repeat(var(--cols),minmax(0,1fr))}
.heat-band button {
  display:flex;align-items:center;justify-content:center;flex-wrap:wrap;gap:2px 8px;
  align-content:center;padding:4px 6px;min-width:0;font:inherit;font-size:13px;line-height:1.3;
  border-radius:6px;border:1px solid color-mix(in srgb,var(--tint) 28%,var(--surface));
  background:color-mix(in srgb,var(--tint) var(--heat),var(--surface));color:var(--text);cursor:pointer;
}
.heat-band button:is(:hover,:focus-visible){border-color:var(--tint);box-shadow:inset 0 0 0 1px var(--tint)}
.heat-band span {max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.heat-band b {color:color-mix(in srgb,var(--tint) 72%,var(--text));font-weight:700;white-space:nowrap}
.heat-band small {color:var(--text);font-size:12px;opacity:.86}
.weighted .heat-band button {flex-direction:column;flex-wrap:nowrap;container-type:size}
@container (max-width:90px) or (max-height:56px) {.heat-band button small{display:none}}
@container (max-width:620px) {
  .heat-grid:not(.weighted) .heat-band {grid-template-columns:repeat(min(3,var(--cols)),minmax(0,1fr))}
  .heat-band button{font-size:12px;padding-inline:3px}
}
@container (max-width:380px) {
  .heat-grid:not(.weighted) .heat-band {grid-template-columns:repeat(min(2,var(--cols)),minmax(0,1fr))}
}
</style>
