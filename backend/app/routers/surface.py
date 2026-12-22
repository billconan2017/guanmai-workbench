"""把 /api/workbench 上已实现的端点按接口面重新挂载。

实盘面（/api/live）与复盘面（/api/review）各自有独立路由表；共享的只读
读模型（账户快照、图表、筛选）在两面各挂一份，避免复盘页去调 /api/live。
挂载复用同一个 handler，签名与校验完全一致，不会出现两套口径。
"""
from app.routers import workbench as wb

PREFIX = '/api/workbench'


def _workbench_routes():
    """/api/workbench 的端点分散在 workbench、chart_feed、minute_watch 三个 router 上。"""
    from app.routers import chart_feed, minute_watch
    for router in (wb.router, chart_feed.router, minute_watch.router):
        yield from router.routes


def _index():
    out = {}
    for route in _workbench_routes():
        path = getattr(route, 'path', '')
        if not path.startswith(PREFIX):
            continue
        out.setdefault(path[len(PREFIX):].lstrip('/'), []).append(route)
    return out


def mount(router, paths):
    """按子路径（不带前导斜杠）把 workbench 的端点挂到另一个 router 上。"""
    index = _index()
    missing = sorted(p for p in paths if p not in index)
    if missing:
        raise RuntimeError('surface mount: 未找到端点 ' + ', '.join(missing))
    for path in paths:
        full = router.prefix + '/' + path
        for route in index[path]:
            methods = sorted(route.methods)
            # 同一路径可能有多个方法（如 /plans GET + POST），必须按方法去重，
            # 否则第二个方法会被误判为“已存在”而漏挂，导致 404。
            existing = {
                (r.path, m)
                for r in router.routes
                for m in (getattr(r, 'methods', None) or [])
            }
            if any((full, m) in existing for m in methods):
                continue
            router.add_api_route('/' + path, route.endpoint, methods=methods,
                                 name=f'{router.prefix.strip("/").replace("/", "_")}_{route.name}',
                                 tags=router.tags)
