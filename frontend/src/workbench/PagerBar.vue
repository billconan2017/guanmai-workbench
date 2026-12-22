<template>
  <nav v-if="pager.total > 0" class="wb-pager" aria-label="列表分页">
    <span aria-live="polite">共 {{ pager.total }} 条 · 当前第 {{pager.offset+1}}–{{pager.offset+pager.rows.length}} 条<span class="scroll-instruction"> · 滚动查看</span></span>
    <template v-if="pager.total > pager.initial">
    <span>第 {{ pager.page }}/{{ pager.pages }} 页</span>
    <label>每页
      <select aria-label="每页条数" :value="pager.size" @change="pager.setSize($event.target.value)">
        <option v-for="size in options" :key="size" :value="size">{{ size }}</option>
      </select>
    </label>
    <button type="button" :disabled="pager.page <= 1" @click="pager.prev()">上一页</button>
    <button type="button" :disabled="pager.page >= pager.pages" @click="pager.next()">下一页</button>
    </template>
  </nav>
</template>
<script setup>
import {computed} from 'vue'
const props = defineProps({pager:{type:Object,required:true}})
const options = computed(() => [...new Set([props.pager.initial, 10, 20, 50])].sort((a,b) => a-b))
</script>
<style scoped>
.wb-pager{grid-column:1/-1;width:100%;flex:0 0 auto;display:flex;align-items:center;justify-content:flex-end;flex-wrap:wrap;gap:8px;min-width:0;margin:8px 0;color:var(--text-2);font-size:13px}
.wb-pager>span:first-child{margin-right:auto}.scroll-instruction{display:none}:global([data-layout=list]) .scroll-instruction{display:inline}.wb-pager label{display:inline-flex;align-items:center;gap:4px}.wb-pager :is(button,select){padding:4px 8px;color:var(--text);background:var(--surface-2);border:1px solid var(--line);border-radius:var(--corner,10px);font:inherit}.wb-pager button:disabled{opacity:.5;cursor:default}
</style>
