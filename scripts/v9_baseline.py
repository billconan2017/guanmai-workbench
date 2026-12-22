"""v9 〇段施工前基线存档（只读）。

产出 data/research/v9_baseline_20261218.json：
  * /health 全文
  * 23 张核心表逐表 count(*) + 顺序哈希（md5(string_agg(md5(row::text), ',' ORDER BY pk))）
    —— 仓库此前无「23 张核心表」定义，本清单在此写死并注明理由：
    行情/证据/观测/调度/模拟决策全链 23 张；其余 18 张为兼容空壳表或版本表，
    全量 41 张的 count 一并记录备查。
  * warehouse chart_bars 分区清单
  * 3 只股票（含 1 只当日活跃股）当日 1m(trend)/5m K线 API 耗时（curl time_total ×3 取中位数）
  * 口径对账基线：同一时刻「今日总览」(mood-snapshot) 与「标的工作台」(screen) 的
    上涨/下跌/平盘原始响应 + 计算代码路径（I 段对照物证）
只读，不写任何业务表。
"""
import hashlib
import json
import os
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg2

SH = ZoneInfo("Asia/Shanghai")
REPO = Path(__file__).resolve().parents[1]
SOCKET = str(Path.home()/".local/share/guanmai/postgres/socket")
DAY = "2026-12-18"
OUT = REPO / "data/research/v9_baseline_20261218.json"
RAW = REPO / "data/research/v9_baseline_raw"

# 23 张核心表：行情分钟/校准、证据与历史、观测与回执、报价与脉冲、任务与调度、
# 竞价轮次、模拟决策全链、选股样本、缺口台账、情绪兼容表。
CORE_TABLES = [
    "wb_market_minute", "wb_market_minute_calibration",
    "wb_evidence", "wb_evidence_history",
    "wb_feed_observation", "wb_feed_receipt",
    "wb_quote_observations", "wb_tick_pulse",
    "wb_jobs", "wb_schedule_runs",
    "wb_auction_poll_days", "wb_auction_poll_rounds",
    "wb_paper_batches", "wb_paper_events", "wb_paper_signals",
    "wb_plans", "wb_selection_closes", "wb_selection_samples",
    "wb_sim_account", "wb_sim_audit", "wb_sim_days",
    "data_gaps", "emotion_cycle",
]


def connect():
    return psycopg2.connect(host=SOCKET, port=55440, user=os.environ.get('PG_USER') or os.environ['USER'], dbname="postgres")


def pk_columns(cur, table):
    cur.execute("""
        SELECT a.attname
        FROM pg_index i
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
        WHERE i.indrelid = %s::regclass AND i.indisprimary
        ORDER BY array_position(i.indkey, a.attnum)
    """, (table,))
    return [r[0] for r in cur.fetchall()]


def table_hash(cur, table):
    pk = pk_columns(cur, table)
    order = ", ".join(f'"{c}"' for c in pk) if pk else "t::text"
    cur.execute(f"SELECT count(*) FROM {table} t")
    count = cur.fetchone()[0]
    cur.execute(
        f"SELECT md5(coalesce(string_agg(md5(t::text), ',' ORDER BY {order}), '')) FROM {table} t")
    digest = cur.fetchone()[0]
    return {"count": count, "ordered_hash": digest, "pk": pk}


def curl_median(url, n=3):
    times = []
    for _ in range(n):
        out = subprocess.run(
            ["curl", "-s", "-o", "/dev/null", "-w", "%{time_total}", url],
            capture_output=True, text=True, timeout=120)
        times.append(float(out.stdout.strip()))
    return {"url": url, "times_s": times, "median_s": statistics.median(times)}


def fetch_json(url):
    out = subprocess.run(["curl", "-s", url], capture_output=True, text=True, timeout=180)
    return json.loads(out.stdout)


