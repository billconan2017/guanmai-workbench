"""v9 A段 CLI：python -m app.cli derive --date YYYY-MM-DD [--range START END] [--periods 5m,15m] [--force]"""
from __future__ import annotations

import argparse
import json
import sys


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='app.cli')
    sub = parser.add_subparsers(dest='cmd', required=True)
    d = sub.add_parser('derive', help='重建 DuckDB 派生层')
    d.add_argument('--date')
    d.add_argument('--range', nargs=2, metavar=('START', 'END'))
    d.add_argument('--periods', default=None, help='逗号分隔，默认 5m,15m,30m,60m,1d')
    d.add_argument('--force', action='store_true')
    args = parser.parse_args(argv)
    if args.cmd != 'derive':
        parser.print_help()
        return 2
    from app.services import derive
    periods = tuple(args.periods.split(',')) if args.periods else derive.PERIODS
    pg = None
    try:
        import psycopg2
        from app.config import get_settings
        settings = get_settings()
        pg = psycopg2.connect(host=settings.pg_host, port=settings.pg_port,
                              user=settings.pg_user, dbname=settings.pg_database,
                              password=settings.pg_password or None)
    except Exception as exc:
        print(f'PG 连接不可用（{exc}），degraded 仅按 parquet 判定', file=sys.stderr)
    try:
        if args.range:
            out = derive.rebuild_range(args.range[0], args.range[1], periods,
                                       force=args.force, pg_conn=pg)
        elif args.date:
            out = derive.rebuild_day(args.date, periods, force=args.force, pg_conn=pg)
        else:
            print('需要 --date 或 --range', file=sys.stderr)
            return 2
    finally:
        if pg is not None:
            pg.close()
    print(json.dumps(out, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())