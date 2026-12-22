"""Exchange sessions, not civil workdays. Unknown calendars fail closed."""
from datetime import date, datetime
from sqlalchemy import text
from app.database import engine
from app.liangmai.parsing import source_date
from app.services.data_evidence import SH


def session_state(day, calendar):
    target=date.fromisoformat(day)
    days=sorted({d for x in calendar if (d:=source_date(x)) and date.fromisoformat(d).weekday()<5})
    year_days=[d for d in days if d[:4]==day[:4]]
    state='closed' if target.weekday()>=5 else 'open' if day in days else 'closed' if year_days and min(year_days)<=day<=max(year_days) else 'unknown'
    return {'today':day,'state':state,'is_trade_day':state=='open',
            'display_date':max((d for d in days if d<=day),default=None),
            'next_trade_date':min((d for d in days if d>day),default=None),
            'label':{'closed':'休市 · 回看最近交易日','open':'交易日','unknown':'交易日历待确认 · 暂停实时采集'}[state]}


async def stored_calendar():
    async with engine.connect() as c:
        rows=(await c.execute(text("SELECT payload FROM wb_evidence WHERE api IN ('basic_trade_calendar','calendar_previous_year','calendar_next_year') AND (status='ready' OR (api='basic_trade_calendar' AND status='local')) ORDER BY fetched_at DESC LIMIT 12"))).scalars().all()
    by_year={}
    for row in rows:
        if not isinstance(row,list):continue
        dates=[d for x in row if (d:=source_date(x))]
        for year in {d[:4] for d in dates}:
            if year not in by_year:by_year[year]=[d for d in dates if d[:4]==year]
    return [d for dates in by_year.values() for d in dates]


def calendar_dates(payload, day):
    """A null error body or a foreign year's list cannot identify an open session."""
    if not isinstance(payload,list):
        return []
    days=[d for x in payload if (d:=source_date(x))]
    return days if any(d[:4]==day[:4] for d in days) else []


async def session_calendar(item, at):
    """Recover only the current session's pre-existing calendar receipt, never a guessed weekday."""
    day=at.astimezone(SH).date().isoformat()
    item=item or {}
    if item.get('status','ready') in ('ready','local'):
        days=calendar_dates(item.get('payload'),day)
        if days:
            return days
    async with engine.connect() as c:
        payload=await c.scalar(text("""
            SELECT payload FROM wb_evidence_history
            WHERE api='basic_trade_calendar' AND trade_date=:day
              AND status IN ('ready','local') AND fetched_at<=:at
              AND jsonb_typeof(payload)='array' AND row_count>0
            ORDER BY fetched_at DESC,id DESC LIMIT 1
        """),dict(day=day,at=at))
    return calendar_dates(payload,day)


async def status(day=None,fetch=False):
    day=day or datetime.now(SH).date().isoformat()
    if fetch and date.fromisoformat(day).weekday()>=5:return session_state(day,[])
    calendar=await stored_calendar();result=session_state(day,calendar)
    if fetch and result['state']=='unknown':
        from app.services import workbench as wb
        response=await wb.liangmai.call('basic_trade_calendar',{'year':day[:4]},ttl=3600)
        await wb.save_evidence('basic_trade_calendar',day,response)
        if response.get('ok'):result=session_state(day,response.get('data') or [])
    return result
