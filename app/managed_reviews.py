"""Daily isolated official sampling. The API and collection worker never start this loop."""
import asyncio
import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import rd_sample as sample
from .bi_snapshot import CST
from .config import get_settings
from .db import SessionLocal, utcnow
from .directory_repair import reconcile
from .integrations import DingtalkClient, IntegrationError
from .rd_review import PilotError, isolated_reader
from .rd_review_db import ManagedReviewRun
from .rd_review_model import PilotModelError


def due_months(now, hour):
    local = now.astimezone(CST)
    if local.hour < hour:
        return []
    months = [local.strftime("%Y-%m")]
    if local.day <= 3:
        months.append((local.replace(day=1) - timedelta(days=1)).strftime("%Y-%m"))
    return months


def claim(day, month):
    try:
        with SessionLocal.begin() as db:
            if db.get(ManagedReviewRun, (day, month)):
                return False
            db.add(ManagedReviewRun(day=day, month=month))
        return True
    except IntegrityError:
        return False


def verify(settings):
    if (not settings.rd_managed_enabled or not settings.rd_sample_execute or settings.rd_pilot_execute
            or settings.notify_on_pass or settings.audit_alert_user_id
            or settings.demo_mode or not settings.bi_push_enabled or settings.stream_enabled):
        raise PilotError("isolated_sample_settings_required")
    isolated_reader(settings)


async def run_month(month, settings, calls, result):
    from .bi_projection import install_change_hooks
    install_change_hooks()
    with SessionLocal() as db:
        sample.model_config(db)
        if sample.unresolved(db, today=True):
            raise PilotError("batch_closed_or_unsettled")
        if sample.spent_today(db) >= settings.rd_managed_daily_tokens:
            raise PilotError("daily_budget")
        if sample._usage(db, sample.ledger(month), month=True)[1] >= settings.rd_pilot_monthly_token_cap:
            raise PilotError("budget_exhausted")
        # Discovery is metadata only. No candidate bypasses the strict path gate in execute.
        items, plan = sample.select_sample(db, settings, month, node_scope=True, exclude_jobs=True)
        before = sample.status(db, month)
        items = [i for i in items if not sample.closed(before["byDepartment"].get(i["dept"], {}),
                                                        plan[i["dept"]]["target"])]
        result["inspected"] = len(items)
    if not items:
        return "idle"
    if calls:
        try:
            result.update(await reconcile(items, settings, DingtalkClient(settings), calls))
        except IntegrationError:
            result["directory_wait"] = True
    report = await sample.execute(month, managed=True)
    outcomes = report.get("outcomes", {})
    result["outcomes"] = dict(outcomes)
    result.update(eligible=report["candidates"], scored=report["scored"]-before["scored"],
                  tokens=report["tokens"]-before["tokens"], held=report["held"]-before["held"],
                  attempted=sum(outcomes.values()), skipped=sum(v for k,v in outcomes.items()
                                                            if k not in {"scored", "manual_review"}))
    if report["pending"] > before["pending"]:
        raise PilotError("batch_closed_or_unsettled")
    for key in ("daily_budget", "budget_exhausted", "invalid_output_pause", "model_changed",
                "other_review_running", "department_budget", "transport_error", "daily_candidates"):
        if key in outcomes:
            result["reason"] = key
            return "deferred"
    if report["candidates"] == 0:
        return "waiting_directory"
    if result["skipped"] and not result["scored"]:
        return "needs_attention"
    return "complete"


async def retry_directory_once(month):
    """Operator-only recovery after a fix. Claim only a zero-attempt run for today."""
    settings = get_settings()
    verify(settings)
    now = utcnow().astimezone(CST)
    if month not in due_months(now, settings.rd_managed_hour):
        raise PilotError("outside_managed_window")
    key = (now.date().isoformat(), month)
    with SessionLocal.begin() as db:
        row = db.get(ManagedReviewRun, key, with_for_update=True)
        if (not row or row.state != "waiting_directory" or row.summary.get("attempted") != 0
                or row.summary.get("retry") or row.summary.get("tokens") != 0):
            raise PilotError("directory_retry_not_available")
        summary = dict(retry=True, initial=row.summary)
        row.state, row.summary, row.finished_at = "running", summary, None
        row.started_at = utcnow()
    state = "blocked"
    try:
        state = await run_month(month, settings, settings.rd_managed_directory_calls, summary)
    except (PilotError, PilotModelError) as exc:
        summary["reason"] = exc.code
    except Exception:
        summary["reason"] = "execution_failed"
    with SessionLocal.begin() as db:
        row = db.get(ManagedReviewRun, key, with_for_update=True)
        row.state, row.summary, row.finished_at = state, summary, utcnow()
    return state, summary


async def tick(now):
    settings = get_settings()
    verify(settings)
    day = now.astimezone(CST).date().isoformat()
    months = due_months(now, settings.rd_managed_hour)
    for i, month in enumerate(months):
        if not claim(day, month):
            continue
        result = {}
        state = "blocked"
        # Reserve a separate share for each upload month, even after a restart.
        calls = (settings.rd_managed_directory_calls + i) // len(months)
        try:
            state = await run_month(month, settings, calls, result)
            # An optional metadata-only batch *after* scoring, from the same monthly share.
            if (getattr(settings, "search_repair_spare_enabled", False) and settings.search_index_enabled
                    and state in ("complete", "idle", "needs_attention") and not result.get("directory_wait")
                    and calls - result.get("calls", 0) >= 4):
                from .directory_repair import repair_spare
                try:
                    extra = await repair_spare(settings, calls - result.get("calls", 0))
                    result["spare_repaired"] = extra.get("repaired", 0)
                    result["calls"] = result.get("calls", 0) + extra.get("calls", 0)
                    if extra.get("directory_wait"):
                        result["directory_wait"] = True
                except Exception:
                    result["directory_wait"] = True
        except (PilotError, PilotModelError) as exc:
            result["reason"] = exc.code
        except Exception:
            result["reason"] = "execution_failed"
        with SessionLocal.begin() as db:
            row = db.get(ManagedReviewRun, (day, month), with_for_update=True)
            row.state, row.summary, row.finished_at = state, result, utcnow()


async def main():
    verify(get_settings())
    while True:
        try:
            await tick(utcnow())
        except Exception:
            await asyncio.sleep(300)
            continue
        now = utcnow().astimezone(CST)
        next_run = now.replace(hour=get_settings().rd_managed_hour, minute=0, second=0, microsecond=0)
        if next_run <= now:
            next_run += timedelta(days=1)
        await asyncio.sleep(max(1, (next_run - now).total_seconds()))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(main())
