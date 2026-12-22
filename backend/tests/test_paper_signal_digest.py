"""Synthetic observations only, no accounts, credentials or service calls."""
import json
from pathlib import Path
import runpy

digest = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'scripts/paper_signal_digest.py'))['digest']
START = '2025-03-03'
NEXT = '2025-03-04'
A, B, C = '000111', '000222', '000333'
POOL = {A: dict(name='测试甲', rank=2), B: dict(name='测试乙', rank=1)}


def write(folder, **docs):
    config = dict(day=START)
    for key, data in docs.items():
        path = folder / (key+'.json')
        path.write_text(json.dumps(dict(day=START, finished=True) | data), encoding='utf-8')
        config[key] = str(path)
    return config


def test_pilot_five_files_do_not_create_orders(tmp_path):
    config = write(tmp_path,
        four=dict(code=C, primary='已独立模拟', orders=[dict(simulation=True)]),
        joint=dict(code=C, name='测试丙', comparisons={'联合双验': dict(phase='未入选', reason='初强未过')}),
        dual=dict(roster=POOL, status='完成', tracks={B: dict(phase='缺证')},
                  events=[dict(code=B, reason='广度不足')], signals=[dict(code=A)]),
        reclaim=dict(roster=POOL, status='窗口结束', stopped={A:'偏离确认价'}, missing_auction=2,
                     events=[dict(code=B, reason='未见回踩转强')]),
        choice=dict(roster=POOL, status='模拟已买', orders=[dict(simulation=True, code=A)],
                    log=[dict(id=START+'T09:42:00|'+A+'|正式池双验', why='单仓入选')]))
    fake = dict(side='buy', simulation=True, code=A, at=START+'T09:42:00')
    result = digest(START, config, dict(gate=dict(status='failed'), report=dict(day=START, orders=[fake])))
    assert not result['selected']
    four, joint, dual, pull, choice = result['strategies']
    assert four['strategy'] == '旧四板对照' and four['scope'] == '独立观察'
    assert '龙头' not in ''.join(result['lines'])
    assert four['candidates'][0]['name'] == '测试丙' and four['candidates'][0]['fill']
    assert joint['candidates'][0]['reason'] == '初强未过'
    assert [r['state'] for r in dual['candidates']] == ['缺证', '已发信号']
    assert pull['missing_auction'] == 2
    assert [r['state'] for r in pull['candidates']] == ['未触发', '未通过']
    assert choice['candidates'][1]['reason'] == '正式池双验 · 单仓入选'
    assert '常驻未核准' in result['lines'][-1]


def test_only_same_day_approved_simulated_buys(tmp_path):
    cfg = write(tmp_path, four=dict(day=NEXT, code=A), choice=dict(roster=POOL, finished=None),
                dual=dict(roster=POOL, status='观察中', tracks={A:dict(phase='缺证')},
                          events=[dict(code=A, reason=str(tmp_path))]))
    broken = tmp_path/'broken.json'
    broken.write_text('{', encoding='utf-8')
    cfg['joint'] = str(broken)
    cfg['reclaim'] = str(tmp_path/'missing')
    buy = dict(side='buy', code=B, name='测试乙', simulation=True, strategy='正式池双验', at=START+'T09:42:12')
    orders = [buy, dict(buy, side='sell'), dict(buy, simulation=False), dict(buy, at=NEXT+'T09:42:00'),
              dict(buy, strategy='旧四板对照')]
    shadow = dict(gate=dict(status='passed'), report=dict(day=START, orders=orders))
    result = digest(START, cfg, shadow)
    assert len(result['selected']) == 1 and result['selected'][0]['at'] == '09:42:12'
    assert str(tmp_path) not in json.dumps(result)
    assert result['strategies'][0]['candidates'] == []
    assert result['strategies'][-1]['status'].startswith('采集中')
    assert digest(NEXT, cfg, shadow)['strategies'] == []


