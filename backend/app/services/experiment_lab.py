"""Read-only research catalogue and local, pre-registered, paired experiments.

The CLI exclusively publishes plans and independently produced receipts. The
web process has no execution or publication path. Archive metadata is never
admitted as out-of-sample evidence, even after the data gate turns green.
"""
import asyncio
from collections import defaultdict
from datetime import date, datetime, time
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, ValidationError, model_validator
from sqlalchemy.exc import SQLAlchemyError

from app.services import holdout_comparison as paired
from app.services.data_quality_gate import SH, instant
from app.services.market_session import stored_calendar


PROJECT = Path(__file__).resolve().parents[3]
ARCHIVE = PROJECT / "data/research"
WALKFORWARD_SCRIPT = PROJECT / "scripts/optimize_strategy_walkforward.py"
# Only known formats. Do not traverse arbitrary research exports, databases or
# filenames supplied by an input document. Never send raw records to the API.
TITLES = {
    "strategy_walkforward": ("滚动训练与季度验证", "loss-review-walkforward-v1"),
    "portfolio_v4": ("组合持仓", "portfolio-v4"),
    "short_monthly_v5": ("短线月度稳定性", "short-monthly-v5"),
    "extended_holds_v6": ("延长持有与动态退出", "extended-holds-v6"),
    "market_confirm_v3": ("市场广度与板块确认", "market-confirm-v3"),
    "five_day_exits": ("五日退出路径", "five-sellable-days-v2"),
    "hot_sector_exits": ("热点板块延续", "hot-sector-observation-v1"),
    "limit_lhb_hold_study": ("涨停与龙虎榜持有期", "limit-lhb-hold-study-v1"),
    "morning_setup_audit": ("早盘形态覆盖", "cash-morning-v2"),
    "context_timeline_replay": ("历史快照逐时回放", "context-limit-v1"),
}
INPUTS = {
    "strategy_walkforward": "expanded_strategy_sample",
    "portfolio_v4": "market_confirm_v3", "short_monthly_v5": "market_confirm_v3",
    "extended_holds_v6": "market_confirm_v3", "hot_sector_exits": "expanded_strategy_sample",
    "five_day_exits": "expanded_strategy_sample",
}
INVALID = (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, IndexError)


def _root():
    return Path(os.getenv("GUANMAI_EXPERIMENT_ROOT", Path.home()/".local/share/guanmai/warehouse/experiments"))


def _signature(path):
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError
    stat = path.stat()
    return path, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@lru_cache(maxsize=16)
def _fingerprint(signature):
    with signature[0].open("rb") as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def _hold_list(rows):
    return " / ".join(f"T+{n}" for n in sorted({r["hold"] for r in rows if type(r.get("hold")) is int}))


