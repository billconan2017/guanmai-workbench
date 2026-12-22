import test from 'node:test'
import assert from 'node:assert/strict'
import {dailyCoverage,rankRun} from './sectorCoverage.js'

const days=['2026-12-18','2026-12-21']
const concept={kind:'concept',days,coverage:[
  {day:days[1],sample_size:18,pool_size:190,board_count:202,mapped_boards:202},
  {day:days[0],sample_size:20,pool_size:131,board_count:235,mapped_boards:235},
]}

test('概念按匹配到的去重股票计数，历史格读取对应日，不以概念条数充当股票数',()=>{
  const now=dailyCoverage(concept,days[1])
  assert.equal(now.text,'18 / 190 只 · 9.5%')
  assert.equal(now.partial,true)
  assert.match(now.note,/已匹配样本/)
  assert.equal(dailyCoverage(concept,days[0]).text,'20 / 131 只 · 15.3%')
})

test('竞价榜按成分可核板块数计覆盖，三池交集比例不代表缺失',()=>{
  const row={day:days[1],sample_size:33,pool_size:190,mapped_boards:10,board_count:10}
  const read=changes=>dailyCoverage({kind:'auction',coverage:[{...row,...changes}]},days[1])
  assert.equal(read().text,'10 / 10 个')
  assert.equal(read().compact,'100%')
  assert.equal(read().partial,false)
  assert.equal(read().note,'榜内成分与三池交集 33 / 190 只')
  assert.equal(read({mapped_boards:9}).partial,true)
  assert.match(read({sample_size:0}).note,/0 \/ 190/)
  assert.match(read({sample_size:null}).note,/待核验/)
})

test('行业全覆盖、缺日、空样本与异常分母分开显示',()=>{
  const read=(n,total,day=days[0])=>dailyCoverage({kind:'industry',
    coverage:[{day:days[0],sample_size:n,pool_size:total}]},day)
  assert.equal(read(190,190).partial,false)
  assert.equal(read(190,190,days[1]).text,'待核验')
  assert.equal(read(0,190).compact,'0%')
  for(const pair of [[null,190],[0,0],[10,5],[-1,5]])assert.equal(read(...pair).text,'待核验')
})

test('点击历史格时只计截至所选日的前十次数，缺榜中断连榜并剔除该日分母',()=>{
  const report={days:['a','b','c','d','e'],missing_days:['c']}
  const row={history:[11,2,null,10,1]}
  assert.deepEqual(rankRun(report,row,'b'),{observed:2,appearances:1,streak:1})
  assert.deepEqual(rankRun(report,row,'d'),{observed:3,appearances:2,streak:1})
  assert.deepEqual(rankRun(report,row,'e'),{observed:4,appearances:3,streak:2})
})

test('旧成分与同花顺当日成分分别标示，旧版 100% 也不算当日核验',()=>{
  const sample={...concept,coverage:[{day:days[1],sample_size:190,pool_size:190}]}
  const read=kind=>dailyCoverage({...sample,kind},days[1])
  assert.match(read('concept_prior').note,/不计入当日核验/)
  assert.equal(read('concept_prior').label,'旧版覆盖')
  assert.equal(read('concept_ths').label,'同花顺当日成分')
  assert.equal(read('concept').label,'量脉当日成分')
})
