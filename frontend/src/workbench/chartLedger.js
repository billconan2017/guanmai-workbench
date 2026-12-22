import {computed} from 'vue'
import {useWorkbenchContext} from './workbenchContext.js'

export function useChartLedger() {
  const {account, day, readOnly} = useWorkbenchContext()
  const fills = computed(() => (account.value?.orders || [])
    .filter(order => !readOnly.value || order.at?.slice(0, 10) <= day.value)
    .map(({code, at, price, side, action, shares, reason, evidence}) => ({
      code, at, price, side, action, shares,
      reason: side === 'buy' ? evidence?.gate?.setup_name || reason : reason,
    })))
  return {fills, failed: computed(() => !account.value?.ready)}
}
