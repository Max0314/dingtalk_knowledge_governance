"""Outbound HTTPS policy, scoped to exact administrator-configured hosts."""
from __future__ import annotations

import ssl
from datetime import datetime, timedelta, timezone
import logging

import httpx

from .config import Settings
from .dingtalk_errors import PAUSE_INTERFACES, SAFE_CODES, retry_after, upstream_block

logger = logging.getLogger('kg.dingtalk')
DINGTALK_HOSTS = frozenset({'api.dingtalk.com', 'oapi.dingtalk.com'})


class _HostTLSAsyncTransport(httpx.AsyncBaseTransport):
    def __init__(self, hosts: set[str]):
        self.hosts = hosts
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        # Support the observed gateway without enabling TLS 1.0/1.1.
        context.set_ciphers("DEFAULT:@SECLEVEL=1")
        # Inner clients preserve HTTPX's proxy, NO_PROXY and CA-bundle rules.
        # Only the outer client follows redirects, choosing TLS again per hop.
        self.strict = httpx.AsyncClient()
        self.compatible = httpx.AsyncClient(verify=context)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        compatible = request.url.scheme == "https" and request.url.host in self.hosts
        client = self.compatible if compatible else self.strict
        return await client.send(request, stream=True, follow_redirects=False)

    async def aclose(self) -> None:
        try:
            await self.strict.aclose()
        finally:
            await self.compatible.aclose()


def _interface(path):
    if path.startswith('/v2.0/wiki/workspaces/'):
        return 'wiki.workspaceDetail'
    if path.startswith('/v1.0/storage/spaces/') and path.endswith('/dentries/query'):
        return 'storage.dentryDetails'
    return PAUSE_INTERFACES.get(path, 'other')


def outbound_client(settings: Settings, *, timeout: float = 5.0,
                    follow_redirects: bool = False) -> httpx.AsyncClient:
    async def pace(request):
        if request.url.host in DINGTALK_HOSTS:
            from .dingtalk_rate import acquire, guard_upstream
            interface = _interface(request.url.path)
            guard_upstream(settings, interface)
            await acquire(settings)
            guard_upstream(settings, interface)

    async def remember_block(response):
        url = response.request.url
        if settings.demo_mode or url.host not in DINGTALK_HOSTS:
            return
        if response.status_code < 400 and not (url.host == 'oapi.dingtalk.com' and url.path.startswith('/topapi/')):
            return
        from .api_usage import CST, _reset_at
        from .dingtalk_rate import guard_upstream, remember_upstream_wait

        await response.aread()
        try:
            payload = response.json()
        except ValueError:
            payload = None
        payload = payload if isinstance(payload, dict) else {}
        if _interface(url.path) == "wiki.batchQuery":
            raw = payload.get("code")
            logger.warning("Wiki batch failure http=%d provider=%s count=%d", response.status_code,
                           raw if isinstance(raw, str) and raw in SAFE_CODES else "unknown",
                           response.request.extensions.get("kg_node_count", 0))
        provider = str(payload.get('code') or payload.get('errcode') or '').lower()
        if response.status_code == 401 or provider in ('invalidaccesstoken', 'invalidtoken', '40014', '42001'):
            from .dingtalk_tokens import invalidate
            invalidate(settings, response.request.headers.get('x-acs-dingtalk-access-token')
                       or url.params.get('access_token'))
        block = upstream_block(response, payload, _interface(url.path))
        if not block:
            return
        scope, code, seconds = block
        if seconds is None:
            until = _reset_at('month:', datetime.now(CST))
        else:
            delay = retry_after(response.headers.get('retry-after')) or seconds
            if code == 'dingtalk_upstream_permission_wait':
                delay = max(seconds, delay)
            until = datetime.now(timezone.utc) + timedelta(seconds=delay)
        remember_upstream_wait(settings, scope, code, until)
        logger.warning('DingTalk pause scope=%s code=%s until=%s', scope or 'all', code, until.isoformat())
        guard_upstream(settings, _interface(url.path))

    options = {"timeout": timeout, "follow_redirects": follow_redirects,
               "event_hooks": {"request": [pace], "response": [remember_block]}}
    if not settings.tls_insecure_hosts:
        return httpx.AsyncClient(**options)
    transport = _HostTLSAsyncTransport(set(settings.tls_insecure_hosts.split(",")))
    return httpx.AsyncClient(transport=transport, **options)
