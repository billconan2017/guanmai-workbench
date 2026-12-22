// 当前选中标的：标的工作台/抽屉里点开的股票，五档盘口与个股分时自动跟随。
import {ref} from 'vue'

export const currentStock = ref('')

export function rememberStock(code) {
  if (typeof code === 'string' && /^\d{6}$/.test(code)) currentStock.value = code
}
