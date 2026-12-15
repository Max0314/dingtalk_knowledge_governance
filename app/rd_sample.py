"""One-shot, bounded official R&D samples. No daemon, notifications or pilot promotion."""
import argparse
import asyncio
from collections import Counter, defaultdict
from datetime import date, timedelta
import hashlib
import json
import logging
import re
from types import SimpleNamespace
import uuid

import httpx
from sqlalchemy import false, select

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
from .rd_review_rubric import RESTRICTED, RUBRICS, SAMPLE_TRIGGER, SAMPLE_VERSION, metadata_hint
from .rd_sample_score import OUTPUT_LIMIT, evaluate, official_review, prompt
from .service import active_model, is_robot_uploader

TARGET, MAX_CALLS, MAX_CANDIDATES, MAX_TOKENS = 10, 14, 28, 48000
SENSITIVE = re.compile(r"绝密|机密|保密协议|不得外传|身份证号|银行卡号|密码\s*[:：=]|合同编号|薪酬|"
                       r"(?<!\d)1[3-9]\d{9}(?!\d)|(?<!\d)\d{17}[0-9Xx](?!\d)")


def candidate(doc, workspace, org, settings, month, node_scope):
    if (not doc or doc.is_folder or doc.is_deleted or not _workspace_allowed(workspace, settings)
            or workspace.owner_department_name not in org or RESTRICTED.search(workspace.name)
            or (not node_scope and (doc.directory_pending or not doc.path))
            or local_day(doc.source_created_at)[:7] != month or not _source_time(doc.source_updated_at)
            or not (doc.uploader_key or doc.source_creator_key)
            or is_robot_uploader(settings, doc.uploader_key, doc.uploader_name, doc.source_creator_key)
            or doc.extension.lower() not in {"docx", "pdf", "adoc", "pptx", "md", "txt", "markdown"}
            or (doc.extension.lower() != "adoc" and not (doc.storage_dentry_id and settings.wiki_storage_space_id))
            or doc.size > settings.content_max_bytes):
        return None
    genre = metadata_hint(doc.name, doc.path)
    if not genre or RUBRICS[genre].tier == "D":
        return None
    dept = workspace.owner_department_name
    version = digest([_version(doc), workspace.name, dept, org[dept], doc.uploader_key, doc.source_creator_key,
                      doc.directory_pending, node_scope, genre, SAMPLE_VERSION])
    return dict(node=doc.node_id, dept=dept, month=month, genre=genre, version=version)


def select_sample(db, settings, month, node_scope=False):
    first = date.fromisoformat(month + "-01")
    end = (first + timedelta(days=32)).replace(day=1)
    org = _members(db, [month]).get(month)
    if not org:
        raise PilotError("rd_organization_snapshot_missing")
    spaces = {w.workspace_id: w for w in db.scalars(select(Workspace))
              if w.owner_department_name in org and _workspace_allowed(w, settings)}
    # Read only the monthly covering index, then bounded primary-key batches. No ORDER BY RAND().
    d = Document
    stmt = (select(d.node_id).where(d.is_deleted == false(), d.is_folder == false(), d.workspace_id.in_(spaces),
                                   d.source_created_at >= (first - timedelta(days=1)).isoformat(),
                                   d.source_created_at < (end + timedelta(days=1)).isoformat())
            .with_hint(d, "FORCE INDEX (ix_documents_current_cover)", dialect_name="mysql")
            .prefix_with("/*+ MAX_EXECUTION_TIME(2500) */", dialect="mysql")
            .order_by(d.source_created_at, d.node_id).limit(60001))
    keys = list(db.scalars(stmt))
    if len(keys) > 60000:
        raise PilotError("monthly_range_too_large")
    keys.sort(key=lambda key: digest([SAMPLE_VERSION, month, key]))
    groups = defaultdict(list)
    for i in range(0, min(5000, len(keys)), 200):
        page = keys[i:i + 200]
        docs = {doc.node_id: doc for doc in db.scalars(select(d).where(d.node_id.in_(page)))}
        for key in page:
            doc = docs.get(key)
            item = doc and candidate(doc, spaces.get(doc.workspace_id), org, settings, month, node_scope)
            if item:
                groups[item["dept"]].append(item)
    # Within each department the seeded order is independent of size, scores and uploader.
    ordered = [item for dept in sorted(groups) for item in groups[dept]]
    ranks = {item["node"]: rank for items in groups.values() for rank, item in enumerate(items)}
    ordered.sort(key=lambda x: (ranks[x["node"]], digest([month, x["dept"]])))
    return ordered[:MAX_CANDIDATES]


