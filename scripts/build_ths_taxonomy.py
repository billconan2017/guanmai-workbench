#!/usr/bin/env python3
"""Build the whole-market stock -> Tonghuashun industry taxonomy snapshot.

Read-only against the legacy research DB (guanmai_reference); writes one atomic JSON
snapshot consumed by app.services.ths_taxonomy. No writes to the legacy DB.
The production timer also refreshes a separate display-only new-stock
supplement. Membership rows are dated by their source tables; the snapshot
records provenance so the UI can label the vintage instead of pretending it
is point-in-time data.

Levels follow THS industry-index conventions evidenced in the legacy catalog:
  881xxx = 二级行业 (90 boards, per-stock membership available)
  884xxx = 三级细分 (catalog + parent edges only; per-stock membership has no
           source yet, so it is exposed as catalog children, never invented)
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import psycopg2
import psycopg2.extras

DEFAULT_DSN = "host=localhost dbname=guanmai_reference"
DEFAULT_OUT = Path(os.environ.get("GUANMAI_STATE") or Path.home() / ".local/share/guanmai/postgres") / "reference/ths_taxonomy.json"
# Trading-channel style pseudo concepts are not themes; keep them out of tags.
CONCEPT_NOISE = {"融资融券", "沪股通", "深股通", "证金持股", "汇金持股", "转融券标的", "标准普尔", "富时罗素", "MSCI概念", "MSCI中国", "标普道琼斯A股"}
CODE_RE = re.compile(r"(\d{6})")


def asof_date(value):
    if value is None:
        return None
    if hasattr(value, "date"):
        return value.date().isoformat()
    return str(value)[:10]


def bare(value):
    m = CODE_RE.search(str(value or ""))
    return m.group(1) if m else None


def fetch(conn):
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("""SELECT board_code, board_name, stock_code, stock_name, member_source, updated_at
                   FROM ths_board_member_local WHERE index_type='行业指数' AND board_code ~ '^881'""")
    members = cur.fetchall()
    cur.execute("""SELECT board_name, stock_code, stock_name FROM ths_industry_member""")
    named = cur.fetchall()
    # Canonical 90-board vocabulary: the dated member table carries a few
    # renamed/extra boards; fold them onto the canonical name so one stock
    # never appears under two spellings of the same industry.
    canonical = {str(r["board_name"]).strip() for r in named}
    code_name = {}
    cur.execute("""SELECT DISTINCT board_code, board_name FROM ths_board_member_local
                   WHERE index_type='行业指数' AND board_code ~ '^881[0-9]{3}(\\.TI)?$'
                   ORDER BY board_code""")
    for r in cur.fetchall():
        # Bare 881xxx rows carry the canonical short name; .TI variants may
        # carry an older alias. Bare wins.
        raw = str(r["board_code"])
        board = raw.split(".")[0]
        if "." not in raw or board not in code_name:
            code_name[board] = str(r["board_name"]).strip()
    cur.execute("""SELECT parent_code, parent_name, child_code, child_name
                   FROM ths_industry_tree_local WHERE parent_name <> '' AND child_code LIKE '884%'""")
    edges = cur.fetchall()
    cur.execute("""SELECT code, name FROM ths_board_catalog_local
                   WHERE ths_layer='THS_L2_DETAIL' AND code LIKE '884%'""")
    catalog = cur.fetchall()
    cur.execute("""SELECT board_name, stock_code FROM ths_concept_member
                   WHERE board_type='概念指数'""")
    concepts = cur.fetchall()
    cur.execute("SELECT count(DISTINCT stock_code) AS n FROM ths_industry_member")
    named_count = cur.fetchone()["n"]
    cur.execute("SELECT max(updated_at) AS m FROM ths_board_member_local WHERE index_type='行业指数'")
    members_asof = cur.fetchone()["m"]
    return members, named, edges, catalog, concepts, members_asof, named_count, canonical, code_name


def build_snapshot(rows):
    members, named, edges, catalog, concepts, members_asof, named_count, canonical, code_name = rows
    stocks = {}

    def slot(code):
        return stocks.setdefault(code, {"code": code, "industry_code": None, "industry": None,
                                        "industry_source": None, "industry_asof": None, "concepts": []})

    # Priority 1: dated board-code membership (881 bare + .TI variants agree).
    for r in members:
        code = bare(r["stock_code"])
        board = str(r["board_code"] or "").split(".")[0]
        if not code or not re.fullmatch(r"881\d{3}", board):
            continue
        s = slot(code)
        stamp = asof_date(r["updated_at"])
        name = code_name.get(board) or str(r["board_name"]).strip()
        if s["industry_code"] is None or (stamp and s["industry_asof"] and stamp > s["industry_asof"]):
            s.update(industry_code=board, industry=name,
                     industry_source="ths_member",
                     industry_asof=stamp)
    # Priority 2: name-keyed membership fills stocks missing from the board table.
    name_code = {}
    for board, name in code_name.items():
        name_code.setdefault(name, board)
    for r in named:
        code = bare(r["stock_code"])
        if not code:
            continue
        s = slot(code)
        if s["industry_code"] is None:
            name = str(r["board_name"]).strip()
            s.update(industry=name, industry_code=name_code.get(name),
                     industry_source="ths_industry_member",
                     industry_asof=asof_date(members_asof))
    # Concepts: dedupe, drop channel noise, cap to keep screen payloads small.
    for r in concepts:
        code = bare(r["stock_code"])
        name = str(r["board_name"] or "").strip()
        if not code or not name or name in CONCEPT_NOISE:
            continue
        s = slot(code)
        if name not in s["concepts"] and len(s["concepts"]) < 8:
            s["concepts"].append(name)
    # Hierarchy: 881 -> 884 parent edges + full 884 catalog (orphans included).
    children = {}
    for e in edges:
        parent = str(e["parent_code"] or "").split(".")[0]
        child = str(e["child_code"] or "").split(".")[0]
        if not re.fullmatch(r"881\d{3}", parent) or not re.fullmatch(r"884\d{3}", child):
            continue
        children.setdefault(parent, []).append({"code": child, "name": str(e["child_name"]).strip()})
    linked = {c["code"] for v in children.values() for c in v}
    orphans = [{"code": str(c["code"]).split(".")[0], "name": str(c["name"]).strip()}
               for c in catalog if str(c["code"]).split(".")[0] not in linked]
    industries = {}
    for s in stocks.values():
        if s["industry"]:
            key = s["industry_code"] or s["industry"]
            entry = industries.setdefault(key, {"code": s["industry_code"], "name": s["industry"],
                                                "count": 0, "children": children.get(s["industry_code"] or "", [])})
            entry["count"] += 1
    snapshot = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {"db": "guanmai_reference", "members_asof": asof_date(members_asof),
                   "named_stocks": named_count,
                   "note": "881=同花顺二级行业(90板,个股成员)；884=三级细分(仅目录与父子边,个股三级成员无数据源,不虚构)"},
        "stocks": stocks,
        "industries": sorted(industries.values(), key=lambda x: -x["count"]),
        "detail_catalog": sorted(orphans, key=lambda x: x["code"]),
    }
    return snapshot


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dsn", default=os.environ.get("THS_TAXONOMY_DSN", DEFAULT_DSN))
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = ap.parse_args()
    conn = psycopg2.connect(args.dsn, connect_timeout=10)
    conn.set_session(readonly=True, autocommit=True)
    try:
        snapshot = build_snapshot(fetch(conn))
    finally:
        conn.close()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(args.out)
    stocks = snapshot["stocks"]
    classified = sum(1 for s in stocks.values() if s["industry"])
    print(json.dumps({"out": str(args.out), "stocks": len(stocks), "classified": classified,
                      "industries": len(snapshot["industries"]),
                      "detail_linked": sum(len(i["children"]) for i in snapshot["industries"]),
                      "detail_orphans": len(snapshot["detail_catalog"])}, ensure_ascii=False))
    if classified and args.out == DEFAULT_OUT and os.environ.get("GUANMAI_STATE"):
        # This is separate from the dated legacy reference used by scoring.
        # Keep the legacy build available if official coverage is unavailable.
        try:
            from refresh_classification import refresh
            result = refresh(use_official=True)
            print(json.dumps(result, ensure_ascii=False))
            if result["catalog"]["status"] in ("unavailable", "unexpected_gap_count"):
                return 2
        except Exception as exc:
            print("industry supplement failed: " + type(exc).__name__, file=sys.stderr)
            return 2
    return 0 if classified else 1


if __name__ == "__main__":
    sys.exit(main())
