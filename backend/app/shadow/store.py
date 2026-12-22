"""Single-writer simulated research. No broker, no SQL tables in the workbench DB."""
from datetime import date, datetime
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

VERSION = 'shadow-single-v1'


def root():
    default = Path.home()/'.local/share/guanmai/research/shadow-v1'
    return Path(os.environ.get('GUANMAI_SHADOW_ROOT', default))


def configuration():
    p = root()/'pilot.json'
    return json.loads(p.read_text()) if p.is_file() else {}


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def _connect(write):
    path = root()/'research.sqlite3'
    if not write:
        return sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=2)
    if not path.exists() and (root()/'promoted').exists():
        raise RuntimeError('已启用账户文件缺失，不可重建')
    path.touch(mode=0o600, exist_ok=True)
    db = sqlite3.connect(path, timeout=4)
    db.executescript("""
        PRAGMA synchronous=FULL;
        CREATE TABLE IF NOT EXISTS checkpoint (id INTEGER PRIMARY KEY CHECK(id=1),
          rev INTEGER NOT NULL, doc TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS reports (day TEXT PRIMARY KEY, doc TEXT NOT NULL);
    """)
    return db


def load():
    if not (root()/'research.sqlite3').exists():
        if (root()/'promoted').exists():
            raise RuntimeError('已启用账户文件缺失，不可重建')
        return 0, {}
    with closing(_connect(False)) as db:
        row = db.execute('SELECT rev,doc FROM checkpoint WHERE id=1').fetchone()
    if not row or not row[0]:
        raise RuntimeError('模拟账户检查点失效')
    return row[0], json.loads(row[1])


def save(revision, data):
    state = data.get('ledger')
    if state and (state['version'] != VERSION or state['rules']['initial_cash'] != 10000
                  or state['cash'] < 0 or len(state['positions']) > 1):
        raise ValueError('不是万元单仓')
    public = data.get('report')
    if public and (not state or public['day'] != state['day']):
        raise ValueError('复盘日期不符')
    with closing(_connect(True)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('SELECT rev FROM checkpoint WHERE id=1').fetchone()
        if revision != (current or (0,))[0]:
            raise RuntimeError('检查点已前进')
        db.execute('REPLACE INTO checkpoint VALUES(1,?,?)', (revision+1, encode(data)))
        if public:
            db.execute('REPLACE INTO reports VALUES(?,?)', (public['day'], encode(public)))
    if state:
        (root()/'promoted').touch(mode=0o600, exist_ok=True)
    return revision+1


def _pending(c):
    return dict(status='waiting' if c else 'disabled', day=c.get('day'),
                reason='等待开盘实测验收' if c else '尚未配置试验')


def trial_progress(config):
    """A preview has no balances, fills or permission to start the persistent book."""
    progress = {}
    for key in ('four', 'joint', 'reclaim', 'dual', 'choice'):
        if key not in config:
            continue
        try:
            observation = json.loads(Path(config[key]).read_text())
            if not isinstance(observation, dict) or observation.get('day') != config['day']:
                continue
            progress[key] = '已收件' if observation.get('finished') else '采集中'
        except (OSError, ValueError):
            continue
    return progress


def _screen_path(day):
    return root()/'screenings'/(date.fromisoformat(day).isoformat()+'.json')


def load_screen(day):
    try:
        snapshot = json.loads(_screen_path(day).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if (snapshot['feed']['day'] != day or snapshot['summary']['day'] != day
            or snapshot['summary']['observation_only'] is not True):
        raise ValueError('择一观察日期不符')
    return snapshot


def save_screen(feed, summary):
    """One atomic day checkpoint. Never opens the account database for writing."""
    if summary['day'] != feed['day'] or not summary['observation_only']:
        raise ValueError('择一观察日期不符')
    path = _screen_path(feed['day'])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = encode(dict(feed=feed, summary=summary))
    with NamedTemporaryFile(dir=path.parent, mode='w', encoding='utf-8', delete=False) as f:
        try:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def summary(day=None):
    config = configuration()
    res = dict(simulation=True, capital=10000, max_positions=1, gate=_pending(config),
               report=None, dates=[], asof=None)
    rev, data = load()
    if config.get('enabled') and not data.get('ledger'):
        target = day or datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
        if target > config['day']:
            screening = load_screen(target).get('summary')
            if screening:
                res['screening'] = screening
    if config and not data.get('ledger') and (not day or day == config['day']):
        res['trial'] = trial_progress(config)
    if not rev:
        return res
    if not day or day==config.get('day'):
        res['preview']=data.get('preview')
    res.update(gate=data['gate'], asof=data.get('asof'), issue=data.get('issue', ''))
    with closing(_connect(False)) as db:
        res['dates'] = [r[0] for r in db.execute('SELECT day FROM reports ORDER BY day DESC LIMIT 500')]
        report_day = day or next(iter(res['dates']), None)
        if report_day:
            row = db.execute('SELECT doc FROM reports WHERE day=?', (report_day,)).fetchone()
            if row:
                report = json.loads(row[0])
                # Keep account history and native minute arrays out of HTTP.
                obs = report.get('observer')
                if obs:
                    report['observer'] = {k:obs.get(k) for k in ('cash','equity','positions','stale_codes')}
                res['report'] = report
    return res
