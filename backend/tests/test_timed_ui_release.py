"""Exercise release refusal/rollback and the real twenty-action loop without touching 8899."""
import importlib.util
import io
import json
from pathlib import Path
from datetime import datetime
from urllib.error import HTTPError

import pytest


def load(path):
    target=Path(__file__).resolve().parents[2]/path
    spec=importlib.util.spec_from_file_location(target.stem,target)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release=load('scripts/nightly_ui_release.py')
verifier=load('tools/verify_local_reads.py')


@pytest.fixture
def staged(tmp_path,monkeypatch):
    repo=tmp_path/'repo'
    out=tmp_path/'output'
    work=out/'prepared'
    old=repo/'frontend/dist/index.html'
    release.put(old,b'old')
    release.put(work/'dist/index.html',b'new')
    release.put(work/'dist/assets/index-tested.js',b'code')
    source=repo/'frontend/src/App.vue'
    release.put(source,b'<template/>')
    process={'pid':777,'cwd':'backend','argv':['uvicorn']}
    baseline=dict(orders_count=1,orders_sha256='original',orders_prefix_sha256='original-prefix',
                  db_started='stable',schema_revision='v1')
    manifest=dict(repo=str(repo),stage=work.name,day='2026-12-11',expected=process,baseline=baseline,
                  src=release.sources(repo),dist=release.hashes(work/'dist',(work/'dist').rglob('*')),
                  release_program=release.sha(Path(release.__file__)),test_logs={},commit='test')
    release.write_json(out/'verified-release.json',manifest)
    monkeypatch.setattr(release,'identity',lambda:dict(process))
    monkeypatch.setattr(release,'gate_day',lambda *a:None)
    monkeypatch.setattr(release,'db_state',lambda prefix_count=None:dict(baseline))
    monkeypatch.setattr(release,'http',lambda path:old.read_bytes())
    monkeypatch.setattr(release,'health',lambda:{'status':'ok'})
    return repo,out,manifest


def test_publish_changes_only_static_assets_and_keeps_pid(staged):
    repo,out,_=staged
    release.deploy(out)
    record=json.loads((out/'deployment.json').read_text())
    assert record['passed'] and record['backend_restarted'] is False
    assert record['previous']==record['current']
    assert (repo/'frontend/dist/index.html').read_bytes()==b'new'
    assert (out/'previous-static/index.html').read_bytes()==b'old'


@pytest.mark.parametrize('changed',('prior_order','pid','asset','source'))
@pytest.mark.parametrize('immediate',(False,True))
def test_refuse_unverified_or_changed_inputs(staged,monkeypatch,changed,immediate):
    repo,out,manifest=staged
    if changed=='prior_order':
        monkeypatch.setattr(release,'db_state',lambda _:{**manifest['baseline'],'orders_prefix_sha256':'different'})
    elif changed=='pid':
        monkeypatch.setattr(release,'identity',lambda:{**manifest['expected'],'pid':888})
    elif changed=='asset':
        (out/manifest['stage']/'dist/assets/index-tested.js').write_bytes(b'untested')
    else:
        (repo/'frontend/src/App.vue').unlink()
    with pytest.raises(RuntimeError):
        release.deploy(out,immediate=immediate)
    assert (repo/'frontend/dist/index.html').read_bytes()==b'old'


def test_restore_previous_index_on_failed_postflight(staged,monkeypatch):
    repo,out,_=staged
    monkeypatch.setattr(release,'http',lambda path:b'old')
    with pytest.raises(RuntimeError,match='8899'):
        release.deploy(out)
    assert (repo/'frontend/dist/index.html').read_bytes()==b'old'
    assert json.loads((out/'deployment.json').read_text())['passed'] is False


def test_twenty_requests_continue_through_one_upstream_error(monkeypatch):
    class Response(io.BytesIO):
        status=200
    visited=[]
    def get(url,timeout):
        visited.append(url)
        if len(visited)==3:
            raise HTTPError(url,503,'test',{},None)
        body={'period_cache':{'upstream_calls':10},'gateway':{'remoteCalls':41},'datasets':['one']}
        return Response(json.dumps(body).encode())
    monkeypatch.setattr(verifier,'urlopen',get)
    result=verifier.verify('http://not-an-actual-server','2026-12-10')
    assert len(visited)==22 and len(result['actions'])==20
    assert result['actions'][1]['http']==503 and result['passed'] is False
    assert result['counters_before']==result['counters_after']=={'gateway':41,'chart_upstream':10}

def test_explicit_publish_outside_window_requires_current_shanghai_day(monkeypatch):
    class AtNine(datetime):
        @classmethod
        def now(cls, tz):
            return datetime(2026,12,11,9,0,tzinfo=release.SH).astimezone(tz)

    monkeypatch.setattr(release,'datetime',AtNine)
    release.gate_day('2026-12-11','publish_now')
    with pytest.raises(RuntimeError,match='执行窗口'):
        release.gate_day('2026-12-11','publish')
    with pytest.raises(RuntimeError,match='日期'):
        release.gate_day('2026-12-10','publish_now')


def test_cli_deploy_now_forwards_explicit_request(tmp_path,monkeypatch):
    args=[]
    monkeypatch.setattr(release,'deploy',lambda out,immediate=False:args.append((out,immediate)))
    monkeypatch.setattr(release.os,'umask',lambda mode:None)
    monkeypatch.setattr(release.sys,'argv',['release','deploy','--output',str(tmp_path),'--now'])
    release.main()
    assert args==[(tmp_path,True)]
