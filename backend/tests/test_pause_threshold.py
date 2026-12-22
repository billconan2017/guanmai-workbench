from datetime import datetime

import pytest

from app.services import paper_account as account
from app.services.data_evidence import SH


@pytest.mark.parametrize('value,base,ratio,expected', [
    (90000, 100000, .10, True), (90000.01, 100000, .10, False),
    (97000, 100000, .03, True), (97000.01, 100000, .03, False),
    (100, 0, .10, False),
])
def test_drawdown_cent_boundary(value, base, ratio, expected):
    assert account.drawdown_breached(value, base, ratio) is expected


@pytest.mark.parametrize('cash,basis,drawdown', [
    (90000, 'peak', .10), (97000, 'daily', .03), (97000.01, 'none', .0299999),
])
def test_daily_reports_the_basis_at_the_point_of_decision(cash,basis,drawdown):
    now = datetime(2026,12,8,10,tzinfo=SH)
    state = account.initial(now)
    state.update(cash=cash,open_day='2026-12-08',opening_equity=100000)
    _, daily = account.advance(state,now,['2026-12-08'],[],{}, {})
    assert daily['pause_basis'] == basis
    assert daily['pause_ratio_actual'] == pytest.approx(drawdown)
