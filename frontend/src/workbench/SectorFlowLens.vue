<template>
  <section class="flow-lens" :aria-label="'近'+days+'日资金与涨跌筛选'">
    <div class="flow-lens-heading">
      <h4>近 {{ days }} 日资金与涨跌</h4>
      <div role="group" aria-label="板块资金周期" class="flow-window-picker">
        <button v-for="n in sectorFlowWindows" :key="n" type="button" :data-flow-days="n"
          :aria-pressed="days===n" @click="emit('period',n)">{{ n }} 日</button>
      </div>
      <small v-if="hasWindowData">{{ sourceLabel }}</small>
      <button v-if="hasWindowData" type="button" class="flow-lens-all" :aria-pressed="!selected"
        @click="emit('select', null)">全部 {{ rows.length }}</button>
    </div>
    <p v-if="!hasWindowData" class="flow-window-empty" role="status">该日未留存近 {{ days }} 日的板块净流入与涨跌幅。</p>
    <div v-else class="flow-lens-grid">
      <button v-for="group in flowQuadrants" :key="group.key" type="button"
        class="flow-lens-cell" :data-trend="group.trend" :data-flow-group="group.key"
        :aria-pressed="selected === group.key" :disabled="!counts[group.key] && selected !== group.key"
        @click="toggle(group.key)">
        <span>{{ group.label }}</span>
        <strong>{{ counts[group.key] || 0 }}</strong>
      </button>
    </div>
    <div v-if="hasWindowData && visibleOthers.length" class="flow-lens-others">
      <button v-for="group in visibleOthers" :key="group.key" type="button"
        :data-flow-group="group.key" :aria-pressed="selected === group.key" @click="toggle(group.key)">
        {{ group.label }} {{ counts[group.key] || 0 }}
      </button>
    </div>
  </section>
</template>

<script setup>
import { computed } from 'vue'
import { flowQuadrants, otherFlowGroups, sectorFlowGroup, sectorFlowWindows } from './sectorFlowLens.js'

const props = defineProps({
  rows: { type: Array, required: true },
  selected: { type: String, default: null },
  sourceLabel: { type: String, required: true },
  days: { type: Number, default: 3 },
  hasWindowData: { type: Boolean, required: true },
})
const emit = defineEmits(['select','period'])
const counts = computed(() => {
  const totals = {}
  for (const row of props.rows) {
    const key = sectorFlowGroup(row, props.days)
    totals[key] = (totals[key] || 0) + 1
  }
  return totals
})
const visibleOthers = computed(() =>
  otherFlowGroups.filter(group => counts.value[group.key] || props.selected === group.key))

function toggle(key) {
  emit('select', props.selected === key ? null : key)
}
</script>

<style scoped>
.flow-lens {
  min-width: 0;
  padding: 8px 12px 12px;
  border-top: 1px solid var(--line-soft);
}
.flow-lens-heading, .flow-lens-others {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 12px;
}
.flow-lens-heading { margin-bottom: 4px; }
.flow-lens-heading small { font-size: 12px; color: var(--text-2); }
.flow-lens-all { margin-inline-start: auto; }
.flow-lens-heading h4 {
  margin: 0;
  color: var(--text);
  font-size: 14px;
}
.flow-window-picker {
  display: inline-flex;
  max-width: 100%;
  gap: 2px;
  padding: 2px;
  background: var(--surface-2);
  border-radius: 8px;
}
.flow-window-picker button {
  min-height: 36px;
  min-width: 42px;
  border-radius: 6px;
  border: 1px solid transparent;
  padding: 0 8px;
  color: var(--text-2);
  background: transparent;
}
.flow-window-empty { color: var(--text-2); font-size: 13px; margin: 4px 0; }
.flow-lens button {
  font: inherit;
  font-size: 13px;
  font-variant-numeric: tabular-nums;
  cursor: pointer;
}
.flow-lens-all, .flow-lens-others button {
  min-height: 36px;
  border: 1px solid transparent;
  border-radius: 6px;
  padding: 0 8px;
  color: var(--text-2);
  background: transparent;
}
.flow-lens-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 4px 8px;
}
.flow-lens-cell {
  display: flex;
  gap: 6px;
  align-items: center;
  justify-content: space-between;
  min-height: 36px;
  min-width: 0;
  padding: 4px 12px;
  border: 1px solid var(--line);
  border-inline-start: 3px solid var(--flow-tone);
  border-radius: 6px;
  background: var(--surface-2);
  color: var(--text);
}
.flow-lens-cell[data-trend="rise"] { --flow-tone: var(--up); }
.flow-lens-cell[data-trend="fall"] { --flow-tone: var(--down); }
.flow-lens-cell strong { color: var(--text); font-size: 15px; }
.flow-lens-others { margin-top: 4px; }
.flow-lens button:not(:disabled):hover { background: var(--surface-3); }
.flow-lens button[aria-pressed="true"] {
  background: var(--accent-soft);
  border-color: var(--accent);
  color: var(--accent);
}
.flow-lens button:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 1px;
}
.flow-lens button:disabled { cursor: default; opacity: .6; }
</style>
