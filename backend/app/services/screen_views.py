"""Compact, date-scoped transport for the workbench's existing scored rows."""
import hashlib
import json

from fastapi.encoders import jsonable_encoder
from starlette.responses import JSONResponse


TABLE_FIELDS = ('code', 'name', 'industry', 'price', 'pct_chg', 'amount', 'volume_ratio',
                'turnover', 'source_at', 'auction_pct', 'auction_amount', 'consecutive',
                'in_pool', 'strong', 'popularity', 'tags', 'risks', 'score', 'trend')
INDUSTRY_FIELDS = ('code', 'industry', 'pct_chg', 'source_at', 'quote_api')


def compact_screen(report, view, since_rows=None):
    """Each revision covers exact rows, their order, field layout and session context."""
    items = report['rows']
    if view == 'industry':
        header = {key: report[key] for key in ('date', 'phase')}
        fields = INDUSTRY_FIELDS
    else:
        header = {key: value for key, value in report.items() if key != 'rows'}
        fields = TABLE_FIELDS

    if any('board' in row for row in items):
        fields += ('board','board_code','board_src','board_as_of','reference_only')
    rows = [[row.get(key) for key in fields] for row in items]
    if view == 'table':
        fields += ('freshness',)
        for values, row in zip(rows, items):
            stamp = row['freshness']
            values.append({'label': stamp['label'], 'state': stamp['state']})
    payload = [report['date'], report['phase'], report['mode'], view, fields, rows]
    digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    result = dict(header, columns=fields, rows_version=digest)
    if since_rows != digest:
        result['rows'] = rows
    return result

def screen_response(report, view, since_rows=None):
    packet = compact_screen(report, view, since_rows)
    # The rows are already JSON primitives. Only the small header has DB date types.
    rows = packet.pop('rows', None)
    content = jsonable_encoder(packet)
    if rows is not None:
        content['rows'] = rows
    return JSONResponse(content)