def frozen(db, item, settings, node_scope, *, saving=False):
    node, month = item["node"], item["month"]
    doc = db.get(Document, node, with_for_update=saving)
    ws = db.get(Workspace, doc.workspace_id, with_for_update=saving) if doc else None
    org = _members(db, [month]).get(month, {})
    if candidate(doc, ws, org, settings, month, node_scope) != item:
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
    calls = list(db.scalars(select(RDPilotCall).where(RDPilotCall.batch_id == ledger(month).id)))
    return dict(calls=len(calls), scored=sum(c.code == "scored" for c in calls),
                pending=sum(c.state != "settled" for c in calls),
                input=sum(c.input_tokens or 0 for c in calls), output=sum(c.output_tokens or 0 for c in calls),
                tokens=sum(c.total_tokens or c.reserved for c in calls))


def reserve(db, item, settings, node_scope, job_id, reserved, version):
    if _control(db).active_batch:
        raise PilotError("other_review_running")
    batch = ledger(item["month"])
    stats = status(db, item["month"])
    if stats["pending"] or stats["scored"] >= TARGET or stats["calls"] >= MAX_CALLS:
        raise PilotError("batch_closed_or_unsettled")
    if (stats["tokens"] + reserved > MAX_TOKENS or
            _usage(db, batch, month=True)[1] + reserved > settings.rd_pilot_monthly_token_cap):
        raise PilotError("budget_exhausted")
    frozen(db, item, settings, node_scope)
    if model_config(db)[1] != version:
        raise PilotError("model_changed")
    db.add(RDPilotCall(batch_id=batch.id, sample_id=job_id, variant="official", attempt=1,
                       state="sent", reserved=reserved))


async def read_body(client, doc, settings, genre):
    # Storage search confirms the exact node, even when parent relationships aren't populated.
    spaces = None if doc.extension.lower() == "adoc" else [settings.wiki_storage_space_id]
    hits = await client.search_dentries(doc.name, settings.dingtalk_sync_operator_id, spaces, max_results=50)
    hit = next((x for x in hits if x["dentry_uuid"] == doc.node_id and x["name"] == doc.name), None)
    if not hit or metadata_hint(doc.name, hit["path"]) != genre:
        raise PilotError("node_unconfirmed")
    content, source = await fetch_document_content(settings, doc, complete=True)
    if not content:
        raise PilotError(source)
    if len(content.strip()) < 100:
        raise PilotError("not_enough_text")
    if SECRET_PATTERN.search(content) or SENSITIVE.search(content):
        raise PilotError("restricted_content")
    return content


def settle(db, job_id, completion, code):
    call = db.get(RDPilotCall, (job_id, "official", 1), with_for_update=True)
    usage = completion.usage
    call.state, call.code = "settled", code
    call.input_tokens, call.output_tokens, call.total_tokens = usage.input_tokens, usage.output_tokens, usage.total_tokens
    call.cached_tokens, call.reasoning_tokens = usage.cached_tokens, usage.reasoning_tokens
    call.provider_ref, call.elapsed_ms = completion.provider_ref, completion.elapsed_ms


