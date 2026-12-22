import { createApp } from 'vue'
import axios from 'axios'
import App from './App.vue'
import { surfacePath } from './workbench/apiSurface.js'

// 实盘与复盘接口面分流：把 /api/workbench/* 改写到 /api/live 或 /api/review。
axios.interceptors.request.use(config => {
  if (typeof config.url === 'string') config.url = surfacePath(config.url, config.params || null)
  return config
})
createApp(App).mount('#app')
