import {computed, reactive, ref, toValue, watch} from 'vue'
import {preferTradable} from './tradable.js'

/** Sort and filter the complete source before slicing, without mutating it.
 * Tradable boards (main/SME/ChiNext) lead every module; an explicit column
 * sort still wins because it runs after the stable partition. */
export function usePager(list, size = 10, {filter, sort, resetOn = []} = {}) {
  const initial = normalizeSize(size)
  const perPage = ref(initial)
  const current = ref(1)
  const matching = computed(() => {
    let records = preferTradable(toValue(list) || [])
    const matches = filter?.()
    const compare = sort?.()
    if (matches) records = records.filter(matches)
    return compare ? [...records].sort(compare) : records
  })
  const total = computed(() => matching.value.length)
  const pages = computed(() => Math.max(1, Math.ceil(total.value / perPage.value)))
  const offset = computed(() => (current.value - 1) * perPage.value)
  const rows = computed(() => matching.value.slice(offset.value, offset.value + perPage.value))

  function reset() {current.value = 1}
  function setSize(value) {perPage.value = normalizeSize(value); reset()}
  // Track filter/comparator factories as well as any external search or category controls.
  const controls = [filter, sort, ...resetOn].filter(Boolean)
  if (controls.length) watch(controls, reset, {flush: 'sync'})
  watch(pages, end => {if (current.value > end) current.value = end}, {flush: 'sync'})
  return reactive({
    rows, total, page: current, pages, size: perPage, offset, initial,
    next() {if (current.value < pages.value) current.value++},
    prev() {if (current.value > 1) current.value--},
    reset, setSize,
  })
}

function normalizeSize(value) {
  const amount = Number(value)
  return Number.isFinite(amount) && amount > 0 ? Math.min(50, Math.max(1, Math.floor(amount))) : 10
}
