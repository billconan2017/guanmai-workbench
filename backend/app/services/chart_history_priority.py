"""Bring opened, incomplete stock histories forward in the existing verified qfq campaign."""
from datetime import date
from pathlib import Path
import re

from app.services import daily_warehouse


def request(code, observed_day):
    if not re.fullmatch(r'[0-9]{6}',code):
        raise ValueError('无效证券代码')
    target=date.fromisoformat(observed_day).isoformat()
    folder=daily_warehouse.ROOT/'history_repair'/'view-priority'/target
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    try:
        (folder/code).touch(exist_ok=False)
    except FileExistsError:
        pass
    return {'state':'requested','day':target}


def requested(observed_day):
    folder=daily_warehouse.ROOT/'history_repair'/'view-priority'/observed_day
    return sorted((p.name for p in folder.glob('[0-9]'*6)),
                  key=lambda name:(folder/name).stat().st_mtime_ns)


def next_batch(remaining, observed_day, *, size=5):
    # Up to four viewer priorities and at least one normal stock per batch.
    # Dated markers survive crashes; the worker's ordinary checkpoint verifies
    # previously published stocks before it may issue another upstream request.
    priority=[code for code in requested(observed_day) if code in remaining][:size-1]
    batch=priority.copy()
    for code in remaining:
        if len(batch)==size:
            break
        if code not in batch:
            batch.append(code)
    for code in batch:
        remaining.pop(code)
    return batch