@lru_cache(maxsize=32)
def _archive(key, signature, parent, script):
    title, version = TITLES[key]
    p = signature[0]
    if signature[2] > 32*1024**2:
        raise ValueError
    raw = p.read_bytes()
    data = json.loads(raw)
    generated = paired.timestamp(data["generated_at"])
    if not generated or data.get("version") != version or data.get("automatic_activation"):
        raise ValueError
    source_hash = data.get("source_sha256")
    if parent and _fingerprint(parent) != source_hash:
        raise ValueError
    if not isinstance(source_hash, str) or len(source_hash) != 64:
        source_hash = None
    params = {}
    days = set()
    if key == 'strategy_walkforward':
        if not script or _fingerprint(script) != data.get("script_sha256"):
            raise ValueError
        folds = data['folds']
        for fold in folds:
            if not (fold['train_start'] < fold['train_end_exclusive'] <= fold['test_start'] <= fold['test_end']):
                raise ValueError
            days.update([fold['test_start'], fold['test_end']])
        size, unit = len(folds), "个验证窗口"
        params = {"条件组合": len(data["policies"]), "备选": data["search_count"],
                  "持有": _hold_list(data["fixed_comparison"])}
    elif key in ("portfolio_v4", "short_monthly_v5", "extended_holds_v6"):
        if key == 'portfolio_v4':
            rows = [row for block in data['splits'] for row in block['rows']]
        else:
            rows = data["rows"]
        curves = [seg for row in rows for seg in row.get("segments", [row])]
        days = {r['day'] for c in curves for r in c['normal']['curve']}
        size, unit = len(days), "交易日"
        params["方案"] = len({r["key"] for r in rows})
        params["持有"] = _hold_list(rows) or " / ".join(
            'T+'+r['key'][5:] for r in rows if r['key'].startswith('fixed') and r['key'][5:].isdigit())
        if key == 'portfolio_v4':
            params["分段"] = len(data["splits"])
        if all('stress' in r for r in curves):
            params["成本"] = "常规 / 压力"
    elif key == 'market_confirm_v3':
        days = {r['day'] for group in data['selected'].values() for r in group}
        size, unit = len(days), "入选日"
        params = {"变体":len(data['selected']), "分段":len(data['splits'])}
    elif key == 'morning_setup_audit':
        days = {r['day'] for r in data['samples']}
        size, unit = sum(r['observations'] for r in data['samples']), "次观察"
        params = {"覆盖天数": len(days), "形态类别": len(data['setups'])}
    elif key == 'context_timeline_replay':
        days = {data['start'], data['end']}
        size, unit = len(data['trades']), "笔记录"
        params = {"竞价截止":data["policy"]["auction_clock"], "收盘截止":data['policy']['close_clock']}
    elif key == 'limit_lhb_hold_study':
        days = {data["coverage"]["limit_start"], data["coverage"]["limit_end"]}
        size, unit = data['sample_count'], "个样本"
        params = {"交集日":data["coverage"]["intersection_dates"],"持有":_hold_list(data["policies"])}
    else:
        if data["sample_count"] != len(data["samples"]):
            raise ValueError
        days = {r["day"] for r in data["samples"]}
        size, unit = len(data["samples"]), "个样本"
        if key == "five_day_exits":
            params = {"退出方案":len(data["policies"]), "持有":_hold_list(data["policies"])}
        else:
            params = {"分段":len(data['summaries']), "退出方案":len(data['summaries'][0]['rows'])}
    dates = sorted(date.fromisoformat(d) for d in days)
    if not dates or dates[-1] > generated.date() or type(size) is not int or size < 0:
        raise ValueError
    return dict(id=key, name=title, version=version, generated_at=generated.isoformat(),
                start=dates[0].isoformat(), end=dates[-1].isoformat(), sample_count=size, sample_unit=unit,
                kind='exploratory', source=p.name, sha256=hashlib.sha256(raw).hexdigest(),
                source_sha256=source_hash, input_verified=bool(parent),
                script_sha256=_fingerprint(script) if script else None,
                parameters=[dict(name=k, value=str(v)) for k,v in params.items() if v],
                reason='探索档案，缺少严格样本外配对凭据')


def _archives(cutoff):
    items, errors = [], []
    for key in TITLES:
        try:
            path = _signature(ARCHIVE / (key + '.json'))
        except FileNotFoundError:
            continue
        except OSError:
            errors.append(key)
            continue
        try:
            parent = _signature(ARCHIVE/(INPUTS[key]+'.json')) if key in INPUTS else None
            script = _signature(WALKFORWARD_SCRIPT) if key == "strategy_walkforward" else None
            row = _archive(key, path, parent, script)
            if paired.timestamp(row['generated_at']) <= cutoff:
                items.append(row)
        except INVALID:
            errors.append(key)
    return sorted(items, key=lambda r: r["generated_at"], reverse=True), errors


