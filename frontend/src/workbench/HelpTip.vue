<template>
  <span ref="anchor" class="help-tip" @pointerenter="enter" @pointerleave="leave">
    <button type="button" :aria-label="label" :aria-expanded="visible"
            :aria-describedby="visible ? id : undefined" @click.stop="toggle"
            @focus="focus" @blur="close">?</button>
    <Teleport v-if="visible" :to="host">
      <span :id="id" ref="bubble" class="help-pop" role="tooltip" :style="position"><slot/></span>
    </Teleport>
  </span>
</template>
<script setup>
import {computed,nextTick,onUnmounted,ref,useId,watch} from 'vue'

defineProps({label:{type:String,default:'查看说明'}})
const id=useId()
const anchor=ref(null),bubble=ref(null),pinned=ref(false),preview=ref(false)
const visible=computed(()=>pinned.value || preview.value)
const host=computed(()=>anchor.value?.closest('.context-workbench') || document.body)
const position=ref({})
function enter(e){if(e.pointerType==='mouse')preview.value=true}
function leave(){preview.value=false}
function focus(e){if(e.target.matches(':focus-visible'))preview.value=true}
function close(){pinned.value=false;preview.value=false}
function toggle(){if(pinned.value)close();else pinned.value=true}
function place(){
  if(!anchor.value || !bubble.value)return
  const rect=anchor.value.getBoundingClientRect(),tip=bubble.value.getBoundingClientRect()
  const left=Math.max(8,Math.min(rect.left,window.innerWidth-tip.width-8))
  const top=rect.bottom+6+tip.height<=window.innerHeight-8 ? rect.bottom+6 : Math.max(8,rect.top-tip.height-6)
  position.value={left:left+'px',top:top+'px'}
}
function outside(e){if(!anchor.value?.contains(e.target) && !bubble.value?.contains(e.target))close()}
function key(e){if(e.key==='Escape')close()}
function unlisten(){
  document.removeEventListener('pointerdown',outside,true)
  document.removeEventListener('keydown',key)
  window.removeEventListener('resize',place)
  window.removeEventListener('scroll',place,true)
}
watch(visible,shown=>{
  if(!shown){unlisten();return}
  nextTick(place)
  document.addEventListener('pointerdown',outside,true)
  document.addEventListener('keydown',key)
  window.addEventListener('resize',place)
  window.addEventListener('scroll',place,true)
})
onUnmounted(unlisten)
</script>
<style scoped>
.help-tip{display:inline-flex;align-items:center;vertical-align:middle;margin-inline:2px}
.help-tip>button{display:inline-grid;place-content:center;width:36px;height:36px;padding:4px;border:0;background:transparent;color:var(--text-2);font-size:14px}
.help-tip>button::before{content:'';position:absolute;width:23px;height:23px;justify-self:center;align-self:center;border:1px solid var(--line);border-radius:50%;pointer-events:none}
.help-pop{position:fixed;z-index:10000;width:max-content;max-width:min(330px,calc(100vw - 16px));max-height:calc(100dvh - 24px);overflow:auto;padding:10px 12px;background:var(--surface-3,var(--surface));color:var(--text);border:1px solid var(--line);border-radius:8px;box-shadow:0 3px 16px rgba(15,23,42,.2);font:400 13px/1.55 system-ui,sans-serif;white-space:normal;text-align:left}
</style>
