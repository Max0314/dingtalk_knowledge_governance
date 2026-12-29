"""Bounded official R&D sampling shared by the manual command and isolated scheduler."""
import argparse
import asyncio
from collections import Counter, defaultdict
from datetime import date, timedelta, timezone
import hashlib
from itertools import islice
import json
import logging
import re
from types import SimpleNamespace
import uuid

import httpx
from sqlalchemy import false, func, select
from sqlalchemy.orm import aliased

from .bi_models import BIFileFact
from .bi_projection import install_change_hooks
from .bi_snapshot import CST, local_day
from .config import get_settings
from .content import fetch_document_content
from .db import Document, ReviewInstance, ReviewJob, SessionLocal, Workspace, utcnow
from .integrations import DingtalkClient, IntegrationError, resolve_model_key
from .rd_review import (PilotError, SECRET_PATTERN, _control, _members, _source_time, _usage, _version,
                        _workspace_allowed, digest, isolated_reader)
from .rd_review_db import RDPilotCall
from .rd_review_model import UTF8_ESTIMATE, FlashConfig, NeoFlowChat, PilotModelError
from .rd_review_rubric import SAMPLE_TRIGGER, SAMPLE_VERSION, metadata_hint
from .rd_sample_evidence import classify, excluded
from .rd_sample_score import OUTPUT_LIMIT, evaluate, official_review, prompt, reconcile_grade
from .service import active_model, is_robot_uploader, robot_keys

# Limits per ten requested scores, always subject to the shared monthly ledger.
MAX_CALLS, MAX_CANDIDATES, MAX_TOKENS = 14, 28, 48000
OUTPUT_FAILURES = frozenset({"invalid_response", "model_output_incomplete", "invalid_check_evidence"})
SENSITIVE = re.compile(r"绝密|机密|保密协议|不得外传|身份证号|银行卡号|密码\s*[:：=]|合同编号|薪酬|"
                       r"(?<!\d)1[3-9]\d{9}(?!\d)|(?<!\d)\d{17}[0-9Xx](?!\d)")


def restricted_metadata(*values):
    return excluded(*values) or any(SECRET_PATTERN.search(v) or SENSITIVE.search(v) for v in values if v)


def candidate(doc, workspace, org, settings, month, node_scope, *, verified_path=None):
    path = verified_path if verified_path is not None else getattr(doc, "path", "")
    if (not doc or doc.is_folder or doc.is_deleted or not _workspace_allowed(workspace, settings)
            or workspace.owner_department_name not in org or restricted_metadata(workspace.name, doc.name, doc.path)
            or restricted_metadata(path) or (not node_scope and (doc.directory_pending or not path))
            or local_day(doc.source_created_at)[:7] != month or not _source_time(doc.source_updated_at)
            or not (doc.uploader_key or doc.source_creator_key)
            or is_robot_uploader(settings, doc.uploader_key, doc.uploader_name, doc.source_creator_key)
            or doc.extension.lower() not in {"docx", "pdf", "adoc", "pptx", "md", "txt", "markdown"}
            or (doc.extension.lower() != "adoc" and not (doc.storage_dentry_id and settings.wiki_storage_space_id))
            or doc.size > settings.content_max_bytes):
        return None
    genre = metadata_hint(doc.name, path)
    dept = workspace.owner_department_name
    version = digest([_version(doc), workspace.name, dept, org[dept], doc.uploader_key, doc.source_creator_key,
                      doc.directory_pending, node_scope, genre, SAMPLE_VERSION])
    if verified_path is not None:
        version = digest([version, verified_path])
    return dict(node=doc.node_id, dept=dept, month=month, genre=genre, version=version)


def department_target(count, settings):
    return 30 if count >= settings.rd_sample_expand_30 else 20 if count >= settings.rd_sample_expand_20 else 10


