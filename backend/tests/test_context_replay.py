from datetime import datetime
import importlib.util
from pathlib import Path
from app.services.data_evidence import SH
from app.services.execution_desk import contextual_decision
from app.services.recent_replay import POLICY


def test_unknown_market_cannot_postpone_confirmation_deadline():
    day='2026-09-23';row={'signal_date':day,'context':{'industry':'测试'}}
    def at(hm):return datetime.fromisoformat(day+'T'+hm).replace(tzinfo=SH)
    decision,context=contextual_decision(day,at('09:39:59'),[],None,[],[],row,POLICY,{})
    assert decision is None and context['state']=='unknown'
    decision,context=contextual_decision(day,at('09:40:00'),[],None,[],[],row,POLICY,{})
    assert decision[0]=='gate' and decision[1]['state']=='missed' and context is None
    decision,context=contextual_decision(day,at('10:00:00'),[],{'state':'confirmed'},[],[],row,POLICY,{})
    assert decision[0]=='entry' and decision[1]['state']=='missed'


def test_virtual_clock_never_reveals_future_or_undated_bars():
    path=Path(__file__).resolve().parents[2]/'scripts/replay_context_timeline.py'
    spec=importlib.util.spec_from_file_location('context_replay_script',path);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    rows=[{'t':'2026-09-23 09:35:00'},{'t':'2026-09-23 09:45:00'},{'t':'2026-09-23'},{'t':'invalid'}]
    assert module.visible_bars(rows,datetime(2026,9,23,9,39,tzinfo=SH))==[rows[0]]
