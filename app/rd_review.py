"""Frozen, bounded review pilots and the metadata-only paths that manage them."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re
import uuid

import httpx
from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.exc import IntegrityError

from .bi_snapshot import CST, local_day
from .config import get_settings
from .content import PILOT_EXTENSIONS, fetch_document_content
from .db import Document, EmployeeOrgMonth, SessionLocal, Workspace, WorkspaceRole, utcnow
from .fileclass import classify
from .integrations import DingtalkClient, IntegrationError, resolve_model_key
from .rd_review_db import RDPilotAssessment, RDPilotBatch, RDPilotCall, RDPilotControl, RDPilotProbe, RDPilotResult, RDPilotSample
from .rd_review_model import MAX_OUTPUT_TOKENS, PROVIDER_COUNT, HaikuConfig, NeoFlowHaiku, PilotModelError, evaluate, make_prompts
from .rd_review_rubric import RUBRICS, VERSION, metadata_hint, score
from .scoring import effective_config
from .service import active_model, is_robot_uploader, resolve_rule_config, workspace_level, workspace_name_is_ignored


OPEN_STATES = frozenset({"running", "stopping", "paused"})
OLD_REVISION = "5512bcb351903b757338db92be7fbc8042f55763"
SECRET_PATTERN = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-(?:proj-)?|gh[pousr]_)[A-Za-z0-9_-]{15,}|"
    r"(?i:\b(?:password|api[_ -]?key|access[_ -]?token|client[_ -]?secret)\s*[:=]\s*['\"]?[A-Za-z0-9!@#$%^&*_+=/-]{10,})"
)


class PilotError(ValueError):
    def __init__(self, code: str, status: int = 409):
        super().__init__(code)
        self.code, self.status = code, status


def digest(value) -> str:
    return sha256(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _aware(value):
    return value.replace(tzinfo=value.tzinfo or timezone.utc)


def _source_time(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=CST).astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError):
        return None


def _version(doc):
    return digest([doc.workspace_id, doc.name, doc.parent_node_id, doc.path, doc.extension,
                   doc.source_created_at, doc.source_updated_at, doc.size, doc.storage_dentry_id])


def _members(db, months):
    org = EmployeeOrgMonth
    values = db.execute(select(org.month, org.department_name, org.directory_version, org.policy_version)
                        .where(org.month.in_(months), org.is_rd_system.is_(True), org.details_ready.is_(True)).distinct()).all()
    by_month = {}
    for month, dept, directory, policy in values:
        old = by_month.setdefault(month, {}).setdefault(dept, (directory, policy))
        if old != (directory, policy):
            raise PilotError("organization_snapshot_ambiguous")
    return {month: depts for month, depts in by_month.items() if len(depts) == 7}


def _workspace_allowed(workspace, settings):
    return (workspace is not None and workspace.is_active and workspace.metadata_confirmed_at is not None
            and workspace_level(workspace.name) in {"C", "D", "P"} and not workspace_name_is_ignored(settings, workspace.name))


def inspect_candidate(doc, ws, members, settings):
    if not _workspace_allowed(ws, settings) or doc.is_deleted or doc.is_folder or doc.directory_pending:
        return None
    day = local_day(doc.source_created_at)
    if not day or not _source_time(doc.source_updated_at):
        return None
    month = day[:7]
    scope = members.get(month, {}).get(ws.owner_department_name)
    if not scope or is_robot_uploader(settings, doc.uploader_key, doc.uploader_name):
        return None
    hint = metadata_hint(doc.name, doc.path)
    if not hint:
        return None
    if RUBRICS[hint].tier != "D":
        extension = doc.extension.lower()
        if (extension not in PILOT_EXTENSIONS or not (extension == "adoc" or doc.storage_dentry_id)
                or doc.size > settings.content_max_bytes):
            return None
    return {"nodeId": doc.node_id, "workspaceId": ws.workspace_id, "name": doc.name, "workspace": ws.name,
            "department": ws.owner_department_name, "createdAt": doc.source_created_at, "month": month,
            "genre": hint, "tier": RUBRICS[hint].tier, "version": _version(doc), "directoryVersion": scope[0],
            "policyVersion": scope[1]}


def recent_candidates(db, settings, *, limit=20, before=None, exclude=(), tiers=("A", "B")):
    """Bounded primary metadata list, ordered by the current-document date key."""
    if not 1 <= limit <= 70 or len(exclude) > 140:
        raise PilotError("candidate_limit_invalid", 422)
    now = utcnow().astimezone(CST)
    floor = (now - timedelta(days=90)).date().isoformat()
    day_fence = (now + timedelta(days=2)).date().isoformat()
    months = {(now - timedelta(days=offset)).strftime("%Y-%m") for offset in range(92)}
    members = _members(db, months)
    if now.strftime("%Y-%m") not in members:
        raise PilotError("rd_organization_snapshot_missing")
    departments = {dept for groups in members.values() for dept in groups}
    workspaces = {ws.workspace_id: ws for ws in db.scalars(select(Workspace).where(
        Workspace.owner_department_name.in_(departments), Workspace.is_active.is_(True), Workspace.metadata_confirmed_at.is_not(None)))
                  if _workspace_allowed(ws, settings)}
    found = []
    before = tuple(before) if before else None
    checked = 0
    excluded = set(exclude)
    while workspaces and checked < 600:
        stmt = (select(Document.source_created_at, Document.node_id)
                .where(Document.is_folder == false(), Document.is_deleted == false(),
                       Document.source_created_at >= floor, Document.source_created_at < day_fence,
                       Document.workspace_id.in_(workspaces))
                .order_by(Document.source_created_at.desc(), Document.node_id.desc()).limit(75))
        if before:
            stamp, key = before
            stmt = stmt.where(or_(Document.source_created_at < stamp, and_(Document.source_created_at == stamp, Document.node_id < key)))
        # The same existing index covers the workspace predicate and cursor.
        # Fetch full metadata by primary key only after the bounded page is selected.
        stmt = (stmt.with_hint(Document, "FORCE INDEX (ix_documents_current_cover)", dialect_name="mysql")
                .prefix_with("/*+ MAX_EXECUTION_TIME(2500) */", dialect="mysql"))
        page = db.execute(stmt).all()
        if not page:
            break
        documents = {doc.node_id: doc for doc in db.scalars(select(Document).where(
            Document.node_id.in_([node_id for _, node_id in page if node_id not in excluded])))}
        for stamp, node_id in page:
            checked += 1
            before = (stamp, node_id)
            doc = documents.get(node_id)
            if doc is None:
                continue
            item = inspect_candidate(doc, workspaces.get(doc.workspace_id), members, settings)
            if item and item["tier"] in tiers:
                found.append(item)
                if len(found) >= limit:
                    return {"items": found, "checked": checked, "before": before}
        if len(page) < 75:
            break
    return {"items": found, "checked": checked, "before": before}


def _control(db):
    row = db.get(RDPilotControl, 1, with_for_update=True)
    if row is not None:
        return row
    try:
        with db.begin_nested():
            db.add(RDPilotControl(id=1, active_batch=""))
    except IntegrityError:
        pass
    return db.get(RDPilotControl, 1, with_for_update=True)


def make_draft(db, *, node_ids, model_id, token_cap, attempt_cap, request_key, actor,
               sample_mode="recent", settings=None, parent_batch=None):
    settings = settings or get_settings()
    count = len(node_ids)
    if (not 1 <= count <= 70 or len(set(node_ids)) != count or not 7000 <= token_cap <= 454000
            or not 2 <= attempt_cap <= 138 or sample_mode not in {"recent", "comparison"}):
        raise PilotError("invalid_pilot_request", 422)
    request_hash = digest([node_ids, model_id, token_cap, attempt_cap, sample_mode, actor, parent_batch])
    _control(db)
    existing = db.scalar(select(RDPilotBatch).where(RDPilotBatch.request_key == request_key))
    if existing:
        if existing.request_hash != request_hash:
            raise PilotError("idempotency_conflict")
        return existing
    if parent_batch is not None:
        parent = _batch(db, parent_batch, True)
        if parent.parent_batch or parent.model_id != model_id or count > 20:
            raise PilotError("expansion_not_eligible")
        if db.scalar(select(RDPilotBatch.id).where(RDPilotBatch.parent_batch == parent_batch)):
            raise PilotError("expansion_already_prepared")
    config = active_model(db)
    if not config:
        raise PilotError("neoflow_config_missing")
    HaikuConfig(config.base_url, model_id, resolve_model_key(dict(api_key=config.api_key, api_key_env_name=config.api_key_env_name)))
    docs = {doc.node_id: doc for doc in db.scalars(select(Document).where(Document.node_id.in_(node_ids)))}
    months = {(local_day(d.source_created_at) or "")[:7] for d in docs.values()}
    members = _members(db, months)
    frozen = []
    rule_versions = {}
    floor = (utcnow().astimezone(CST) - timedelta(days=90)).date().isoformat()
    for node in node_ids:
        doc = docs.get(node)
        item = inspect_candidate(doc, db.get(Workspace, doc.workspace_id), members, settings) if doc else None
        if not item or local_day(item["createdAt"]) < floor or sample_mode == "recent" and item["tier"] not in {"A", "B"}:
            raise PilotError("ineligible_pilot_document", 422)
        if doc.department_name not in rule_versions:
            row = resolve_rule_config(db, doc.department_name)
            ref = (f"department:{row.department_name}@v{row.version}" if row.scope == "department" else f"global@v{row.version}") if row else "builtin"
            rule_versions[doc.department_name] = (ref, effective_config(row.config if row else None))
        item["oldRuleRef"], item["oldRuleConfig"] = rule_versions[doc.department_name]
        frozen.append(item)
    manifest_hash = digest([(i["nodeId"], i["version"], i["department"], i["month"], i["directoryVersion"],
                             i["policyVersion"], i["genre"], i["oldRuleRef"], i["oldRuleConfig"]) for i in frozen])
    batch = RDPilotBatch(id=str(uuid.uuid4()), request_key=request_key, request_hash=request_hash,
                         manifest_hash=manifest_hash, parent_batch=parent_batch, model_id=model_id, model_config_ref=config.version,
                         old_revision=OLD_REVISION, rubric_version=VERSION, sample_mode=sample_mode,
                         token_cap=token_cap, attempt_cap=attempt_cap, requested_by=actor,
                         timezone_month=utcnow().astimezone(CST).strftime("%Y-%m"), expires_at=utcnow() + timedelta(days=3))
    db.add(batch)
    for position, item in enumerate(frozen, 1):
        db.add(RDPilotSample(id=str(uuid.uuid4()), batch_id=batch.id, node_id=item["nodeId"], workspace_id=item["workspaceId"],
                             source_name=item["name"], node_version=item["version"], department=item["department"], org_month=item["month"],
                             directory_version=item["directoryVersion"], policy_version=item["policyVersion"],
                             old_rule_ref=item["oldRuleRef"], old_rule_config=item["oldRuleConfig"],
                             genre_hint=item["genre"], position=position, state="queued"))
    db.commit()
    return batch


def _batch(db, batch_id, lock=False):
    batch = db.get(RDPilotBatch, batch_id, with_for_update=lock)
    if not batch:
        raise PilotError("pilot_not_found", 404)
    return batch


def _frozen_doc(db, sample, settings):
    doc = db.get(Document, sample.node_id)
    item = inspect_candidate(doc, db.get(Workspace, doc.workspace_id), _members(db, [sample.org_month]), settings) if doc else None
    if (not item or item["version"] != sample.node_version or item["department"] != sample.department
            or item["directoryVersion"] != sample.directory_version or item["policyVersion"] != sample.policy_version):
        raise PilotError("approved_document_changed")
    return doc


def approve(db, batch_id, manifest, actor, reference, settings=None):
    batch = _batch(db, batch_id, True)
    if batch.manifest_hash != manifest or _aware(batch.expires_at) <= utcnow():
        raise PilotError("pilot_manifest_mismatch")
    if batch.state == "approved" and batch.approval_ref == reference:
        return batch
    if batch.state != "draft" or not reference:
        raise PilotError("pilot_approval_invalid")
    for item in db.scalars(select(RDPilotSample).where(RDPilotSample.batch_id == batch_id)):
        _frozen_doc(db, item, settings or get_settings())
    batch.state, batch.approved_by, batch.approval_ref, batch.approved_at = "approved", actor, reference, utcnow()
    db.commit()
    return batch


def start(db, batch_id, manifest, *, execution_enabled=False):
    if not execution_enabled:
        raise PilotError("pilot_execution_disabled", 423)
    control = _control(db)
    batch = _batch(db, batch_id, True)
    if control.active_batch and control.active_batch != batch.id:
        raise PilotError("another_pilot_active")
    if batch.manifest_hash != manifest or _aware(batch.expires_at) <= utcnow() or batch.timezone_month != utcnow().astimezone(CST).strftime("%Y-%m"):
        raise PilotError("pilot_manifest_mismatch")
    if batch.state == "running":
        return batch
    if batch.state not in {"approved", "stopped", "paused"}:
        raise PilotError("pilot_start_invalid")
    unresolved = db.scalar(select(RDPilotCall.sample_id).where(RDPilotCall.batch_id == batch.id,
                           RDPilotCall.state.in_(("sent", "unknown"))).limit(1))
    if unresolved:
        raise PilotError("pilot_usage_unreconciled")
    batch.state, batch.code, batch.finished_at = "running", "", None
    control.active_batch = batch.id
    db.commit()
    return batch


def stop(db, batch_id):
    control = _control(db)
    batch = _batch(db, batch_id, True)
    if batch.state in {"stopped", "stopping", "complete"}:
        return batch
    if batch.state not in {"running", "paused"}:
        raise PilotError("pilot_stop_invalid")
    active = db.scalar(select(RDPilotSample.id).where(RDPilotSample.batch_id == batch.id, RDPilotSample.state == "running").limit(1))
    batch.state = "stopping" if active else "stopped"
    if not active and control.active_batch == batch.id:
        control.active_batch = ""
    db.commit()
    return batch


def _usage(db, batch, month=False):
    call = RDPilotCall
    stmt = select(func.count(), func.coalesce(func.sum(func.coalesce(call.total_tokens, call.reserved)), 0),
                  func.coalesce(func.sum(call.total_tokens), 0), func.coalesce(func.sum(call.input_tokens), 0),
                  func.coalesce(func.sum(call.output_tokens), 0), func.coalesce(func.sum(call.elapsed_ms), 0))
    if month:
        first = datetime.fromisoformat(batch.timezone_month + "-01").replace(tzinfo=CST).astimezone(timezone.utc)
        stmt = stmt.where(call.created_at >= first)
    else:
        stmt = stmt.where(call.batch_id == batch.id)
    return tuple(map(int, db.execute(stmt).one()))


def _lease(db, batch_id):
    control = _control(db)
    batch = _batch(db, batch_id, True)
    if batch.state != "running" or control.active_batch != batch.id:
        return None
    if _aware(batch.expires_at) <= utcnow() or batch.timezone_month != utcnow().astimezone(CST).strftime("%Y-%m"):
        batch.state, batch.code = "paused", "approval_expired"
        db.commit()
        return None
    outstanding = db.scalar(select(RDPilotSample).where(RDPilotSample.batch_id == batch.id, RDPilotSample.state == "running").limit(1).with_for_update())
    if outstanding:
        if outstanding.lease_until and _aware(outstanding.lease_until) > utcnow():
            raise PilotError("pilot_worker_already_running")
        possible_send = db.scalar(select(RDPilotCall.sample_id).where(RDPilotCall.sample_id == outstanding.id,
                                  RDPilotCall.state.in_(("sent", "unknown"))).limit(1))
        if possible_send:
            batch.state, batch.code = "paused", "usage_reconciliation_required"
            db.commit()
            return None
        outstanding.state, outstanding.lease = "queued", ""
        db.flush()
    sample = db.scalar(select(RDPilotSample).where(RDPilotSample.batch_id == batch.id, RDPilotSample.state == "queued")
                       .order_by(RDPilotSample.position).limit(1).with_for_update())
    if not sample:
        batch.state, batch.finished_at, control.active_batch = "complete", utcnow(), ""
        db.commit()
        return None
    lease = str(uuid.uuid4())
    sample.state, sample.lease = "running", lease
    sample.lease_until = utcnow() + timedelta(minutes=10)
    db.commit()
    return sample.id, lease


def _leased_sample(db, sample_id, lease):
    sample = db.get(RDPilotSample, sample_id, with_for_update=True)
    if not sample or sample.state != "running" or sample.lease != lease:
        raise PilotError("pilot_lease_lost")
    return sample


def _reserve(db, batch_id, sample_id, lease, variant, input_cap, settings):
    _control(db)
    batch = _batch(db, batch_id, True)
    sample = _leased_sample(db, sample_id, lease)
    if batch.state != "running" or _aware(batch.expires_at) <= utcnow():
        raise PilotError("pilot_not_running")
    _frozen_doc(db, sample, settings)
    if db.get(RDPilotResult, (sample.id, variant)) is not None:
        return None
    prior = db.scalar(select(func.max(RDPilotCall.attempt)).where(RDPilotCall.sample_id == sample.id, RDPilotCall.variant == variant)) or 0
    max_total = input_cap + MAX_OUTPUT_TOKENS
    count, reserved, *_ = _usage(db, batch)
    _, month_reserved, *_ = _usage(db, batch, month=True)
    if (count >= batch.attempt_cap or reserved + max_total > batch.token_cap
            or month_reserved + max_total > settings.rd_pilot_monthly_token_cap):
        raise PilotError("pilot_budget_exhausted")
    if prior:
        raise PilotError("variant_already_sent")
    db.add(RDPilotCall(batch_id=batch.id, sample_id=sample.id, variant=variant, attempt=1,
                       state="sent", reserved=max_total))
    db.commit()
    return 1


def _complete_call(db, batch_id, sample_id, lease, variant, attempt, completion, details):
    batch = _batch(db, batch_id, True)
    _leased_sample(db, sample_id, lease)
    call = db.get(RDPilotCall, (sample_id, variant, attempt), with_for_update=True)
    usage = completion.usage
    call.state, call.input_tokens, call.output_tokens, call.total_tokens = "settled", usage.input_tokens, usage.output_tokens, usage.total_tokens
    call.cached_tokens, call.reasoning_tokens = usage.cached_tokens, usage.reasoning_tokens
    call.provider_ref, call.elapsed_ms = completion.provider_ref, completion.elapsed_ms
    exceeded = usage.total_tokens > call.reserved or usage.input_tokens > call.reserved - MAX_OUTPUT_TOKENS or usage.output_tokens > MAX_OUTPUT_TOKENS
    if exceeded:
        call.code = "token_reservation_exceeded"
        batch.state, batch.code = "paused", call.code
        details = {"status": "usage_limit_exceeded"}
    db.add(RDPilotResult(sample_id=sample_id, variant=variant, details=details))
    db.commit()
    return not exceeded


def _finish(db, batch_id, sample_id, lease, state, code="", pause=False):
    control = _control(db)
    batch = _batch(db, batch_id, True)
    sample = _leased_sample(db, sample_id, lease)
    sample.state, sample.code, sample.lease, sample.lease_until = state, code, "", None
    if pause and batch.state != "stopping":
        batch.state, batch.code = "paused", code
    if batch.state == "stopping":
        batch.state, batch.finished_at, control.active_batch = "stopped", utcnow(), ""
    db.commit()


async def _check_upstream(client, doc, operator):
    nodes = await client.batch_query_wiki_nodes([doc.node_id], operator)
    if len(nodes) != 1:
        raise PilotError("source_version_unavailable")
    node = nodes[0]
    updated = _source_time(node.get("updated_at"))
    if (not updated or updated != _source_time(doc.source_updated_at) or node.get("node_id") != doc.node_id
            or node.get("workspace_id") != doc.workspace_id or str(node.get("type", "")).upper() != "FILE"
            or node.get("name") != doc.name):
        raise PilotError("approved_document_changed")


async def run_one(batch_id, sample_id, lease, model, settings, *, current_content=False):
    try:
        with SessionLocal() as db:
            sample = _leased_sample(db, sample_id, lease)
            doc = _frozen_doc(db, sample, settings)
            hint = sample.genre_hint
            if hint in RUBRICS and RUBRICS[hint].tier == "D":
                _finish(db, batch_id, sample_id, lease, "registry_only")
                return
            rules = sample.old_rule_config
            rule_ref = sample.old_rule_ref
            file_class = doc.file_class or classify(doc.extension)
            db.expunge(doc)
        if not current_content:
            dingtalk = DingtalkClient(settings)
            await _check_upstream(dingtalk, doc, settings.dingtalk_sync_operator_id)
        content, source = await fetch_document_content(settings, doc, complete=True)
        if not content:
            raise PilotError(source)
        if SECRET_PATTERN.search(content):
            raise PilotError("restricted_content_detected")
        if not current_content:
            await _check_upstream(dingtalk, doc, settings.dingtalk_sync_operator_id)
        fingerprint = sha256(content.encode()).hexdigest()
        prompts, positions = make_prompts(content, doc.name, file_class, hint)
        with SessionLocal() as db:
            sample = _leased_sample(db, sample_id, lease)
            _frozen_doc(db, sample, settings)
            if sample.fingerprint and sample.fingerprint != fingerprint:
                raise PilotError("approved_document_changed")
            sample.fingerprint = fingerprint
            db.commit()
        # Both estimated inputs must fit before either generation starts.
        reservations = {variant: await model.reserve_input(prompt) for variant, prompt in prompts.items()}
        order = ("old", "new") if int(digest([batch_id, doc.node_id])[-1], 16) % 2 == 0 else ("new", "old")
        for variant in order:
            with SessionLocal() as db:
                attempt = _reserve(db, batch_id, sample_id, lease, variant, reservations[variant], settings)
            if attempt is None:
                continue
            try:
                completion = await model.complete(prompts[variant], structured=variant == "new")
            except PilotModelError as exc:
                with SessionLocal() as db:
                    call = db.get(RDPilotCall, (sample_id, variant, attempt), with_for_update=True)
                    call.state, call.code = "unknown", exc.code
                    db.commit()
                with SessionLocal() as db:
                    _finish(db, batch_id, sample_id, lease, "failed", exc.code, pause=True)
                return
            try:
                details = evaluate(variant, completion, name=doc.name, content=content, file_class=file_class,
                                   rule_config=rules, genre_hint=hint, positions=positions)
            except ValueError as exc:
                details = {"status": str(exc) if str(exc) in {"model_output_incomplete", "model_result_invalid"} else "model_result_invalid"}
            if variant == "old" or details.get("status") == "basic_compliance_only":
                details["ruleConfigRef"] = rule_ref
            if current_content:
                details["sourceMode"] = "current"
            with SessionLocal() as db:
                if not _complete_call(db, batch_id, sample_id, lease, variant, attempt, completion, details):
                    _finish(db, batch_id, sample_id, lease, "failed", "token_reservation_exceeded", pause=True)
                    return
        with SessionLocal() as db:
            _finish(db, batch_id, sample_id, lease, "complete")
    except PilotError as exc:
        pause = exc.code in {"pilot_budget_exhausted", "pilot_not_running"}
        with SessionLocal() as db:
            _finish(db, batch_id, sample_id, lease, "queued" if pause else "skipped", exc.code, pause=pause)
    except PilotModelError as exc:
        with SessionLocal() as db:
            pause = exc.code != "input_over_limit"
            _finish(db, batch_id, sample_id, lease, "queued" if pause else "skipped", exc.code, pause=pause)
    except IntegrationError as exc:
        busy = exc.status_code in (429, 503) or "budget" in exc.code or "quota" in exc.code
        with SessionLocal() as db:
            _finish(db, batch_id, sample_id, lease, "queued" if busy else "skipped",
                    "dingtalk_temporarily_unavailable" if busy else "dingtalk_document_unavailable", pause=busy)
    except httpx.HTTPError:
        with SessionLocal() as db:
            _finish(db, batch_id, sample_id, lease, "queued", "dingtalk_transport_unavailable", pause=True)


def worker_settings(settings):
    if not settings.rd_pilot_execute:
        raise PilotError("isolated_pilot_settings_required", 423)
    return isolated_reader(settings)


def isolated_reader(settings):
    if not settings.metadata_only or settings.notify_enabled or settings.review_enabled:
        raise PilotError("isolated_pilot_settings_required", 423)
    if not settings.dingtalk_sync_operator_id:
        raise PilotError("pilot_read_service_identity_missing")
    # Only this process uses the explicit content reader. Do not start the normal worker.
    return settings.model_copy(update=dict(metadata_only=False, model_allow_content_transfer=True,
                                            content_extract_enabled=True, notify_on_pass=False,
                                            audit_alert_user_id="", review_enabled=False))


def model_config(db, model_id, expected_ref=None):
    config = active_model(db)
    if not config or expected_ref is not None and expected_ref != config.version:
        raise PilotError("pilot_model_config_changed")
    return HaikuConfig(config.base_url, model_id, resolve_model_key(dict(api_key=config.api_key, api_key_env_name=config.api_key_env_name)))


async def probe(model_id, settings=None):
    settings = settings or get_settings()
    worker_settings(settings)
    with SessionLocal() as db:
        config = model_config(db, model_id)
        ref = active_model(db).version
    async with httpx.AsyncClient(timeout=35, trust_env=False, verify=True, follow_redirects=False) as http:
        model = NeoFlowHaiku(config, http)
        catalogue = await model.catalogue_row()
        with SessionLocal() as db:
            _control(db)
            previous = db.get(RDPilotProbe, (model_id, ref), with_for_update=True)
            identity = digest(catalogue)
            if previous and previous.state == "verified" and previous.catalogue_hash == identity and _aware(previous.checked_at) > utcnow() - timedelta(days=1):
                return previous.usage
            if previous and previous.state == "in_progress":
                raise PilotError("synthetic_probe_unsettled")
            record = previous or RDPilotProbe(model_id=model_id, config_ref=ref, state="in_progress")
            record.state, record.catalogue_hash, record.checked_at = "in_progress", identity, utcnow()
            db.add(record)
            db.commit()
        try:
            verified, usage = await model.check_capability()
            if digest(verified) != identity:
                raise PilotError("pilot_model_catalog_changed")
        except (PilotError, PilotModelError) as exc:
            with SessionLocal() as db:
                record = db.get(RDPilotProbe, (model_id, ref), with_for_update=True)
                if not getattr(exc, "billed_unknown", False):
                    record.state, record.usage = "failed", {"code": exc.code}
                db.commit()
            raise
        counted = {"inputTokens": usage.input_tokens, "outputTokens": usage.output_tokens,
                   "totalTokens": usage.total_tokens, "inputMeter": model.input_meter}
        with SessionLocal() as db:
            record = db.get(RDPilotProbe, (model_id, ref), with_for_update=True)
            record.state, record.usage = "verified", counted
            db.commit()
        return counted


async def run(batch_id, manifest, settings=None, *, current_content=False):
    settings = worker_settings(settings or get_settings())
    with SessionLocal() as db:
        batch = _batch(db, batch_id)
        config = model_config(db, batch.model_id, batch.model_config_ref)
        verified = db.get(RDPilotProbe, (batch.model_id, batch.model_config_ref))
        if not verified or verified.state != "verified" or _aware(verified.checked_at) <= utcnow() - timedelta(days=1):
            raise PilotError("haiku_synthetic_preflight_required", 423)
        catalogue_hash = verified.catalogue_hash
        input_meter = (verified.usage or {}).get("inputMeter", PROVIDER_COUNT)
    async with httpx.AsyncClient(timeout=60, trust_env=False, verify=True, follow_redirects=False) as http:
        model = NeoFlowHaiku(config, http, input_meter=input_meter)
        if digest(await model.catalogue_row()) != catalogue_hash:
            raise PilotError("pilot_model_catalog_changed")
        with SessionLocal() as db:
            start(db, batch_id, manifest, execution_enabled=True)
        while True:
            with SessionLocal() as db:
                claimed = _lease(db, batch_id)
            if not claimed:
                break
            await run_one(batch_id, *claimed, model, settings, current_content=current_content)


def report(db, batch_id):
    batch = _batch(db, batch_id)
    samples = list(db.scalars(select(RDPilotSample).where(RDPilotSample.batch_id == batch.id).order_by(RDPilotSample.position)))
    ids = [s.id for s in samples]
    results = {(r.sample_id, r.variant): r.details for r in db.scalars(select(RDPilotResult).where(RDPilotResult.sample_id.in_(ids)))}
    assessed = {}
    for entry in db.scalars(select(RDPilotAssessment).where(RDPilotAssessment.sample_id.in_(ids))):
        assessed.setdefault(entry.sample_id, []).append(entry)
    references = {key: _reference(rows) for key, rows in assessed.items()}
    usage_by_sample = dict(db.execute(select(RDPilotCall.sample_id, func.sum(RDPilotCall.total_tokens))
                                    .where(RDPilotCall.sample_id.in_(ids)).group_by(RDPilotCall.sample_id)).all())
    count, charged, actual, prompt, output, ms = _usage(db, batch)
    counts = Counter(s.state for s in samples)
    scores = [r["score"] for (sample, variant), r in results.items() if variant == "new" and r.get("status") == "scored"]
    score_deltas = []
    old_errors, new_errors = [], []
    labelled, correct_genre, correct_tier, concluded, agrees = (0, 0, 0, 0, 0)
    for item in samples:
        old = results.get((item.id, "old"), {})
        new = results.get((item.id, "new"), {})
        human, _ = references.get(item.id, (None, False))
        if "score" in old and "score" in new:
            score_deltas.append(new["score"] - old["score"])
        if not human or human["tier"] == "D":
            continue
        labelled += 1
        if new.get("status") == "scored":
            correct_genre += new.get("genre") == human["genre"]
            correct_tier += new.get("tier") == human["tier"]
        if human["tier"] in {"A", "B"}:
            concluded += 1
            # Pending machine review is intentionally not an agreed conclusion.
            agrees += new.get("suggestion") == human.get("suggestion")
            if "score" in old and "score" in new:
                old_errors.append(abs(old["score"] - human["score"]))
                new_errors.append(abs(new["score"] - human["score"]))

    def average(values):
        return round(sum(values) / len(values), 2) if values else None

    return {"batchId": batch.id, "modelId": batch.model_id, "rubricVersion": batch.rubric_version,
            "state": batch.state, "code": batch.code, "manifest": batch.manifest_hash, "sampleCount": len(samples),
            "counts": dict(counts), "scoreAverage": round(sum(scores) / len(scores), 2) if scores else None,
            "scored": len(scores), "manualReview": sum(r.get("suggestion") == "manual_review" for (_, v), r in results.items() if v == "new"),
            "usage": {"attempts": count, "tokenCap": batch.token_cap, "inputTokens": prompt, "outputTokens": output,
                      "totalTokens": actual, "unsettledTokens": charged - actual, "elapsedMs": ms},
            "comparison": {"pairedModelScores": len(score_deltas), "meanNewMinusOld": average(score_deltas),
                           "humanReferences": labelled, "threeWayPairs": len(old_errors), "oldMAE": average(old_errors),
                           "newMAE": average(new_errors), "genreMatches": correct_genre, "tierMatches": correct_tier,
                           "conclusionComparisons": concluded, "conclusionMatches": agrees},
            "items": [{"sampleId": s.id, "position": s.position, "name": s.source_name, "department": s.department,
                       "state": s.state, "code": s.code, "genreHint": s.genre_hint, "tokens": usage_by_sample.get(s.id) or 0,
                       "old": results.get((s.id, "old")), "new": results.get((s.id, "new")),
                       "human": references.get(s.id, (None, False))[0]} for s in samples]}


def allowed_assessor(db, sample, employee_key):
    if not employee_key:
        return False
    permitted = db.scalar(select(WorkspaceRole.id).where(WorkspaceRole.workspace_id == sample.workspace_id,
                          WorkspaceRole.employee_key == employee_key, WorkspaceRole.role.in_(("reviewer", "administrator"))).limit(1))
    doc = db.get(Document, sample.node_id)
    return bool(permitted and doc and doc.uploader_key and employee_key not in {doc.uploader_key, doc.source_creator_key})


def assign(db, batch_id, sample_id, reviewers, adjudicator):
    batch = _batch(db, batch_id, True)
    sample = db.get(RDPilotSample, sample_id, with_for_update=True)
    people = [*reviewers, adjudicator]
    if not sample or sample.batch_id != batch.id:
        raise PilotError("pilot_sample_not_found", 404)
    if len(reviewers) != 2 or len(set(people)) != 3 or not all(allowed_assessor(db, sample, p) for p in people):
        raise PilotError("reviewer_assignment_invalid", 422)
    if sample.assignments:
        if sample.assignments == {"reviewers": reviewers, "adjudicator": adjudicator}:
            return
        raise PilotError("reviewer_assignment_locked")
    sample.assignments = {"reviewers": reviewers, "adjudicator": adjudicator}
    db.commit()


def reference(db, sample):
    entries = list(db.scalars(select(RDPilotAssessment).where(RDPilotAssessment.sample_id == sample.id)))
    return _reference(entries)


def _reference(entries):
    adjudication = next((row.details for row in entries if row.kind == "adjudicator"), None)
    if adjudication:
        return adjudication, False
    scores = [row.details for row in entries if row.kind == "reviewer"]
    if len(scores) != 2:
        return None, False
    a, b = scores
    if (any(a.get(key) != b.get(key) for key in ("genre", "critical", "suggestion"))
            or abs(a.get("score", 0) - b.get("score", 0)) > 10):
        return None, True
    if "score" not in a:
        return a, False
    return {"genre": a["genre"], "tier": a["tier"], "critical": a["critical"], "suggestion": a["suggestion"],
            "score": (a["score"] + b["score"]) / 2}, False


def submit_assessment(db, batch_id, sample_id, actor, version, genre, values, critical, *, adjudicate=False):
    batch = _batch(db, batch_id, True)
    sample = db.get(RDPilotSample, sample_id, with_for_update=True)
    if not sample or sample.batch_id != batch.id:
        raise PilotError("pilot_sample_not_found", 404)
    if not sample.assignments or actor not in ([sample.assignments["adjudicator"]] if adjudicate else sample.assignments["reviewers"]) or not allowed_assessor(db, sample, actor):
        raise PilotError("not_assigned_to_pilot_sample", 403)
    if batch.state not in {"approved", "running", "paused", "complete"} or sample.node_version != version:
        raise PilotError("pilot_assessment_version_changed")
    _frozen_doc(db, sample, get_settings())
    if genre not in RUBRICS:
        raise PilotError("assessment_genre_invalid", 422)
    if RUBRICS[genre].tier == "D":
        details = dict(genre=genre, tier="D", suggestion="registry_only")
    else:
        try:
            details = score(genre, values, critical)
        except ValueError:
            raise PilotError("assessment_checks_invalid", 422) from None
        if details["suggestion"] == "manual_review":
            details["suggestion"] = "return"
    existing = db.get(RDPilotAssessment, (sample.id, actor))
    if existing:
        if existing.details == details:
            return
        raise PilotError("assessment_already_locked")
    if adjudicate and not reference(db, sample)[1]:
        raise PilotError("adjudication_not_required")
    db.add(RDPilotAssessment(sample_id=sample.id, reviewer_key=actor,
                             kind="adjudicator" if adjudicate else "reviewer", details=details))
    db.commit()
