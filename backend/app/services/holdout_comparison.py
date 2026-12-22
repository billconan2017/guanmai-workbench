"""Read-only data gate and paired out-of-sample comparison.

Each study contains two independently produced net-of-cost daily equity curves.
Only archived evidence is read. There is no optimizer, simulated execution,
account access or strategy selection here. See --holdout-schema in the CLI.
"""
import asyncio
from datetime import date, datetime, time
import hashlib
import json
from math import fsum, isfinite
import os
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from app.services.market_session import stored_calendar
from app.services.strict_replay import visibility
from app.services.data_quality_gate import SH, GATE_TITLES, check_drill, instant, report_view

# Mirror the published acceptance contract in tools/audit_data_gate.py, including a2.
START = "2026-12-11"
TARGETS = {
    "a": "有行分钟 ≥238/240",
    "a2": "新行情分钟 ≥120/240",
    "b": "所有候选截至收盘完整桶 ≥46/48",
    "c": "全市场覆盖 ≥5000 只的分钟 ≥228/240",
    "d": "实盘断流 ≥180 秒，冷却调用 0 次，恢复 ≤60 秒且 ≥4500 只，页面与横幅通过",
    "e": "本交易日全市场日线与候选日线视图均 100%",
}
FIELDS = {
    "a": ("with_rows", "denominator"),
    "a2": ("new_minutes", "denominator"),
    "b": ("passing_codes", "denominator", "min_complete", "buckets_per_day"),
    "c": ("minutes_5000", "denominator", "pct_full_day"),
    "d": ("source", "cooldown_window_seconds", "upstream_calls_during_cooldown",
          "recovery_seconds", "recovery_fresh_n", "remote_recovery_verified", "checks"),
    "e": ("target", "daily_verified", "denominator", "verified_views", "candidate_views_tested"),
}


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo:
            return parsed.astimezone(SH)
    except (TypeError, ValueError):
        return None


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def matches(day, key, metric):
    if key == "d":
        if not isinstance(metric["checks"], dict):
            return False
        return check_drill(date.fromisoformat(day), {**metric, "day": day,
                           "recovery_source": metric["source"]})["pass"]
    if not all(type(v) is int for k, v in metric.items() if k not in ("target", "pct_full_day")):
        return False
    total = metric["denominator"]
    if key == "e":
        return (metric["target"] == day and metric["daily_verified"] == total > 0
                and metric["verified_views"] == metric["candidate_views_tested"] > 0)
    if key == "b":
        return (metric["passing_codes"] == total > 0 and metric["buckets_per_day"] == 48
                and 46 <= metric["min_complete"] <= 48)
    return total == 240 and {"a": 238, "a2": 120, "c": 228}[key] <= metric[FIELDS[key][0]] <= total


def inspect_day(row, published):
    day = row["day"]
    expected_cutoff = instant(date.fromisoformat(day), 15)
    missing, failed, actual = [], [], {}
    if not (row.get("closed") is True and row.get("elapsed_minutes") == 240
            and timestamp(row.get("as_of")) == expected_cutoff <= published):
        missing.append("完整收盘记录")
    for key in GATE_TITLES:
        metric = row.get("checks", {}).get(key) or {}
        values = {field: metric.get(field) for field in FIELDS[key]}
        actual[key] = values
        if metric.get("pass") is None or None in values.values():
            missing.append(key)
        elif metric["pass"] is not True or not matches(day, key, values):
            failed.append(key)
    passed = row.get("pass") is True and not failed and not missing
    return dict(day=day, passed=passed, missing=missing, failed=failed, actual=actual)


