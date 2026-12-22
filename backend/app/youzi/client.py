"""柚子实时行情网关客户端（套餐 a0051「全部实时接口」）。

- 网关：https://youzi.example.invalid（`YOUZI_BASE` 可覆盖），鉴权用 query/body 里的 `key`
  （`YOUZI_KEY`，只从环境/配置文件读取，不进日志和错误文案）。
- 返回体是 `{"status": "成功", "columns": [...], "data"/"datas": [[...]]}`；
  HTTP 失败时可能仍带 JSON `{"status":"失败","error":"..."}`，这里统一归一成
  `{'ok': bool, 'code': str, 'msg': str, 'data': [dict], 'columns': [...], '_meta': {...}}`。
- 只读、无重试（失败由调用方决定是否重试）；同一参数有 TTL 内存缓存。
- 月租订阅套餐（不按次扣费）；`usage()` 仅记录本进程当日远程调用次数用作观测。
"""
import asyncio
import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from app.config import get_settings

DEFAULT_BASE = 'https://youzi.example.invalid'
CACHE_MAX = 200
SH = ZoneInfo('Asia/Shanghai')
AUTH_COOLDOWN = 300  # 每个拒绝范围冷却五分钟，之后借下一次正常请求探测，不另开轮询。
AUTH_MESSAGE = '柚子授权暂不可用，冷却后自动复核'


@dataclass
class _Refusal:
    code: str
    retry_at: float


def _denial(http, body):
    """A subscription refusal is not a transient '查询错误' or an empty session."""
    body = body if isinstance(body, dict) else {}
    # 正常回包也可能附带「会员到期日」或续费提醒。
    if 200 <= http < 300 and body.get('status') == '成功':
        return None
    message = ' '.join(str(body.get(k) or '') for k in ('error','msg','message','status')).lower()
    code = str(body.get('code', ''))
    if http == 401 or code == '401':
        return 'invalid_key'
    if http == 403 or code == '403' or any(term in message for term in (
            '未开通', '未购买', '无权限', '没有权限', '权限不足', '无权访问', '未授权',
            'forbidden', 'permission denied', '没有开通')):
        return 'access_denied'
    if any(term in message for term in (
            'key错误', 'key无效', '无效的key', 'key不存在', '密钥无效', 'key expired',
            'invalid key', 'unauthorized', '身份认证失败', '鉴权失败')):
        return 'invalid_key'
    if re.search(r'接口的?(?:授权|套餐|订阅|权限)?(?:已|已经)?(?:到期|过期)(?!日|时间)', message):
        return 'access_denied'
    if re.search(r'(?:套餐|订阅|会员|授权|账户|key|密钥|subscription)\s*(?:已|已经|has)?\s*'
                 r'(?:过期|到期|expired)(?!日|时间)', message):
        return 'expired'
    return None


