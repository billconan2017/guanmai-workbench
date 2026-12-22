"""A bounded async TTL cache. Identical calls share work even if one reader disconnects."""
import asyncio
from collections import OrderedDict
from collections.abc import Mapping
from functools import wraps
from inspect import signature
from time import monotonic


def cache_key(value):
    if isinstance(value, Mapping):
        return (dict, frozenset((key,cache_key(item)) for key,item in value.items()))
    if isinstance(value, (tuple,list)):
        return (type(value),tuple(cache_key(item) for item in value))
    if isinstance(value, (set,frozenset)):
        return (type(value),frozenset(cache_key(item) for item in value))
    return (type(value),value)


def ttl_singleflight(seconds, maxsize=128, cache_if=lambda value: True, clock=monotonic):
    if seconds <= 0 or maxsize < 1:
        raise ValueError("positive TTL and maxsize required")

    def decorate(function):
        call_signature = signature(function)
        saved = OrderedDict()
        pending = {}
        stats = {"hits": 0, "loads": 0, "joined": 0}

        async def run(key, args, kwargs):
            try:
                result = await function(*args, **kwargs)
                if cache_if(result):
                    saved[key] = (clock() + seconds, result)
                    saved.move_to_end(key)
                    if len(saved) > maxsize:
                        saved.popitem(last=False)
                return result
            finally:
                pending.pop(key, None)

        def finish(task):
            if not task.cancelled():
                task.exception()  # Observe a failed load even if every waiter disconnected.

        @wraps(function)
        async def wrapped(*args, **kwargs):
            bound = call_signature.bind(*args, **kwargs)
            bound.apply_defaults()
            key = tuple((name,cache_key(value)) for name,value in bound.arguments.items())
            entry = saved.get(key)
            if entry is not None:
                if clock() < entry[0]:
                    stats["hits"] += 1
                    saved.move_to_end(key)
                    return entry[1]
                del saved[key]
            if key in pending:
                stats["joined"] += 1
            else:
                stats["loads"] += 1
                pending[key] = asyncio.create_task(run(key, args, kwargs))
                pending[key].add_done_callback(finish)
            return await asyncio.shield(pending[key])

        async def close():
            tasks = list(pending.values())
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            saved.clear()

        wrapped.close = close
        wrapped.cache_info = lambda: {**stats, "entries": len(saved), "inflight": len(pending)}
        return wrapped
    return decorate
