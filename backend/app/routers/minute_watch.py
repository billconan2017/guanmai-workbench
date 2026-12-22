"""Local read-only observations, also available outside the account's morning entry window."""
from datetime import date, datetime

from fastapi import APIRouter
from sqlalchemy import text

from app.database import engine
from app.services import dynamic_entry, minute_bars
from app.services.data_evidence import SH

router = APIRouter(prefix='/api/workbench',tags=['workbench'])


async def watch(asof):
    minute = asof.replace(second=0,microsecond=0).time()
    result = dict(day=asof.date().isoformat(),asof=asof.isoformat(),items=[])
    if (asof.weekday()>=5 or minute_bars.configured_source()!='snapshot'
            or not any(start < minute <= end for start,end in minute_bars.SESSIONS)):
        return result
    async with engine.connect() as db:
        candidates=(await db.execute(text("""SELECT DISTINCT ON(code) code,name FROM wb_paper_signals
            WHERE trade_date=:day AND strategy=:strategy AND created_at<=:at ORDER BY code,created_at DESC,id DESC"""),
            dict(day=result['day'],strategy=dynamic_entry.STRATEGY,at=asof))).mappings().all()
    if candidates:
        rows=await minute_bars.bars1_many([c['code'] for c in candidates],result['day'],asof)
        for c in candidates:
            pre=dynamic_entry.pre_signal(rows.get(c['code'],[]),asof)
            if pre['matched']:
                result['items'].append(dict(**c,signal_level='pre',reason=pre['reason'],
                                       signal_inputs_asof=asof.isoformat(),pre_signal=pre))
    return result


@router.get('/minute-watch')
async def minute_watch():
    return await watch(datetime.now(SH))


@router.get('/data-quality-gate.csv')
def data_quality_gate_csv(day: date):
    from fastapi.responses import Response
    from app.services.data_quality_gate import gate_csv, report_view
    return Response('\ufeff' + gate_csv(report_view(day)['rows']), media_type='text/csv; charset=utf-8',
                    headers={'Content-Disposition': f'attachment; filename="data-gate-{day}.csv"'})


@router.get('/data-quality-gate')
def data_quality_gate(day: date):
    from app.services.data_quality_gate import report_view
    return report_view(day)


@router.get('/minute-anomalies')
async def minute_anomalies(day: date):
    from app.services.minute_anomalies import report
    return await report(day)
