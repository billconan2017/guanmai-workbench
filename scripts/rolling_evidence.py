"""Independent, append-only daily receipts for market_quote_multi. Never an order input."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3

from app.liangmai.parsing import number, records
from app.services.data_evidence import SH, quote_time


def partition(day):
    root = Path(os.getenv('GUANMAI_ROLLING_ROOT', Path.home()/'.local/share/guanmai/warehouse/rolling_quotes'))
    return root / (day + '.sqlite3')


def _iso(at):
    return at.astimezone(SH).isoformat(timespec='microseconds')


class Tape:
    """Single writer under rolling_quotes.lock. An interrupted batch is not a receipt."""
    def __init__(self, day):
        self.day = day
        path = partition(day)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=2)
        path.chmod(0o600)
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=FULL;
        PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS batches(
          id INTEGER PRIMARY KEY, offset INTEGER NOT NULL, sent_at TEXT NOT NULL,
          requested TEXT NOT NULL, received_at TEXT, published_at TEXT, outcome TEXT,
          accepted INTEGER, returned INTEGER);
        CREATE INDEX IF NOT EXISTS sent ON batches(sent_at);
        CREATE TABLE IF NOT EXISTS quotes(
          batch INTEGER REFERENCES batches(id), seq INTEGER, code TEXT, source_at TEXT,
          p REAL, pc REAL, yc REAL, v NUMERIC, pv NUMERIC, cje NUMERIC, accepted INTEGER,
          PRIMARY KEY(batch,seq)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS reference(
          started_at TEXT PRIMARY KEY, receipt TEXT NOT NULL);
        """)

    def close(self):
        self.db.close()

    def recent_starts(self, n):
        """Includes failed and interrupted attempts: neither refunds a permit."""
        rows = self.db.execute('SELECT sent_at FROM batches ORDER BY id DESC LIMIT ?', (n,))
        return list(reversed([quote_time(r[0]) for r in rows]))

    def begin(self, offset, at, codes):
        if at.date().isoformat() != self.day:
            raise ValueError('wrong trading day')
        with self.db:
            return self.db.execute('INSERT INTO batches(offset,sent_at,requested) VALUES(?,?,?)',
                                   (offset, _iso(at), ','.join(codes))).lastrowid

    def finish(self, batch, received, payload, valid, outcome, clock):
        codes = {r['code'] for r in valid}
        rows = []
        for row in records(payload):
            code = str(row.get('dm') or row.get('code') or '').split('.')[0]
            if len(code) != 6 or not code.isascii() or not code.isdigit():
                continue
            t = quote_time(row.get('t'))
            # Vendor units: v is the reported cumulative volume, not minute volume.
            fields = [number(row.get(k)) for k in ('p','pc','yc','v','pv','cje')]
            rows.append((batch,len(rows),code,_iso(t) if t else None,*fields,int(code in codes)))
        with self.db:
            changed = self.db.execute("""UPDATE batches SET received_at=?,outcome=?,accepted=?,returned=?
                WHERE id=? AND received_at IS NULL""", (_iso(received),outcome,len(valid),len(rows),batch))
            if changed.rowcount != 1:
                raise ValueError('unknown or finished batch')
            self.db.executemany("INSERT INTO quotes VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
        # Stamp publication AFTER the data commit. A crash here leaves the batch ineligible.
        with self.db:
            self.db.execute("UPDATE batches SET published_at=? WHERE id=?", (_iso(clock()),batch))

    def reference(self, at, receipt):
        with self.db:
            self.db.execute('INSERT INTO reference VALUES(?,?)',
                            (_iso(at),json.dumps(receipt,ensure_ascii=False,allow_nan=False)))

    def restore(self):
        last = self.db.execute('SELECT offset,sent_at FROM batches ORDER BY id DESC LIMIT 1').fetchone()
        latest = self.db.execute("""SELECT code,max(source_at) FROM quotes q
            JOIN batches b ON b.id=q.batch WHERE b.published_at IS NOT NULL AND q.accepted=1
            GROUP BY code""")
        ref = self.db.execute('SELECT max(started_at) FROM reference').fetchone()[0]
        return (last[0]+1 if last else 0, quote_time(last[1]) if last else None,
                {c:quote_time(t) for c,t in latest},quote_time(ref))


def read_sample(at):
    """As-of read. Only verifiable, fresh per-symbol LM quotes, never the THS batch time."""
    if at.tzinfo is None:
        raise ValueError('timezone required')
    from datetime import timedelta
    at = at.astimezone(SH)
    path = partition(at.date().isoformat())
    missing = dict(status='missing',batches=0,latest_at=None)
    if not path.is_file():
        return [],missing
    upper = _iso(at)
    lower = _iso(at-timedelta(seconds=120))
    try:
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.2)) as db:
            db.execute("BEGIN")
            params = (_iso(at-timedelta(seconds=135)), upper, upper, upper)
            where = """b.sent_at BETWEEN ? AND ? AND b.received_at<=? AND b.published_at<=?
                     AND b.sent_at<=b.received_at AND b.received_at<=b.published_at"""
            n, latest = db.execute("SELECT count(*),max(b.published_at) FROM batches b WHERE "+where,params).fetchone()
            if not n:
                return [],missing
            result = {}
            for code,p,pc,v,yc,t,seen in db.execute("""SELECT q.code,p,pc,v,yc,source_at,b.received_at
                    FROM batches b JOIN quotes q ON q.batch=b.id WHERE """+where+"""
                    AND q.accepted=1 AND source_at BETWEEN ? AND b.received_at
                    AND p>0 AND v>0 AND pc IS NOT NULL AND yc>0 ORDER BY b.id""", (*params,lower)):
                if code in result and t<=result[code]['t']:
                    continue
                if (datetime.fromisoformat(seen)-datetime.fromisoformat(t)).total_seconds()<=20:
                    result[code] = dict(code=code,p=p,pc=pc,v=v,yc=yc,t=t)
            return list(result.values()),dict(status='ok',batches=n,latest_at=latest)
    except (sqlite3.Error,ValueError,OSError):
        return [],dict(missing,status='error')
