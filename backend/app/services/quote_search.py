"""Stock picker backed by the dated A-share roster already stored by the workbench."""
from sqlalchemy import text

from app.chart_feed.cache import ttl_singleflight
from app.database import engine
from app.liangmai.parsing import records
from app.services.workbench import code_of


@ttl_singleflight(seconds=120, maxsize=12)
async def roster(day):
    async with engine.connect() as db:
        row = (await db.execute(text("""
            SELECT trade_date, payload FROM wb_evidence
            WHERE api='basic_stock_list' AND trade_date<=:day AND status IN ('ready','local')
              AND row_count>0 ORDER BY trade_date DESC LIMIT 1
        """), {'day': day})).first()
    if row is None:
        return None, []
    names = {}
    for item in records(row.payload):
        code = code_of(item)
        if code:
            names[code] = str(item.get('mc') or item.get('name') or code).strip()
    return str(row.trade_date), sorted(names.items())


async def search(day, term):
    through, rows = await roster(day)
    term = term.strip().upper()
    matches = [(code, name) for code, name in rows if term and (term in code or term in name.upper())]
    matches.sort(key=lambda item: (term not in (item[0], item[1].upper()),
                                   not (item[0].startswith(term) or item[1].upper().startswith(term)), item[0]))
    return {'roster_day': through, 'items': [{'code': code, 'name': name} for code, name in matches[:8]]}