def _report(day, cutoff, calendar):
    anchor = day.isoformat()
    default = Path(os.getenv('GUANMAI_HOLDOUT_ROOT',Path.home()/'.local/share/guanmai/warehouse/holdout'))
    comparison = paired._evaluate(day, cutoff, calendar, default/(anchor+'.json'))
    visible = False
    try:
        published = paired.report_view(day)
        check = paired.check(published, calendar, day, cutoff)
        visible = check["days"] and check["report_sha256"] == comparison.get("report_sha256")
        gate_rows = published.get("rows",[]) if visible else []
        rows = [dict(day=r['day'], cells=[{**c,'pass':{'PASS':True,'FAIL':False}.get(c['verdict'])}
                                        for c in r['cells']]) for r in gate_rows]
    except INVALID:
        visible, rows = False, []
    # Do not mix metrics from one publication with cells from another if
    # the timer atomically replaced the gate report during these two reads.
    if not visible and comparison['status'] != 'frozen':
        comparison = dict(day=anchor, as_of=cutoff.isoformat(), status='frozen', automatic_activation=False,
                          passing_days=0, required_days=3, failed=[], metrics=None,
                          blockers=['核验期间门槛报告发生变化，请重新读取'])
    gate = {k:comparison[k] for k in ('passing_days','required_days','failed','blockers')}
    gate.update(rows=rows, targets=paired.TARGETS, start=paired.START)
    archives, errors = _archives(cutoff)
    frozen = comparison['status'] == 'frozen'
    if not frozen:
        gate['blockers'] = []
    experiments = _plans(cutoff, calendar, frozen, errors)
    status = 'ready' if any(r['status']=='ready' for r in experiments) else comparison['status']
    return dict(day=anchor,as_of=cutoff.isoformat(), status=status, automatic_activation=False,
                gate=gate,archives=archives,experiments=experiments,comparison=comparison,
                unavailable=errors, summary=dict(archive_count=len(archives), experiment_count=len(experiments),
                    verified_count=sum(r['status']=='ready' for r in experiments),
                    fold_count=sum(len(r['folds']) for r in experiments)))


async def report(day: str):
    target = date.fromisoformat(day)
    now = datetime.now(SH)
    if target > now.date():
        raise ValueError('不可查询未来日期')
    cutoff = min(now,datetime.combine(target, time.max, SH))
    try:
        calendar = await stored_calendar()
    except (SQLAlchemyError, OSError):
        calendar = []
    return await asyncio.to_thread(_report, target, cutoff, calendar)


# Plans and receipts are immutable local metadata. Registration is deliberately
# separate from collecting data and from both strategy and account settings.
Name = Annotated[str, Field(min_length=1, max_length=64, pattern=r'^[\w .%+()/-]+$')]
Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Window(paired.Contract):
    training_through: date
    start: date
    end: date


class Plan(paired.Contract):
    name: Name
    version: Name
    axis: Literal["entry","exit"]
    baseline: Name
    candidate: Name
    data_version: Name
    universe_version: Name
    cost_version: Name
    initial_cash: float = Field(gt=0)
    parameters: dict[Name, Name | int | float | bool] = Field(min_length=1,max_length=32)
    folds: list[Window] = Field(min_length=1,max_length=60)

    @model_validator(mode="after")
    def chronological(self):
        if self.baseline == self.candidate:
            raise ValueError("对照版本不得相同")
        previous = None
        for w in self.folds:
            if (not w.training_through < w.start <= w.end or
                    previous and (w.start <= previous.end or w.training_through < previous.training_through)):
                raise ValueError("训练期越界或滚动窗口存在交叠")
            previous = w
        return self


class Costs(paired.Contract):
    gross_pnl_yuan: float
    fees_yuan: float = Field(ge=0)
    slippage_yuan: float = Field(ge=0)
    order_count: int = Field(ge=0)
    filled_count: int = Field(ge=0)


class Environment(paired.Contract):
    day: date
    label: Literal["普涨","局部热点","高位分歧","情绪退潮","极弱市场"]
    available_at: AwareDatetime
    evidence_kind: Literal["receipt"]
    origin: paired.Origin


class Receipt(paired.Contract):
    experiment_id: Hash
    sample: paired.Holdout
    baseline_costs: Costs
    candidate_costs: Costs
    regimes: list[Environment] = Field(default_factory=list)