def main():
    RAW.mkdir(parents=True, exist_ok=True)
    reuse = "--reuse-hashes" in sys.argv and OUT.exists()
    prior = json.loads(OUT.read_text()) if reuse else {}
    baseline = {"captured_at": datetime.now(SH).isoformat(), "day": DAY,
                "head": subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO,
                                       capture_output=True, text=True).stdout.strip()}
    baseline["health"] = fetch_json("http://127.0.0.1:8899/api/health")
    pid = subprocess.run(["pgrep", "-f", "uvicorn app.main:app"],
                         capture_output=True, text=True).stdout.split()[0]
    status = Path(f"/proc/{pid}/status").read_text()
    baseline["uvicorn"] = {"pid": int(pid),
                           "rss_kb": int(next(l.split()[1] for l in status.splitlines()
                                              if l.startswith("VmRSS")))}

    conn = connect()
    conn.set_session(readonly=True, autocommit=True)
    cur = conn.cursor()
    cur.execute("SET statement_timeout = 0")
    cur.execute("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename")
    all_tables = [r[0] for r in cur.fetchall()]
    baseline["core_tables_definition"] = {
        "note": "仓库无既有23张核心表定义；本清单由 v9 基线脚本写死（行情/证据/观测/调度/模拟决策全链）。其余为兼容空壳或版本表。",
        "tables": CORE_TABLES}
    if reuse:
        # 采集器 15s 节拍仍在写观测表；哈希以 17:21 首次冻结为准，避免漂移。
        baseline["tables"] = prior["tables"]
        baseline["hashes_frozen_at"] = prior["captured_at"]
        print("reuse frozen hashes from", prior["captured_at"], flush=True)
    else:
        baseline["tables"] = {}
        for t in CORE_TABLES:
            t0 = time.time()
            baseline["tables"][t] = table_hash(cur, t)
            print(f"hash {t}: count={baseline['tables'][t]['count']} "
                  f"hash={baseline['tables'][t]['ordered_hash'][:12]}… {time.time()-t0:.1f}s", flush=True)
        baseline["hashes_frozen_at"] = baseline["captured_at"]
    baseline["all_table_counts"] = {}
    for t in all_tables:
        cur.execute(f"SELECT count(*) FROM {t}")
        baseline["all_table_counts"][t] = cur.fetchone()[0]
    conn.close()

    bars = Path.home() / ".local/share/guanmai/warehouse/chart_bars"
    parts = sorted(p.name for p in bars.iterdir() if p.name.startswith("date="))
    baseline["chart_bars_partitions"] = {"count": len(parts), "dirs": parts}

    # 当日活跃股取证：从今日涨停/候选池取一只 + 600519 + 000001
    screen = fetch_json(f"http://127.0.0.1:8899/api/live/screen?day={DAY}&phase=live&view=full")
    (RAW / "screen_full.json").write_text(json.dumps(screen, ensure_ascii=False))
    rows = screen.get("rows") or []
    active = next((r["code"] for r in rows if r.get("in_pool")), None) or \
        (rows[0]["code"] if rows else "000837")
    codes = list(dict.fromkeys([active, "600519", "000001"]))
    baseline["timing"] = {"active_code": active, "codes": codes, "runs": []}
    for code in codes:
        for period in ("trend", "5m"):
            url = (f"http://127.0.0.1:8899/api/workbench/chart-period/{code}"
                   f"?period={period}&day={DAY}&view=latest")
            baseline["timing"]["runs"].append({"code": code, "period": period,
                                               **curl_median(url)})
            print(f"timing {code} {period}: {baseline['timing']['runs'][-1]['median_s']}s", flush=True)

    # I 段口径对账物证：同一时刻抓两页原始响应。
    # 今日总览(OverviewSummary→MarketMood)真实宽度端点 = /api/review/market-mood
    # (market_mood.py summarize/report)；mood-snapshot 是盘口股池面板，另存旁证。
    mood = fetch_json(f"http://127.0.0.1:8899/api/review/market-mood?day={DAY}")
    (RAW / "market_mood.json").write_text(json.dumps(mood, ensure_ascii=False))
    panel = fetch_json(f"http://127.0.0.1:8899/api/live/mood-snapshot?day={DAY}")
    (RAW / "mood_snapshot.json").write_text(json.dumps(panel, ensure_ascii=False))
    review = fetch_json(f"http://127.0.0.1:8899/api/review/daily-review?day={DAY}")
    (RAW / "daily_review.json").write_text(json.dumps(review, ensure_ascii=False))
    sample = mood.get("sample")
    baseline["breadth_reconciliation"] = {
        "captured_at": datetime.now(SH).isoformat(),
        "overview_mood": {
            "endpoint": f"/api/review/market-mood?day={DAY}",
            "code_path": "backend/app/services/market_mood.py:summarize (quotes 过滤: 6位代码+前缀00/30/60/68/43/83/87/88/92+源日期==day+pct非空+价格>0剔停牌+basic_stock_list身份核验; up=p>0, down=p<0, 平盘隐含于sample不单列)",
            "up": mood.get("up"), "down": mood.get("down"),
            "flat_implied": sample - (mood.get("up") or 0) - (mood.get("down") or 0)
            if sample is not None else None,
            "sample": sample, "breadth_pct": mood.get("breadth"),
        },
        "screen_workbench": {
            "endpoint": f"/api/live/screen?day={DAY}&phase=live&view=full",
            "code_path": "backend/app/services/workbench.py:build→_score_screen (:353 market.up/down = 候选rows池按 pct_chg>0/<0 计数, or 0 把 None 当平盘; UI小字'本批股票快照统计'; 平盘不显示)",
            "up": (screen.get("market") or {}).get("up"),
            "down": (screen.get("market") or {}).get("down"),
            "flat": None,
            "total_rows": screen.get("total"),
        },
        "review_breadth": {
            "endpoint": f"/api/review/daily-review?day={DAY}",
            "code_path": "backend/app/services/review_service.py:309 (SQL COUNT CASE pct_chg>0/<0/=0 → up_count/down_count/flat_count); daily-review 顶层 market 仅 limit_up/broken/sectors",
            "market": review.get("market"),
        },
        "raw_files": ["data/research/v9_baseline_raw/market_mood.json",
                      "data/research/v9_baseline_raw/mood_snapshot.json",
                      "data/research/v9_baseline_raw/screen_full.json",
                      "data/research/v9_baseline_raw/daily_review.json"],
    }
    OUT.write_text(json.dumps(baseline, ensure_ascii=False, indent=1))
    print("BASELINE_WRITTEN", OUT, OUT.stat().st_size, "bytes")


if __name__ == "__main__":
    sys.exit(main())
