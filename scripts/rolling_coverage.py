"""Admission for the display-only batch fallback. No remote calls or trading inputs."""
from datetime import timedelta

from sqlalchemy import text

from app.liangmai.parsing import number, snapshot_records
from app.services.data_evidence import quote_time

LM = 'market_snapshot_all'
YZ = 'market_snapshot_youzi'
WIDE = 5000
MAX_AGE = 120
POLL_SECONDS = 5
# During a dual outage keep at least 60 of 180 permits free at planning time.
# The gateway still enforces all shared caps and reserved lanes at wire time.
OUTAGE_BATCHES = 12
FOCUS_BATCHES = 2


def quotes(payload, received, roster):
    """Measure coverage only. A vendor's common timestamp is not a native minute bar."""
    result = {}
    for row in snapshot_records(payload):
        code = row['code']
        if (code not in roster or (number(row.get('p')) or 0) <= 0
                or (number(row.get('v')) or 0) <= 0 or number(row.get('pc')) is None):
            continue
        stamp = quote_time(row.get('t'))
        if (stamp is not None and stamp.date() == received.date()
                and 0 <= (received-stamp).total_seconds() <= MAX_AGE):
            result[code] = max(stamp, result.get(code, stamp))
    return result


class Coverage:
    """Read just two local version stamps per poll; transfer a payload only when changed."""
    def __init__(self, roster):
        self.roster = set(roster)
        self.receipts = {}
        self.checked = None
        self.error = None
        self.covered = set()
        self.halted = set()
        self.limit = 0
        self.stats = {'mode': 'checking'}

    async def refresh(self, engine, at):
        previous = {k: self.receipts.get(k, (None,))[0] for k in (LM, YZ)}
        async with engine.connect() as db:
            result = await db.execute(text("""
                SELECT api, fetched_at,
                       CASE WHEN fetched_at IS DISTINCT FROM
                         (CASE WHEN api='market_snapshot_all' THEN CAST(:lm AS timestamptz)
                               ELSE CAST(:yz AS timestamptz) END)
                         THEN payload END
                  FROM wb_evidence WHERE trade_date=:day AND status IN ('ready','local')
                    AND api IN ('market_snapshot_all','market_snapshot_youzi')
                    AND fetched_at BETWEEN :since AND :at
            """), dict(day=at.date().isoformat(), lm=previous[LM], yz=previous[YZ],
                        since=at-timedelta(seconds=MAX_AGE), at=at))
            rows = result.all()
        for api, stamp, payload in rows:
            if stamp != previous[api]:
                self.receipts[api] = (stamp, quotes(payload, stamp, self.roster))
        self.checked, self.error = at, None

    def decide(self, at, pool):
        def codes(api):
            fetched, rows = self.receipts.get(api, (None, {}))
            if not fetched or not 0 <= (at-fetched).total_seconds() <= MAX_AGE:
                return set()
            return {code for code, t in rows.items() if 0 <= (at-t).total_seconds() <= MAX_AGE}

        lm, yz = codes(LM), codes(YZ)
        self.covered = lm | yz
        # An exchange halt is neither a received quote nor a reason to poll.
        missing = set(pool) - self.covered - self.halted
        # Give each full-market job its first turn at the session boundary.
        opening = (at.hour, at.minute) in ((9, 30), (13, 0)) and at.second < 45
        if self.error or not self.checked or not 0 <= (at-self.checked).total_seconds() <= POLL_SECONDS+3:
            mode, self.limit = 'local_check_unavailable', 0
        elif len(self.covered) >= min(WIDE, len(self.roster)):
            mode, self.limit = ('focus_gap', FOCUS_BATCHES) if missing else ('full_covered', 0)
        elif opening:
            mode, self.limit = 'awaiting_full', 0
        else:
            mode, self.limit = 'market_gap', OUTAGE_BATCHES
        self.stats = dict(mode=mode, liangmai_n=len(lm), youzi_n=len(yz), combined_n=len(self.covered),
                          focus_gap_n=len(missing), suspended_n=len(set(pool) & self.halted),
                          cap_60s=self.limit, error=self.error,
                          checked_at=self.checked.isoformat() if self.checked else None)

    def due(self, at, sent, last_start):
        if not self.limit or (len(sent) >= self.limit and (at-sent[-self.limit]).total_seconds() < 60):
            return False
        return last_start is None or (at-last_start).total_seconds() >= 60 / self.limit

    def targets(self, at, pool, plan, attempted, size):
        """Use gaps in held/decision names first. Don't spin on untradeable stale symbols."""
        def needed(code):
            return code not in self.covered and code not in self.halted and (code not in attempted or
                    (at-attempted[code]).total_seconds() >= 60)
        codes = [code for code in pool if needed(code)]
        if codes or self.stats['mode'] != 'market_gap':
            return codes[:size]
        for _ in range((len(self.roster)+size-1)//size):
            codes = [code for code in next(plan) if needed(code)]
            if codes:
                return codes
        return []
