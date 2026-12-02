"""Host-shared request pacing. No SQL, credentials or request data in its state."""
import asyncio
import hashlib
import os
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path


UPSTREAM_WAIT_CODES = frozenset({
    'dingtalk_org_month_exhausted', 'dingtalk_rate_limited',
    'dingtalk_upstream_unavailable', 'dingtalk_upstream_permission_wait',
})


@contextmanager
def shared_lock(settings, name):
    path = _state_path(settings, name)
    path.parent.mkdir(mode=0o770, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o660)
    with os.fdopen(fd, 'r+b') as handle:
        locked = False
        try:
            if os.name == 'nt':
                import msvcrt
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                except OSError as exc:
                    if exc.errno not in (13, 36):
                        raise
            else:
                import fcntl
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                except BlockingIOError:
                    pass
            yield handle if locked else None
        finally:
            if locked:
                if os.name == 'nt':
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)


def _state_path(settings, name):
    root = Path(settings.dingtalk_rate_dir or (Path(tempfile.gettempdir()) / 'kg-dingtalk-rate'))
    key = hashlib.sha256(settings.dingtalk_app_key.encode()).hexdigest()[:24]
    return root / (key + '-' + name)


def _try_slot(settings):
    with shared_lock(settings, 'qps') as handle:
        if handle is None:
            return 0.01
        now = time.monotonic_ns()
        interval = 1_000_000_000 / settings.dingtalk_qps
        handle.seek(1)  # byte zero is reserved for the Windows lock
        raw = handle.read(64)
        last = int(raw) if raw else 0
        delay = (last + interval - now) / 1_000_000_000
        if 0 < delay <= 1 and last <= now:
            return delay
        handle.seek(0)
        handle.write(b'0' + str(now).encode())
        handle.truncate()
        handle.flush()
        return 0


async def acquire(settings):
    """Reserve at send time, never future slots; cancellation cannot strand a queue."""
    try:
        while True:
            delay = _try_slot(settings)
            if not delay:
                return
            await asyncio.sleep(delay)
    except (OSError, ValueError) as exc:
        from .integrations import IntegrationError
        raise IntegrationError('dingtalk_rate_unavailable', '接口限速状态暂不可用，请稍后重试。', 503) from exc


def _upstream_state_error():
    from .integrations import IntegrationError

    error = IntegrationError('dingtalk_rate_unavailable', '钉钉调用暂停状态暂不可用。', 503)
    error.retry_at = datetime.now(timezone.utc) + timedelta(seconds=5)
    return error


def _pause_state(path):
    try:
        with path.open('rb') as handle:
            stamp, code = handle.read(128).decode('ascii').split(' ', 1)
        if code not in UPSTREAM_WAIT_CODES:
            raise ValueError('invalid pause code')
        until = datetime.fromtimestamp(int(stamp), timezone.utc)
        return (until, code) if until > datetime.now(timezone.utc) else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError, OverflowError) as exc:
        raise _upstream_state_error() from exc


def upstream_wait(settings, interface=None):
    if settings.demo_mode:
        return None
    global_pause = _pause_state(_state_path(settings, 'pause-all.state'))
    if not interface:
        return global_pause
    local_pause = _pause_state(_state_path(settings, f'pause-{interface}.state'))
    return max((p for p in (global_pause, local_pause) if p), default=None)


def guard_upstream(settings, interface=None):
    from .integrations import IntegrationError

    waiting = upstream_wait(settings, interface)
    if waiting:
        until, code = waiting
        error = IntegrationError(code, '钉钉请求暂缓，达到恢复时间后按断点继续。', 429 if code in (
            'dingtalk_org_month_exhausted', 'dingtalk_rate_limited') else 503)
        error.retry_at = until
        error.retry_after = max(1, int((until - datetime.now(timezone.utc)).total_seconds()))
        error.diagnostic = {'kind': 'dingtalk', 'code': code, 'retryAfter': error.retry_after}
        raise error


def remember_upstream_wait(settings, interface, code, until):
    name = f"pause-{interface or 'all'}"
    path = _state_path(settings, name + '.state')
    try:
        with shared_lock(settings, name) as handle:
            if handle is None:
                raise OSError('busy pause file')
            current = _pause_state(path)
            if current and current[0] >= until:
                return
            pending = path.with_suffix('.pending')
            fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o660)
            with os.fdopen(fd, 'wb') as output:
                output.write(f'{int(until.timestamp() + 0.999)} {code}'.encode('ascii'))
            pending.replace(path)
    except OSError as exc:
        raise _upstream_state_error() from exc
