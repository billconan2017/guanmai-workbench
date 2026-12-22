"""Local, dated evidence for retrospective concept views only. No signal consumers."""
from datetime import datetime
import os
from pathlib import Path
import re

from pydantic_core import from_json

from app.services.data_evidence import SH, quote_time


def root():
    bars = Path(os.getenv('GUANMAI_CHART_ROOT') or Path.home()/'.local/share/guanmai/warehouse/chart_bars')
    return bars.parent/'derived'/'concept_membership'


def read(path, day):
    try:
        obj = from_json(path.read_bytes(), cache_strings=False)
    except (OSError, ValueError):
        return {}
    return obj if isinstance(obj, dict) and obj.get('day') == day else {}


def direct(path, day, vendor):
    """Reject cross-day responses, wrong taxonomy, orphaned rows and future clocks."""
    batch = read(path, day)
    if batch.get('source') != vendor or not isinstance(batch.get('stocks'), dict):
        return {}
    pattern = r'chgn_[0-9]+' if vendor == 'lm' else r'88[56][0-9]{3}\.TI'
    valid = {}
    now = datetime.now(SH)
    for code, row in batch['stocks'].items():
        if not isinstance(row, dict) or not re.fullmatch(r'[0-9]{6}', code):
            continue
        at = quote_time(row.get('at'))
        if not at or at > now or at.date().isoformat() != day or not isinstance(row.get('boards'), dict):
            continue
        boards = {k: v for k, v in row['boards'].items()
                  if re.fullmatch(pattern, k) and isinstance(v, str) and v.strip()}
        if boards:
            valid[code] = dict(at=at.isoformat(), boards=boards)
    return valid


def same_day(day, directory, vendor):
    result = {}
    for phase in ('pre', 'close'):
        result.update(direct(directory/f'{day}.{phase}.{vendor}.json', day, vendor))
    return result


def local(day, directory):
    raw = read(directory/f'{day}.local.json', day)
    result = {'prior': {}, 'hints': {}}
    now = datetime.now(SH)
    for group, entries in result.items():
        data = raw.get(group)
        if not isinstance(data, dict):
            continue
        for code, rows in data.items():
            if not isinstance(rows, list):
                continue
            for item in rows:
                if not isinstance(item, dict) or not item.get('name'):
                    continue
                at = quote_time(item.get('at'))
                if not at or at > now:
                    continue
                if group == 'prior':
                    if at.date().isoformat() >= day or not item.get('key'):
                        continue
                elif at.date().isoformat() != day or item.get('source') not in (
                        'anomaly_popularity_rank', 'sector_concept_list', 'youzi_sector_fund_concept'):
                    continue
                entries.setdefault(code, []).append(item)
    return result


def memberships(day, sources, stamps, stocks, layer, directory):
    """One namespace per ranking. Never infer membership from a leader or a popular tag."""
    if layer == 'concept_prior':
        for code, rows in local(day, directory)['prior'].items():
            if code in stocks:
                for row in rows:
                    if row.get('source') == 'lm_sector_member' and row['key'].startswith('chgn_'):
                        yield code, 'prior:'+row['key'], row['name'].removeprefix('A股-热门概念-'), row['at']
        return
    vendor = 'ths' if layer == 'concept_ths' else 'lm'
    values = same_day(day, directory, vendor)
    for code in stocks:
        api = 'sector_of_stock:' + code
        if vendor == 'lm' and api in sources and stamps.get(api, '') > values.get(code, {}).get('at', ''):
            boards = {r['code']: r['name'].removeprefix('A股-热门概念-') for r in sources[api]
                      if str(r.get('code') or '').startswith('chgn_') and isinstance(r.get('name'), str) and r['name']}
            if boards:
                values[code] = dict(boards=boards, at=stamps[api])
        if code in values:
            for key, name in values[code]['boards'].items():
                yield code, key, name, values[code]['at']


def explain(day, session, directory):
    sources, stamps, stocks, _ = session
    clues = local(day, directory)
    rows = {code:dict(code=code, name=r['name'], lm=[], ths=[], hints=[], prior=[]) for code,r in stocks.items()}
    for vendor, layer in (('lm','concept'), ('ths','concept_ths')):
        for code, key, name, at in memberships(day, sources, stamps, stocks, layer, directory):
            rows[code][vendor].append(dict(name=name, key=key, at=at))
    for code, row in rows.items():
        # Multiple receipts of a repeated tag count once. Preserve IDs in the archive.
        unique = {}
        for hint in clues['hints'].get(code, []):
            unique.setdefault((hint['source'],hint['name']), hint)
        row['hints'] = list(unique.values())
        row['prior'] = [r for r in clues['prior'].get(code, []) if r.get('source') == 'lm_sector_member']
    items = sorted(rows.values(), key=lambda r:(not (r['lm'] or r['ths']), not r['hints'], r['code']))
    total = len(items)
    counts = {k:sum(bool(r[k]) for r in items) for k in ('lm','ths','hints','prior')}
    counts['direct'] = sum(bool(r['lm'] or r['ths']) for r in items)
    counts['hint_only'] = sum(bool(r['hints'] and not (r['lm'] or r['ths'])) for r in items)
    counts['unknown'] = total - counts['direct'] - counts['hint_only']
    return dict(day=day, pool_size=total, counts=counts, items=items,
                status='missing' if not total else 'ready' if counts['direct']==total else 'partial')