class YouziClient:
    def __init__(self):
        self._http_client = None
        self._lock = asyncio.Lock()
        self._cache = {}
        self._access_epoch = None
        self._denied = {}
        # 本服务当日远程调用计数（仅观测：柚子按月租付费，这里只记本进程用量，不代表额度）
        self._usage = {'day': None, 'remote_calls': 0, 'by_path': {}}

    # ── 配置 ──────────────────────────────────────────────
    @property
    def base(self):
        return (get_settings().youzi_base or DEFAULT_BASE).rstrip('/')

    @property
    def key(self):
        return get_settings().youzi_key or ''

    def configured(self):
        return bool(self.key.strip())

    def access(self, path=None):
        """Last explicit refusal in this worker. No network probe and no credential output."""
        epoch = (datetime.now(SH).date(), self.base, hashlib.sha256(self.key.encode()).digest())
        if self._access_epoch != epoch:
            self._access_epoch = epoch
            self._denied.clear()
            self._cache.clear()
        if not self.configured():
            return 'not_configured'
        blocked = self._denied.get('*') or self._denied.get(path)
        return blocked.code if blocked else 'configured'

    def _mask(self, text):
        text = str(text or '')
        k = self.key
        return text.replace(k, '[REDACTED]') if k else text

    async def _client(self):
        if self._http_client is None:
            async with self._lock:
                if self._http_client is None:
                    self._http_client = httpx.AsyncClient(
                        timeout=httpx.Timeout(45.0, connect=8.0),
                        limits=httpx.Limits(max_connections=8, max_keepalive_connections=4))
        return self._http_client

    async def close(self):
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    # ── 调用 ──────────────────────────────────────────────
    def _cache_key(self, path, method, params):
        blob = json.dumps([path, method, sorted((k, str(v)) for k, v in params.items())], ensure_ascii=False)
        return hashlib.sha256(blob.encode()).hexdigest()

    def _cache_get(self, key):
        hit = self._cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        if hit:
            self._cache.pop(key, None)
        return None

    def _cache_put(self, key, value, ttl):
        if ttl and ttl > 0:
            if len(self._cache) >= CACHE_MAX:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = (time.monotonic() + ttl, value)

    async def call(self, path, params=None, *, method='GET', ttl=0, timeout=45):
        """GET(默认)/POST 调用。params 不含 key，自动带上；返回统一结构。"""
        params = {k: v for k, v in (params or {}).items() if v is not None}
        access = self.access(path)
        pending = {k: self._denied[k] for k in ('*', path) if k in self._denied}
        if access == 'not_configured' or any(r.retry_at > time.monotonic() for r in pending.values()):
            return {'ok': False, 'code': access, 'msg': '柚子未配置' if access == 'not_configured'
                    else AUTH_MESSAGE, 'data': [], 'columns': []}
        ck = self._cache_key(path, method, params)
        if ttl and not pending:
            cached = self._cache_get(ck)
            if cached is not None:
                return cached
        epoch = self._access_epoch
        # 在首个 await 前占住复核机会；并发请求只读拒绝状态。取消或超时也要恢复冷却。
        for refusal in pending.values():
            refusal.retry_at = float('inf')
        try:
            result = await self._request(path, params, method, timeout)
        finally:
            for refusal in pending.values():
                refusal.retry_at = time.monotonic() + AUTH_COOLDOWN
        if epoch != self._access_epoch:
            return result
        code = result['code']
        if result['ok'] or code == 'access_denied':
            # 续费后若只剩单接口受限，其他接口立即恢复。
            for scope, refusal in pending.items():
                if self._denied.get(scope) is refusal:
                    self._denied.pop(scope)
        if code in ('expired', 'invalid_key', 'access_denied'):
            scope = path if code == 'access_denied' else '*'
            self._denied[scope] = _Refusal(code, time.monotonic() + AUTH_COOLDOWN)
        elif result['ok'] and ttl:
            self._cache_put(ck, result, ttl)
        return result

    async def _request(self, path, params, method, timeout):
        started = time.monotonic()
        self._count(path)
        payload = {**params, 'key': self.key}
        url = self.base + path
        meta = {}
        try:
            client = await self._client()
            if method == 'POST':
                resp = await client.post(url, data=payload, timeout=timeout)
            else:
                resp = await client.get(url, params=payload, timeout=timeout)
        except httpx.TimeoutException:
            return {'ok': False, 'code': 'timeout', 'msg': '柚子接口超时', 'data': [], 'columns': [],
                    '_meta': {'elapsedMs': round((time.monotonic() - started) * 1000)}}
        except httpx.HTTPError as exc:
            return {'ok': False, 'code': 'transport_error', 'msg': self._mask(f'柚子连接失败 ({type(exc).__name__})'),
                    'data': [], 'columns': [], '_meta': {'elapsedMs': round((time.monotonic() - started) * 1000)}}
        elapsed = round((time.monotonic() - started) * 1000)
        meta['elapsedMs'] = elapsed
        meta['httpStatus'] = resp.status_code
        try:
            body = resp.json()
        except ValueError:
            body = None
        denied = _denial(resp.status_code, body)
        if denied:
            return {'ok': False, 'code': denied, 'msg': AUTH_MESSAGE,
                    'data': [], 'columns': [], '_meta': meta}
        if not isinstance(body, dict):
            code = 'http_%d' % resp.status_code if resp.status_code >= 400 else 'bad_payload'
            return {'ok': False, 'code': code, 'msg': self._mask(f'柚子返回非 JSON（HTTP {resp.status_code}）'),
                    'data': [], 'columns': [], '_meta': meta}
        status = str(body.get('status') or '')
        if resp.status_code >= 400:
            err = self._mask(body.get('error') or body.get('msg') or f'HTTP {resp.status_code}')
            return {'ok': False, 'code': 'http_%d' % resp.status_code, 'msg': err[:200], 'data': [], 'columns': [],
                    '_meta': meta}
        if status == '失败':
            err = self._mask(body.get('error') or body.get('msg') or '业务失败')
            return {'ok': False, 'code': 'business_error', 'msg': err[:200], 'data': [], 'columns': [],
                    '_meta': meta}
        columns = body.get('columns') or []
        raw = body.get('data')
        if raw is None:
            raw = body.get('datas')
        rows = []
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict):
                    rows.append(item)
                elif isinstance(item, list) and columns:
                    rows.append(dict(zip(columns, item)))
                elif isinstance(item, list):
                    rows.append({str(i): v for i, v in enumerate(item)})
        return {'ok': True, 'code': 0, 'msg': '', 'data': rows, 'columns': list(columns), '_meta': meta}


    # ── 当日用量（仅本进程内存计数，不落盘、不扣减判断） ──────────────
    def _count(self, path):
        day = time.strftime('%Y-%m-%d')
        if self._usage['day'] != day:
            self._usage = {'day': day, 'remote_calls': 0, 'by_path': {}}
        self._usage['remote_calls'] += 1
        self._usage['by_path'][path] = self._usage['by_path'].get(path, 0) + 1

    def usage(self):
        day = time.strftime('%Y-%m-%d')
        if self._usage['day'] != day:
            return {'day': day, 'remote_calls': 0, 'by_path': {}}
        return {'day': day, 'remote_calls': self._usage['remote_calls'],
                'by_path': dict(self._usage['by_path'])}


# 上游瞬时失败（5xx / 业务「查询错误」）同参数重试即可恢复；超时/连接失败不重试，避免请求拖长。
TRANSIENT_CODES = ('http_500', 'http_502', 'http_503', 'business_error')


async def call_retry(path, params=None, *, method='GET', ttl=0, timeout=45, attempts=3, backoff=0.4):
    """带有限重试的调用：只对瞬时失败重试，失败结果不写缓存。"""
    result = await youzi.call(path, params, method=method, ttl=ttl, timeout=timeout)
    for attempt in range(1, attempts):
        if result.get('ok') or result.get('code') not in TRANSIENT_CODES:
            break
        await asyncio.sleep(backoff * attempt)
        result = await youzi.call(path, params, method=method, ttl=ttl, timeout=timeout)
    return result


youzi = YouziClient()
