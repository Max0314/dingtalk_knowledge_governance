"""A single local read view for all aggregate dimensions; no HTTP or bodies."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4
from sqlalchemy import and_, func, literal, select, union_all
from .bi_models import BIIdentityMonth, BIPushState
from .bi_push_contract import BUCKETS, Q_COUNTS, content_hash, empty_quality, utc_text, validate_snapshot
from .db import AuditState, Document, HistoricalFileNode, HistoricalSnapshot, ReviewInstance, ScanCycle, ScanTask, SyncRun, Workspace, utcnow
from .metrics import primary_snapshot_id
from .service import review_excluded_levels, workspace_level, workspace_name_is_ignored

CST = timezone(timedelta(hours=8))


class SnapshotUnavailable(RuntimeError):
    pass


def local_day(value):
    """Persisted source values: offset ISO -> CST; naive ISO/date -> CST."""
    if not isinstance(value, str) or not value:
        return ""
    try:
        if len(value) < 10 or value[4] != "-" or value[7] != "-":
            return ""
        d = datetime.fromisoformat(value.replace("Z", "+00:00"))
        d = d.replace(tzinfo=CST) if d.tzinfo is None else d.astimezone(CST)
        return d.strftime("%Y-%m-%d")
    except (ValueError, OverflowError):
        return ""


def add_quality(target, other):
    for k in Q_COUNTS:
        target[k] += other[k]
    target["scoreSum"] = format(Decimal(target["scoreSum"]) + Decimal(other["scoreSum"]), ".4f")


def _instant(ms):
    return utc_text(datetime.fromtimestamp(ms / 1000, timezone.utc)) if ms else None


def _collection(db, now):
    audit = db.get(AuditState, 1)
    month = now.astimezone(CST).strftime("%Y-%m")
    cycle = db.get(ScanCycle, month)
    tasks = db.scalars(select(ScanTask).where(ScanTask.month == month)).all() if cycle else []
    # Only a full, successful cycle advances the complete-calibration time.
    last = db.scalar(select(func.max(ScanCycle.finished_at)).where(ScanCycle.status == "completed"))
    return {
        "auditCompletedThrough": _instant(audit.completed_end_ms) if audit else None,
        "lastAuditSuccessAt": utc_text(audit.last_run_at) if audit and audit.last_run_at else None,
        "calibrationMonth": month if cycle else None,
        "calibrationStatus": cycle.status if cycle else "not_started",
        "lastCompleteCalibrationAt": utc_text(last) if last else None,
        "remainingWorkspaceCount": sum(t.status in {"pending", "running"} for t in tasks),
        "failedWorkspaceCount": sum(t.status == "dead_letter" for t in tasks),
        "unresolvedEventCount": 0,
        "gapSince": _instant(audit.gap_since_ms) if audit else None,
        "inventoryReconciledAt": utc_text(audit.inventory_reconciled_at) if audit and audit.inventory_reconciled_at else None,
    }


def collect_inputs(db, settings, now=None):
    """Caller owns a repeatable-read transaction and closes it before any HTTP."""
    now = now or utcnow()
    state = db.get(BIPushState, 1)
    if not state or state.workspace_registry_ready_at is None:
        raise SnapshotUnavailable("workspace_metadata_unready")
    all_spaces = db.scalars(select(Workspace)).all()
    names = {w.workspace_id: w.name for w in all_spaces if w.is_active and w.metadata_confirmed_at is not None
             and not workspace_name_is_ignored(settings, w.name)
             and workspace_level(w.name) not in review_excluded_levels(settings)}
    ids = set(names)
    baseline = primary_snapshot_id(db)
    snap = db.get(HistoricalSnapshot, baseline) if baseline else None
    baseline_kind = (snap.definition or {}).get("creator_identity_kind", "unknown") if snap else "unknown"
    if baseline_kind not in {"user_id", "union_id"}:
        baseline_kind = "unknown"
    h = HistoricalFileNode
    # Deduplicate baseline rows by authoritative nodeId, then anti-join live.
    ranked = select(h.node_id, h.workspace_id, h.creator_user_id.label("creator"), h.source_created_at.label("created"),
                    func.row_number().over(partition_by=h.node_id, order_by=h.id).label("rn"))
    ranked = ranked.where(h.snapshot_id == baseline, func.lower(h.node_type) != "folder").subquery()
    deleted = select(Document.node_id).where(Document.is_deleted.is_(True))
    base = select(ranked.c.node_id, ranked.c.workspace_id, ranked.c.creator,
                  literal(baseline_kind).label("kind"), ranked.c.created).where(
                      ranked.c.rn == 1, ranked.c.node_id.not_in(deleted), ranked.c.workspace_id.in_(ids))
    known_baseline = select(h.node_id).where(h.snapshot_id == baseline)
    live = select(Document.node_id, Document.workspace_id,
                  func.coalesce(func.nullif(Document.source_creator_key, ""), Document.uploader_key).label("creator"),
                  func.coalesce(Document.source_creator_kind, literal("unknown")).label("kind"),
                  Document.source_created_at.label("created")).where(Document.is_folder.is_(False), Document.is_deleted.is_(False),
                      Document.node_id.not_in(known_baseline), Document.workspace_id.in_(ids))
    files = union_all(base, live).subquery()
    groups = Counter()
    for row in db.execute(select(files.c.workspace_id, files.c.creator, files.c.kind, files.c.created)
                          .execution_options(yield_per=2000)):
        kind = row.kind if row.kind in {"user_id", "union_id"} else "unknown"
        groups[(row.workspace_id, kind, row.creator or "", local_day(row.created))] += 1
    latest = select(ReviewInstance.node_id, ReviewInstance.ai_score, ReviewInstance.verdict, ReviewInstance.created_at,
                    func.row_number().over(partition_by=ReviewInstance.node_id,
                      order_by=(ReviewInstance.created_at.desc(), ReviewInstance.review_instance_id.desc())).label("rn"))
    latest = latest.where(ReviewInstance.review_scope == "full_content").subquery()
    quality = defaultdict(empty_quality)
    rows = select(files.c.workspace_id, files.c.kind, files.c.creator, latest.c.ai_score,
                  latest.c.verdict, latest.c.created_at).join(latest, latest.c.node_id == files.c.node_id).where(latest.c.rn == 1)
    for r in db.execute(rows.execution_options(yield_per=2000)):
        when = r.created_at.replace(tzinfo=r.created_at.tzinfo or timezone.utc).astimezone(CST)
        key = (r.workspace_id, r.kind or "unknown", r.creator or "", when.strftime("%Y-%m"))
        q = quality[key]
        q["reviewedDocumentCount"] += 1
        if r.ai_score is not None:
            score = Decimal(str(r.ai_score))
            if score.is_finite() and 0 <= score <= 100:
                q["scoredDocumentCount"] += 1
                q["scoreSum"] = format(Decimal(q["scoreSum"]) + score.quantize(Decimal("0.0001")), ".4f")
        field = {"pass": "passCount", "manual_review": "manualReviewCount", "return": "returnCount"}.get(r.verdict)
        if field:
            q[field] += 1
    from .db import FileAuditEvent
    collection = _collection(db, now)
    collection["unresolvedEventCount"] = db.scalar(select(func.count()).select_from(FileAuditEvent).where(FileAuditEvent.processed.is_(False))) or 0
    months = sorted({day[:7] for (_, _, _, day) in groups if day} | {k[3] for k in quality})[-24:]
    return {"names": names, "groups": groups, "quality": dict(quality), "baseline": baseline or "none",
            "months": months, "now": now, "collection": collection,
            "unconfirmed": sum(w.is_active and w.metadata_confirmed_at is None for w in all_spaces)}


def needed_identities(inputs):
    selected = set(inputs["months"])
    wanted = {(day[:7], kind, creator) for (_, kind, creator, day) in inputs["groups"] if creator and day[:7] in selected}
    wanted |= {(m, kind, creator) for (_, kind, creator, m) in inputs["quality"] if creator and m in selected}
    return sorted(wanted)


def load_identities(db, inputs):
    wanted = needed_identities(inputs)
    rows = db.scalars(select(BIIdentityMonth).where(BIIdentityMonth.month.in_(inputs["months"]))).all()
    found = {(r.month, r.identity_kind, r.source_key): r for r in rows}
    if any(k not in found or found[k].resolve_status in {"error", "snapshot_missing"} for k in wanted):
        raise SnapshotUnavailable("identity_unready")
    return found


def build_snapshot(inputs, identities, settings, versions, allow_empty=False):
    now, months = inputs["now"], inputs["months"]
    current = now.astimezone(CST).strftime("%Y-%m")
    groups, qualities = inputs["groups"], inputs["quality"]
    robots = {x.strip() for x in settings.robot_user_ids.split(",") if x.strip()}
    workspaces = {w: {"workspaceId": w, "workspaceName": n, "fileCount": 0, "currentMonthNewFileCount": 0, **empty_quality()} for w, n in inputs["names"].items()}
    monthly = {m: {"month": m, "uploadedFileCount": 0, "routineUploadedFileCount": 0, "bulkUploadedFileCount": 0, **empty_quality()} for m in months}
    diagnostics = {m: {"month": m, **{k: 0 for k in BUCKETS}} for m in months}
    employees, workspace_sets = {}, defaultdict(set)
    summary = {"workspaceCount": len(workspaces), "totalFileCount": 0, "currentMonthNewFileCount": 0, "undatedFileCount": 0, **empty_quality(), "currentMonthQuality": empty_quality()}
    person_day = Counter()
    for (_, _, source, day), count in groups.items():
        if day:
            person_day[source, day] += count

    def identity(month, kind, source):
        r = identities.get((month, kind, source))
        if source in robots or (r and r.employee_key in robots):
            return None, "robotExcludedFileCount"
        if r and r.resolve_status == "matched" and r.include_official and r.employee_key:
            return r.employee_key, "officialUploadedFileCount"
        if r and r.resolve_status in {"inactive", "ignored", "unassigned", "conflict"}:
            return None, "policyExcludedFileCount"
        return None, "unknownIdentityFileCount" if not source or kind == "unknown" else "unmatchedIdentityFileCount"

    def employee(month, key):
        return employees.setdefault((month, key), {"month": month, "employeeKey": key, "uploadedFileCount": 0, "workspaceCount": 0, **empty_quality()})

    for (ws, kind, source, day), count in groups.items():
        workspaces[ws]["fileCount"] += count
        summary["totalFileCount"] += count
        if not day:
            summary["undatedFileCount"] += count
            continue
        m = day[:7]
        if m == current:
            summary["currentMonthNewFileCount"] += count
            workspaces[ws]["currentMonthNewFileCount"] += count
        if m not in monthly:
            continue
        monthly[m]["uploadedFileCount"] += count
        key, bucket = identity(m, kind, source)
        bulk = bucket == "robotExcludedFileCount" or person_day[source, day] >= 200
        monthly[m]["bulkUploadedFileCount" if bulk else "routineUploadedFileCount"] += count
        diagnostics[m][bucket] += count
        if key:
            employee(m, key)["uploadedFileCount"] += count
            workspace_sets[m, key].add(ws)
    for (ws, kind, source, m), q in qualities.items():
        add_quality(summary, q)
        add_quality(workspaces[ws], q)
        if m == current:
            add_quality(summary["currentMonthQuality"], q)
        if m in monthly:
            add_quality(monthly[m], q)
            key, _ = identity(m, kind, source)
            if key:
                add_quality(employee(m, key), q)
    for key, row in employees.items():
        row["workspaceCount"] = len(workspace_sets[key])
    v = {"contractVersion": 1, "sourceId": settings.bi_push_source_id, "snapshotId": str(uuid4()), "sequence": "1",
         "generatedAt": utc_text(utcnow()), "metadataReadAt": utc_text(now), "contentHash": "",
         "scope": {"timezone": "Asia/Shanghai", "metricVersion": "kg-bi-v3", "maxMonths": 24, "currentMonth": current,
                   "baselineId": inputs["baseline"], "excludedWorkspaceLevels": sorted(review_excluded_levels(settings)),
                   "ignoredPrefixes": sorted({p.strip() for p in settings.ignored_workspace_prefixes.split(",") if p.strip()}),
                   "baselineAttribution": "baseline_wins", "allowEmpty": allow_empty},
         "collection": inputs["collection"], "identityVersions": [versions[m] for m in months],
         "data": {"summary": summary, "monthly": [monthly[m] for m in months],
                  "workspaces": [workspaces[w] for w in sorted(workspaces)], "employees": [employees[k] for k in sorted(employees)],
                  "diagnostics": {"undatedFileCount": summary["undatedFileCount"], "unconfirmedWorkspaceCount": inputs["unconfirmed"], "monthly": [diagnostics[m] for m in months]}}}
    v["contentHash"] = content_hash(v)
    validate_snapshot(v)
    return v
