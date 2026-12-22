import {test} from 'node:test'
import assert from 'node:assert/strict'
import {cadenceText} from './gateAudit.js'

test('采样间隔须经独立源时间核验',()=>{
  assert.equal(cadenceText({average_interval_seconds:120,granularity:{confirmed:false}}),'更新粒度待核')
  assert.match(cadenceText({granularity:{confirmed:true,seconds:120}}),/120 秒/)
})
test('验收矩阵和下载的 CSV 使用后端发布记录',async()=>{
  const {readFile}=await import('node:fs/promises')
  const panel=await readFile(new URL('./DataGateAudit.vue',import.meta.url),'utf8')
  assert.match(panel,/report.rows\[index\].cells/)
  assert.match(panel,/data-quality-gate\.csv/)
})