def _publish(path, body, now, *, gate_snapshot=None):
    """Publish only once. No reader can observe an incomplete file."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = dict(recorded_at=now.isoformat(), data=body)
    if gate_snapshot is not None:
        payload['gate_snapshot'] = gate_snapshot
    raw = json.dumps({**payload,'sha256':paired.digest(payload)},ensure_ascii=False,allow_nan=False).encode()
    if len(raw) > 16*1024**2:
        raise ValueError("含核验快照的回执过大")
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
            os.link(tmp,path)
        finally:
            tmp.unlink(missing_ok=True)


def _load(path, cls, cutoff):
    if _signature(path)[2] > 16*1024**2:
        raise ValueError("回执过大")
    data = json.loads(path.read_bytes())
    if data.pop("sha256") != paired.digest(data):
        raise ValueError("存档校验失败")
    stored = paired.timestamp(data["recorded_at"])
    if not stored or stored > cutoff:
        raise FileNotFoundError
    return cls.model_validate_json(json.dumps(data["data"])), stored, data.get("gate_snapshot")


def _eligible(plan, calendar):
    sessions = sorted(set(d for d in calendar if date.fromisoformat(d).weekday() < 5))
    positions = {date.fromisoformat(d):i for i,d in enumerate(sessions)}
    for i,w in enumerate(plan.folds):
        if w.start not in positions or w.end not in positions:
            raise ValueError("交易日历尚未覆盖窗口")
        if i and positions[w.start] != positions[plan.folds[i-1].end] + 1:
            raise ValueError("不能选择性跳过留出交易日")


def _at(anchor, calendar, cutoff, published):
    try:
        gate = paired.check(published, calendar, anchor, cutoff)
    except INVALID:
        raise paired.InvalidSample("三日数据报告不可核验") from None
    if gate["frozen"]:
        raise paired.InvalidSample("数据门槛未通过")
    return gate


def _receipt_gate(snapshot, calendar, deadline, cutoff):
    """Preserve the point-in-time report across the 18:25 / 23:45 publications.

    A later publication with identical gate inputs is fine. A new verdict or
    corrected input needs review. A later report never proves an earlier fact.
    """
    day = deadline.astimezone(SH).date()
    current = paired.report_view(day)
    if snapshot is None:  # Old envelopes have no evidence beyond the current file.
        return _at(day, calendar, deadline, current)
    if snapshot["sha256"] != paired.digest(snapshot["report"]):
        raise paired.InvalidSample("登记时门槛快照摘要不符")
    original = _at(day, calendar, deadline, snapshot["report"])
    if paired.digest(current) != original["report_sha256"]:
        latest = _at(day, calendar, cutoff, current)
        if latest["days"] != original["days"]:
            raise paired.InvalidSample("门槛核验数据已有修订，需重新核对")
    return original


def _validate(receipt, plan, calendar, registered, stored, gate):
    """Link every paired receipt to the original preregistration and gate."""
    sample = receipt.sample
    if receipt.experiment_id != paired.digest(plan.model_dump(mode="json")):
        raise paired.InvalidSample("回执与预登记摘要不符")
    if (not registered <= sample.frozen_at < sample.as_of <= stored or
            (sample.baseline.version, sample.candidate.version) != (plan.baseline,plan.candidate)
            or any(getattr(sample,k) != getattr(plan,k) for k in
                   ('data_version','universe_version','cost_version','initial_cash'))
            or not any((w.start,w.end,w.training_through) ==
                       (sample.start,sample.end,sample.training_through) for w in plan.folds)):
        raise paired.InvalidSample("留出期、冻结时间或对照口径与预登记不符")
    day = sample.as_of.astimezone(SH).date()
    # The original checker enforces complete exchange dates, real input
    # receipts, T+1 and matched entry sets. Entry trials compare paired daily
    # NAV only, without submitting a misleading set of matched exit trades.
    if plan.axis=='entry' and any(c.trades is not None for c in (sample.baseline,sample.candidate)):
        raise paired.InvalidSample("入场变化仅接受同日配对净值")
    if plan.axis=='exit' and any(c.trades is None for c in (sample.baseline,sample.candidate)):
        raise paired.InvalidSample("退出变化需要同批逐笔入场明细")
    metrics = paired._paired(sample,calendar,day,stored,gate)
    decisions = {}
    for side in ('baseline','candidate'):
        curve = getattr(sample,side)
        cost = getattr(receipt,side+'_costs')
        expected = cost.gross_pnl_yuan-cost.fees_yuan-cost.slippage_yuan
        if (cost.filled_count > cost.order_count or
                abs(expected-(curve.curve[-1].nav-sample.initial_cash)) > .01 or
                cost.filled_count < 2*len(curve.trades or []) or
                not cost.filled_count and (any(m.nav != sample.initial_cash for m in curve.curve)
                                           or cost.fees_yuan or cost.slippage_yuan)):
            raise paired.InvalidSample("费用、成交数或净值不相符")
        for mark in curve.curve:
            decisions[mark.day] = min(mark.decision_at, decisions.get(mark.day, mark.decision_at))
    seen = set()
    for regime in receipt.regimes:
        if (regime.day not in decisions or regime.day in seen or
                regime.available_at.astimezone(SH).date() != regime.day or regime.available_at > decisions[regime.day]):
            raise paired.InvalidSample("市场环境缺少同日决策前的唯一收件凭据")
        seen.add(regime.day)
    return metrics


def _plan_dir(key):
    if len(key)!=64 or set(key) - set("abcdef0123456789"):
        raise ValueError("实验编号无效")
    return _root()/key


def _read_plan(path, cutoff):
    plan, registered, _ = _load(path/'plan.json', Plan, cutoff)
    if (path.name != paired.digest(plan.model_dump(mode="json"))
            or registered >= instant(plan.folds[0].start,0)):
        raise ValueError("登记时间或摘要不符")
    return plan, registered


def publish_plan(plan, calendar):
    _eligible(plan,calendar)
    now = datetime.now(SH)
    if now >= instant(plan.folds[0].start,0):
        raise ValueError('预登记须早于首个留出日')
    body = plan.model_dump(mode="json")
    key = paired.digest(body)
    _publish(_plan_dir(key)/'plan.json',body,now)
    return key


def publish_receipt(raw_file, calendar, day, as_of):
    """Gate before opening the input, with a mandatory caller-supplied cutoff."""
    now = datetime.now(SH)
    if not as_of or not as_of.tzinfo or as_of > now or as_of.astimezone(SH).date() != day:
        raise ValueError("截止时间不合法")
    published = paired.report_view(day)
    gate = _at(day, calendar, as_of, published)
    if _signature(raw_file)[2] > 15*1024**2:
        raise ValueError("回执过大")
    receipt = Receipt.model_validate_json(raw_file.read_bytes())
    key = receipt.experiment_id
    plan, registered = _read_plan(_plan_dir(key),now)
    _eligible(plan,calendar)
    if receipt.sample.as_of != as_of:
        raise ValueError("命令行和回执截止时刻不符")
    _validate(receipt, plan, calendar, registered, now, gate)
    _publish(_plan_dir(key)/(receipt.sample.end.isoformat()+'.json'), receipt.model_dump(mode="json"), now,
             gate_snapshot={"report": published, "sha256": gate["report_sha256"]})
    return key


def _summary(pnls):
    if not pnls:
        return None
    return dict(trade_count=len(pnls),win_rate_pct=round(sum(p>0 for p in pnls)*100/len(pnls),4),
                net_pnl_yuan=round(math.fsum(pnls),2))


def _grouped(values):
    return [dict(label=str(label),**{k:_summary(rows.get(k)) for k in ('baseline','candidate')})
            for label,rows in sorted(values.items())]


def _rollup(receipts):
    """Chain non-overlapping fold returns, resetting cash at each fold.

    Trade amounts and costs use the original, unscaled, equal-budget windows.
    Only the NAV series is compounded. No sample is silently dropped.
    """
    sides, costs = {}, {}
    holding = defaultdict(lambda:defaultdict(list))
    regimes = defaultdict(lambda:defaultdict(list))
    for side in ('baseline','candidate'):
        equity = peak = 1.
        changes = {}
        pnl = []
        fees = slippage = drawdown = 0.
        longest = streak = orders = fills = 0
        for receipt in receipts:
            sample = receipt.sample
            ledger = getattr(receipt,side+'_costs')
            orders += ledger.order_count
            fills += ledger.filled_count
            fees += ledger.fees_yuan
            slippage += ledger.slippage_yuan
            curve = getattr(sample,side)
            indexes = {}
            scale = equity/sample.initial_cash
            for i,mark in enumerate(curve.curve):
                indexes[mark.day] = i
                equity = mark.nav * scale
                peak = max(peak,equity)
                drawdown = max(drawdown, 100*(1-equity/peak))
                changes[mark.day.strftime("%Y-%m")] = equity
            labels = {r.day:r.label for r in receipt.regimes}
            for trade in curve.trades or []:
                entry = trade.entry_at.astimezone(SH).date()
                exit_day = trade.exit_at.astimezone(SH).date()
                value = trade.net_pnl_yuan
                holding[indexes[exit_day]-indexes[entry]][side].append(value)
                regimes[labels.get(entry,'环境未核实')][side].append(value)
                pnl.append(value)
                streak = streak+1 if value < 0 else 0
                longest = max(streak,longest)
        prev, up = 1., 0
        for mark in changes.values():
            up += mark > prev
            prev = mark
        wins, losses = [p for p in pnl if p>0], [-p for p in pnl if p<0]
        payoff = math.fsum(wins)*len(losses)/math.fsum(losses)/len(wins) if wins and losses else None
        if not all(math.isfinite(x) for x in (equity*100,fees,slippage,payoff or 0)):
            raise ValueError('超出指标范围')
        sides[side] = dict(version=curve.version,net_return_pct=round((equity-1)*100,6),
            max_drawdown_pct=round(drawdown,6),profitable_month_pct=round(100*up/len(changes),4),
            trade_count=len(pnl) if curve.trades is not None else None,
            win_rate_pct=round(len(wins)*100/len(pnl),4) if pnl else None,
            payoff_ratio=round(payoff,6) if payoff is not None else None,
            expectancy_yuan=round(math.fsum(pnl)/len(pnl),4) if pnl else None,
            max_loss_streak=longest if pnl else None)
        costs[side] = dict(fees_yuan=round(fees,2),slippage_yuan=round(slippage,2),
            order_count=orders,filled_count=fills,fill_rate_pct=round(100*fills/orders,4) if orders else None)
    baseline, candidate = sides["baseline"], sides["candidate"]
    metrics = dict(start=receipts[0].sample.start.isoformat(),end=receipts[-1].sample.end.isoformat(),
                   sample_count=sum(len(r.sample.baseline.curve) for r in receipts), **sides,
                   delta_net_pp=round(candidate["net_return_pct"]-baseline["net_return_pct"],6),
                   delta_drawdown_pp=round(candidate["max_drawdown_pct"]-baseline["max_drawdown_pct"],6))
    return dict(metrics=metrics, costs=costs,holding=_grouped(holding),regimes=_grouped(regimes))


def _experiment(path, cutoff, calendar, frozen):
    plan, registered = _read_plan(path,cutoff)
    if not frozen:
        _eligible(plan,calendar)
    result = {k:getattr(plan,k) for k in ('name','version','baseline','candidate','axis','data_version',
                                          'universe_version','cost_version','initial_cash')}
    result.update(id=path.name, registered_at=registered.isoformat(),
                  parameters=[dict(name=k,value=str(v)) for k,v in plan.parameters.items()],
                  folds=[],metrics=None,holding=[],regimes=[],costs=None)
    verified = []
    for window in plan.folds:
        row = dict(window.model_dump(mode="json"), metrics=None)
        if frozen:
            row.update(status='frozen', reason='三日门槛未通过')
        elif cutoff < instant(window.end,15):
            row.update(status='planned', reason='留出期未结束')
        else:
            try:
                receipt, received, snapshot = _load(path/(row['end']+'.json'),Receipt,cutoff)
                if receipt.sample.end != window.end:
                    raise ValueError("窗口错配")
                gate = _receipt_gate(snapshot, calendar, receipt.sample.as_of, cutoff)
                metrics = _validate(receipt, plan, calendar, registered, received, gate)
                verified.append(receipt)
                row.update(status='ready',metrics=metrics,reason=None,
                           gate_at=gate["report_at"], gate_sha256=gate["report_sha256"],
                           as_of=receipt.sample.as_of.isoformat(),received_at=received.isoformat())
            except FileNotFoundError:
                row.update(status='pending', reason='缺少截止时点前的配对回执')
            except paired.InvalidSample as exc:
                row.update(status='invalid',reason=str(exc))
            except INVALID:
                row.update(status='invalid',reason='回执摘要、结构或实验编号不符')
        result['folds'].append(row)
    states = {f['status'] for f in result['folds']}
    result['status'] = ('frozen' if frozen else 'invalid' if 'invalid' in states else
                        'ready' if states=={'ready'} else 'partial' if verified else
                        'planned' if states=={'planned'} else 'pending')
    if result['status']=='ready':
        result.update(_rollup(verified))
    return result


def _plans(cutoff, calendar, frozen, errors):
    rows=[]
    for p in _root().glob('?'*64):
        if not p.is_dir() or p.is_symlink():
            continue
        try:
            rows.append(_experiment(p,cutoff,calendar,frozen))
        except FileNotFoundError:
            continue
        except INVALID:
            errors.append('实验计划无法核验')
    return sorted(rows,key=lambda r:r['registered_at'],reverse=True)
