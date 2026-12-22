<template>
  <section class="wb-panel session-quality" aria-label="全市场行情核验">
    <div class="wb-panel-title"><h3>全市场行情核验</h3><span>{{day}}</span></div>
    <div class="quality-sessions">
      <div v-for="q in rows" :key="q.label" class="quality-session">
        <strong>{{q.label}}</strong><b>{{q.rate==null?'待检查':q.rate+'%'}}</b>
        <span>{{q.rounds ? '行情不足 '+q.insufficient+' / '+q.rounds+' 轮' : '暂无检查记录'}}</span>
        <small v-if="q.first">{{q.first.slice(11,16)}} — {{q.last.slice(11,16)}}</small>
      </div>
    </div>
  </section>
</template>
<script setup>
defineProps({day:String,rows:{type:Array,required:true}})
</script>
<style scoped>
.quality-sessions{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))}
.quality-session{display:grid;gap:5px;padding:0 12px;color:#344b5a}
.quality-session:first-child{padding-left:0;border-right:1px solid var(--line)}
.quality-session strong,.quality-session small{font-size:12px;color:#526779}
.quality-session b{line-height:1.25;font-size:20px}.quality-session span{font-size:13px}
</style>
