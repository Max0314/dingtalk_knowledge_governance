"""Bounded local observations. No probes, candidate scans or billing on page load."""
from datetime import timedelta, timezone
from sqlalchemy import false, select

from . import rd_sample as sample
from .api_usage import usage_status
from .bi_models import BIDirtyNode, BIPushState
from .bi_snapshot import CST
from .db import AuditState, FileAuditEvent, utcnow
from .dingtalk_rate import upstream_wait
from .integrations import IntegrationError
from .rd_review import PilotError
from .rd_review_db import ManagedReviewRun
from .rd_review_model import PilotModelError
from .rd_review_rubric import SAMPLE_VERSION, RUBRICS, WEIGHTS, fixed_checks
from .rd_sample_score import CORE


def rules(settings):
    return dict(version=SAMPLE_VERSION, expand20=settings.rd_sample_expand_20, expand30=settings.rd_sample_expand_30,
                genres=[dict(name=g, tier=RUBRICS[g].tier, critical=RUBRICS[g].critical, checks=fixed_checks(g),
                             core=list(core), weights=WEIGHTS) for g, core in CORE.items()])


def status(db, settings, runtime):
    now = utcnow().astimezone(CST)
    month = now.strftime("%Y-%m")
    day = now.date().isoformat()
    usage = usage_status(db, settings)
    totals = {item["period"]: item["calls"] for item in usage["items"] if item["interface"] == "total"}
    push = db.get(BIPushState, 1)
    # A capped, covering-index probe. Counts are events, never a count of lost documents.
    queue = db.execute(select(FileAuditEvent.id).where(FileAuditEvent.processed == false())
                       .order_by(FileAuditEvent.id).limit(1001)).all()
    audit = db.get(AuditState, 1)
    dirty = db.scalar(select(BIDirtyNode.requested_at).order_by(BIDirtyNode.requested_at).limit(1))
    pauses = {}
    for key in ("exclusive.fileAuditLogs", "storage.search", "wiki.batchQuery", "wiki.nodes", "oauth.accessToken"):
        try:
            wait = upstream_wait(settings, key)
            if wait:
                pauses[key] = wait[0].isoformat()
        except IntegrationError:
            pauses[key] = None
    try:
        _, version = sample.model_config(db)
    except (PilotError, PilotModelError):
        version = None
    calls, reserved, settled, *_ = sample._usage(db, sample.ledger(month), month=True)
    run = ManagedReviewRun
    history = list(db.scalars(select(run).order_by(run.day.desc(), run.month.desc()).limit(8)))
    latest = history[0] if history else None
    start = now.replace(hour=settings.rd_managed_hour, minute=0, second=0, microsecond=0)
    expected = start if now >= start else start - timedelta(days=1)
    overdue = settings.rd_managed_enabled and now >= expected + timedelta(minutes=15) and (
        not latest or latest.day < expected.date().isoformat())
    def run_state(row):
        if row.state == "running" and row.started_at.replace(tzinfo=timezone.utc) < now - timedelta(hours=2):
            return "interrupted"
        return row.state
    return dict(runtime=runtime, month=month, qps=settings.dingtalk_qps, usage=usage,
                queue=len(queue), pauses=pauses, dirtySince=dirty.isoformat() if dirty else None,
                gapSince=audit.gap_since_ms if audit else None,
                reconciled=audit.inventory_reconciled_at.isoformat() if audit and audit.inventory_reconciled_at else None,
                today=totals.get("day:"+day, 0), monthly=totals.get("month:"+month, 0),
                auditMinutes=settings.audit_pull_interval_seconds / 60, bridgeSeconds=settings.bridge_interval_seconds,
                biMinutes=settings.bi_push_interval_seconds / 60, ack=push.acked_sequence if push else 0,
                queued=max(0, push.last_issued_sequence-push.acked_sequence) if push else 0,
                biError=(push.send_blocked_code or (push.last_error_code if push.send_failures else "")) if push else "",
                configured=settings.rd_managed_enabled, hour=settings.rd_managed_hour, overdue=overdue,
                directoryLimit=settings.rd_managed_directory_calls, modelVersion=version,
                rule=SAMPLE_VERSION, calls=calls, tokens=reserved, settled=settled, pending=sample.unresolved(db),
                dailyTokens=sample.spent_today(db), dailyLimit=settings.rd_managed_daily_tokens,
                modelPaused=sample.unresolved(db, today=True), monthlyLimit=settings.rd_pilot_monthly_token_cap,
                runs=[dict(day=row.day, month=row.month, state=run_state(row), summary=row.summary) for row in history])