def interleave(groups, month):
    departments = sorted(groups, key=lambda dept: digest([month, dept]))
    for i in range(max(map(len, groups.values()), default=0)):
        for dept in departments:
            if i < len(groups[dept]):
                yield groups[dept][i]


def checked_candidate(doc, workspace, org, settings, month, node_scope, chains):
    if chains is not None:
        path = chains.get((doc.workspace_id, doc.parent_node_id))
        if doc.directory_pending or not path:
            return None
        return candidate(doc, workspace, org, settings, month, node_scope, verified_path=path)
    return candidate(doc, workspace, org, settings, month, node_scope)


def _may_resume(job, now):
    if job.result_review_instance_id:
        return False
    if job.status == "deferred":
        return True
    if job.status != "sampling" or job.trigger != SAMPLE_TRIGGER:
        return False
    # A restart during extraction can leave a claim without a model reservation.
    expires = job.lease_until or job.created_at + timedelta(hours=2)
    return expires.replace(tzinfo=timezone.utc) <= now


def select_sample(db, settings, month, node_scope=False, *, exclude_jobs=False):
    first = date.fromisoformat(month + "-01")
    end = (first + timedelta(days=32)).replace(day=1)
    org = _members(db, [month]).get(month)
    if not org:
        raise PilotError("rd_organization_snapshot_missing")
    spaces = {w.workspace_id: w for w in db.scalars(select(Workspace))
              if w.owner_department_name in org and _workspace_allowed(w, settings)}
    # Exclude machine uploads before the hydration cap. The Python gate remains
    # authoritative and is checked again before sending and persisting.
    d = Document
    stmt = (select(d.node_id, d.workspace_id).where(d.is_deleted == false(), d.is_folder == false(), d.workspace_id.in_(spaces),
                                   d.source_created_at >= (first - timedelta(days=1)).isoformat(),
                                   d.source_created_at < (end + timedelta(days=1)).isoformat())
            .with_hint(d, "FORCE INDEX (ix_documents_current_cover)", dialect_name="mysql")
            .prefix_with("/*+ MAX_EXECUTION_TIME(2500) */", dialect="mysql")
            .order_by(d.source_created_at, d.node_id).limit(60001))
    robots = robot_keys(settings)
    prefixes = [p.strip() for p in settings.robot_name_prefixes.split(",") if p.strip()]
    for field in (d.uploader_key, d.uploader_name, d.source_creator_key):
        value = func.trim(func.coalesce(field, ""))
        if robots:
            stmt = stmt.where(value.not_in(robots))
        for prefix in prefixes:
            stmt = stmt.where(~value.startswith(prefix, autoescape=True))
    keys = db.execute(stmt).all()
    if len(keys) > 60000:
        raise PilotError("monthly_range_too_large")
    pools = defaultdict(list)
    for node, ws in keys:
        pools[spaces[ws].owner_department_name].append(node)
    for pool in pools.values():
        pool.sort(key=lambda key: digest([SAMPLE_VERSION, month, key]))
    keys = list(islice(interleave(pools, month), 5000))
    inspected = set(keys)
    groups = defaultdict(list)
    for i in range(0, len(keys), 200):
        page = keys[i:i + 200]
        docs = {doc.node_id: doc for doc in db.scalars(select(d).where(d.node_id.in_(page)))}
        from .directory_repair import paths
        chains = paths(db, docs.values()) if settings.rd_managed_enabled and not node_scope else None
        for key in page:
            doc = docs.get(key)
            item = doc and checked_candidate(doc, spaces.get(doc.workspace_id), org, settings, month, node_scope, chains)
            if item:
                groups[item["dept"]].append(item)
    # Within each department the seeded order is independent of size, scores and uploader.
    plan = {}
    for dept in sorted(org):
        count = len(groups[dept])
        target = department_target(count, settings)
        plan[dept] = dict(eligibleMetadata=count, target=target, sampledPool=any(k not in inspected for k in pools[dept]))
        if exclude_jobs and count:
            job_ids = [sample_id(month, item["node"]) for item in groups[dept]]
            now = utcnow()
            seen = {job.job_id for job in db.scalars(select(ReviewJob).where(ReviewJob.job_id.in_(job_ids)))
                    if not _may_resume(job, now)}
            seen.update(db.scalars(select(RDPilotCall.sample_id).where(
                RDPilotCall.sample_id.in_(job_ids), RDPilotCall.variant == "official")))
            groups[dept] = [item for item, key in zip(groups[dept], job_ids) if key not in seen]
        groups[dept] = groups[dept][:MAX_CANDIDATES * (target // 10)]
    return list(interleave(groups, month)), plan


def frozen(db, item, settings, node_scope, *, saving=False):
    node, month = item["node"], item["month"]
    doc = db.get(Document, node, with_for_update=saving)
    ws = db.get(Workspace, doc.workspace_id, with_for_update=saving) if doc else None
    org = _members(db, [month]).get(month, {})
    from .directory_repair import paths
    chains = paths(db, [doc]) if doc and settings.rd_managed_enabled and not node_scope else None
    if not doc or checked_candidate(doc, ws, org, settings, month, node_scope, chains) != item:
        raise PilotError("candidate_changed")
    fact = db.get(BIFileFact, node)
    projection = json.loads(fact.projection_json) if fact else None
    if not projection or projection["workspaceId"] != doc.workspace_id or projection["day"][:7] != month:
        raise PilotError("projection_mismatch")
    if db.scalar(select(ReviewInstance.review_instance_id).where(
            ReviewInstance.node_id == node, ReviewInstance.review_scope == "full_content").limit(1)):
        raise PilotError("already_reviewed")
    return doc


def model_config(db):
    row = active_model(db)
    if not row or not row.version or row.thinking_mode != "off" or row.temperature != 0:
        raise PilotError("flash_config_required")
    key = resolve_model_key(dict(api_key=row.api_key, api_key_env_name=row.api_key_env_name))
    return FlashConfig(row.base_url, row.model_name, key), row.version


def ledger(month):
    return SimpleNamespace(id=f"rd-sample-{month}", timezone_month=utcnow().astimezone(CST).strftime("%Y-%m"))


def status(db, month):
    c = RDPilotCall
    calls = db.execute(select(c.sample_id, c.sample_department, c.code, c.state, c.input_tokens, c.output_tokens,
                              c.total_tokens, c.reserved).where(c.batch_id == ledger(month).id)).all()
    # S1 rows predate the frozen department field. Resolve only those specific jobs.
    old = [row.sample_id for row in calls if not row.sample_department]
    legacy = dict(db.execute(select(ReviewJob.job_id, Workspace.owner_department_name)
                             .join(Document, Document.node_id == ReviewJob.node_id)
                             .join(Workspace, Workspace.workspace_id == Document.workspace_id)
                             .where(ReviewJob.job_id.in_(old))).all()) if old else {}
    totals = dict(calls=0, scored=0, held=0, pending=0, input=0, output=0, tokens=0)
    departments = {}
    for row in calls:
        dept = row.sample_department or legacy.get(row.sample_id, "")
        progress = departments.setdefault(dept, dict.fromkeys(totals, 0))
        progress["calls"] += 1
        progress["scored"] += row.code == "scored"
        progress["held"] += row.code == "manual_review"
        progress["pending"] += row.state != "settled"
        progress["input"] += row.input_tokens or 0
        progress["output"] += row.output_tokens or 0
        progress["tokens"] += row.total_tokens if row.total_tokens is not None else row.reserved
    for progress in departments.values():
        for key in totals:
            totals[key] += progress[key]
    return dict(**totals, byDepartment=departments)


def closed(progress, target):
    return (progress.get("scored", 0) >= target or progress.get("calls", 0) >= MAX_CALLS * (target // 10)
            or progress.get("tokens", 0) >= MAX_TOKENS * (target // 10))


def recurring_deductions(db, month):
    """Audit a small indexed batch, never request bodies or rescore to match a distribution."""
    call, job, review = RDPilotCall, ReviewJob, ReviewInstance
    stmt = (select(review.rule_version, review.model_config_version, review.dimensions)
            .select_from(call).join(job, job.job_id == call.sample_id)
            .join(review, review.review_instance_id == job.result_review_instance_id)
            .where(call.batch_id == ledger(month).id, call.attempt == 1, review.trigger == SAMPLE_TRIGGER))
    totals, deductions = Counter(), Counter()
    for rule, model, dimensions in db.execute(stmt):
        for i in range(1, 9):
            check = (dimensions or {}).get(f"check_{i}", {})
            if not check or check.get("reason") == "inapplicable":
                continue
            key = (rule, model, i)
            totals[key] += 1
            deductions[key] += int(check.get("deduction", 0) > 0)
    return [dict(rule=rule, modelVersion=model, check=i, deducted=deductions[rule, model, i], applicable=n)
            for (rule, model, i), n in sorted(totals.items()) if n >= 5 and deductions[rule, model, i] * 5 >= n * 4]


def _day_start():
    return utcnow().astimezone(CST).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def spent_today(db):
    start = _day_start()
    c = RDPilotCall
    return int(db.scalar(select(func.sum(func.coalesce(c.total_tokens, c.reserved))).where(
        c.created_at >= start, c.created_at < start + timedelta(days=1))) or 0)


def unresolved(db, *, today=False):
    stmt = select(RDPilotCall.sample_id).where(RDPilotCall.variant == "official", RDPilotCall.state != "settled")
    if today:
        stmt = stmt.where(RDPilotCall.created_at >= _day_start())
    return bool(db.scalar(stmt.limit(1)))


def reserve(db, item, settings, node_scope, job_id, reserved, version, target, fingerprint, *,
            verification=False, recovery=False):
    if _control(db).active_batch:
        raise PilotError("other_review_running")
    batch = ledger(item["month"])
    stats = status(db, item["month"])
    # Unknown calls retain the full reservation and the unique fingerprint.
    # Stop the model for today, not unrelated tasks or future days.
    if (unresolved(db, today=True) if settings.rd_managed_enabled else stats["pending"]):
        raise PilotError("batch_closed_or_unsettled")
    if settings.rd_managed_enabled and spent_today(db) + reserved > settings.rd_managed_daily_tokens:
        raise PilotError("daily_budget")
    progress = stats["byDepartment"].get(item["dept"], {})
    if closed(progress, target):
        raise PilotError("department_closed")
    if not settings.rd_managed_enabled and progress.get("tokens", 0) + reserved > MAX_TOKENS * (target // 10):
        raise PilotError("department_budget")
    if _usage(db, batch, month=True)[1] + reserved > settings.rd_pilot_monthly_token_cap:
        raise PilotError("budget_exhausted")
    frozen(db, item, settings, node_scope)
    # A sent or unsettled model call also consumes the fingerprint, including
    # when a different node in another upload month has identical content.
    if verification or recovery:
        first = db.get(RDPilotCall, (job_id, "official", 1), with_for_update=True)
        allowed = OUTPUT_FAILURES if recovery else {"checking"}
        if (not first or first.sample_fingerprint != fingerprint or first.code not in allowed
                or first.state != "settled" or db.get(RDPilotCall, (job_id, "official", 2))):
            raise PilotError("duplicate_content")
        if recovery and db.scalar(select(ReviewInstance.review_instance_id).where(
                ReviewInstance.content_fingerprint == fingerprint, ReviewInstance.review_scope == "full_content").limit(1)):
            raise PilotError("duplicate_content")
    elif (db.scalar(select(RDPilotCall.sample_id).where(RDPilotCall.sample_fingerprint == fingerprint))
            or db.scalar(select(ReviewInstance.review_instance_id).where(
                ReviewInstance.content_fingerprint == fingerprint, ReviewInstance.review_scope == "full_content").limit(1))):
        raise PilotError("duplicate_content")
    if model_config(db)[1] != version:
        raise PilotError("model_changed")
    db.add(RDPilotCall(batch_id=batch.id, sample_id=job_id, variant="official", attempt=2 if verification or recovery else 1,
                       sample_department=item["dept"], sample_fingerprint=None if verification or recovery else fingerprint,
                       state="sent", reserved=reserved))


async def read_body(client, doc, settings, genre):
    # Storage search confirms the exact node, even when parent relationships aren't populated.
    spaces = None if doc.extension.lower() == "adoc" else [settings.wiki_storage_space_id]
    hits = await client.search_dentries(doc.name, settings.dingtalk_sync_operator_id, spaces, max_results=50)
    hit = next((x for x in hits if x["dentry_uuid"] == doc.node_id and x["name"] == doc.name), None)
    if (not hit or restricted_metadata(hit.get("path"))
            or (hit.get("path") and metadata_hint(doc.name, hit["path"]) != genre)):
        raise PilotError("node_unconfirmed")
    content, source = await fetch_document_content(settings, doc, complete=True)
    if not content:
        raise PilotError(source)
    if len(content.strip()) < 100:
        raise PilotError("not_enough_text")
    if SECRET_PATTERN.search(content) or SENSITIVE.search(content):
        raise PilotError("restricted_content")
    return content


def settle(db, job_id, completion, code, attempt=1):
    call = db.get(RDPilotCall, (job_id, "official", attempt), with_for_update=True)
    usage = completion.usage
    call.state, call.code = "settled", code
    call.input_tokens, call.output_tokens, call.total_tokens = usage.input_tokens, usage.output_tokens, usage.total_tokens
    call.cached_tokens, call.reasoning_tokens = usage.cached_tokens, usage.reasoning_tokens
    call.provider_ref, call.elapsed_ms = completion.provider_ref, completion.elapsed_ms


def sample_id(month, node):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{SAMPLE_TRIGGER}/{month}/{node}"))


def needs_verification(rated):
    checks = rated["dimensions"]
    meta = checks["check_1"]
    return (rated["verdict"] == "manual_review" and meta["critical"] == "present"
            and bool(meta["review_items"]) and all(checks[f"check_{i}"]["state"] == "partial"
                                                    for i in meta["review_items"]))


def over_reservation(completion, reserved):
    return (completion.usage.total_tokens > reserved or completion.usage.output_tokens > OUTPUT_LIMIT
            or completion.usage.input_tokens > reserved - OUTPUT_LIMIT)


async def process(item, settings, node_scope, client, model, version, fingerprints, target, *, recovery=False):
    job_id = sample_id(item["month"], item["node"])
    with SessionLocal.begin() as db:
        if _control(db).active_batch:
            raise PilotError("other_review_running")
        job = db.get(ReviewJob, job_id, with_for_update=True)
        now = utcnow()
        if recovery:
            first = db.get(RDPilotCall, (job_id, "official", 1))
            if (not settings.rd_managed_enabled or node_scope or not job or job.status != "skipped"
                    or job.trigger != SAMPLE_TRIGGER or job.result_review_instance_id or not first
                    or first.state != "settled" or first.code not in OUTPUT_FAILURES or job.error_code != first.code
                    or first.batch_id != ledger(item["month"]).id or first.sample_department != item["dept"]
                    or not first.sample_fingerprint or db.get(RDPilotCall, (job_id, "official", 2))):
                return "already_attempted", False, None
        elif ((job and (not settings.rd_managed_enabled or not _may_resume(job, now)))
                or db.get(RDPilotCall, (job_id, "official", 1))):
            return "already_attempted", False, None
        doc = frozen(db, item, settings, node_scope)
        db.expunge(doc)
        if job:
            job.status, job.error_code, job.finished_at = "sampling", "", None
            job.lease_until = now + timedelta(hours=2)
        else:
            db.add(ReviewJob(job_id=job_id, node_id=doc.node_id, trigger=SAMPLE_TRIGGER, status="sampling",
                             lease_until=now + timedelta(hours=2),
                             requested_by=f"authorized-operations/{item['month']}"))
    completion = rated = verification = None
    check_code = "verification_invalid"
    code, stop = "skipped", False
    try:
        content = await read_body(client, doc, settings, item["genre"])
        fingerprint = hashlib.sha256(content.encode()).hexdigest()
        if fingerprint in fingerprints:
            raise PilotError("duplicate_content")
        genre, genre_source = classify(content, item["genre"])
        messages, positions, reserved = prompt(content, genre)
        with SessionLocal.begin() as db:
            reserve(db, item, settings, node_scope, job_id, reserved, version, target, fingerprint, recovery=recovery)
        fingerprints.add(fingerprint)
        completion = await model.complete(messages, max_tokens=OUTPUT_LIMIT, structured=True)
        if over_reservation(completion, reserved):
            code, stop = "token_reservation_exceeded", True
        else:
            rated = evaluate(completion, genre, positions, content=content)
            code = "manual_review" if rated["verdict"] == "manual_review" else "scored"
            if settings.rd_managed_enabled and not recovery and needs_verification(rated):
                # Atomic transition. No unreserved retry, no second download, no exposure of the first score.
                try:
                    with SessionLocal.begin() as db:
                        settle(db, job_id, completion, "checking")
                        db.flush()
                        reserve(db, item, settings, node_scope, job_id, reserved + 256, version, target,
                                fingerprint, verification=True)
                except PilotError as exc:
                    rated["dimensions"]["check_1"]["verification"] = "deferred"
                    stop = exc.code not in {"department_closed", "department_budget", "duplicate_content"}
                else:
                    messages[0]["content"] += "独立复核每一处扣分，逐项查找不同的直接依据。无独立依据不得重复扣分。"
                    try:
                        verification = await model.complete(messages, max_tokens=OUTPUT_LIMIT, structured=True)
                        if over_reservation(verification, reserved + 256):
                            check_code, stop = "verification_over_budget", True
                        else:
                            second = evaluate(verification, genre, positions, content=content)
                            rated = reconcile_grade(rated, second)
                            code = "manual_review" if rated["verdict"] == "manual_review" else "scored"
                            check_code = "verification_held" if code == "manual_review" else "verified"
                    except ValueError:
                        rated["dimensions"]["check_1"]["verification"] = "invalid"
                    except (PilotModelError, httpx.HTTPError):
                        rated["dimensions"]["check_1"]["verification"] = "unsettled"
                        stop = True
    except PilotModelError as exc:
        # The sent reservation stays outstanding. An uncertain charge is never retried automatically.
        code, stop = exc.code, True
    except PilotError as exc:
        code = exc.code
        stop = code in {"batch_closed_or_unsettled", "other_review_running", "model_changed",
                        "budget_exhausted", "daily_budget", "flash_config_required"}
    except IntegrationError as exc:
        code = exc.code
        stop = exc.status_code in {401, 429, 503} or "quota" in code or "budget" in code
    except httpx.HTTPError:
        code, stop = "transport_error", True
    except ValueError as exc:
        code = str(exc) if str(exc) in {"input_over_limit", "classification_pending", "model_output_incomplete",
                                        "restricted_content", "insufficient_evidence", "invalid_check_evidence"} else "invalid_response"
    finally:
        content = messages = None
    with SessionLocal.begin() as db:
        job = db.get(ReviewJob, job_id, with_for_update=True)
        if rated:
            try:
                doc = frozen(db, item, settings, node_scope, saving=True)
            except PilotError as exc:
                code = exc.code
            else:
                review = official_review(dict(item, genre=genre, genre_source=genre_source), version, fingerprint, rated)
                db.add(review)
                doc.content_fingerprint = fingerprint
                doc.genre, doc.genre_source = review.genre, review.genre_source
                job.result_review_instance_id = review.review_instance_id
        if completion:
            settle(db, job_id, completion, code, attempt=2 if recovery else 1)
        if verification:
            settle(db, job_id, verification, check_code, attempt=2)
        job.status = "succeeded" if job.result_review_instance_id else "failed" if stop else "skipped"
        if (settings.rd_managed_enabled and (stop or code == "department_budget")
                and not completion and not db.get(RDPilotCall, (job_id, "official", 1))):
            job.status = "deferred"
        job.error_code = "" if job.result_review_instance_id else code[:64]
        if recovery and not completion and (stop or code in {"department_closed", "department_budget"}):
            if not db.get(RDPilotCall, (job_id, "official", 2)):
                job.status, job.error_code = "skipped", db.get(RDPilotCall, (job_id, "official", 1)).code
        job.lease_until = None
        job.finished_at = utcnow()
    return code, stop, completion.usage.total_tokens if completion else None


def recovery_pool(db, settings, month):
    """Only previously settled schema failures, never a rescan or a retry of a usable review."""
    c, j, retry = RDPilotCall, ReviewJob, aliased(RDPilotCall)
    candidates = db.execute(select(j.node_id, c.sample_department).select_from(c)
        .prefix_with("/*+ MAX_EXECUTION_TIME(1200) */ STRAIGHT_JOIN", dialect="mysql")
        .with_hint(c, "FORCE INDEX (ix_kg_rd_pilot_calls_batch)", dialect_name="mysql")
        .join(j, j.job_id == c.sample_id).where(c.batch_id == ledger(month).id, c.attempt == 1,
            c.variant == "official", c.state == "settled", c.code.in_(OUTPUT_FAILURES),
            c.sample_fingerprint.is_not(None), j.trigger == SAMPLE_TRIGGER, j.error_code == c.code,
            j.status == "skipped", j.result_review_instance_id == "",
            ~select(retry.sample_id).where(retry.sample_id == c.sample_id, retry.variant == "official",
                                           retry.attempt == 2).exists())
        .order_by(c.created_at, c.sample_id).limit(64)).all()
    if not candidates:
        return [], {}
    org = _members(db, [month]).get(month)
    if not org:
        raise PilotError("rd_organization_snapshot_missing")
    plan = {dept: dict(target=10) for dept in org}
    return verified_pool(db, settings, month, ([dict(node=n, dept=d) for n, d in candidates], plan))


def verified_pool(db, settings, month, pool):
    """Recheck only the selected keys after repair. Do not re-read the month's files."""
    from .directory_repair import paths
    items, plan = pool
    org = _members(db, [month]).get(month)
    if not org or set(org) != set(plan):
        raise PilotError("rd_organization_snapshot_missing")
    docs = {d.node_id: d for d in db.scalars(select(Document).where(
        Document.node_id.in_([item["node"] for item in items])))}
    chains = paths(db, docs.values())
    spaces = {w.workspace_id: w for w in db.scalars(select(Workspace).where(
        Workspace.workspace_id.in_({doc.workspace_id for doc in docs.values()})))}
    selected = []
    for original in items:
        doc = docs.get(original["node"])
        if doc:
            item = checked_candidate(doc, spaces.get(doc.workspace_id), org, settings, month, False, chains)
            if item and item["dept"] == original["dept"]:
                selected.append(item)
    return selected, plan


async def execute(month, *, node_scope=False, approved=None, managed=False, pool=None, recover_only=False):
    settings = get_settings()
    install_change_hooks()
    with SessionLocal() as db:
        if managed and (not settings.rd_managed_enabled or node_scope or approved):
            raise PilotError("managed_scope_required")
        if (pool is not None or recover_only) and not managed:
            raise PilotError("managed_scope_required")
        if recover_only:
            items, plan = [], {}
        else:
            items, plan = (verified_pool(db, settings, month, pool) if pool is not None
                           else select_sample(db, settings, month, node_scope, exclude_jobs=managed))
        recovery = recover_only or (managed and pool is not None and not items)
        if recovery:
            items, plan = recovery_pool(db, settings, month)
            items = items[:3]
        config, version = model_config(db)
        summary = status(db, month)
        patterns = recurring_deductions(db, month)
    manifest = digest([items, version, node_scope, plan, MAX_TOKENS, MAX_CALLS, OUTPUT_LIMIT, settings.rd_pilot_monthly_token_cap,
                       SAMPLE_VERSION])
    report = dict(month=month, recovery=recovery, manifest=manifest, candidates=len(items), departments=len({i["dept"] for i in items}),
                  nodeScope=node_scope, model=config.model_id, version=version, plan=plan,
                  recurringDeductions=patterns, **summary)
    if (not approved and not managed) or (managed and not items):
        return report
    if not managed and (manifest != approved or not items):
        raise PilotError("manifest_mismatch_or_empty")
    if not settings.rd_sample_execute or settings.rd_pilot_execute or not settings.bi_push_enabled:
        raise PilotError("isolated_sample_settings_required")
    settings = isolated_reader(settings)
    if not managed and summary["pending"]:
        raise PilotError("batch_closed_or_unsettled")
    with SessionLocal() as db:
        if managed and unresolved(db, today=True):
            raise PilotError("batch_closed_or_unsettled")
    results, depts, fingerprints = Counter(), set(), set()
    progress = summary["byDepartment"]
    done = {dept for dept, spec in plan.items() if closed(progress.get(dept, {}), spec["target"])}
    if all(i["dept"] in done for i in items):
        return report
    async with httpx.AsyncClient(timeout=60, trust_env=False, follow_redirects=False) as http:
        model = NeoFlowChat(config, http, input_meter=UTF8_ESTIMATE)
        await model.catalogue_row()
        client = DingtalkClient(settings)
        invalid = checked = 0
        for item in items:
            dept = item["dept"]
            if dept in done:
                continue
            if managed and checked >= 28:
                results["daily_candidates"] += 1
                break
            checked += 1
            target = plan[dept]["target"]
            try:
                code, stop, used = await process(item, settings, node_scope, client, model, version, fingerprints, target,
                                                recovery=recovery)
            except PilotError as exc:
                code, stop, used = exc.code, exc.code == "other_review_running", None
            results[code] += 1
            invalid = invalid + 1 if used is not None and code not in {"scored", "manual_review"} else 0
            if managed and invalid >= 3:
                results["invalid_output_pause"] += 1
                break
            current = progress.setdefault(dept, dict(calls=0, scored=0, tokens=0))
            if used is not None:
                current["calls"] += 1
                current["tokens"] += used
            if code == "scored":
                depts.add(dept)
                current["scored"] += 1
            if closed(current, target) or code == "department_closed" or (not managed and code == "department_budget"):
                done.add(dept)
            if stop:
                break
    with SessionLocal() as db:
        report.update(status(db, month), outcomes=results, newDepartments=len(depts),
                      recurringDeductions=recurring_deductions(db, month))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--month", required=True)
    parser.add_argument("--node-scope", action="store_true", help="Only for explicitly authorized library/node samples")
    parser.add_argument("--approve-manifest", help="Omit to preview without external requests")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(execute(args.month, node_scope=args.node_scope, approved=args.approve_manifest))
    except (PilotError, PilotModelError) as exc:
        print(json.dumps({"blocked": exc.code}))
        return 2
    except Exception as exc:
        print(json.dumps({"failed": type(exc).__name__}))
        return 1
    print(json.dumps(result))
    return int(bool(result["pending"]))


if __name__ == "__main__":
    raise SystemExit(main())
