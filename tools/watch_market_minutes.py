"""Record a finite live trading window from the local warehouse and HTTP API.

The process can be started ahead of a session. All snapshots and counts are
dated from the server; it never alters the clock, triggers collection or trades.
"""
import argparse
import asyncio
import json
from datetime import datetime, timedelta
from math import ceil
from pathlib import Path
from urllib.request import urlopen

from verify_market_minutes import inspect, SH
from app.database import engine


def get_local(url):
    with urlopen(url, timeout=12) as resp:
        return json.load(resp)


def write_json(path, value):
    tmp=path.with_suffix(".pending")
    tmp.write_text(json.dumps(value,ensure_ascii=False,default=str,indent=2))
    tmp.replace(path)


def fresh_count(row):
    n = row.get('fresh_n')
    return n if type(n) is int and n >= 0 else None


def coverage_counts(samples):
    counts=[n for row in samples if (n := fresh_count(row)) is not None]
    return {'sampled':len(samples),'valid':len(counts),'at_least_4500':sum(n>=4500 for n in counts),
            'between_1000_and_4499':sum(1000<=n<4500 for n in counts),
            'below_1000':sum(n<1000 for n in counts),'zero':sum(n==0 for n in counts),
            'unknown':len(samples)-len(counts)}


def sample_time(row):
    # The lightweight endpoint and /screen share latest_coverage; use the
    # server's measurement time, or the request time to locate failed samples.
    try:
        time = datetime.fromisoformat(row.get('as_of') or row['checked_at'])
        return time if time.tzinfo is not None else None
    except (ValueError, KeyError, TypeError):
        return None


