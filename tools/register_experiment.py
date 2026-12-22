"""Local-only experiment registry. This command never runs, deploys or tunes a strategy."""
import argparse
import asyncio
from datetime import date
import json
from pathlib import Path
import sys

from dotenv import load_dotenv

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))


async def main():
    import os
    load_dotenv(Path(os.environ.get('GUANMAI_CONFIG',Path.home()/'.config/guanmai/runtime.env')))
    if 'GUANMAI_STATE' in os.environ:
        os.environ.setdefault('PG_HOST',str(Path(os.environ['GUANMAI_STATE'])/'socket'))
    from app.services import experiment_lab as lab
    from app.database import engine

    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--schema',choices=['plan','receipt'],help='导出登记或留出期回执格式，离线可用')
    mode.add_argument('--plan',type=Path,help='在首个留出日前登记只读计划，输出实验编号')
    mode.add_argument('--receipt',type=Path,help='提交一个窗口的严格配对回执，必须同时给出 --day 和 --as-of')
    parser.add_argument('--day',type=date.fromisoformat,help='门槛报告日期')
    parser.add_argument('--as-of',type=lab.paired.timestamp,help='与回执一致的完整研究截止时点，含时区')
    args = parser.parse_args()
    if args.schema:
        schema = (lab.Plan if args.schema=='plan' else lab.Receipt).model_json_schema()
        print(json.dumps(schema,ensure_ascii=False,indent=2))
        return
    if args.receipt and (not args.day or not args.as_of):
        parser.error("提交回执须同时给出 --day 和含时区的 --as-of")
    try:
        calendar = await lab.stored_calendar()
        if args.plan:
            key = lab.publish_plan(lab.Plan.model_validate_json(args.plan.read_bytes()),calendar)
        else:
            key = lab.publish_receipt(args.receipt,calendar,args.day,args.as_of)
    except lab.ValidationError as exc:
        parser.error('参数格式错误，请核对 --schema。首个问题字段为 '+str(exc.errors()[0]['loc']))
    except FileExistsError:
        parser.error('该实验或窗口已登记，禁止覆盖')
    except (ValueError, OSError, lab.SQLAlchemyError) as exc:
        parser.error(str(exc) if isinstance(exc,ValueError) else '无法读取本地日历或回执')
    finally:
        await engine.dispose()
    print(json.dumps(dict(experiment_id=key,automatic_activation=False),ensure_ascii=False))


if __name__=='__main__':
    asyncio.run(main())
