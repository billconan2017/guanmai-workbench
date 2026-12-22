"""Receipt dates and exchange dates for the native, latest-only radar boards."""
from datetime import date
from app.services.data_evidence import SH, quote_time
from app.services.market_session import session_state


def recovery_target(now, calendar):
    now = now.astimezone(SH)
    today = now.date().isoformat()
    if not '08:35' <= now.strftime('%H:%M') < '09:00':
        return None
    if session_state(today, calendar)['state'] == 'unknown':
        return None
    # An empty or expired calendar must not prompt an arbitrary historical pull.
    prior = max((d for d in calendar if d < today and date.fromisoformat(d).weekday() < 5),default=None)
    if prior and (now.date()-date.fromisoformat(prior)).days <= 20:
        return prior
    return None


def describe_radar(day, sources):
    receipts = {}
    for api, (rows, raw_at) in sources.items():
        stamp = quote_time(raw_at)
        receipts[api] = dict(day=day, rows=len(rows), received_at=stamp.isoformat(),
                             late=stamp.date().isoformat()>day)
    return dict(radar=dict(kind='liangmai_native', business_day=day, receipts=receipts,
                           late=any(r['late'] for r in receipts.values()),
                           first_received_at=min((r['received_at'] for r in receipts.values()),default=None),
                           last_received_at=max((r['received_at'] for r in receipts.values()),default=None)))
