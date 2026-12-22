"""Local synthetic experiments only. Reuse the strict comparison test vectors."""
from datetime import datetime
import json

import pytest

from app.services import experiment_lab as lab
from test_holdout_comparison import AS_OF, DAY, DAYS, at, closed, gate, sample


class Clock(datetime):
    stamp = None

    @classmethod
    def now(cls, tz=None):
        return cls.stamp.astimezone(tz)


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("GUANMAI_EXPERIMENT_ROOT", str(tmp_path / "lab"))
    monkeypatch.setenv("GUANMAI_HOLDOUT_ROOT", str(tmp_path / "old"))
    monkeypatch.setattr(lab, 'ARCHIVE', tmp_path)
    monkeypatch.setattr(lab, 'datetime', Clock)
    monkeypatch.setattr(lab.paired, "report_view", lambda day: gate())
    Clock.stamp = lab.paired.timestamp('2026-12-30T15:00:00+08:00')


def plan(**kwargs):
    body = dict(name="试验", version="v1", axis="exit", baseline='first', candidate='second',
                data_version='d1', universe_version='u1', cost_version='f1', initial_cash=10000,
                parameters={"持有": 2}, folds=[
                    dict(training_through="2026-12-30", start=DAYS[0], end=DAYS[2])])
    return lab.Plan.model_validate_json(json.dumps({**body, **kwargs}))


def receipt(key):
    s = sample()
    s['baseline']['trades'] = closed([-300,-100,200])
    s['candidate']['trades'] = closed([900,-100,-200])
    costs = dict(order_count=8, filled_count=6, fees_yuan=6, slippage_yuan=4)
    return dict(experiment_id=key, sample=s, baseline_costs=dict(costs,gross_pnl_yuan=-190),
                candidate_costs=dict(costs,gross_pnl_yuan=610),
                regimes=[dict(day=DAYS[0], label="普涨", available_at=at(0,"09:38"),
                              evidence_kind="receipt", origin="collector")])


def submit(path, r):
    path.write_text(json.dumps(r))
    Clock.stamp = AS_OF
    return lab.publish_receipt(path,DAYS,DAY,lab.paired.timestamp(r['sample']['as_of']))


def test_registry_exact_rolling_summary_and_visibility(tmp_path):
    key = lab.publish_plan(plan(),DAYS)
    with pytest.raises(FileExistsError):
        lab.publish_plan(plan(),DAYS)
    r = receipt(key)
    assert submit(tmp_path/'receipt',r)==key
    with pytest.raises(FileExistsError):
        submit(tmp_path/'receipt',r)
    body = lab._report(DAY, AS_OF, DAYS)
    assert not body["automatic_activation"]
    assert body["status"] == "ready" and body["summary"]["verified_count"] == 1
    row = body['experiments'][0]
    assert row['metrics']['delta_net_pp']==8 and row['metrics']['baseline']['max_drawdown_pct']==10
    assert row['metrics']['candidate'] == row['folds'][0]['metrics']['candidate']
    assert row['costs']['candidate']['fill_rate_pct']==75
    assert row['holding'][0]['label']=='2' and row['holding'][0]['candidate']['net_pnl_yuan']==600
    assert row['regimes'][0]['label']=='普涨' and row['regimes'][0]['baseline']['trade_count']==3
    # Actual registration timestamps supersede user claims about the research date.
    prior = lab._report(DAY,lab.paired.timestamp(at(2,"18:00")),DAYS)
    assert prior['experiments'][0]['status']=='pending'
    path = lab._plan_dir(key)/(DAYS[-1]+'.json')
    path.write_text(path.read_text().replace("610","620"))
    bad = lab._report(DAY, AS_OF, DAYS)['experiments'][0]
    assert bad['status']=='invalid' and not bad['metrics']


def test_gate_frozen_changes_visibility_not_plan(tmp_path, monkeypatch):
    key = lab.publish_plan(plan(),DAYS)
    r = receipt(key)
    submit(tmp_path/'r',r)
    doc = gate()
    doc['days'][2]['checks']['c']['minutes_5000']=220
    monkeypatch.setattr(lab.paired,"report_view",lambda day:doc)
    with pytest.raises(lab.paired.InvalidSample):
        lab.publish_receipt(tmp_path/'no-file', DAYS, DAY, AS_OF)
    report = lab._report(DAY,AS_OF,DAYS)
    exp = report['experiments'][0]
    assert report['status']=='frozen' and exp['folds'][0]['status']=='frozen'
    assert exp['data_version']=='d1' and not exp['metrics'] and not exp['folds'][0]['metrics']
    assert lab._report(DAY, AS_OF, [])['experiments'][0]['status']=='frozen'


