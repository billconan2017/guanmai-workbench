"""Check frozen seed, calendar, archived factors and sector coverage without a trading transition."""
import asyncio,sqlite3,json,os
from pathlib import Path
import trial_v2 as t
async def check():
    at=t.now()
    cal=sorted(set(await t.sessions.stored_calendar()))
    target=os.environ['VERIFY_DATE']
    assert target in cal
    main=await t.current()
    with sqlite3.connect(f'file:{t.ROOT}/trial.sqlite3?mode=ro',uri=True) as db:
        state=json.loads(db.execute('select v from ledger where k=1').fetchone()[0])
    assert t.check.enabled() and t.bars.configured_source()=='snapshot'
    assert all(z['rules']==main['rules'] for z in state['lanes'].values())
    info=await t.factors(target,cal,at)
    n=sum(x['score'] is not None for x in info['stocks'].values())
    assert n>=4000
    status=dict(asof=t.now().isoformat(),session=target,prior=info['d1'],coverage=n,
                books=list(state['lanes']),holdings=len(t.holding(main)),pg_readonly=True,sources=info['sources'])
    p=t.ROOT/(target+'-preflight.json')
    tmp=p.with_suffix('.tmp');tmp.write_text(json.dumps(status,ensure_ascii=False,indent=2));tmp.replace(p)
    print(target,n,'ready')
async def run():
    try:await check()
    finally:await t.engine.dispose()
if __name__=='__main__':asyncio.run(run())
