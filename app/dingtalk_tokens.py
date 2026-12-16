"""One in-process refresh per app credential pair. Nothing is persisted."""
import asyncio
import hashlib
import threading
import time
from concurrent.futures import Future

_lock = threading.Lock()
_tokens = {}
_inflight = {}


def _key(settings):
    return hashlib.sha256((settings.dingtalk_app_key + "\0" + settings.dingtalk_app_secret).encode()).digest()


def invalidate(settings, rejected):
    if not rejected:
        return
    key = _key(settings)
    with _lock:
        if _tokens.get(key, (None,))[0] == rejected:
            _tokens.pop(key, None)


async def access_token(settings, refresh):
    key = _key(settings)
    with _lock:
        cached = _tokens.get(key)
        if cached and cached[1] > time.monotonic() + 60:
            return cached[0]
        pending = _inflight.get(key)
        leader = pending is None
        if leader:
            pending = _inflight[key] = Future()
    if not leader:
        return await asyncio.shield(asyncio.wrap_future(pending))
    try:
        started = time.monotonic()
        token, lifetime = await refresh()
        with _lock:
            if len(_tokens) >= 8:
                _tokens.pop(next(iter(_tokens)))
            _tokens[key] = (token, started + min(lifetime, 7200))
        pending.set_result(token)
        return token
    except BaseException as exc:
        pending.set_exception(exc)
        raise
    finally:
        with _lock:
            _inflight.pop(key, None)