@pytest.mark.parametrize("failure",['cost','version','entry','late','import','cf','freeze'])
def test_no_bad_claims(tmp_path,failure):
    r=receipt(lab.publish_plan(plan(),DAYS))
    s=r['sample']
    if failure=='version':
        s['cost_version']='new'
    elif failure=='late':
        r['regimes'][0]['available_at']=at(0,'15:00')
    elif failure=='entry':
        s['baseline']['trades'][0]['code']='900123'
    elif failure=='import':
        s['candidate']['curve'][0]['origin']='netdisk_zip'
    elif failure=='freeze':
        s['frozen_at']='2026-12-30T14:00:00+08:00'
    elif failure=='cf':
        s['candidate']['curve'][0]['first_available_at']=at(0,"09:41")
    else:
        r['candidate_costs']['fees_yuan']=0
    with pytest.raises(ValueError):
        submit(tmp_path/'r',r)
    assert not lab._report(DAY, AS_OF, DAYS)['experiments'][0]['metrics']


def test_no_cherry_picking_or_registration_after_start():
    first=dict(training_through="2026-12-30",start=DAYS[0],end=DAYS[0])
    with pytest.raises(ValueError):
        plan(folds=[first,first])
    with pytest.raises(ValueError):
        lab.publish_plan(plan(folds=[first,dict(first,start=DAYS[2],end=DAYS[2])]),DAYS)
    Clock.stamp=AS_OF
    with pytest.raises(ValueError):
        lab.publish_plan(plan(), DAYS)


def test_entry_experiment_paired_on_session_days(tmp_path):
    r=receipt(lab.publish_plan(plan(axis='entry'),DAYS))
    with pytest.raises(ValueError):
        submit(tmp_path/'r',r)
    r['sample']=sample()
    submit(tmp_path/'r',r)
    exp=lab._report(DAY, AS_OF, DAYS)['experiments'][0]
    assert exp['metrics']['sample_count']==3 and exp['metrics']['candidate']['trade_count'] is None
    assert not exp['regimes'] and not exp['holding']


async def test_archive_metadata_only_as_of_no_calendar_or_implicit_replay(tmp_path,monkeypatch):
    async def offline():
        raise OSError()
    monkeypatch.setattr(lab,'stored_calendar',offline)
    Clock.stamp=AS_OF
    path=tmp_path/'morning_setup_audit.json'
    raw=dict(version='cash-morning-v2', generated_at=at(2,'16:00'),
             samples=[dict(day=DAYS[0],observations=6)], setups={}, net_return_pct=12345)
    path.write_text(json.dumps(raw))
    assert not (await lab.report(DAYS[1]))['archives']
    report=await lab.report(DAYS[2])
    assert report['archives'][0]['sample_count']==6 and report['status']=='frozen'
    assert 'net_return_pct' not in json.dumps(report)
    path.write_text('bad')
    assert (await lab.report(DAYS[2]))['unavailable']==['morning_setup_audit']
    with pytest.raises(ValueError):
        await lab.report('2027-01-06')


def test_walk_forward_requires_both_windows_and_chains_nav(tmp_path):
    """The three-day test gate covers both windows at the receipt cutoff."""
    folds = [
        dict(training_through="2026-12-30", start=DAYS[0], end=DAYS[0]),
        dict(training_through=DAYS[0], start=DAYS[1], end=DAYS[2]),
    ]
    key = lab.publish_plan(plan(axis="entry", folds=folds), DAYS)
    first = receipt(key)
    first["sample"] = {**sample(), **folds[0]}
    second = receipt(key)
    second["sample"] = {**sample(), **folds[1], "frozen_at": at(0, "16:00")}
    for side in ("baseline", "candidate"):
        a = first["sample"][side]["curve"]
        a[1:] = []
        b = second["sample"][side]["curve"]
        b.pop(0)
        for record, final in ((first, a[-1]), (second, b[-1])):
            record[side + "_costs"]["gross_pnl_yuan"] = final["nav"] - 10000 + 10
    second["regimes"] = []
    submit(tmp_path / "a", first)
    exp = lab._report(DAY, AS_OF, DAYS)["experiments"][0]
    assert exp["status"] == "partial" and exp["metrics"] is None
    assert [r["status"] for r in exp["folds"]] == ["ready", "pending"]
    submit(tmp_path / "b", second)
    exp = lab._report(DAY, AS_OF, DAYS)["experiments"][0]
    assert exp["status"] == "ready"
    assert exp["metrics"]["candidate"]["net_return_pct"] == 16.6
    assert exp["metrics"]["baseline"]["net_return_pct"] == -11.8
    assert exp["metrics"]["baseline"]["max_drawdown_pct"] == 11.8
    assert exp["costs"]["baseline"]["fees_yuan"] == 12