def test_daily_reasons_only_for_correct_strategy_and_no_fills_for_observations():
    report = dict(day=NEXT, settled=True, source_status='观察结束', summary='跨日持仓',
                  roster=[dict(code=k, formal=True, **r) for k, r in POOL.items()],
                  assessments=[dict(code=A, strategy='正式池双验', state='缺证', reason='分钟迟到'),
                               dict(code=B, strategy='龙头首阴', state='结束', reason='未站稳')],
                  decisions=[dict(code=B, strategy='正式池双验', state='blocked', reason='已有持仓'),
                             dict(code=A, strategy='正式竞价回踩', state='observed', reason='暂停期观察买入')])
    result = digest(NEXT, dict(day=START), dict(gate=dict(status='passed'), report=report))
    dual, pull, leader = result['strategies']
    assert leader['strategy'] == '龙头首阴'
    assert [r['state'] for r in dual['candidates']] == ['受阻', '缺证']
    assert dual['candidates'][0]['signal']
    assert pull['candidates'][1]['state'] == '暂停期观察'
    assert not pull['candidates'][1]['fill'] and result['selected'] == []
    assert len(leader['candidates']) == 1 and leader['candidates'][0]['reason'] == '未站稳'


def test_snapshot_start_and_same_day_selection_line():
    report = dict(day=NEXT, roster=[dict(code=B, formal=True, **POOL[B])],
                  orders=[dict(code=B, strategy='正式池双验', name='测试乙', simulation=True,
                               side='buy', at=NEXT+'T09:42:25+08:00', rank=1)],
                  decisions=[dict(code=B, strategy='正式池双验', state='bought', reason='单仓已买入')],
                  assessments=[dict(code=B, strategy='正式池双验', state='信号', reason='重确后双验通过')])
    cfg = dict(day=START)
    result = digest(NEXT, cfg, dict(gate=dict(status='passed'), report=report))
    row = result['strategies'][0]['candidates'][0]
    assert row['signal'] and row['fill'] and '重确后双验通过' in row['reason']
    assert '竞价第 1 名' in result['lines'][-1]
    assert not digest(NEXT, cfg, dict(gate=dict(status='passed'), report=report, simulation=False))['selected']


def test_leader_preview_never_unlocks_a_pilot_or_creates_an_order():
    preview = dict(day=START, roster=[dict(code=A, board={'eligible':True}, formal=True, **POOL[A])],
                   assessments=[dict(code=A, strategy='龙头首阴', state='仅观察', reason='验价通过')],
                   orders=[dict(code=A, strategy='龙头首阴', simulation=True, side='buy', at=START+'T09:46:12')])
    out = digest(START, dict(day=START), dict(gate=dict(status='waiting'), preview=preview))
    assert out['selected'] == []
    leader = out['strategies'][-1]
    assert leader['strategy'] == '龙头首阴' and '不计成交' in leader['scope']
    assert leader['candidates'][0]['signal'] and not leader['candidates'][0]['fill']


def test_daily_screen_preserves_failed_gate_and_never_reports_observation_as_buy():
    cfg=dict(day=START)
    screen=dict(day=NEXT, observation_only=True, source_status='完成',
                roster=[dict(code=B,formal=True,**POOL[B])],
                preferred=dict(code=B,strategy='正式池双验',name='演示股'),
                assessments=[dict(code=B,strategy='正式池双验',state='信号',reason='双验通过')])
    failed=dict(gate=dict(status='failed',reason='未通过'),screening=screen)
    out=digest(NEXT,cfg,failed)
    assert len(out['strategies'])==3 and out['gate']=='failed' and out['selected']==[]
    candidate=out['strategies'][0]['candidates'][0]
    assert candidate['signal'] and not candidate['fill']
    assert '仅观察' in out['lines'][-1] and B in out['lines'][-1]
    assert digest(NEXT,cfg,dict(failed,screening=dict(screen,day=START)))['strategies']==[]