def window_verdict(samples, start, end, interval):
    expected = ceil((end - start).total_seconds() / interval)
    step = timedelta(seconds=interval)
    observations = sorted(((at, fresh_count(row)) for row in samples
                           if (at := sample_time(row)) and start <= at < end), key=lambda pair: pair[0])
    slots = {(at - start) // step for at, _ in observations}
    missing = [(start + i * step).isoformat() for i in range(expected) if i not in slots]
    unplaced = len(samples) - len(observations)
    screen_checks = [row['screen_check'] for row in samples if 'screen_check' in row]
    uncertain_screen = [r for r in screen_checks if fresh_count(r) is None or not (
                        (at := sample_time(r)) and start <= at < end)]
    checked_screen = [(at, fresh_count(r)) for r in screen_checks if fresh_count(r) is not None
                      and (at := sample_time(r)) and start <= at < end]
    all_values = sorted(observations + checked_screen, key=lambda pair: pair[0])
    unknown = [at.isoformat() for at, n in observations if n is None]
    zero = [at.isoformat() for at, n in all_values if n == 0]
    first = next((at for at, n in all_values if n is not None and n >= 4500), None)
    dropped = [at.isoformat() for at, n in all_values if first and at > first and n is not None and n < 4500]
    separations = [(b[0] - a[0]).total_seconds() for a, b in zip(observations, observations[1:])]
    max_gap = max(separations, default=0)
    # Every planned slot must be covered. Independently catch a late-in-one-slot,
    # early-in-another pattern that leaves a long unobserved span.
    gap_limit = 1.5 * interval
    complete = bool(observations and not missing and not unplaced and max_gap <= gap_limit)
    return dict(expected_slots=expected, observed_slots=len(slots), missing_slots=missing,
                start_delay_seconds=(observations[0][0] - start).total_seconds() if observations else None,
                end_lag_seconds=(end - observations[-1][0]).total_seconds() if observations else None,
                largest_gap_seconds=max_gap if observations else None, allowed_gap_seconds=gap_limit,
                unknown_at=unknown, unplaced_samples=unplaced, sampling_complete=complete,
                first_at_least_4500_at=first.isoformat() if first else None, zero_at=zero,
                below_4500_after_first_at=dropped, any_observed_zero=bool(zero),
                dropped_after_first=bool(dropped) if first else None,
                unknown_screen_checks=len(uncertain_screen),
                sustained_4500=complete and not uncertain_screen and all(n is not None and n >= 4500 for _, n in all_values))


def actual_window_streak(minutes, start, end):
    streak = []
    previous = None
    for minute in minutes:
        at = datetime.fromisoformat(minute['minute'])
        if not start <= at < end or at + timedelta(minutes=1) > end:
            continue
        if previous is None or at - previous != timedelta(minutes=1) or minute['valid_a_shares'] < 4500:
            streak.clear()
        if minute['valid_a_shares'] >= 4500:
            streak.append(minute)
            if len(streak) == 3:
                return streak
        previous = at
    return []


async def capture(start, end, interval, base, output):
    output.mkdir(parents=True,exist_ok=True)
    while (delay := (start-datetime.now(SH)).total_seconds())>0:
        await asyncio.sleep(min(delay,60))
    session="pm" if start.hour>=13 else "am"
    key="下午" if session=="pm" else "上午实时"
    data={"start":start.isoformat(),"end":end.isoformat(),"samples":[],
          "screen_first_fresh":None,"capture_completed":False}
    path=output/(key+"开盘跟踪.json")
    if path.is_file():
        saved = json.loads(path.read_text())
        if (saved.get('start'), saved.get('end'), saved.get('interval_seconds', interval)) != (data['start'], data['end'], interval):
            raise ValueError(f'该报告已记录另一个观测窗口：{path}')
        data['samples'] = saved['samples']
        data['screen_first_fresh'] = saved.get('screen_first_fresh')
    data['interval_seconds'] = interval
    step = timedelta(seconds=interval)
    attempted_slots = {(at-start)//step for row in data['samples'] if (at:=sample_time(row)) and start<=at<end}
    while (now:=datetime.now(SH)) < end:
        slot = (now - start) // step
        next_at = min(start + (slot + 1) * step, end)
        if slot in attempted_slots:
            await asyncio.sleep(max(0, (next_at - datetime.now(SH)).total_seconds()))
            continue
        attempted_slots.add(slot)
        point={"checked_at":now.isoformat()}
        try:
            url=base+"/api/workbench/market-minute-coverage?day="+str(start.date())
            cov=await asyncio.to_thread(get_local,url)
            point.update(cov)
            if (fresh_count(cov) or 0)>=4500 and not data["screen_first_fresh"]:
                point["screen_check"] = {"checked_at":datetime.now(SH).isoformat()}
                screen=await asyncio.to_thread(get_local,base+"/api/workbench/screen?phase=live&day="+str(start.date()))
                confirmed=screen.get("market_minute_coverage") or {}
                point["screen_check"].update(confirmed)
                stamp = sample_time(confirmed)
                if (fresh_count(confirmed) or 0)>=4500 and stamp and start <= stamp < end:
                    data["screen_first_fresh"]=confirmed
        except (OSError,ValueError) as exc:
            point["error"]=type(exc).__name__
        data["samples"].append(point)
        data["coverage_counts"]=coverage_counts(data["samples"])
        write_json(path,data)
        await asyncio.sleep(max(0, (next_at - datetime.now(SH)).total_seconds()))
    check=None
    for attempt in range(3):
        try:
            check=await inspect(start.date(),session,base)
            write_json(output/(key+"分钟实测.json"),check)
            break
        except (OSError, ValueError, TimeoutError) as error:
            data["final_read_error"]=type(error).__name__
            if attempt<2:
                await asyncio.sleep(2)
    if check is not None:
        data.pop("final_read_error",None)
    data["capture_completed"]=True
    data["coverage_counts"] = coverage_counts(data["samples"])
    data["three_consecutive"] = actual_window_streak(check['minutes'], start, end) if check else []
    data["window"] = window_verdict(data['samples'], start, end, interval)
    # Preserve the original first-positive evidence alongside the strict window verdict.
    confirmation = data["screen_first_fresh"] or {}
    confirmed_at = sample_time(confirmation)
    data["screen_reached_4500_once"] = bool(confirmed_at and start <= confirmed_at < end
                                            and (fresh_count(confirmation) or 0) >= 4500)
    data["passes_4500_screen"] = data["screen_reached_4500_once"] and data["window"]["sustained_4500"]
    write_json(path,data)
    await engine.dispose()
    if session=="pm":
        summary_path=output/"实测.json"
        summary=json.loads(summary_path.read_text()) if summary_path.exists() else {}
        summary["afternoon"]={
            "start":data["start"], "end":data["end"], "completed":True,
            "samples":len(data["samples"]), "screen_first_fresh":data["screen_first_fresh"],
            "coverage_counts":data["coverage_counts"], "window":data["window"],
            "passes_4500_screen":data["passes_4500_screen"], "screen_reached_4500_once":data["screen_reached_4500_once"],
            "first_three_consecutive":data["three_consecutive"],
            "final_read_error":data.get("final_read_error"), "details":path.name,
        }
        write_json(summary_path,summary)
    return bool(check and data["three_consecutive"] and data["passes_4500_screen"])


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start",required=True,help="Asia/Shanghai YYYY-MM-DDTHH:MM:SS")
    parser.add_argument("--minutes",type=int,default=15)
    parser.add_argument("--interval",type=int,default=15)
    parser.add_argument("--base",default="http://127.0.0.1:8899")
    parser.add_argument("--output",required=True,type=Path)
    a=parser.parse_args()
    if a.interval<5 or a.minutes<1:
        parser.error("interval must be at least 5 seconds, duration at least 1 minute")
    s=datetime.fromisoformat(a.start)
    s=s.replace(tzinfo=SH) if s.tzinfo is None else s.astimezone(SH)
    passed=asyncio.run(capture(s,s+timedelta(minutes=a.minutes),a.interval,a.base.rstrip("/"),a.output))
    raise SystemExit(0 if passed else 1)
