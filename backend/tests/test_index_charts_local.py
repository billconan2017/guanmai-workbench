import json
from unittest.mock import AsyncMock

from app.services import index_charts as charts, terminal_evidence as te


async def test_local_only_cannot_trigger_remote_on_partial_archive(monkeypatch):
    remote=AsyncMock(side_effect=AssertionError('must use local index data'))
    monkeypatch.setattr(charts,'remote_daily_bars',remote)
    monkeypatch.setattr(charts,'daily_bars_local',lambda *a,**kw:[
        dict(t='2025-12-18',src='local',source='idx_bars_history',c=100)])
    result=await charts.chart('000001.SH','day','2025-12-19',local_only=True)
    assert result['remote_count']==0 and result['local_count']==1
    assert result['through_day']=='2025-12-18' and result['src_chain']==['idx_bars_history']
    remote.assert_not_called()


async def test_north_index_no_equity_substitution_and_exact_prior_close(tmp_path,monkeypatch):
    remote=AsyncMock(side_effect=AssertionError('no live fetch'))
    monkeypatch.setattr(charts,'index_strip_live',remote)
    monkeypatch.setattr(te,'stored_calendar',AsyncMock(return_value=['2025-12-18','2025-12-19']))
    monkeypatch.setattr(te,'LIVE_DIR',tmp_path)
    monkeypatch.setattr(te,'INDEX_DIR',tmp_path)
    monkeypatch.setattr(charts,'INDEX_DIR',tmp_path)
    te._live_file('2025-12-19').write_text(json.dumps({'899050':{'09:31':102}}))
    te._live_file('2025-12-18').write_text(json.dumps({'899050':{'14:59':101}}))
    assert not await charts.index_strip_local('2025-12-19')
    te._live_file('2025-12-18').write_text(json.dumps({'899050':{'15:00':100}}))
    trend=await charts.chart('899050','trend','2025-12-19',local_only=True)
    assert trend['points']=={'09:31':2} and trend['base']==100
    assert 'index_live_prior_15:00' in trend['src_chain']
    assert (await charts.chart('899050','day','2025-12-19',local_only=True))['status']=='missing'
    remote.assert_not_called()


async def test_archive_rejects_equity_and_keeps_newer_rows_and_primary(tmp_path,monkeypatch):
    from app.services import derive
    monkeypatch.setattr(derive,'DERIVED',tmp_path)
    monkeypatch.setattr(charts,'daily_bars_local',lambda *a,**k:[
        dict(t='2026-10-20',src='local',c=3600.0)])
    monkeypatch.setattr(charts,'_read_tape',lambda day:{})
    def row(d,c):
        return dict(t=d,src='youzi',o=c,h=c,l=c,c=c)
    d1,d2,d3='2026-10-19','2026-10-20','2026-10-21'
    assert charts._archive('000001',[d2],[row(d2,11)])['status']=='conflict'
    assert not charts._cached_daily('000001')
    assert charts._archive('000001',[d2,d3],[row(d2,3600.001),row(d3,3620)])['status']=='ready'
    assert charts._archive('000001',[d1,d2],[row(d1,3570),row(d2,3600)])['status']=='ready'
    doc=await charts.chart('000001','day',d3,local_only=True)
    assert [r['c'] for r in doc['bars']]==[3570,3600.0,3620]
    assert doc['local_count']==3 and doc['remote_count']==0 and doc['through_day']==d3
    assert (await charts.chart('000001','day',d2,local_only=True))['through_day']==d2
