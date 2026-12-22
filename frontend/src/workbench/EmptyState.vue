<template>
  <div class="wb-empty-state" :class="{compact}" role="status">
    <div class="empty-state-lines" aria-hidden="true"><i/><i/><i/></div>
    <div class="empty-state-copy">
      <strong>{{ title }}</strong><p v-if="detail">{{ detail }}</p>
      <div v-if="$slots.default" class="empty-state-actions"><slot/></div>
    </div>
  </div>
</template>

<script setup>
defineProps({title:{type:String,required:true},detail:String,compact:Boolean})
</script>

<style scoped>
.wb-empty-state {display:flex;align-items:center;gap:16px;min-width:0;padding:16px;border:1px solid var(--line);border-radius:var(--corner,10px);background:var(--surface);box-shadow:var(--card-shadow);color:var(--text-2);text-align:left}
.empty-state-lines {display:grid;gap:8px;flex:0 1 80px;min-width:24px}
.empty-state-lines i {height:6px;border-radius:10px;background:var(--line)}
.empty-state-lines i:nth-child(2) {width:70%}
.empty-state-lines i:nth-child(3) {width:85%}
.empty-state-copy {min-width:0;overflow-wrap:anywhere}
.empty-state-copy>strong {color:var(--text);font-size:14px;font-weight:600}
.empty-state-copy>p {margin:4px 0 0;font-size:13px}
.empty-state-actions {display:flex;align-items:center;flex-wrap:wrap;gap:8px 12px;margin-top:12px}
.compact {padding:8px 12px;gap:8px;background:var(--surface-2);box-shadow:none}
.compact .empty-state-lines {display:none}
</style>