def test_walkforward_exploration_requires_attested_source_and_script(tmp_path, monkeypatch):
    script = tmp_path / 'archive.py'
    script.write_text('raise AssertionError')
    monkeypatch.setattr(lab, 'WALKFORWARD_SCRIPT', script)
    source = tmp_path / 'expanded_strategy_sample.json'
    source.write_text('{}')
    report = dict(version="loss-review-walkforward-v1", generated_at=at(2, "16:00"),
                  source_sha256=lab._fingerprint(lab._signature(source)),
                  script_sha256=lab._fingerprint(lab._signature(script)),
                  folds=[dict(train_start="2026-12-01", train_end_exclusive=DAYS[0],
                              test_start=DAYS[0], test_end=DAYS[2])],
                  fixed_comparison=[dict(hold=3)], policies=[{}], search_count=1)
    (tmp_path / 'strategy_walkforward.json').write_text(json.dumps(report))
    records, errors = lab._archives(AS_OF)
    assert not errors and records[0]['kind'] == 'exploratory'
    assert records[0]['sample_count'] == 1 and 'metrics' not in records[0]
    source.write_text('{"changed":true}')
    assert lab._archives(AS_OF) == ([], ["strategy_walkforward"])


def test_evening_republication_cannot_retime_or_rewrite_receipt(tmp_path, monkeypatch):
    doc = gate()
    monkeypatch.setattr(lab.paired, "report_view", lambda _: doc)
    key = lab.publish_plan(plan(), DAYS)
    r = receipt(key)
    r["sample"]["as_of"] = at(2, "19:00")
    doc["as_of"] = at(2, "18:25")
    original_hash = lab.paired.digest(doc)
    source = tmp_path / "r"
    source.write_text(json.dumps(r))
    Clock.stamp = lab.paired.timestamp(at(2, "19:01"))
    lab.publish_receipt(source, DAYS, DAY, lab.paired.timestamp(at(2, "19:00")))
    stored_path = lab._plan_dir(key) / (DAYS[-1] + ".json")
    original = stored_path.read_bytes()
    assert json.loads(original)["gate_snapshot"]["sha256"] == original_hash
    doc["as_of"] = at(2, "23:45")
    response = lab._report(DAY, AS_OF, DAYS)
    assert response["gate"]["start"] == lab.paired.START
    row = response["experiments"][0]["folds"][0]
    assert row["status"] == "ready" and row["gate_at"] == at(2, "18:25")
    assert row["gate_sha256"] == original_hash
    assert stored_path.read_bytes() == original
    # A later publication can never be used to register a backdated receipt.
    Clock.stamp = AS_OF
    with pytest.raises(lab.paired.InvalidSample):
        lab.publish_receipt(source, DAYS, DAY, lab.paired.timestamp(at(2, "19:00")))
    # Even a green correction needs reconciliation.
    doc["days"][0]["checks"]["c"]["minutes_5000"] += 1
    row = lab._report(DAY, AS_OF, DAYS)["experiments"][0]
    assert row["status"] == "invalid" and not row["metrics"]
    assert "修订" in row["folds"][0]["reason"]
    doc["days"][0]["checks"]["c"]["minutes_5000"] = 100
    assert lab._report(DAY, AS_OF, DAYS)["status"] == "frozen"


def test_gate_snapshot_inner_hash_and_missing_legacy_snapshot(tmp_path, monkeypatch):
    doc = gate()
    monkeypatch.setattr(lab.paired, "report_view", lambda _: doc)
    key = lab.publish_plan(plan(), DAYS)
    submit(tmp_path / "r", receipt(key))
    path = lab._plan_dir(key) / (DAYS[-1] + ".json")
    envelope = json.loads(path.read_bytes())
    envelope.pop("sha256")

    def rewrite():
        path.write_text(json.dumps({**envelope, "sha256": lab.paired.digest(envelope)}))
        return lab._report(DAY, AS_OF, DAYS)["experiments"][0]

    envelope["gate_snapshot"]["report"]["as_of"] = at(2, "16:31")
    assert rewrite()["status"] == "invalid"
    envelope.pop("gate_snapshot")
    assert rewrite()["status"] == "ready"
    doc["as_of"] = at(2, "23:45")
    assert rewrite()["status"] == "invalid"


def test_gate_publish_race_never_mixes_different_revisions(monkeypatch):
    updated = gate()
    updated['days'][1]['checks']['c']['minutes_5000'] = 1
    events = iter([gate(), updated])
    monkeypatch.setattr(lab.paired, 'report_view', lambda _: next(events))
    result = lab._report(DAY, AS_OF, DAYS)
    assert result['status'] == 'frozen' and result['comparison']['metrics'] is None
    assert '重新读取' in result['gate']['blockers'][0]
