"""Import original forward observation files, preserving their source time and group."""
import argparse,asyncio,json,os,sys
from datetime import datetime
from pathlib import Path
from dotenv import dotenv_values
from sqlalchemy import text

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))

async def run(files):
    from app.database import engine
    try:
        async with engine.begin() as conn:
            for path in files:
                doc=json.loads(path.read_text())
                stamp=datetime.fromisoformat(doc['frozen_at'])
                if stamp.tzinfo is None or stamp.date().isoformat()!=doc['day']:
                    raise ValueError('Invalid observation date')
                for row in doc['rows']:
                    if row['group'] not in ('pool','outside') or len(row['code'])!=6 or not row['code'].isdigit():
                        raise ValueError('Invalid observation')
                    await conn.execute(text("""INSERT INTO wb_selection_samples
                        (study,trade_date,code,cohort,observed_at,evidence) VALUES
                        ('strength-comparison-v1',:day,:code,:cohort,:at,CAST(:ev AS jsonb)) ON CONFLICT DO NOTHING"""),
                        dict(day=doc['day'],code=row['code'],cohort=row['group'],at=stamp,
                             ev=json.dumps({**row,'rule':doc['rule'],'source_date':doc['source_date']},ensure_ascii=False)))
    finally:await engine.dispose()

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('files',type=Path,nargs='+');args=parser.parse_args()
    config=dotenv_values(Path.home()/'.config/guanmai/runtime.env')
    os.environ.update({k:v for k,v in config.items() if v is not None})
    base=Path(os.environ.get('GUANMAI_STATE',str(Path.home()/'.local/share/guanmai/postgres')))
    os.environ.update(PG_HOST=str(base/'socket'),PG_DATABASE=os.environ.get('PG_DATABASE','postgres'),PG_PASSWORD='')
    asyncio.run(run(args.files))
