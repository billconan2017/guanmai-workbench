"""Read the local Liangmai SW level-one membership snapshot for the frontend build."""
import json
import re
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from datetime import date
from pathlib import Path

SOURCE = '量脉申万一级行业'
PREFIX = 'A股-申万行业-'
QUERY = """
SELECT m.stock_code, t.name, substr(m.updated_at,1,10)
FROM lm_sector_member AS m
JOIN lm_sector_tree AS t ON t.code = m.sector_code
WHERE t.sector_kind = '申万行业' AND t.pname = 'A股-申万行业'
  AND t.level = 2 AND t.isleaf = 1
"""


def industry_index(path):
    # URI mode=ro sees committed WAL rows and cannot create a missing database.
    labels = defaultdict(set)
    dates = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as conn:
        for raw, name, stamp in conn.execute(QUERY):
            match = re.fullmatch(r'(\d{6})(?:\.(?:SH|SZ|BJ))?', raw or '')
            if not match or not name or not name.startswith(PREFIX) or not name[len(PREFIX):]:
                continue
            try:
                day = date.fromisoformat(stamp).isoformat()
            except (ValueError, TypeError):
                continue
            code = match[1]
            labels[code].add(name[len(PREFIX):])
            dates[code] = max(dates.get(code, ''), day)
    # A conflicting assignment is not evidence that a stock belongs to either group.
    codes = {key: next(iter(labels[key])) for key in sorted(labels) if len(labels[key]) == 1}
    days = [dates[code] for code in codes]
    return dict(available=bool(codes), source=SOURCE, as_of=min(days, default=None),
                through=max(days, default=None), codes=codes)


if __name__ == '__main__':
    print(json.dumps(industry_index(Path(sys.argv[1])), ensure_ascii=False, separators=(',', ':')))