def check(report, calendar, day, as_of):
    anchor = day.isoformat()
    sessions = sorted({d for d in calendar if d <= anchor and date.fromisoformat(d).weekday() < 5})
    expected = sessions[-3:]
    reasons = []
    data = dict(anchor=anchor, as_of=as_of.isoformat(), gate_start=START, expected=expected,
                calendar_sha256=digest(sessions), targets=TARGETS, report_sha256=None,
                report_at=report.get("as_of"), days=[], blockers=reasons, passing_days=0, frozen=True)
    if len(expected) != 3 or expected[-1] != anchor:
        reasons.append("交易日历不足或锚定日非交易日")
    published = timestamp(report.get("as_of"))
    if not published or published > as_of or report.get("anchor") != anchor:
        reasons.append("截止时间前无有效同日门槛报告")
        return data
    rows = report.get("days", [])
    data["report_sha256"] = digest(report)
    if [r.get("day") for r in rows] != expected or reasons:
        reasons.append("报告日期与连续三个交易日不符")
        return data
    for row in rows:
        if row["day"] < START:
            data["days"].append(dict(day=row["day"], status="计入期前"))
        else:
            result = inspect_day(row, published)
            data["days"].append(result)
            data["passing_days"] += int(result["passed"])
    if data["passing_days"] != 3:
        reasons.append("计入期内不足连续三个交易日逐项通过")
    if report.get("three_days_pass") is not True or report.get("passing_days") != 3:
        reasons.append("正式报告未通过")
    data["frozen"] = bool(reasons)
    return data


