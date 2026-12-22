import {test} from 'node:test'
import assert from 'node:assert/strict'
import {mkdtemp,mkdir,writeFile,readFile,readdir,rm,stat} from 'node:fs/promises'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {readArchiveIndex,publishArchiveIndex,snapshotRoot} from '../../tools/archiveIndex.mjs'
import {partitionDates,retryClock,retryNote} from './archiveDates.js'

test('可用日期分榜列出，忽略无效文件、未刊登日期和正在写入的分区',async t=>{
  const root=await mkdtemp(join(tmpdir(),'guanmai-partitions-'))
  t.after(()=>rm(root,{recursive:true,force:true}))
  const parquet=Buffer.from([80,65,82,49,0,1,0,0,0,80,65,82,49])
  for(const d of ['2026-12-06','2026-12-07','2026-12-08','writing']){
    await mkdir(join(root,d))
  }
  await writeFile(join(root,'2026-12-06','capital-flow.parquet'),Buffer.alloc(0))
  await writeFile(join(root,'2026-12-08','capital-flow.parquet'),parquet)
  await writeFile(join(root,'2026-12-07','lhb-daily.parquet'),parquet)
  await writeFile(join(root,'2026-12-07','capital-flow.parquet.tmp'),parquet)
  await writeFile(join(root,'writing','capital-flow.parquet'),parquet)
  const output=join(root,'assets','archive-index.json')
  await publishArchiveIndex(root,output)
  const manifest=JSON.parse(await readFile(output,'utf8'))
  assert.deepEqual(manifest.panels,{'capital-flow':['2026-12-08'],'lhb-daily':['2026-12-07'],'intraday-monitor':[]})
  assert.deepEqual(await readdir(join(root,'assets')),['archive-index.json'])
  await writeFile(join(root,'2026-12-06','capital-flow.parquet'),parquet)
  await publishArchiveIndex(root,output)
  assert.deepEqual(JSON.parse(await readFile(output,'utf8')).panels['capital-flow'],['2026-12-08','2026-12-06'])
  assert.equal((await readArchiveIndex(join(root,'not-mounted'))).available,false)
})

test('分区根目录跟随本机仓库设置',()=>{
  assert.equal(snapshotRoot({GUANMAI_SNAPSHOT_ROOT:'/opt/snapshots'}),'/opt/snapshots')
  assert.equal(snapshotRoot({GUANMAI_CHART_ROOT:'/opt/warehouse/chart_bars'}),'/opt/warehouse/snapshots')
  assert.equal(snapshotRoot({GUANMAI_CHART_ROOT:'/opt/store'}),'/opt/store/snapshots')
})

test('最近可用日期由所在榜单已落盘分区决定',()=>{
  const idx={panels:{'lhb-daily':['2026-12-06','2026-12-04','bad','2026-12-04'],'capital-flow':['2026-12-08']}}
  assert.deepEqual(partitionDates(idx,'lhb-daily','2026-12-05'),['2026-12-06','2026-12-04'])
  assert.deepEqual(partitionDates(idx,'lhb-daily','2026-12-06'),['2026-12-04'])
  assert.deepEqual(partitionDates(null,'capital-flow','2026-12-08'),[])
})

test('只有真实排定的重试才显示上海时钟',()=>{
  const next=Date.parse('2026-12-09T16:50:22+08:00')/1000
  assert.equal(retryClock({next_at:next,state:'retrying'}),'16:50')
  assert.equal(retryClock({next_at:next,state:'running'}),'')
  assert.equal(retryClock({state:'queued'}),'')
})

test('后台无任务不猜重试时间，补齐队列与收盘队列取最近的实际时间',()=>{
  const now=Date.parse('2026-12-09T16:25:00+08:00')
  assert.equal(retryNote({backfill:{state:'unavailable'}},now),'后台未安排重试')
  assert.equal(retryNote({backfill:{state:'running'}},now),'后台正在补齐')
  assert.equal(retryNote({backfill:{state:'retrying',retry_after:60},archive_job:{state:'retrying',next_at:now/1000+800}},now),'后台重试于 16:26')
  assert.equal(retryNote({reason:'交易日 15:35 归档'},now),'')
})

test('重复发布相同分区保留原文件、时间戳和内容，仓库重新挂载会更新',async t=>{
  const base=await mkdtemp(join(tmpdir(),'guanmai-unchanged-'))
  t.after(()=>rm(base,{recursive:true,force:true}))
  const root=join(base,'warehouse'),output=join(base,'archive-index.json')
  const original=await publishArchiveIndex(root,output)
  const before=await stat(output,{bigint:true})
  assert.equal(original.available,false)
  const same=await publishArchiveIndex(root,output)
  const after=await stat(output,{bigint:true})
  assert.deepEqual(same,original)
  assert.equal(after.ino,before.ino)
  assert.equal(after.mtimeNs,before.mtimeNs)
  await mkdir(root)
  const available=await publishArchiveIndex(root,output)
  assert.equal(available.available,true)
  assert.notEqual((await stat(output,{bigint:true})).ino,before.ino)
  await writeFile(output,'broken')
  assert.equal((await publishArchiveIndex(root,output)).available,true)
})
