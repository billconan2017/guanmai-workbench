import test from 'node:test'
import assert from 'node:assert/strict'
import {mkdtemp,rm,stat} from 'node:fs/promises'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {execFileSync} from 'node:child_process'
import {readIndustryIndex} from '../../tools/industryIndex.mjs'

test('build produces only unambiguous level-one classifications and their dates',async t=>{
  const dir=await mkdtemp(join(tmpdir(),'gm-sector-'))
  t.after(()=>rm(dir,{recursive:true,force:true}))
  const db=join(dir,'industry.db')
  execFileSync('python3',['-c',`
import sqlite3,sys
c=sqlite3.connect(sys.argv[1])
c.execute('CREATE TABLE lm_sector_member (stock_code,sector_code,updated_at)')
c.execute('CREATE TABLE lm_sector_tree (code,name,sector_kind,pname,level,isleaf)')
rows=[('sw_a','基础化工'),('sw_b','电子')]
c.executemany("INSERT INTO lm_sector_tree VALUES(?,?,'申万行业','A股-申万行业',2,1)",[(k,'A股-申万行业-'+v) for k,v in rows])
c.execute("INSERT INTO lm_sector_tree VALUES('concept','A股-概念-科技','概念','A股-概念',2,1)")
c.executemany('INSERT INTO lm_sector_member VALUES(?,?,?)',[
 ('000001.SZ','sw_a','2026-06-23 08:56'),('600001.SH','sw_b','2026-06-23 08:56'),('600001.SH','sw_b','2026-06-23 08:56'),
 ('000002.SZ','sw_a','2026-06-23'),('000002.SZ','sw_b','2026-06-23'),('000003.SZ','concept','2026-06-23'),
 ('000004.SZ','sw_b','xy'),('000005.SZ','sw_b','2026-06-24')])
c.commit()`,db])
  assert.deepEqual(await readIndustryIndex(db),{available:true,source:'量脉申万一级行业',as_of:'2026-06-23',through:'2026-06-24',
    codes:{'000001':'基础化工','600001':'电子','000005':'电子'}})
})

test('an absent local source yields an unavailable index without creating a database',async t=>{
  const dir=await mkdtemp(join(tmpdir(),'gm-sector-missing-'))
  t.after(()=>rm(dir,{recursive:true,force:true}))
  const db=join(dir,'missing.db')
  const index=await readIndustryIndex(db)
  assert.equal(index.available,false)
  assert.deepEqual(index.codes,{})
  await assert.rejects(stat(db),{code:'ENOENT'})
})
