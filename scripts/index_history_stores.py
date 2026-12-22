"""Index retained historical SQLite stores without copying or modifying their data."""
import argparse,sys,json
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
from app.services.history_index import build
if __name__=='__main__':
 ap=argparse.ArgumentParser();ap.add_argument('paths',nargs='+');args=ap.parse_args()
 print(json.dumps(build(args.paths),ensure_ascii=False))
