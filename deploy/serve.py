"""Local standalone entry point. All credentials and database state stay outside Git."""
from pathlib import Path
import os,subprocess,getpass
from dotenv import dotenv_values
os.umask(0o077)
repo=Path(__file__).resolve().parents[1]
config=Path(os.environ.get('GUANMAI_CONFIG',str(Path.home()/'.config/guanmai/runtime.env')))
env={**os.environ,**{k:v for k,v in dotenv_values(config).items() if v is not None}}
if not env.get('LIANGMAI_TOKEN'):raise SystemExit('Configure LIANGMAI_TOKEN outside the repository first')
base=Path(env.get('GUANMAI_STATE',str(Path.home()/'.local/share/guanmai/postgres')))
pg=Path(env.get('PG_BIN','/usr/lib/postgresql/16/bin'))
port=env.get('PG_PORT','55440');user=env.get('PG_USER',getpass.getuser())
base.mkdir(parents=True,exist_ok=True,mode=0o700);socket=base/'socket';socket.mkdir(exist_ok=True,mode=0o700)
if not (base/'cluster/PG_VERSION').is_file():
    subprocess.run([str(pg/'initdb'),'-D',str(base/'cluster'),'-A','trust','--no-locale','-E','UTF8','-U',user],check=True,stdout=subprocess.DEVNULL)
if subprocess.run([str(pg/'pg_ctl'),'-D',str(base/'cluster'),'status'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode:
    subprocess.run([str(pg/'pg_ctl'),'-D',str(base/'cluster'),'-l',str(base/'postgres.log'),'-o',f"-k {socket} -h '' -p {port}",'-w','start'],check=True,stdout=subprocess.DEVNULL)
env.update(PG_HOST=str(socket),PG_PORT=port,PG_USER=user,PG_DATABASE=env.get('PG_DATABASE','postgres'),PG_PASSWORD='',SCHEDULER_ENABLED='false',REDIS_PORT=env.get('REDIS_PORT','1'),PYTHONPATH=str(repo/'backend'))
env['PYTHONPATH']=os.pathsep.join([str(repo),str(repo/'backend')])
python=str(repo/'.venv/bin/python')
subprocess.run([python,'-m','alembic','upgrade','head'],cwd=repo/'backend',env=env,check=True)
os.chdir(repo/'backend')
os.execve(python,[python,'-m','uvicorn','app.main:app','--host',env.get('GUANMAI_HOST','127.0.0.1'),'--port',env.get('GUANMAI_PORT','8899'),'--workers','1','--timeout-graceful-shutdown','12','--log-level','warning'],env)