async def process(item, settings, node_scope, client, model, version, fingerprints):
    job_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{SAMPLE_TRIGGER}/{item['month']}/{item['node']}"))
    with SessionLocal.begin() as db:
        if db.get(ReviewJob, job_id):
            return "already_attempted", False
        doc = frozen(db, item, settings, node_scope)
        db.expunge(doc)
        db.add(ReviewJob(job_id=job_id, node_id=doc.node_id, trigger=SAMPLE_TRIGGER, status="sampling",
                         requested_by=f"authorized-operations/{item['month']}"))
    completion = rated = None
    code, stop = "skipped", False
    try:
        content = await read_body(client, doc, settings, item["genre"])
        fingerprint = hashlib.sha256(content.encode()).hexdigest()
        if fingerprint in fingerprints:
            raise PilotError("duplicate_content")
        messages, positions, reserved = prompt(content, item["genre"])
        with SessionLocal.begin() as db:
            reserve(db, item, settings, node_scope, job_id, reserved, version)
        fingerprints.add(fingerprint)
        completion = await model.complete(messages, max_tokens=OUTPUT_LIMIT, structured=True)
        if (completion.usage.total_tokens > reserved or completion.usage.output_tokens > OUTPUT_LIMIT
                or completion.usage.input_tokens > reserved - OUTPUT_LIMIT):
            code, stop = "token_reservation_exceeded", True
        else:
            rated = evaluate(completion, item["genre"], positions)
            code = "scored"
    except PilotModelError as exc:
        # The sent reservation stays outstanding. An uncertain charge is never retried automatically.
        code, stop = exc.code, True
    except PilotError as exc:
        code = exc.code
        stop = code in {"batch_closed_or_unsettled", "other_review_running", "model_changed",
                        "budget_exhausted", "flash_config_required"}
    except IntegrationError as exc:
        code = exc.code
        stop = exc.status_code in {401, 429, 503} or "quota" in code or "budget" in code
    except httpx.HTTPError:
        code, stop = "transport_error", True
    except ValueError as exc:
        code = str(exc) if str(exc) in {"input_over_limit", "classification_pending", "model_output_incomplete",
                                        "insufficient_evidence", "invalid_check_evidence"} else "invalid_response"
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
                review = official_review(item, version, fingerprint, rated)
                db.add(review)
                doc.content_fingerprint = fingerprint
                doc.genre, doc.genre_source = review.genre, review.genre_source
                job.result_review_instance_id = review.review_instance_id
        if completion:
            settle(db, job_id, completion, code)
        job.status = "succeeded" if code == "scored" else "failed" if stop else "skipped"
        job.error_code = "" if code == "scored" else code[:64]
        job.finished_at = utcnow()
    return code, stop


async def execute(month, *, node_scope=False, approved=None):
    settings = get_settings()
    install_change_hooks()
    with SessionLocal() as db:
        items = select_sample(db, settings, month, node_scope)
        config, version = model_config(db)
        summary = status(db, month)
    manifest = digest([items, version, node_scope, TARGET, MAX_TOKENS, MAX_CALLS, SAMPLE_VERSION])
    report = dict(month=month, manifest=manifest, candidates=len(items), departments=len({i["dept"] for i in items}),
                  nodeScope=node_scope, model=config.model_id, version=version, **summary)
    if not approved:
        return report
    if manifest != approved or not items:
        raise PilotError("manifest_mismatch_or_empty")
    if not settings.rd_sample_execute or settings.rd_pilot_execute or not settings.bi_push_enabled:
        raise PilotError("isolated_sample_settings_required")
    settings = isolated_reader(settings)
    if summary["pending"] or summary["scored"] >= TARGET or summary["calls"] >= MAX_CALLS:
        raise PilotError("batch_closed_or_unsettled")
    results, depts, fingerprints = Counter(), set(), set()
    async with httpx.AsyncClient(timeout=60, trust_env=False, follow_redirects=False) as http:
        model = NeoFlowChat(config, http, input_meter=UTF8_ESTIMATE)
        await model.catalogue_row()
        client = DingtalkClient(settings)
        for item in items:
            try:
                code, stop = await process(item, settings, node_scope, client, model, version, fingerprints)
            except PilotError as exc:
                code, stop = exc.code, False
            results[code] += 1
            if code == "scored":
                depts.add(item["dept"])
            if stop or summary["scored"] + results["scored"] >= TARGET:
                break
    with SessionLocal() as db:
        report.update(status(db, month), outcomes=results, newDepartments=len(depts))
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
