from datetime import datetime

import httpx
import pytest

from app.adapters import fuyao as f

AT = datetime(2026, 12, 19, 10, tzinfo=f.SH)
BOARD = dict(thscode="881126.TI",name="汽车零部件",type="industry")
ITEM = dict(thscode="920097.BJ",index_list=[BOARD])


def test_mixed_venue_duplicate_and_wrong_identity():
    stocks, gaps = f.normalize([ITEM, dict(ITEM,thscode="000001.SH")], ["920097","000001"], AT)
    assert stocks["920097"]["board_code"] == "881126"
    assert gaps == {"000001":"missing_symbol"}
    assert f.normalize([ITEM,ITEM],["920097"],AT)[1] == {"920097":"duplicate_symbol"}
    with pytest.raises(ValueError):
        f.full_code("000001.SH")


def test_only_unique_881_industry_counts():
    extra = [dict(BOARD,thscode="884111.TI"),dict(BOARD,type="concept")]
    assert not f.normalize([dict(ITEM,index_list=extra)],["920097"],AT)[0]
    conflict = [BOARD,dict(BOARD,thscode="881101.TI")]
    assert f.normalize([dict(ITEM,index_list=conflict)],["920097"],AT)[1]["920097"]=="ambiguous_881"


@pytest.fixture(autouse=True)
def isolated_meter(monkeypatch, tmp_path):
    monkeypatch.setenv("GUANMAI_FUYAO_ROOT", str(tmp_path))
    monkeypatch.setattr(f.time, "time", lambda: AT.timestamp())


def _mock(monkeypatch, sequence):
    sent, waited = [], []
    def get(self,url,*,params,headers):
        sent.append((url,params))
        assert headers["X-api-key"]=="fixture"
        return sequence.pop(0)
    monkeypatch.setattr(f.httpx.Client,"get",get)
    monkeypatch.setattr(f,"_credential",lambda:"fixture")
    monkeypatch.setattr(f.time,"sleep",waited.append)
    return sent,waited


def test_throttle_and_serial_success(monkeypatch):
    sent,waited = _mock(monkeypatch,[httpx.Response(429),httpx.Response(200,json={"code":4001}),
            httpx.Response(200,json={"code":0,"data":{"item":[ITEM]}})])
    out=f.lookup(["920097","920097"])
    assert out["calls"]==3 and len(out["stocks"])==1 and waited==[1,2]
    assert sent[0] == (f.URL,dict(type="industry",thscode="920097.BJ"))


def test_nonzero_code_and_redirect_rejected(monkeypatch):
    _mock(monkeypatch, [httpx.Response(200,json={"code":2003,"message":"fixture"}),
                        httpx.Response(302,headers={"location":"http://invalid"})])
    for _ in range(2):
        with pytest.raises(f.ReferenceUnavailable) as exc:
            f.lookup(["920097"])
        assert "fixture" not in str(exc.value)


def test_no_empty_wire_and_enforced_batch_max(monkeypatch):
    reply=httpx.Response(200,json={"code":0,"data":{"item":[]}})
    sent,waited=_mock(monkeypatch,[reply,reply])
    assert f.lookup([])["calls"]==0
    out=f.lookup([f"600{i:03d}" for i in range(101)])
    assert [len(v["thscode"].split(",")) for _,v in sent]==[100,1]
    assert waited==[1] and out["calls"]==2 and len(out["gaps"])==101


def test_daily_limit_shared_with_other_collectors(monkeypatch):
    sent, _ = _mock(monkeypatch, [httpx.Response(429, json={"code":4001,"message":"daily_limited"})])
    with pytest.raises(f.ReferenceUnavailable, match="daily_limited"):
        f.lookup(["920097"])
    for kind in ("daily","auction","benchmark","limit_up"):
        with pytest.raises(f.ReferenceUnavailable, match="daily_limited"):
            with f.quota(kind):
                pytest.fail("daily quota must stop all network I/O")
    assert len(sent) == 1
