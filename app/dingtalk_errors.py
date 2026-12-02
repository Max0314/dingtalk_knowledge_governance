"""Structured, bounded provider diagnostics; never keep response text or URLs."""
import json
import re
import hashlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


SAFE_CODES = frozenset({'Forbidden.UserPermissionDenied','Forbidden.AccessDenied','Forbidden.UserAccessDenied',
    'Forbidden.UserNotInAppScope','Forbidden.UserNotInWhiteList','permissionDenied','accessDenied',
    'Forbidden.Unknown','Throttling.User','Throttling.Api','Throttling','Forbidden.RateLimit',
    'TooManyRequests','SystemError','InternalError','InvalidAccessToken','InvalidParameter'})
PERMISSION_CODES = frozenset({'Forbidden.UserPermissionDenied','Forbidden.AccessDenied','Forbidden.UserAccessDenied',
    'Forbidden.UserNotInAppScope','Forbidden.UserNotInWhiteList','permissionDenied','accessDenied'})

# Stable provider routes used by the background collectors. Resource IDs are
# never used as pause keys.
PAUSE_INTERFACES = {
    '/v1.0/oauth2/accessToken': 'oauth.accessToken',
    '/v1.0/exclusive/fileAuditLogs': 'exclusive.fileAuditLogs',
    '/v2.0/storage/dentries/search': 'storage.search',
    '/v2.0/wiki/nodes/batchQuery': 'wiki.batchQuery',
    '/v2.0/wiki/workspaces': 'wiki.workspaces',
    '/v2.0/wiki/nodes': 'wiki.nodes',
}
LEGACY_RATE_CODES = frozenset({'90002', '90005', '90006', '90008', '90010', '90014', '90018', '90019'})


def _identifier(value, secrets=(), *, request=False):
    if not isinstance(value, str) or not value or len(value)>512 or any(s and s in value for s in secrets):
        return None, None
    phone = re.search(r'1[3-9]\d{9}', value)
    trusted_trace = re.fullmatch(r'(?i)(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})', value)
    if not phone and ((request and trusted_trace) or (not request and value in SAFE_CODES)):
        return value, None
    return None, hashlib.sha256(value.encode()).hexdigest()


def retry_after(value):
    if not value:
        return None
    try:
        delay = float(value)
    except (ValueError, TypeError):
        try:
            moment = parsedate_to_datetime(value)
            delay = (moment.astimezone(timezone.utc)-datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    if not 0 <= delay <= 86400:
        return None
    return max(1, int(delay))


def upstream_block(response, body, interface):
    """Return the pause scope, safe reason and fallback delay in seconds."""
    status = response.status_code
    provider = str(body.get('code') or body.get('errcode') or '')[:128].lower()
    message = str(body.get('message') or body.get('errmsg') or '')[:500].casefold()
    if (status in (400, 403, 429) or (status == 200 and provider not in ('', '0'))) and (
        re.search(r'(企业|组织|开放平台|open\s*api|organi[sz]ation)', message)
        and re.search(r'(每月|本月|当月|单月|月度|自然月|monthly|this month)', message)
        and re.search(r'(调用|open\s*api|api (?:calls?|requests?))', message)
        and re.search(r'(上限|超限|用尽|用完|不足|超出|exceed|exhaust)', message)
    ):
        return None, 'dingtalk_org_month_exhausted', None
    if (status == 429 or provider in LEGACY_RATE_CODES
            or any(word in provider for word in ('throttl', 'toomanyrequests', 'qpslimit', 'frequencylimit', 'ratelimit'))):
        # A generic HTTP 429 can be application-wide. A documented API QPS
        # error can be isolated when the affected interface is known.
        return interface if status != 429 else None, 'dingtalk_rate_limited', 60
    if interface and (status == 401 or (status == 403 and str(body.get('code', '')) in PERMISSION_CODES)):
        return interface, 'dingtalk_upstream_permission_wait', 900
    if interface and status in (408, 425, 500, 502, 503, 504):
        return interface, 'dingtalk_upstream_unavailable', 60
    return None


def from_response(response, *, endpoint, secrets=()):
    from .integrations import IntegrationError
    try:
        payload = response.json()
    except ValueError:
        payload = None
    body = payload if isinstance(payload, dict) else {}
    provider, provider_hash = _identifier(body.get('code'), secrets)
    request_id, request_hash = _identifier(body.get('requestid', body.get('requestId', response.headers.get('x-acs-request-id'))), secrets, request=True)
    status = response.status_code
    raw_code = body.get('code')
    lowered = raw_code.lower() if isinstance(raw_code,str) and len(raw_code)<=512 and not any(s and s in raw_code for s in secrets) else ''
    throttled = status == 429 or any(word in lowered for word in ('throttl', 'toomanyrequests', 'qpslimit', 'frequencylimit', 'ratelimit'))
    permission = provider in PERMISSION_CODES
    if throttled:
        code, message = 'dingtalk_rate_limited', '钉钉接口限流，稍后按断点重试。'
    elif status >= 500 or status in (408, 425):
        code, message = 'dingtalk_service_unavailable', '钉钉接口暂时不可用。'
    elif status == 401:
        code, message = 'dingtalk_authentication_failed', '钉钉应用身份校验失败。'
    elif status == 403 and permission:
        code, message = 'dingtalk_permission_denied', '钉钉返回明确的权限或访问范围错误。'
    elif status == 403:
        code, message = 'dingtalk_forbidden', '钉钉拒绝请求，尚不能判定为权限不足。'
    else:
        code, message = 'dingtalk_request_failed', '钉钉接口请求失败。'
    error = IntegrationError(code, message, status)
    error.retryable = throttled or status >= 500 or status in (408, 425) or code == 'dingtalk_forbidden'
    error.retry_after = retry_after(response.headers.get('retry-after'))
    error.diagnostic = {'kind': 'dingtalk', 'status': status, 'endpoint': endpoint,
                        'providerCode': provider, 'requestId': request_id,
                        'retryAfter': error.retry_after, 'retryable': error.retryable,
                        'responseKind': 'json' if isinstance(payload, dict) else 'non_json'}
    if provider_hash:error.diagnostic['providerCodeHash']=provider_hash
    if request_hash:error.diagnostic['requestIdHash']=request_hash
    return error


def diagnostic_detail(error):
    from .integrations import IntegrationError
    if isinstance(error, IntegrationError):
        value = getattr(error, 'diagnostic', {'kind': 'integration', 'code': error.code, 'status': error.status_code})
    else:
        original = getattr(error, 'orig', None)
        args = getattr(original, 'args', ())
        value = {'kind': 'database' if original else 'execution', 'exception': type(error).__name__}
        if args and isinstance(args[0], int):
            value['errno'] = args[0]
        # Extract only the column name, never error arguments/SQL/parameters.
        if len(args) > 1 and isinstance(args[1], str):
            match = re.search(r"column ['`]([A-Za-z_][A-Za-z0-9_]*)['`]", args[1])
            if match:
                value['column'] = match[1][:64]
    result = json.dumps(value, separators=(',', ':'), ensure_ascii=True)
    if len(result) > 512:
        value.pop('requestId', None)
        value.pop('requestIdHash', None)
        result = json.dumps(value, separators=(',', ':'), ensure_ascii=True)
    return result if len(result) <= 512 else '{"kind":"diagnostic_too_large"}'
