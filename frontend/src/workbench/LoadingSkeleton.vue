<template>
  <div class="loading-skeleton" :class="{ settled }" role="status">
    <div class="skeleton-lines" aria-hidden="true"><i/><i/><i/></div>
    <div><strong>{{ label }}</strong><span v-if="detail">{{ detail }}</span><slot/></div>
  </div>
</template>
<script setup>
defineProps({label:{type:String,default:'正在读取所选日期的数据…'},detail:String,settled:Boolean})
</script>
<style scoped>
.loading-skeleton{display:flex;align-items:center;gap:16px;min-height:76px;padding:12px 16px;border:1px solid var(--line);border-radius:10px;background:var(--surface,var(--paper));box-shadow:var(--card-shadow,0 1px 2px rgba(0,0,0,.06));color:var(--text-2,var(--muted))}
.skeleton-lines{flex:0 1 96px;display:grid;gap:8px;min-width:48px}
.skeleton-lines i{display:block;height:7px;border-radius:10px;background:linear-gradient(90deg,var(--surface-2,var(--soft)),var(--line),var(--surface-2,var(--soft)));background-size:220% 100%;animation:skel 1.5s ease-in-out infinite}
.skeleton-lines i:nth-child(2){width:72%}.skeleton-lines i:nth-child(3){width:87%}
.loading-skeleton strong,.loading-skeleton span{display:block}.loading-skeleton strong{color:var(--text,var(--ink));font-size:14px;font-weight:600}.loading-skeleton span{margin-top:4px;font-size:13px}
.settled .skeleton-lines i{animation:none;background:var(--line)}
@keyframes skel{to{background-position:-220% 0}}
@media(prefers-reduced-motion:reduce){.skeleton-lines i{animation:none}}
</style>
