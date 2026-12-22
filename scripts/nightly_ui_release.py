"""Stage a tested local release, audit local reads at close, and publish verified static assets in the scheduled or explicit same-day release window."""
import argparse
from datetime import datetime, time as clock
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback
from urllib.request import urlopen
from zoneinfo import ZoneInfo

import psycopg2

SH = ZoneInfo('Asia/Shanghai')
URL = 'http://127.0.0.1:8899'
UNIT = 'guanmai-workbench.service'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def sha(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def put(path, body):
    """Atomic publication with no partial index/receipt visible to the service or timer."""
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(body)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def write_json(path, val):
    put(path,json.dumps(val,ensure_ascii=False,indent=2,sort_keys=True).encode())


def hashes(base, paths):
    return {str(p.relative_to(base)):sha(p) for p in sorted(paths) if p.is_file()}


SOURCE_DIRS = ('backend/app','backend/alembic','backend/tests','frontend/src','frontend/public','frontend/tools')
SOURCE_FILES = (
    'backend/pytest.ini','backend/alembic.ini','backend/requirements.txt','backend/requirements-dev.txt',
    'frontend/index.html','frontend/package.json','frontend/package-lock.json','frontend/vite.config.js',
    'scripts/check_isolated_pipeline.py','scripts/nightly_ui_release.py','tools/verify_local_reads.py')


def sources(repo):
    """Hash importable and tested code, including working-tree additions."""
    files = [f for d in SOURCE_DIRS for f in (repo/d).rglob('*')
             if '__pycache__' not in f.parts and f.suffix not in {'.pyc','.pyo'}]
    files.extend(repo/f for f in SOURCE_FILES)
    return hashes(repo,files)


def same(expected, actual, label):
    changed = [k for k in sorted(set(expected)|set(actual)) if expected.get(k)!=actual.get(k)]
    if changed:
        raise RuntimeError(f'{label}与已测试版本不一致：{changed[:60]}')


def system(*args):
    return subprocess.check_output(['systemctl','--user',*args],text=True).strip()


def prop(key):
    return system('show',UNIT,'-p',key,'--value')


def identity():
    pid = int(prop('MainPID'))
    if pid<2 or prop('ActiveState')!='active':
        raise RuntimeError('当前服务无有效主进程')
    proc = Path('/proc')/str(pid)
    argv = list(map(os.fsdecode,(proc/'cmdline').read_bytes().rstrip(b'\0').split(b'\0')))
    if not ('uvicorn' in argv and 'app.main:app' in argv and '--port' in argv and argv[argv.index('--port')+1]=='8899'):
        raise RuntimeError('实际主进程不匹配 8899 Uvicorn')
    return dict(pid=pid,argv=argv,cwd=str((proc/'cwd').resolve(strict=True)))


def run_log(cmd,cwd,out,stem,env=None):
    with (out/(stem+'.stdout.log')).open('wb') as std, (out/(stem+'.stderr.log')).open('wb') as err:
        subprocess.run(cmd,cwd=cwd,stdout=std,stderr=err,check=True,env=env)


def prepare(repo,out,day,revision,expected_pid):
    if (out/'deployment.json').exists():
        raise RuntimeError('该次发布已执行，禁止覆盖验收')
    expected = sources(repo)
    commit = subprocess.check_output(['git','rev-parse','--verify',revision+'^{commit}'],cwd=repo,text=True).strip()
    head = subprocess.check_output(['git','rev-parse','HEAD'],cwd=repo,text=True).strip()
    tracked = {os.fsdecode(s) for s in subprocess.check_output(['git','ls-files','-z'],cwd=repo).split(b'\0') if s}
    if head!=commit or set(expected)-tracked:
        raise RuntimeError('本次发布源码尚未完整提交到指定版本')
    subprocess.run(['git','diff','--quiet',commit,'--',*SOURCE_DIRS,*SOURCE_FILES],cwd=repo,check=True)
    frontend = repo/'frontend'
    tests = sorted((frontend/'src').rglob('*.test.mjs'))+sorted((frontend/'tools').rglob('*.test.mjs'))
    if not tests:
        raise RuntimeError('未发现前端测试')
    work = Path(tempfile.mkdtemp(prefix='prepared-',dir=out))
    uvicorn = identity()
    if uvicorn['pid']!=expected_pid or uvicorn['cwd']!=str(repo/'backend'):
        raise RuntimeError('运行中的服务目录与测试仓库不一致')
    python = repo/'.venv/bin/python'
    with tempfile.TemporaryDirectory(prefix='guanmai-preflight-') as private:
        env=dict(os.environ)
        for key in ('GUANMAI_CHART_ROOT','GUANMAI_SNAPSHOT_ROOT','GUANMAI_MARKET_MINUTE_ROOT','GUANMAI_DATAHUB_CACHE_ROOT'):
            env[key]=str(Path(private)/key)
        run_log([python,repo/'scripts/check_isolated_pipeline.py'],repo,work,'backend-test',env)
    run_log(['node','--test',*tests], frontend, work,'frontend-test')
    run_log(['npm','run','build','--','--outDir',work/'dist','--emptyOutDir'],frontend,work,'frontend-build')
    dist = hashes(work/'dist',(work/'dist').rglob('*'))
    if 'index.html' not in dist or not any(k.startswith('assets/index-') and k.endswith('.js') for k in dist):
        raise RuntimeError('构建没有有效的入口文件')
    same(expected,sources(repo),'准备期间源码')
    put(work/'release.py',Path(__file__).read_bytes())
    stamp = dict(repo=str(repo),day=day,prepared_at=datetime.now(SH).isoformat(),stage=work.name,
                 commit=commit,
                 expected=uvicorn,src=expected,dist=dist,baseline=db_state(),
                 test_logs=hashes(work,work.glob('*.log')),release_program=sha(work/'release.py'))
    put(out/'pinned-verify.py',(repo/'tools/verify_local_reads.py').read_bytes())
    put(out/'verify-sha256.txt',expected['tools/verify_local_reads.py'].encode())
    put(out/'pinned-release.py',Path(__file__).read_bytes())
    write_json(out/'verified-release.json',stamp)
    print(json.dumps(dict(staged=work.name,source_files=len(expected),assets=len(dist),commit=stamp['commit'])))


def db_state(prefix_count=None):
    # Only the pre-existing local PG cluster serving 8899. Never record DSNs or account rows.
    with psycopg2.connect(host=str(Path.home()/'.local/share/guanmai/postgres/socket'),port=55440,
                         dbname='postgres',user=os.environ.get('PG_USER') or os.environ['USER'],connect_timeout=3,options='-c default_transaction_read_only=on') as conn:
        with conn.cursor() as cur:
            cur.execute("""SELECT (state->'orders')::text,pg_postmaster_start_time(),
                      (SELECT version_num FROM alembic_version) FROM wb_sim_account WHERE id=1""")
            orders,pg_start,version=cur.fetchone()
            history=json.loads(orders)
            if not isinstance(history,list):
                raise ValueError('缺少可核对的本地模拟订单数组')
            cur.execute("""SELECT table_name FROM information_schema.tables WHERE table_schema='public'
                       AND table_type='BASE TABLE' ORDER BY table_name COLLATE "C" """)
            tables=[r[0] for r in cur]
            cur.execute("""SELECT table_name,column_name,ordinal_position,udt_name,is_nullable,column_default
                FROM information_schema.columns WHERE table_schema='public'
                ORDER BY table_name COLLATE "C",ordinal_position""")
            columns=cur.fetchall()
    prefix=history if prefix_count is None else history[:prefix_count]
    return dict(orders_count=len(history),orders_sha256=digest(orders.encode()),
                orders_prefix_sha256=digest(json.dumps(prefix,sort_keys=True,separators=(',',':')).encode()),
                table_count=len(tables),tables_sha256=digest('\n'.join(tables).encode()),
                columns_sha256=digest(json.dumps(columns,ensure_ascii=False).encode()),
                db_started=pg_start.isoformat(),schema_revision=version)


def http(path):
    with urlopen(URL+path,timeout=2) as res:
        return res.read()


def health():
    value=json.loads(http('/api/health'))
    if value.get('status')!='ok':
        raise RuntimeError('8899 健康检查失败')
    return value


def gate_day(day, kind):
    now=datetime.now(SH)
    if now.date().isoformat()!=day:
        raise RuntimeError(f'封版日期 {day} 与上海当前日期不一致')
    if kind=='publish_now':
        return
    lower,upper=(clock(8,15),clock(8,50)) if kind=='publish' else (clock(18,35),clock(18,45))
    if not lower<=now.time()<upper:
        raise RuntimeError(f'不在上海时间 {day} {lower}–{upper} 执行窗口')


def night_check(repo,out,day):
    gate_day(day,'check')
    receipt_path=out/'18-35-本地读验收.json'
    if receipt_path.exists():
        raise RuntimeError('已存在本次收盘验收结果')
    record=dict(started_at=datetime.now(SH).isoformat(),previous=identity(),health_before=health(),
                database_before=db_state(),frontend_sha256=digest(http('/')),read_only_http=True)
    write_json(receipt_path,record)
    try:
        verifier=out/'pinned-verify.py'
        if sha(verifier)!=(out/'verify-sha256.txt').read_text().strip():
            raise RuntimeError('收盘验收程序与已固定的版本不符')
        actions={}
        try:
            run_log([repo/'.venv/bin/python',verifier,'--base',URL,'--day',day,
                     '--output',out/'20-actions.json'],repo,out,'20-actions')
        finally:
            record.update(current=identity(),health_after=health(),database_after=db_state())
            if (out/'20-actions.json').is_file():
                actions=json.loads((out/'20-actions.json').read_bytes())
                record.update(chart_upstream_delta=actions['chart_upstream_delta'],
                              gateway_delta_including_background=actions['gateway_delta_including_background'])
        if len(actions.get('actions',[]))!=20 or not actions.get('passed'):
            raise RuntimeError('收盘后的20次本地读不符合门槛')
        same(record['previous'],record['current'],'收盘检查期间进程身份')
        same(record['database_before'],record['database_after'],'收盘检查期间数据库及订单')
        record['passed']=True
    except Exception as exc:
        record.update(passed=False,error=f'{type(exc).__name__}: {exc}')
        raise
    finally:
        record['ended_at']=datetime.now(SH).isoformat()
        write_json(receipt_path,record)


def deploy(out, *, immediate=False):
    receipt_path=out/'deployment.json'
    if receipt_path.exists():
        raise RuntimeError('已存在实际发布记录，拒绝重复执行')
    manifest=json.loads((out/'verified-release.json').read_bytes())
    gate_day(manifest['day'],'publish_now' if immediate else 'publish')
    repo=Path(manifest['repo'])
    work=out/manifest['stage']
    if sha(Path(__file__))!=manifest['release_program']:
        raise RuntimeError('正在运行的发布脚本与封版版本不符')
    same(manifest['src'],sources(repo),'服务和前端源码')
    same(manifest['dist'],hashes(work/'dist',(work/'dist').rglob('*')),'待发布前端')
    same(manifest['test_logs'],hashes(work,work.glob('*.log')),'测试及构建凭据')
    prev=identity()
    same(manifest['expected'],prev,'已部署后端的进程身份')
    dest=repo/'frontend/dist'
    if http('/')!=(dest/'index.html').read_bytes():
        raise RuntimeError('前端发布目录与 8899 实际页面不一致')
    db_before=db_state(manifest['baseline']['orders_count'])
    same({k:v for k,v in manifest['baseline'].items() if k not in ('orders_count','orders_sha256','orders_prefix_sha256')},
         {k:v for k,v in db_before.items() if k not in ('orders_count','orders_sha256','orders_prefix_sha256')},'数据库身份和结构')
    if (db_before['orders_count']<manifest['baseline']['orders_count'] or
            db_before['orders_prefix_sha256']!=manifest['baseline']['orders_prefix_sha256']):
        raise RuntimeError('历史订单被删改，保留当前界面')
    record=dict(started_at=datetime.now(SH).isoformat(),previous=prev,health_before=health(),
                database_before=db_before,frontend_before=sha(dest/'index.html'),commit=manifest['commit'],
                backend_restarted=False,publish_mode='manual' if immediate else 'scheduled')
    write_json(receipt_path,record)
    backup=out/'previous-static'
    modified=[]
    try:
        for name in sorted(manifest['dist'],key=lambda n:n=='index.html'):
            source,target=work/'dist'/name,dest/name
            if target.is_file():
                if sha(target)==manifest['dist'][name]:
                    continue
                put(backup/name,target.read_bytes())
                modified.append(name)
            put(target,source.read_bytes())
            target.chmod(0o644)
        same(manifest['dist'],{name:sha(dest/name) for name in manifest['dist']},'线上前端')
        if digest(http('/'))!=manifest['dist']['index.html']:
            raise RuntimeError('8899 首页仍非封版 HTML')
        record.update(current=identity(),health_after=health(),database_after=db_state(manifest['baseline']['orders_count']),
                      frontend_after=sha(dest/'index.html'))
        same(prev,record['current'],'前端发布期间后端身份')
        same(db_before,record['database_after'],'前端发布期间数据库及订单')
        record['passed']=True
    except Exception as exc:
        # Only static files previously served by 8899 need to be restored.
        # Unselected content-hashed assets are harmless to existing browser sessions.
        for name in reversed(modified):
            put(dest/name,(backup/name).read_bytes())
            (dest/name).chmod(0o644)
        record.update(passed=False,error=f'{type(exc).__name__}: {exc}',restored=modified)
        raise
    finally:
        record['ended_at']=datetime.now(SH).isoformat()
        write_json(receipt_path,record)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('prepare','check','deploy'))
    parser.add_argument('--repo',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--day')
    parser.add_argument('--revision')
    parser.add_argument('--expected-pid',type=int)
    parser.add_argument('--now',action='store_true',help='手工立即发布上海当日已封版并通过验证的静态资源')
    args=parser.parse_args()
    if args.now and args.action!='deploy':
        parser.error('--now is only valid with deploy')
    os.environ.setdefault('XDG_RUNTIME_DIR',f'/run/user/{os.getuid()}')
    os.umask(0o077)
    out=args.output.resolve()
    out.mkdir(exist_ok=True,parents=True,mode=0o700)
    if args.action=='prepare':
        if not args.repo or not args.day or not args.revision or not args.expected_pid:
            parser.error('prepare requires --repo, --day, --expected-pid and a frozen --revision')
        prepare(args.repo.resolve(),out,args.day,args.revision,args.expected_pid)
    else:
        try:
            if args.action=='check':
                if not args.repo or not args.day:
                    parser.error('check requires --repo and --day')
                night_check(args.repo.resolve(),out,args.day)
            else:
                deploy(out,immediate=args.now)
        except Exception:
            # Include preflight refusals (before a deployment receipt exists).
            with (out/(args.action+'.stderr.log')).open('a') as f:
                print(datetime.now(SH).isoformat(),file=f)
                traceback.print_exc(file=f)
            raise


if __name__=='__main__':
    main()
