"""Persistent, fail-closed budgets for DingTalk request attempts."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .config import Settings
from .db import ApiUsage, SessionLocal, utcnow

logger = logging.getLogger("kg.api_usage")
scan_month: ContextVar[str] = ContextVar("scan_month", default="")
CST = timezone(timedelta(hours=8))
LOCAL_WAIT_CODES = frozenset({'dingtalk_budget_exhausted', 'dingtalk_budget_unavailable',
                              'dingtalk_org_review_required', 'dingtalk_rate_unavailable'})


@contextmanager
def scan_budget(month: str):
    token = scan_month.set(month)
    try:
        yield
    finally:
        scan_month.reset(token)


def monthly_budget(settings, now):
    if not settings.dingtalk_org_review_required or settings.dingtalk_org_approved_month == now.strftime('%Y-%m'):
        return settings.dingtalk_monthly_limit
    return min(settings.dingtalk_monthly_limit, settings.dingtalk_org_review_at)


def _limits(settings, interface, now):
    day, month = now.strftime("day:%Y-%m-%d"), now.strftime("month:%Y-%m")
    scanning = bool(scan_month.get())
    daily = (max(0, settings.dingtalk_daily_limit - (settings.scan_daily_reserve if scanning else 0))
             if settings.dingtalk_daily_limit else None)
    monthly = max(0, monthly_budget(settings, now) - (settings.scan_monthly_reserve if scanning else 0))
    limits = [(month, "total", monthly), (day, "total", daily)]
    endpoint_limits = {
        "wiki.nodes": (settings.dingtalk_daily_limit, settings.dingtalk_nodes_monthly_limit),
        "storage.search": (settings.dingtalk_search_daily_limit, settings.dingtalk_search_monthly_limit),
        "exclusive.fileAuditLogs": (settings.dingtalk_audit_daily_limit, 0),
    }
    dl, ml = endpoint_limits.get(interface, (settings.dingtalk_daily_limit, 0))
    limits += [(day, interface, dl or None), (month, interface, ml or None)]
    if scan_month.get():
        limits.append(("scan:" + scan_month.get(), "total", settings.scan_max_api_calls))
    return limits


def _reset_at(period, now):
    if period.startswith('day:'):
        reset = (now + timedelta(days=1)).replace(hour=0, minute=0, second=1, microsecond=0)
    else:
        reset = (now.replace(day=28) + timedelta(days=4)).replace(day=1, hour=0, minute=0, second=1, microsecond=0)
    return reset.astimezone(timezone.utc)


def budget_wait_until(db, settings, interface):
    """Cheap advisory read; reserve_call remains the atomic final gate."""
    if settings.demo_mode:
        return None
    from .integrations import IntegrationError
    from .dingtalk_rate import upstream_wait
    pause = upstream_wait(settings, interface)
    if pause:
        return pause[0]
    now = datetime.now(CST)
    limits = _limits(settings, interface, now)
    try:
        # Independent short snapshot: never roll back local event changes when
        # this advisory read fails, or retain a caller's stale quota snapshot.
        with Session(bind=db.get_bind()) as reader:
            rows = reader.scalars(select(ApiUsage).where(ApiUsage.period.in_({p for p, _, _ in limits}),
                                                         ApiUsage.interface.in_({'total', interface}))).all()
            calls = {(r.period, r.interface): r.calls for r in rows}
    except Exception as exc:
        raise IntegrationError('dingtalk_budget_unavailable', '调用量计数不可用，已停止钉钉请求。', 503) from exc
    resets = [_reset_at(p, now) for p, name, limit in limits if limit is not None and calls.get((p, name), 0) >= limit]
    return max(resets) if resets else None


def reserve_call(settings: Settings, interface: str) -> None:
    if settings.demo_mode:
        return
    from .integrations import IntegrationError
    from .dingtalk_rate import guard_upstream
    guard_upstream(settings, interface)
    now = datetime.now(CST)
    day, month = now.strftime("day:%Y-%m-%d"), now.strftime("month:%Y-%m")
    scanning = bool(scan_month.get())
    limits = _limits(settings, interface, now)
    try:
        with SessionLocal.begin() as db:
            for period, name, limit in limits:
                values = dict(period=period, interface=name, calls=0, updated_at=utcnow())
                if db.bind.dialect.name == "mysql":
                    from sqlalchemy.dialects.mysql import insert
                    stmt = insert(ApiUsage).values(**values)
                    if limit is None:
                        db.execute(stmt.values(calls=1).on_duplicate_key_update(
                            calls=ApiUsage.calls + 1, updated_at=values['updated_at']))
                        continue
                    db.execute(stmt.on_duplicate_key_update(calls=ApiUsage.calls))
                else:
                    from sqlalchemy.dialects.sqlite import insert
                    db.execute(insert(ApiUsage).values(**values).on_conflict_do_nothing())
                counter = update(ApiUsage).where(ApiUsage.period == period, ApiUsage.interface == name)
                if limit is not None:
                    counter = counter.where(ApiUsage.calls < limit)
                changed = db.execute(counter.values(calls=ApiUsage.calls + 1, updated_at=utcnow())).rowcount
                if not changed:
                    logger.warning("DingTalk budget exhausted: %s %s limit=%s", period, name, limit)
                    if scanning and name == 'total' and period == day and settings.scan_daily_reserve:
                        raise IntegrationError('dingtalk_scan_daily_reserved', '本日补采额度已用尽，预留额度供增量采集；次日继续断点。', 429)
                    if scanning and name == 'total' and period == month and settings.scan_monthly_reserve:
                        raise IntegrationError('dingtalk_budget_scan_monthly_reserved', '补采触及月度增量预留额度，已停止。', 429)
                    if period == month and name == 'total' and monthly_budget(settings, now) < settings.dingtalk_monthly_limit:
                        error = IntegrationError('dingtalk_org_review_required', '请核对组织剩余额度后放行本月追加预算。', 429)
                    else:
                        error = IntegrationError('dingtalk_budget_exhausted', '钉钉接口调用预算已达上限，已停止外部请求。', 429)
                    error.retry_at = _reset_at(period, now)
                    raise error
    except IntegrationError:
        raise
    except Exception as exc:
        raise IntegrationError("dingtalk_budget_unavailable", "调用量计数不可用，已停止钉钉请求。", 503) from exc


def usage_status(db, settings: Settings) -> dict:
    now = datetime.now(CST)
    periods = [now.strftime("day:%Y-%m-%d"), now.strftime("month:%Y-%m"), now.strftime("scan:%Y-%m")]
    rows = db.scalars(select(ApiUsage).where(ApiUsage.period.in_(periods))).all()
    effective = monthly_budget(settings, now)
    return {"measurement": "应用内请求尝试数，包含失败及取令牌请求",
            "limits": {"daily": settings.dingtalk_daily_limit, "monthly": settings.dingtalk_monthly_limit,
                       "effective_monthly": effective, "org_review_at": settings.dingtalk_org_review_at,
                       "org_approved_month": settings.dingtalk_org_approved_month,
                       "org_review_required": settings.dingtalk_org_review_required,
                       "nodes_monthly": settings.dingtalk_nodes_monthly_limit,
                       "search_daily": settings.dingtalk_search_daily_limit,
                       "search_monthly": settings.dingtalk_search_monthly_limit,
                       "audit_daily": settings.dingtalk_audit_daily_limit,
                       "scan": settings.scan_max_api_calls,
                       "scan_daily_reserve": settings.scan_daily_reserve, "scan_monthly_reserve": settings.scan_monthly_reserve},
            "items": [{"period": r.period, "interface": r.interface, "calls": r.calls} for r in rows]}