Version = Annotated[str, Field(min_length=1, max_length=128, pattern=r'\S')]
Origin = Literal["pg_evidence", "collector", "liangmai", "datahub"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class DailyMark(Contract):
    """单日组合收盘净值。空仓日也须保留。信号及估值各自提供真实收件凭据。"""

    day: date
    decision_at: AwareDatetime
    business_time: AwareDatetime = Field(description="该次决策最后一个已完成输入的业务时刻")
    first_available_at: AwareDatetime = Field(description="所有决策输入均已收到的时刻")
    evidence_kind: Literal["receipt"]
    origin: Origin
    close_received_at: AwareDatetime
    close_kind: Literal["receipt"]
    close_origin: Origin
    nav: float = Field(ge=0, strict=True, description="扣除费用与滑点后的收盘权益，元，无外部入金出金")


class ClosedTrade(Contract):
    """同一笔入场的分次卖出合并一行，按最终平仓时刻排序，净额含双边费用和滑点。"""

    code: str = Field(pattern=r"^[0-9]{6}$")
    entry_at: AwareDatetime
    exit_at: AwareDatetime
    received_at: AwareDatetime
    evidence_kind: Literal["receipt"]
    origin: Origin
    net_pnl_yuan: float


class Curve(Contract):
    version: Version = Field(description="冻结的代码与参数版本")
    complete: Literal[True]
    curve: list[DailyMark] = Field(min_length=1)
    trades: list[ClosedTrade] | None = None


class Holdout(Contract):
    """两版共享评估条件，训练标签全部结束后锁定。留出期每个交易日必须有两份净值。"""

    mode: Literal["strict"]
    as_of: AwareDatetime = Field(description="同日实际研究截止时间，必须带时区")
    data_version: Version
    universe_version: Version
    cost_version: Version
    initial_cash: float = Field(gt=0, strict=True)
    training_through: date = Field(description="训练样本最后一笔标签结束日期，包含顺延的退出")
    frozen_at: AwareDatetime = Field(description="两个版本和完整留出区间共同锁定时刻，早于留出首日")
    start: date
    end: date
    baseline: Curve
    candidate: Curve


class InvalidSample(ValueError):
    pass


def _closed_trades(curve, cash, deadline):
    stats = dict(trade_count=None, win_rate_pct=None, payoff_ratio=None,
                 expectancy_yuan=None, max_loss_streak=None)
    if curve.trades is None:
        return stats, None
    days = {m.day: m for m in curve.curve}
    entries = set()
    pnl = []
    previous_exit = None
    longest = streak = 0
    for trade in curve.trades:
        entry, exit_at = trade.entry_at.astimezone(SH), trade.exit_at.astimezone(SH)
        start, end = entry.date(), exit_at.date()
        key = (trade.code, entry)
        if (start not in days or end not in days or not start < end
                or not days[start].decision_at <= entry <= instant(start, 15)
                or not instant(end, 9, 15) <= exit_at <= instant(end, 15)
                or not exit_at <= trade.received_at <= deadline):
            raise InvalidSample("平仓跨窗、违反 T+1 或成交凭据晚到")
        if key in entries or (previous_exit and exit_at < previous_exit):
            raise InvalidSample("重复入场或平仓次序错误")
        previous_exit = exit_at
        entries.add(key)
        pnl.append(trade.net_pnl_yuan)
        streak = streak + 1 if trade.net_pnl_yuan < 0 else 0
        longest = max(longest, streak)
    total = fsum(pnl)
    if not pnl and any(mark.nav != cash for mark in curve.curve):
        raise InvalidSample("空仓样本与净值变化不符")
    if abs(total - (curve.curve[-1].nav - cash)) > .01:
        raise InvalidSample("逐笔净额与净值未对平")
    stats["trade_count"] = len(pnl)
    if pnl:
        gains, losses = [x for x in pnl if x > 0], [-x for x in pnl if x < 0]
        stats.update(win_rate_pct=round(100 * len(gains) / len(pnl), 4),
                     expectancy_yuan=round(total / len(pnl), 4), max_loss_streak=longest)
        if gains and losses:
            stats["payoff_ratio"] = round((fsum(gains) / len(gains)) / (fsum(losses) / len(losses)), 6)
    return stats, entries


def _measure(curve, dates, cash, deadline):
    if [m.day for m in curve.curve] != dates:
        raise InvalidSample("两版须逐日覆盖同一留出期，不可重复或跳日")
    peak, drawdown = cash, 0.
    monthly = {}
    for mark in curve.curve:
        decision = mark.decision_at.astimezone(SH)
        close = instant(mark.day, 15)
        if not (decision.date() == mark.day and decision <= close <= mark.close_received_at <= deadline):
            raise InvalidSample("决策或收盘估值时点越界")
        signal = dict(business_time=mark.business_time, first_available_at=mark.first_available_at,
                      origin=mark.origin, evidence_kind=mark.evidence_kind)
        if (mark.business_time > mark.first_available_at
                or not visibility(signal, decision, interval_minutes=0)["visible"]):
            raise InvalidSample("决策时点尚未收到全部输入")
        monthly[mark.day.strftime("%Y-%m")] = mark.nav
        peak = max(peak, mark.nav)
        drawdown = max(drawdown, (1 - mark.nav / peak) * 100)
    net = (curve.curve[-1].nav / cash - 1) * 100
    previous = cash
    wins = 0
    for value in monthly.values():
        wins += value > previous
        previous = value
    stats, entries = _closed_trades(curve, cash, deadline)
    if not isfinite(net) or not isfinite(stats["payoff_ratio"] or 0):
        raise InvalidSample("样本数值越界")
    return dict(version=curve.version, net_return_pct=round(net, 6), max_drawdown_pct=round(drawdown, 6),
                profitable_month_pct=round(100 * wins / len(monthly), 4), **stats), entries


def _verify_earlier_sessions(days, gate, deadline):
    # The latest three certified sessions may cover only the tail of a long
    # holdout. A green anchor does not certify the rest of the input window.
    proven = set(gate["expected"])
    for session in reversed(days):
        if session.isoformat() in proven:
            continue
        if session.isoformat() < START:
            raise InvalidSample("留出期包含门槛计入期前的交易日")
        report = report_view(session)
        published = timestamp(report.get("as_of"))
        if published and published <= deadline and report.get("anchor") == session.isoformat():
            for row in report["days"]:
                if START <= row["day"] <= session.isoformat() and inspect_day(row, published)["passed"]:
                    proven.add(row["day"])
        if session.isoformat() not in proven:
            raise InvalidSample("留出期存在未达标或无收盘凭据的交易日")


def _paired(sample, calendar, day, cutoff, gate):
    report_at = timestamp(gate["report_at"])
    deadline = sample.as_of.astimezone(SH)
    if deadline.date() != day or not report_at <= deadline <= cutoff:
        raise InvalidSample("样本截止时间与门槛报告或查询时间不符")
    if not (instant(sample.training_through, 15) <= sample.frozen_at < instant(sample.start, 0)
            and sample.start <= sample.end <= day):
        raise InvalidSample("训练标签、版本冻结或留出期跨窗")
    if sample.baseline.version == sample.candidate.version:
        raise InvalidSample("对照版本相同")
    days = sorted({date.fromisoformat(d) for d in calendar if sample.start.isoformat() <= d <= sample.end.isoformat()
                   and date.fromisoformat(d).weekday() < 5})
    if not days or days[0] != sample.start or days[-1] != sample.end:
        raise InvalidSample("留出区间缺少交易日历")
    _verify_earlier_sessions(days, gate, deadline)
    baseline, base_entries = _measure(sample.baseline, days, sample.initial_cash, deadline)
    candidate, alternative_entries = _measure(sample.candidate, days, sample.initial_cash, deadline)
    if base_entries != alternative_entries:
        raise InvalidSample("两版逐笔入场集合不一致")
    return dict(start=sample.start.isoformat(), end=sample.end.isoformat(), sample_count=len(days),
                baseline=baseline, candidate=candidate, data_version=sample.data_version,
                universe_version=sample.universe_version, cost_version=sample.cost_version,
                delta_net_pp=round(candidate["net_return_pct"] - baseline["net_return_pct"], 6),
                delta_drawdown_pp=round(candidate["max_drawdown_pct"] - baseline["max_drawdown_pct"], 6))


def _evaluate(day, cutoff, calendar, source):
    result = dict(day=day.isoformat(), as_of=cutoff.isoformat(), passing_days=0, required_days=3,
                  blockers=[], failed=[], metrics=None, automatic_activation=False)
    try:
        gate = check(report_view(day), calendar, day, cutoff)
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        return dict(result, status="frozen", blockers=["三日门槛凭据无法核验"])
    result.update(passing_days=gate["passing_days"], report_sha256=gate["report_sha256"],
                  calendar_sha256=gate["calendar_sha256"])
    failures = {key for row in gate["days"] for field in ("missing", "failed") for key in row.get(field, [])}
    result["failed"] = [title for key, title in GATE_TITLES.items() if key in failures]
    if gate["frozen"]:
        return dict(result, status="frozen", blockers=gate["blockers"])
    try:
        raw = source.read_bytes()
        sample = Holdout.model_validate_json(raw)
        metrics = _paired(sample, calendar, day, cutoff, gate)
    except FileNotFoundError:
        return dict(result, status="missing", blockers=["尚无配对样本外回执"])
    except InvalidSample as exc:
        return dict(result, status="invalid", blockers=[str(exc)])
    except (OSError, OverflowError, TypeError, KeyError, AttributeError, ValueError):
        return dict(result, status="invalid", blockers=["回执不完整或缺少严格收件凭据"])
    return dict(result, status="ready", metrics=metrics, as_of=sample.as_of.astimezone(SH).isoformat(),
                sample_sha256=hashlib.sha256(raw).hexdigest())


async def comparison(day: str, *, as_of=None, source=None) -> dict:
    """HTTP supplies only day. CLI may narrow the read cutoff and supply a local file.

    The read ceiling never replaces the mandatory as_of embedded in the study.
    """
    target = date.fromisoformat(day)
    now = datetime.now(SH)
    cutoff = min(now, datetime.combine(target, time.max, SH))
    if as_of is not None:
        if not as_of.tzinfo or as_of > now:
            raise ValueError("截止时间必须带时区且不晚于当前时间")
        cutoff = min(cutoff, as_of.astimezone(SH))
    root = Path(os.environ.get("GUANMAI_HOLDOUT_ROOT", Path.home() / ".local/share/guanmai/warehouse/holdout"))
    path = source if source is not None else root / (target.isoformat() + ".json")
    try:
        calendar = await stored_calendar()
    except (SQLAlchemyError, OSError):
        calendar = []
    return await asyncio.to_thread(_evaluate, target, cutoff, calendar, path)
