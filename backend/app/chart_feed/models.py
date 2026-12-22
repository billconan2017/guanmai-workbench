"""Public snapshot contract. All prices are unadjusted CNY, times are Shanghai local."""
from dataclasses import dataclass
from datetime import date as Date
import re
from typing import Protocol


@dataclass
class BarBatch:
    code: str
    frequency: str
    rows: list[dict]
    quality: dict


class MarketDataProvider(Protocol):
    async def get_intraday(self, code: str, date: str) -> BarBatch: ...
    async def get_daily(self, code: str, start: str, end: str) -> BarBatch: ...


def check_code(code: str) -> str:
    if not isinstance(code, str) or not re.fullmatch(r'[0-9]{6}', code):
        raise ValueError('股票代码需为六位数字')
    return code


def check_day(day: str) -> str:
    if not isinstance(day, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', day):
        raise ValueError('日期格式须为 YYYY-MM-DD')
    return Date.fromisoformat(day).isoformat()
