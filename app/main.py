from __future__ import annotations
import hashlib
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, false, func, literal, or_, select, union_all
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from . import bi_export, metrics, orgmap
from .config import get_settings
from .db import Document, EmployeeMap, HistoricalFileNode, ModelConfig, Notification, ReviewInstance, ReviewJob, ScoringRuleConfig, ScoringRuleConfigHistory, SessionLocal, SyncRun, Workspace, WorkspaceRole, init_db
from .integrations import BiCenterClient, DingtalkClient, IntegrationError, model_connection_check
from .scoring import RULE_VERSION, catalog_dict, effective_config
from .service import ALL_WORKSPACE_LEVELS, WORKSPACE_LEVEL_LABELS, document_dict, review_dict, seed_demo, workspace_dict, workspace_level

ROOT = Path(__file__).resolve().parent.parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    def initialize():
        init_db()
        if get_settings().demo_mode:
            with SessionLocal() as db:
                seed_demo(db)
    await run_in_threadpool(initialize)
    read_cache.start()
    import threading
    stop = threading.Event()
    indexer = None
    if get_settings().search_index_enabled:
        from .search_index import run
        indexer = threading.Thread(target=run, args=(stop,), daemon=True, name="search-index")
        indexer.start()
    try:
        yield
    finally:
        stop.set()
        if indexer:
            await run_in_threadpool(indexer.join, 4)
        read_cache.stop()


app = FastAPI(title="DingTalk Knowledge Governance", version="1.0.0", lifespan=lifespan)

from .auth import guard_middleware, register_auth_routes  # noqa: E402

app.middleware("http")(guard_middleware)
# Nothing in front of us compresses: the platform nginx only reverse-proxies,
# so JSON payloads and the static bundle went out raw (1.1 MB per page load).
# Level 6 is nginx's default — level 9 costs ~3x the CPU for ~2% less bytes.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)
register_auth_routes(app)

from . import performance  # noqa: E402
from .db import engine  # noqa: E402
performance.install(app, engine)


def db_session():
    db = SessionLocal()
    try: yield db
    finally: db.close()


def actor() -> str:
    return get_settings().default_actor


def require_admin(request: Request):
    """Model configs and diagnostics are operator-only. With auth off (local
    dev) everything stays open; with auth on, an empty admin list fails closed."""
    settings = get_settings()
    if not settings.auth_enabled:
        return
    admins = {token.strip() for token in settings.admin_union_ids.split(",") if token.strip()}
    user = getattr(request.state, "user", None) or {}
    if user.get("union_id") not in admins:
        raise HTTPException(403, "仅管理员可执行此操作。")


class GovernancePatch(BaseModel):
    owner_department_id: str = ""
    owner_department_name: str = ""
    owner_biz_group_name: str = ""
    administrators: list[str] = Field(default_factory=list)
    reviewers: list[str] = Field(default_factory=list)


class ReviewRequest(BaseModel):
    # Public callers can only request a manual rerun. Internal audit/watch
    # triggers are assigned server-side and must not be spoofable via the API.
    trigger: str = Field(default="manual_rerun", pattern="^manual_rerun$")


class ModelRequest(BaseModel):
    name: str
    provider: str = "openai_compatible"
    base_url: str = ""
    model_name: str = ""
    api_key: str = ""  # blank keeps the stored key
    api_key_env_name: str = "KG_MODEL_API_KEY"
    temperature: float | None = Field(default=None, ge=0, le=2)
    thinking_mode: str = Field(default="", pattern="^$|^(on|off)$")
    timeout_seconds: int = Field(default=30, ge=1, le=120)
    enabled: bool = False
    version: str = "v1"


class RuleConfigRequest(BaseModel):
    config: dict = Field(default_factory=dict)


class RuleDepartmentCreateRequest(BaseModel):
    department_name: str = Field(min_length=1, max_length=255)


class RuleEditorsRequest(BaseModel):
    editors: list[dict] = Field(default_factory=list, max_length=50)


@app.get("/api/health")
def health():
    return {"status": "ok", "service": "dingtalk_knowledge_governance", "document_body_persistence": "disabled"}


@app.get("/api/ready")
def ready(db: Session = Depends(db_session)):
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        raise HTTPException(503, "数据库暂时不可用。") from None
    return {"status": "ready"}


def _bi_export_error(error: bi_export.ExportApiError) -> JSONResponse:
    return JSONResponse(status_code=error.status_code, content={"ok": False, "error": error.code})


def _bi_export_page(value: str, page_size: str) -> tuple[int, int]:
    settings = get_settings()
    maximum = max(1, min(int(settings.bi_export_max_page_size or 200), 500))
    return (
        bi_export.validate_page(value, name="page", minimum=1, maximum=1_000_000),
        bi_export.validate_page(page_size, name="pageSize", minimum=1, maximum=maximum),
    )


@app.get("/api/export/v1/knowledge-governance/latest")
def bi_export_latest(request: Request, db: Session = Depends(db_session)):
    try:
        bi_export.authorize(request, get_settings())
        data, meta = bi_export.latest(db)
        return {"ok": True, "data": data, "meta": meta}
    except bi_export.ExportApiError as error:
        return _bi_export_error(error)


@app.get("/api/export/v1/knowledge-governance/monthly-summary")
def bi_export_monthly_summary(request: Request, month: str = "", db: Session = Depends(db_session)):
    try:
        bi_export.authorize(request, get_settings())
        data, meta = bi_export.monthly_summary(db, bi_export.validate_month(month))
        return {"ok": True, "data": data, "meta": meta}
    except bi_export.ExportApiError as error:
        return _bi_export_error(error)


@app.get("/api/export/v1/knowledge-governance/monthly-employees")
def bi_export_monthly_employees(request: Request, month: str = "", page: str = "1",
                                page_size: str = Query(default="200", alias="pageSize"),
                                db: Session = Depends(db_session)):
    try:
        bi_export.authorize(request, get_settings())
        month = bi_export.validate_month(month)
        page_number, parsed_page_size = _bi_export_page(page, page_size)
        items, meta = bi_export.monthly_employees(db, month)
        data, pagination = bi_export.paginate(items, page_number, parsed_page_size)
        return {"ok": True, "data": data, "pagination": pagination, "meta": meta}
    except bi_export.ExportApiError as error:
        return _bi_export_error(error)


@app.get("/api/export/v1/knowledge-governance/monthly-employee-workspaces")
def bi_export_monthly_employee_workspaces(request: Request, month: str = "", page: str = "1",
                                           page_size: str = Query(default="200", alias="pageSize"),
                                           db: Session = Depends(db_session)):
    try:
        bi_export.authorize(request, get_settings())
        month = bi_export.validate_month(month)
        page_number, parsed_page_size = _bi_export_page(page, page_size)
        items, meta = bi_export.monthly_employee_workspaces(db, month)
        data, pagination = bi_export.paginate(items, page_number, parsed_page_size)
        return {"ok": True, "data": data, "pagination": pagination, "meta": meta}
    except bi_export.ExportApiError as error:
        return _bi_export_error(error)


@app.get("/api/export/v1/knowledge-governance/dashboard")
def bi_export_dashboard(request: Request, months: int = Query(default=6, ge=1, le=24),
                        db: Session = Depends(db_session)):
    try:
        bi_export.authorize(request, get_settings())
        data, meta = bi_export.dashboard(db, months)
        return {"ok": True, "data": data, "meta": meta}
    except bi_export.ExportApiError as error:
        return _bi_export_error(error)


@app.get("/api/v1/dashboard/overview")
def dashboard(db: Session = Depends(db_session)):
    """The overview page's only request. Everything it returns is rendered;
    it used to also build `latest_documents` (8 docs x 2 N+1 queries, ordered
    by an unindexed column) and `coverage_summary` (the full per-workspace
    list, of which 4 integers were kept) — neither was ever read by app.js.
    """
    workspaces = db.scalar(select(func.count()).select_from(Workspace).where(Workspace.is_active.is_(True))) or 0
    increments = metrics.monthly_increments(db)
    now = datetime.now(timezone.utc)
    # Naive-UTC bounds, matching how the rest of the service compares stored
    # timestamps in SQL (see notify._day_start).
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    next_month = (month_start + timedelta(days=32)).replace(day=1)
    # 均值口径：每份文档只取最新实例——旧实例是审计留痕（含早期 35/0 分误判
    # 存成 pass 的历史），不再参与平均分。口径不变，但取最新和求均值都下推到
    # SQL：这里原先把整张 review_instances（含 dimensions/findings 两个 JSON
    # 列）拉进 Python 只为算两个平均分，正是 metrics._collect 警告过的反模式。
    from . import page_metrics
    rd_progress = None
    if page_metrics.enabled():
        from .api_usage import CST
        from .bi_models import BIQualityMonth
        local_time = now.astimezone(CST)
        rd_progress = page_metrics.rd_dashboard_progress(db, local_time.year, local_time.month)
        names = page_metrics.spaces(db)
        rows = db.execute(select(BIQualityMonth.month, func.sum(BIQualityMonth.score_sum), func.sum(BIQualityMonth.scored_count))
                          .where(BIQualityMonth.workspace_id.in_(names)).group_by(BIQualityMonth.month)).all()
        total_score, total_count = sum(float(r[1] or 0) for r in rows), sum(int(r[2] or 0) for r in rows)
        average = total_score / total_count if total_count else None
        current = now.astimezone(timezone(timedelta(hours=8))).strftime('%Y-%m')
        current_row = next((r for r in rows if r[0] == current), None)
        month_average = float(current_row[1])/int(current_row[2]) if current_row and current_row[2] else None
    else:
        ranked = (
            select(
                ReviewInstance.formal_score.label("ai_score"),
                ReviewInstance.sample_month.label("sample_month"),
                ReviewInstance.created_at.label("created_at"),
                func.row_number().over(partition_by=ReviewInstance.node_id,
                                       order_by=ReviewInstance.created_at.desc()).label("rank"),
            )
            .join(Document, Document.node_id == ReviewInstance.node_id)
            .join(Workspace, Workspace.workspace_id == Document.workspace_id)
            .where(Workspace.is_active.is_(True))
            .subquery()
        )
        latest = select(ranked.c.ai_score, ranked.c.created_at, ranked.c.sample_month).where(ranked.c.rank == 1).subquery()
        current_month = now.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m")
        average, month_average = db.execute(select(
            func.avg(latest.c.ai_score),
            # AVG skips NULLs, so the CASE narrows the same population to this month.
            func.avg(case((or_(latest.c.sample_month == current_month,
                               and_(latest.c.sample_month.is_(None), latest.c.created_at >= month_start,
                                    latest.c.created_at < next_month)), latest.c.ai_score))),
        )).one()
    month_row = next((row for row in increments["rows"] if row["month"] == now.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m")), None)
    # The snapshot-frozen org note dates from the personal-authorization era
    # (23.5% coverage); rebuild it from whichever snapshot is the primary
    # baseline right now so a baseline switch never leaves a stale banner.
    # monthly_increments already resolved and returned that snapshot — asking
    # for it again re-read every snapshot row with its full definition JSON.
    baseline = increments["baseline"]
    definition = baseline["definition"] or {}
    org_context = dict(definition.get("org_context", {}))
    baseline_libs = len(definition.get("workspaces") or {})
    if baseline["snapshot_id"] and not baseline_libs and not page_metrics.enabled():  # older snapshots store no workspace map
        baseline_libs = db.scalar(select(func.count(func.distinct(HistoricalFileNode.workspace_id)))
                                  .where(HistoricalFileNode.snapshot_id == baseline["snapshot_id"])) or 0
    org_context["note"] = (f"文件总量与月度增量按全量基线 {baseline['snapshot_id'] or '—'}"
                           f"（{baseline_libs or '—'} 库）+ 实时增量计算；服务身份已登记 {workspaces} 个知识库。")
    if page_metrics.enabled():
        org_context["note"] += " 本页含个人知识库；BI 看板按已确认且非个人的治理范围统计。总览本月均分按北京时间评审发生月统计；趋势评分按文档入库日期统计。"
    return {
        "metrics": {
            "workspace_count": workspaces,
            "total_files": increments["total_files"],
            "month_increment": month_row["total"] if month_row else 0,
            "average_ai_score": round(average, 1) if average is not None else None,
            "month_average_score": round(month_average, 1) if month_average is not None else None,
        },
        "org_context": org_context,
        "rd_progress": rd_progress,
        "monthly": increments["rows"][-14:],
        "yearly": increments["yearly"],
    }


@app.get("/api/v1/metrics/monthly-increments")
def metrics_monthly(year: str = Query(default="", pattern=r"^$|^\d{4}$"), db: Session = Depends(db_session)):
    return metrics.monthly_increments(db, year)


@app.get('/api/v1/metrics/knowledge-inventory')
def metrics_knowledge_inventory(scope: str = Query(default='', pattern=r'^$|^rd_system$'),
                                levels: int | None = Query(default=None, ge=0, le=ALL_WORKSPACE_LEVELS),
                                db: Session = Depends(db_session)):
    from . import page_metrics
    return page_metrics.knowledge_inventory(db, scope, levels)


@app.get('/api/v1/metrics/filter-options')
def metrics_filter_options(query: str = Query(default='', max_length=64),
                           month: str = Query(default='', pattern=r'^$|^\d{4}-(0[1-9]|1[0-2])$'),
                           scope: str = Query(default='', pattern=r'^$|^rd_system$'),
                           levels: int | None = Query(default=None, ge=0, le=ALL_WORKSPACE_LEVELS),
                           db: Session = Depends(db_session)):
    from sqlalchemy.exc import DBAPIError
    from .page_metrics import dashboard_filter_options
    try:
        return {'items': dashboard_filter_options(db, query.strip(), month, scope, levels)}
    except DBAPIError:
        raise HTTPException(503, '搜索暂时不可用，请稍后重试。') from None


@app.get("/api/v1/metrics/coverage")
def metrics_coverage(db: Session = Depends(db_session)):
    return metrics.coverage(db)


@app.get("/api/v1/metrics/increments/tree")
def metrics_increments_tree(year: str = Query(default="", pattern=r"^$|^\d{4}$"),
                            month: str = Query(default="", pattern=r"^$|^\d{4}-\d{2}$"),
                            day: str = Query(default="", pattern=r"^$|^\d{4}-\d{2}-\d{2}$"),
                            scope: str = Query(default="", pattern=r"^$|^rd_system$"),
                            levels: int | None = Query(default=None, ge=0, le=ALL_WORKSPACE_LEVELS),
                            group_by: str = Query(default="", pattern=r"^(?:owner|uploader)?$"),
                            owner_department: str = Query(default="", max_length=255),
                            workspace_id: str = Query(default="", max_length=128),
                            include_scores: bool = True, exact_org: bool = False,
                            department: str = "", biz_group: str = "", person: str = "",
                            db: Session = Depends(db_session)):
    """Drillable increment composition: no params -> years (recent first);
    year -> its months; month -> its days. People filters narrow the
    population via the bi_center employee cache."""
    try:
        return metrics.increments_tree(db, year=year, month=month, department=department,
                                        biz_group=biz_group, person=person, scope=scope,
                                        group_by=group_by, owner_department=owner_department,
                                        workspace_id=workspace_id, day=day if month and day.startswith(month + "-") else "",
                                        include_scores=include_scores, exact_org=exact_org, levels=levels)
    except metrics.OrganizationScopeCacheMissingError as exc:
        raise HTTPException(status_code=409, detail={
            "code": "organization_scope_cache_missing",
            "message": "研发体系组织口径缓存未就绪，请联系管理员同步后重试。",
            "missing_months": exc.missing_months,
        }) from exc


@app.get("/api/v1/metrics/workspaces/{workspace_id}/months")
def metrics_workspace_months(workspace_id: str, db: Session = Depends(db_session)):
    return metrics.workspace_months(db, workspace_id)


@app.get("/api/v1/metrics/uploaders/months")
def uploader_months_api(db: Session = Depends(db_session)):
    return metrics.uploader_months(db)


@app.get("/api/v1/metrics/uploaders")
def uploaders_api(month: str = Query(default="", pattern=r"^$|^\d{4}-\d{2}$"),
                  exclude_unmatched: bool = True, limit: int = Query(default=50, ge=1, le=200),
                  department: str = "", db: Session = Depends(db_session)):
    return metrics.uploaders(db, month, exclude_unmatched=exclude_unmatched, limit=limit, department=department)


@app.get("/api/v1/metrics/uploaders/{user_id}")
def uploader_detail_api(user_id: str, db: Session = Depends(db_session)):
    return metrics.uploader_detail(db, user_id)


@app.get("/api/v1/metrics/uploaders/{user_id}/breakdown")
def uploader_breakdown_api(user_id: str, year: str = Query(default="", pattern=r"^$|^\d{4}$"),
                           month: str = Query(default="", pattern=r"^$|^\d{4}-\d{2}$"),
                           db: Session = Depends(db_session)):
    return metrics.uploader_breakdown(db, user_id, year=year, month=month)


@app.get("/api/v1/metrics/org")
def org_rollup_api(year: str = Query(default="", pattern=r"^$|^\d{4}$"),
                   month: str = Query(default="", pattern=r"^$|^\d{4}-\d{2}$"),
                   db: Session = Depends(db_session)):
    return metrics.org_rollup(db, year=year, month=month)


@app.get("/api/v1/metrics/departments")
def departments_api(month: str = Query(default="", pattern=r"^$|^\d{4}-\d{2}$"), db: Session = Depends(db_session)):
    return metrics.department_rollup(db, month)


ROOT_FOLDER = "(根目录)"


@app.get("/api/v1/baseline/workspaces/{workspace_id}/folders")
def baseline_folders(workspace_id: str, parent: str = "", snapshot_id: str = "",
                     limit: int = Query(default=200, ge=1, le=1000), db: Session = Depends(db_session)):
    """One level of the directory tree, not the whole thing flattened.

    The previous version grouped every file by parent_node_id and returned the
    top-N buckets by size, so a library's root folders and their deeply nested
    children arrived as one undifferentiated list with no way to descend or
    back out — and `total_folders` reported the page size, never the real count.

    `parent` selects the level: "" (or the root sentinel) is the library root.
    Each child folder carries both its own file count and the recursive total,
    so a folder that only holds subfolders still shows what is underneath it.
    """
    snapshot = snapshot_id or metrics.uploader_snapshot_id(db) or metrics.primary_snapshot_id(db)
    nodes = db.execute(
        select(HistoricalFileNode.node_id, HistoricalFileNode.parent_node_id,
               HistoricalFileNode.node_type, HistoricalFileNode.name,
               HistoricalFileNode.source_created_at)
        .where(HistoricalFileNode.workspace_id == workspace_id,
               HistoricalFileNode.snapshot_id == snapshot)).all()

    folders: dict[str, dict] = {}
    direct_files: dict[str, int] = {}
    span: dict[str, list[str]] = {}
    for node_id, parent_id, node_type, name, created in nodes:
        key = parent_id or ""
        if node_type == "folder":
            folders[node_id] = {"name": name or "", "parent": key}
        else:
            direct_files[key] = direct_files.get(key, 0) + 1
            if created:
                bucket = span.setdefault(key, [created, created])
                bucket[0] = min(bucket[0], created)
                bucket[1] = max(bucket[1], created)
    # Older snapshots stored files only, so a file's parent_node_id points at a
    # folder that has no row of its own; the same happens to a folder whose own
    # parent was not captured. Both are hung off the root rather than dropped,
    # which keeps a folder-less snapshot browsing exactly as the flat list did.
    for key in list(direct_files):
        if key and key not in folders:
            folders[key] = {"name": "", "parent": ""}
    for entry in folders.values():
        if entry["parent"] and entry["parent"] not in folders:
            entry["parent"] = ""
    children: dict[str, list[str]] = {}
    for node_id, entry in folders.items():
        children.setdefault(entry["parent"], []).append(node_id)

    # One memoised post-order pass, iterative: a per-child recursive walk is
    # quadratic once a level is wide (the primary baseline stores no folder
    # rows, so a large library synthesises ~9k root entries), and a deep tree
    # would blow the recursion limit. `visiting` breaks a cyclic parent chain.
    totals: dict[str, int] = {}
    for start in folders:
        if start in totals:
            continue
        stack, visiting = [(start, False)], set()
        while stack:
            node, expanded = stack.pop()
            if expanded:
                visiting.discard(node)
                totals[node] = direct_files.get(node, 0) + sum(totals.get(c, 0) for c in children.get(node, ()))
                continue
            if node in totals or node in visiting:
                continue
            visiting.add(node)
            stack.append((node, True))
            stack.extend((child, False) for child in children.get(node, ()))

    current = "" if parent in ("", ROOT_FOLDER) else parent
    breadcrumb = []
    walker, guard = current, set()
    while walker and walker in folders and walker not in guard:
        guard.add(walker)
        breadcrumb.append({"node_id": walker, "name": folders[walker]["name"] or walker})
        walker = folders[walker]["parent"]
    breadcrumb.reverse()

    items = []
    for child in children.get(current, ()):
        window = span.get(child, ["", ""])
        items.append({"node_id": child, "name": folders[child]["name"] or "（未记录名称）",
                      "direct_files": direct_files.get(child, 0), "total_files": totals.get(child, 0),
                      "subfolders": len(children.get(child, ())),
                      "earliest": (window[0] or "")[:10], "latest": (window[1] or "")[:10]})
    items.sort(key=lambda x: (-x["total_files"], x["name"]))
    # A level is normally small, but the folder-less fallback puts every parent
    # id at the root. Cap it and say so rather than shipping thousands of rows.
    children_at_level = len(items)
    items = items[:limit]

    named = any(entry["name"] for entry in folders.values())
    return {"workspace_id": workspace_id, "snapshot_id": snapshot,
            "parent": current or ROOT_FOLDER,
            "parent_of_current": folders.get(current, {}).get("parent", "") if current else "",
            "breadcrumb": breadcrumb,
            "total_folders": len(folders),
            "children_at_level": children_at_level,
            "omitted": max(0, children_at_level - len(items)),
            "direct_files": direct_files.get(current, 0),
            "note": "" if named else "该快照未记录目录名称，目录以节点 ID 标识。",
            "items": items}


@app.get("/api/v1/baseline/files")
def baseline_files(workspace_id: str = "", folder: str = "", query: str = "", snapshot_id: str = "",
                   offset: int = Query(default=0, ge=0),
                   limit: int = Query(default=50, ge=1, le=200), db: Session = Depends(db_session)):
    stmt = select(HistoricalFileNode).where(
        HistoricalFileNode.snapshot_id == (snapshot_id or metrics.uploader_snapshot_id(db) or metrics.primary_snapshot_id(db)),
        HistoricalFileNode.node_type != "folder")
    if workspace_id:
        stmt = stmt.where(HistoricalFileNode.workspace_id == workspace_id)
    if folder:
        stmt = stmt.where(HistoricalFileNode.parent_node_id == ("" if folder == "(根目录)" else folder))
    if query:
        stmt = stmt.where(HistoricalFileNode.name.contains(query))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.order_by(HistoricalFileNode.source_created_at.desc()).offset(offset).limit(limit)).all()
    return {"total": total, "offset": offset, "limit": limit,
            "items": [{"node_id": r.node_id, "workspace_id": r.workspace_id, "parent_node_id": r.parent_node_id,
                       "name": r.name, "extension": r.extension, "url": r.url, "size": r.size,
                       "creator_user_id": r.creator_user_id,
                       "created_at": r.source_created_at, "updated_at": r.source_updated_at} for r in rows]}


@app.get("/api/v1/files")
def files_unified(workspace_id: str = "", folder: str = "", query: str = "",
                  department: str = "", uploader: str = "",
                  month: str = Query(default="", pattern=r"^$|^\d{4}-(0[1-9]|1[0-2])$"),
                  offset: int = Query(default=0, ge=0),
                  limit: int = Query(default=50, ge=1, le=200), db: Session = Depends(db_session)):
    """The single merged document list: primary-baseline snapshot rows plus the
    live increment mirror, deduplicated by node_id (the live row wins — it has
    fresher attribution and review state), soft-deleted nodes hidden. Newest
    first, so page one is "最新入库".

    Paging never materializes the union: each source is read newest-first with
    its own LIMIT (the snapshot side rides ix_hfn_snapshot_created) and the two
    ordered streams are merged in Python — page one costs ~2×(offset+limit)
    indexed rows instead of a 140k-row temp-table sort."""
    snapshot = metrics.uploader_snapshot_id(db) or metrics.primary_snapshot_id(db)
    inventory = read_cache.source_data("file_inventory", {"snapshot": ""}, db)
    if inventory["snapshot"] != snapshot:
        inventory = file_inventory(snapshot=snapshot, db=db)
    # 不可见库（连续缺席/404 自动标记）双臂都不进当前检索——基线臂也要滤
    # （codex 第九轮 P1）；历史数据仍可走基线专用接口查询。
    inactive_ws = select(Workspace.workspace_id).where(Workspace.is_active.is_(False))
    base = select(
        HistoricalFileNode.node_id, HistoricalFileNode.workspace_id, HistoricalFileNode.name,
        HistoricalFileNode.extension, HistoricalFileNode.url,
        HistoricalFileNode.source_created_at.label("created_at"),
        HistoricalFileNode.creator_user_id.label("creator"),
    ).where(HistoricalFileNode.snapshot_id == snapshot, HistoricalFileNode.node_type == "file",
            HistoricalFileNode.workspace_id.not_in(inactive_ws))
    live = select(
        Document.node_id, Document.workspace_id, Document.name,
        Document.extension, Document.url,
        Document.source_created_at.label("created_at"),
        Document.uploader_key.label("creator"),
    ).where(Document.is_folder == false(), Document.is_deleted == false(),
            Document.workspace_id.not_in(inactive_ws))  # 不可见库的增量不进检索
    if workspace_id:
        base = base.where(HistoricalFileNode.workspace_id == workspace_id)
        live = live.where(Document.workspace_id == workspace_id)
    if query:
        base = base.where(HistoricalFileNode.name.contains(query))
        live = live.where(Document.name.contains(query))
    if month:  # 文档业务入库月，不是评审实例创建月
        base = base.where(HistoricalFileNode.source_created_at.startswith(month))
        live = live.where(Document.source_created_at.startswith(month))
    if department:  # 知识库归属部门（workspaces.owner_department_name，宜搭回填）
        dept_ws = select(Workspace.workspace_id).where(Workspace.owner_department_name.contains(department))
        base = base.where(HistoricalFileNode.workspace_id.in_(dept_ws))
        live = live.where(Document.workspace_id.in_(dept_ws))
    if uploader:  # 姓名经 bi_center 员工缓存解析；同时接受原始 userId/uploader_key
        emp_ids = select(EmployeeMap.user_id).where(EmployeeMap.name.contains(uploader))
        base = base.where(or_(HistoricalFileNode.creator_user_id.in_(emp_ids),
                              HistoricalFileNode.creator_user_id == uploader))
        live = live.where(or_(Document.uploader_name.contains(uploader), Document.uploader_key == uploader))
    if folder:  # folder browsing is a snapshot feature; the live mirror stores no parent
        base = base.where(HistoricalFileNode.parent_node_id == ("" if folder == "(根目录)" else folder))
        total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
        rows = db.execute(base.order_by(HistoricalFileNode.source_created_at.desc(), HistoricalFileNode.node_id.desc())
                          .offset(offset).limit(limit)).all()
    else:
        # 反连接而不是 NOT IN：NOT IN 携带一个 28 万行的子查询，MySQL 对这种
        # 形态优化很差，而两次 COUNT(*) 都要过它。改法与 metrics._collect 的
        # live 臂一致（该处已验证走 ix_hfn_snapshot_node）。
        base = base.outerjoin(Document, Document.node_id == HistoricalFileNode.node_id)                    .where(Document.node_id.is_(None))
        if inventory["baseline_ids"] is not None:
            base = base.where(HistoricalFileNode.node_id.in_(inventory["baseline_ids"]))
        need = offset + limit
        # Top N of the merged order can only come from top N of each arm.
        # Limit BEFORE union/filesort, but only materialize the final page.
        # Page through narrow covering indexes first. Selecting names/URLs
        # here forced clustered-row reads for every rejected baseline node.
        narrow_base = base.with_only_columns(HistoricalFileNode.node_id, HistoricalFileNode.workspace_id,
                         HistoricalFileNode.source_created_at.label("created_at"), literal("baseline").label("origin"))
        narrow_live = live.with_only_columns(Document.node_id, Document.workspace_id,
                         Document.source_created_at.label("created_at"), literal("live").label("origin"))
        if not workspace_id and not query and not uploader:
            narrow_base = narrow_base.with_hint(HistoricalFileNode,
                "FORCE INDEX (ix_hfn_snapshot_node)" if inventory["baseline_ids"] is not None else "FORCE INDEX (ix_hfn_file_page_cover)", "mysql")
            narrow_live = narrow_live.with_hint(Document, "FORCE INDEX (ix_documents_current_cover)", "mysql")
        base_page = narrow_base.order_by(HistoricalFileNode.source_created_at.desc(),
                                  HistoricalFileNode.node_id.desc()).limit(need).subquery()
        live_page = narrow_live.order_by(Document.source_created_at.desc(),
                                  Document.node_id.desc()).limit(need).subquery()
        merged = union_all(select(base_page), select(live_page)).subquery()
        page = db.execute(select(merged).order_by(merged.c.created_at.desc(), merged.c.node_id.desc())
                          .offset(offset).limit(limit)).all()
        page_ids = [r.node_id for r in page]
        page_docs = {doc.node_id: doc for doc in db.scalars(select(Document).where(Document.node_id.in_(page_ids)))} if page_ids else {}
        historical = {(node.node_id, node.workspace_id): node for node in db.scalars(select(HistoricalFileNode).where(
                       HistoricalFileNode.snapshot_id == snapshot, HistoricalFileNode.node_id.in_([
                           r.node_id for r in page if r.origin == "baseline"])))} if page else {}
        rows = []
        for row in page:
            node = page_docs.get(row.node_id) if row.origin == "live" else historical.get((row.node_id, row.workspace_id))
            if node:
                rows.append(SimpleNamespace(node_id=row.node_id, workspace_id=row.workspace_id, created_at=row.created_at,
                            name=node.name, extension=node.extension, url=node.url,
                            creator=node.uploader_key if row.origin == "live" else node.creator_user_id))
        if not query and not uploader:
            base = base.with_hint(HistoricalFileNode,
                                 "FORCE INDEX (ix_hfn_file_page_cover)" if month else "FORCE INDEX (ix_hfn_file_count_cover)", "mysql")
            live = live.with_hint(Document, "FORCE INDEX (ix_documents_current_cover)", "mysql")
        if not any((workspace_id, query, month, department, uploader)):
            total = inventory["baseline_total"] + inventory["live_total"]
        else:
            total = (db.scalar(select(func.count()).select_from(base.subquery())) or 0) + \
                    (db.scalar(select(func.count()).select_from(live.subquery())) or 0)
    ids = [r.node_id for r in rows]
    docs = page_docs if not folder else ({d.node_id: d for d in db.scalars(select(Document).where(Document.node_id.in_(ids)))} if ids else {})
    latest_review, _ = _latest_reviews(db, ids)
    creators = {r.creator for r in rows if r.creator and r.node_id not in docs}
    emp = {e.user_id: e for e in db.scalars(select(EmployeeMap).where(EmployeeMap.user_id.in_(creators)))} if creators else {}
    items = []
    for r in rows:
        doc, rv, person = docs.get(r.node_id), latest_review.get(r.node_id), emp.get(r.creator)
        items.append({
            "node_id": r.node_id, "workspace_id": r.workspace_id, "name": r.name,
            "extension": r.extension, "url": (doc.url if doc and doc.url else r.url),
            "created_at": r.created_at, "source": "live" if doc else "baseline",
            "uploader_name": (doc.uploader_name if doc and doc.uploader_name else (person.name if person else "")),
            "department_name": (doc.department_name if doc and doc.department_name else (person.department_name if person else "")),
            "ai_score": round(rv.formal_score, 1) if rv and rv.formal_score is not None else None,
            "verdict": rv.verdict if rv else "",
            "has_detail": doc is not None,
        })
    return {"total": total, "offset": offset, "limit": limit, "snapshot_id": snapshot, "items": items}


@app.get("/api/v1/search/nodes")
def search_nodes(query: str = Query(default="", max_length=140),
                 match: str = Query(default="name", pattern=r"^(name|path|both)$"),
                 sort: str = Query(default="newest", pattern=r"^(newest|updated|relevance)$"),
                 extension: str = Query(default="", pattern=r"^[a-zA-Z0-9]{0,16}$"),
                 kind: str = Query(default="all", pattern=r"^(all|file|folder)$"),
                 workspace_id: str = Query(default="", max_length=128), folder: str = Query(default="", max_length=128),
                 year: str = Query(default="", pattern=r"^$|^\d{4}$"),
                 month: str = Query(default="", pattern=r"^$|^\d{4}-\d{2}$"),
                 day: str = Query(default="", pattern=r"^$|^\d{4}-\d{2}-\d{2}$"),
                 date_from: str = Query(default="", pattern=r"^$|^\d{4}-\d{2}-\d{2}$"),
                 date_to: str = Query(default="", pattern=r"^$|^\d{4}-\d{2}-\d{2}$"),
                 scope: str = Query(default="", pattern=r"^$|^rd_system$"),
                 levels: int | None = Query(default=None, ge=0, le=ALL_WORKSPACE_LEVELS),
                 owner: str = Query(default="", max_length=255), uploader_department: str = Query(default="", max_length=255),
                 biz_group: str = Query(default="", max_length=255), employee: str = Query(default="", max_length=128),
                 uploader: str = Query(default="", max_length=128), cursor: str = Query(default="", max_length=2048),
                 previous: bool = False, limit: int = Query(default=30, ge=1, le=60), db: Session = Depends(db_session)):
    from .document_search import search

    return search(db, query=query.strip(), kind=kind, workspace_id=workspace_id, folder=folder,
                  year=year, month=month, day=day, date_from=date_from, date_to=date_to, scope=scope,
                  owner=owner, uploader_department=uploader_department, biz_group=biz_group, employee=employee,
                  uploader=uploader.strip(), cursor=cursor, previous=previous, limit=limit, levels=levels,
                  match=match, sort=sort, extension=extension)


@app.get("/api/v1/search/uploaders")
def search_uploaders(query: str = Query(min_length=1, max_length=64),
                     month: str = Query(default="", pattern=r"^$|^\d{4}-(0[1-9]|1[0-2])$"), db: Session = Depends(db_session)):
    from .document_search import uploader_choices

    return {"items": uploader_choices(db, query.strip(), month) if query.strip() else []}


def file_inventory(db: Session, snapshot: str = ""):
    """Small local source cache: baseline-only IDs and live count, not bodies.

    Bound IDs to 10k; a larger gap falls back to regular SQL pagination rather
    than filling RAM/JSON with hundreds of thousands of identifiers.
    """
    requested_snapshot = snapshot
    snapshot = snapshot or metrics.uploader_snapshot_id(db) or metrics.primary_snapshot_id(db)
    from . import page_metrics
    stamp = None
    if page_metrics.enabled():
        from .inventory_cache import previous
        cached, stamp = previous(db, snapshot, {'snapshot': requested_snapshot})
        if cached is not None:
            return cached
    inactive = select(Workspace.workspace_id).where(Workspace.is_active.is_(False))
    stmt = select(HistoricalFileNode.node_id).outerjoin(Document,
            Document.node_id == HistoricalFileNode.node_id).where(
            HistoricalFileNode.snapshot_id == snapshot, HistoricalFileNode.node_type == "file",
            HistoricalFileNode.workspace_id.not_in(inactive), Document.node_id.is_(None))
    ids = list(db.scalars(stmt.limit(10001)))
    total = len(ids) if len(ids) <= 10000 else (db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    live_count = db.scalar(select(func.count()).select_from(Document).where(
        Document.is_folder == false(), Document.is_deleted == false(), Document.workspace_id.not_in(inactive))) or 0
    return {"snapshot": snapshot, "baseline_ids": ids if len(ids) <= 10000 else None,
            "baseline_total": total, "live_total": live_count, "inventory_stamp": stamp}


class NotifyTestRequest(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)
    title: str = "知识库治理推送测试"
    text: str = "### 知识库治理推送测试\n如果你看到这条消息，机器人发送链路已打通。"


@app.post("/api/v1/notifications/test", dependencies=[Depends(require_admin)])
async def notification_test(payload: NotifyTestRequest):
    try:
        result = await DingtalkClient(get_settings()).send_robot_markdown([payload.user_id], payload.title, payload.text)
        return {"status": "sent", "result": result}
    except IntegrationError as exc:
        raise HTTPException(exc.status_code, {"code": exc.code, "message": str(exc)})


@app.get("/api/v1/reviews")
def reviews_list(verdict: str = Query(default="", pattern="^$|^(pass|return|manual_review)$"),
                 query: str = "", department: str = "", uploader: str = "", workspace_id: str = "", genre: str = "",
                 source: Literal["", "sample", "other"] = "",
                 sort: Literal["recent", "low", "high", "oldest"] = "recent",
                 month: str = Query(default="", pattern=r"^$|^\d{4}-(0[1-9]|1[0-2])$"),
                 offset: int = Query(default=0, ge=0),
                 limit: int = Query(default=50, ge=1, le=200), db: Session = Depends(db_session)):
    from .rd_review_rubric import SAMPLE_TRIGGER
    r, d, w = ReviewInstance, Document, Workspace
    sample = and_(r.trigger == SAMPLE_TRIGGER, r.review_scope == "full_content")
    stmt = (select(r, d, w.name, w.owner_department_name).select_from(r)
            .join(d, d.node_id == r.node_id).join(w, w.workspace_id == d.workspace_id))
    if verdict:
        stmt = stmt.where(r.verdict == verdict)
    if source:
        stmt = stmt.where(sample if source == "sample" else ~sample)
    if workspace_id:
        stmt = stmt.where(d.workspace_id == workspace_id)
    if genre:
        stmt = stmt.where(r.genre == genre)
    for word in query.strip().split()[:5]:
        stmt = stmt.where(or_(*(field.contains(word, autoescape=True) for field in
                                (d.name, w.name, w.owner_department_name, d.uploader_name, r.genre, r.rule_version))))
    if month:
        stmt = stmt.where(func.coalesce(r.sample_month, func.substr(d.source_created_at, 1, 7)) == month)
    if department:
        stmt = stmt.where(w.owner_department_name.contains(department, autoescape=True))
    if uploader:
        stmt = stmt.where(or_(d.uploader_name.contains(uploader, autoescape=True), d.uploader_key == uploader))
    score = case((sample, r.formal_score))
    total, scored, avg, held = db.execute(stmt.with_only_columns(
        func.count(), func.count(score), func.avg(score), func.count(case((r.verdict == "manual_review", 1)))
    )).one()
    order = {"low": [r.formal_score.is_(None), r.formal_score.asc()],
             "high": [r.formal_score.is_(None), r.formal_score.desc()],
             "oldest": [r.created_at.asc()], "recent": []}[sort]
    from sqlalchemy.orm import load_only
    stmt = stmt.options(
        load_only(r.review_instance_id, r.trigger, r.review_scope, r.ai_score, r.verdict, r.rule_version,
                  r.rule_config_ref, r.genre, r.tier, r.created_at),
        load_only(d.node_id, d.name, d.workspace_id, d.uploader_name, d.department_name, d.source_created_at))
    rows = db.execute(stmt.order_by(*order, r.created_at.desc(), r.review_instance_id.desc())
                      .offset(offset).limit(limit)).all()
    return {"total": total, "offset": offset, "limit": limit, "summary": {
            "scored": scored, "average": round(float(avg), 2) if avg is not None else None, "held": held},
            "items": [{"review_instance_id": rev.review_instance_id, "node_id": doc.node_id, "document_name": doc.name,
                       "workspace_id": doc.workspace_id, "workspace_name": name, "owner_department": owner,
                       "uploader_name": doc.uploader_name, "department_name": doc.department_name,
                       "ai_score": round(rev.formal_score, 1) if rev.formal_score is not None else None,
                       "document_created_at": doc.source_created_at,
                       "upload_month": rev.sample_month or (doc.source_created_at or "")[:7],
                       "verdict": rev.verdict, "genre": rev.genre, "tier": rev.tier, "review_scope": rev.review_scope,
                       "trigger": rev.trigger, "sample": rev.trigger == SAMPLE_TRIGGER and rev.review_scope == "full_content",
                       "rule_version": rev.rule_version, "rule_config_ref": rev.rule_config_ref,
                       "created_at": rev.created_at.isoformat() if rev.created_at else None}
                      for rev, doc, name, owner in rows]}


@app.get("/api/v1/audit/status", dependencies=[Depends(require_admin)])
def audit_status_api(db: Session = Depends(db_session)):
    from .audit_bridge import bridge_status
    from .audit_pull import audit_status
    settings = get_settings()
    return {"enabled": settings.audit_pull_enabled, "interval_seconds": settings.audit_pull_interval_seconds,
            **audit_status(db),
            "bridge": {"enabled": settings.bridge_enabled, "scope": settings.bridge_scope,
                       "debounce_seconds": settings.bridge_debounce_seconds, **bridge_status(db)}}


@app.get("/api/v1/stream-events", dependencies=[Depends(require_admin)])
def stream_events(limit: int = Query(default=20, ge=1, le=100), event_type: str = "", db: Session = Depends(db_session)):
    from .db import StreamEvent
    stmt = select(StreamEvent).order_by(StreamEvent.received_at.desc()).limit(limit)
    if event_type:
        stmt = stmt.where(StreamEvent.event_type == event_type)
    return {"stream_enabled": get_settings().stream_enabled,
            "items": [{"id": e.id, "event_type": e.event_type, "biz_id": e.biz_id,
                       "received_at": e.received_at.isoformat() if e.received_at else None,
                       "payload": e.payload[:2000]} for e in db.scalars(stmt).all()]}


@app.get("/api/v1/notifications", dependencies=[Depends(require_admin)])
def notifications(status: str = "", limit: int = Query(default=20, ge=1, le=100), db: Session = Depends(db_session)):
    stmt = select(Notification).order_by(Notification.created_at.desc()).limit(limit)
    if status:
        stmt = stmt.where(Notification.status == status)
    settings = get_settings()
    return {"notify_enabled": settings.notify_enabled,
            "robot_code": settings.robot_code or settings.dingtalk_app_key or "(未配置)",
            "items": [{"id": n.id, "node_id": n.node_id, "status": n.status, "error_code": n.error_code,
                       "title": n.title, "target_user_id": n.target_user_id,
                       "created_at": n.created_at.isoformat() if n.created_at else None,
                       "sent_at": n.sent_at.isoformat() if n.sent_at else None} for n in db.scalars(stmt).all()]}


@app.get("/api/v1/filters/workspaces")
def workspace_options(db: Session = Depends(db_session)):
    """知识库下拉选项。文档列表页此前为了这份 id→名称映射调用 /metrics/coverage，
    那个接口会为每个知识库构造完整明细（状态、部门、基线与实时计数）。"""
    rows = db.execute(select(Workspace.workspace_id, Workspace.name)
                      .where(Workspace.is_active.is_(True)).order_by(Workspace.name)).all()
    return {"items": [{"workspace_id": r[0], "name": r[1]} for r in rows]}


@app.get("/api/v1/filters/departments")
def department_options(db: Session = Depends(db_session)):
    """知识库归属部门选项（workspaces.owner_department_name，来源：宜搭知识库登记）。"""
    rows = db.execute(select(Workspace.owner_department_name, func.count())
                      .where(Workspace.owner_department_name != "")
                      .group_by(Workspace.owner_department_name)
                      .order_by(func.count().desc())).all()
    return {"items": [{"name": r[0], "count": r[1]} for r in rows]}


@app.get("/api/v1/workspaces")
def workspaces(query: str = "", level: str = "", department: str = "", creator: str = "", admin: str = "",
               missing: Literal["", "department", "admin", "empty"] = "",
               sort: Literal["name", "files", "size", "recent"] = "name",
               offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=200),
               db: Session = Depends(db_session)):
    """Registry listing with level classification (C/D/P/I by name prefix),
    search, filters and pagination. Counts and role rows are prefetched in
    bulk so the page costs a handful of queries, not one per workspace.
    不可见库（is_active=False，连续缺席/404 自动标记）不进列表。"""
    rows = db.scalars(select(Workspace).where(Workspace.is_active.is_(True))
                      .order_by(Workspace.name)).all()
    doc_counts = metrics._live_workspace_counts(db)
    from .bi_models import BIInventoryCapacity, BIInventoryCapacityState, BIProjectionState
    cap, projection = db.get(BIInventoryCapacityState, 1), db.get(BIProjectionState, 1)
    sizes = {x.workspace_id: x for x in db.scalars(select(BIInventoryCapacity))} if (
        cap and cap.complete and projection and projection.seed_complete and cap.baseline_id == projection.baseline_id) else {}
    roles: dict[str, dict[str, list[str]]] = {}
    for role_row in db.scalars(select(WorkspaceRole)).all():
        bucket = roles.setdefault(role_row.workspace_id, {"administrator": [], "reviewer": []})
        bucket.setdefault(role_row.role, []).append(role_row.display_name or role_row.employee_key)
    # Only the creators these workspaces actually name — this used to read the
    # whole bi_center employee cache on every page of the registry.
    creator_keys = {ws.creator_key for ws in rows if ws.creator_key}
    creator_names = {row.user_id: row.name for row in db.scalars(
        select(EmployeeMap).where(EmployeeMap.user_id.in_(creator_keys)))} if creator_keys else {}

    items = []
    for ws in rows:
        level_code = workspace_level(ws.name)
        admins = roles.get(ws.workspace_id, {}).get("administrator", [])
        creator_name = creator_names.get(ws.creator_key, "") or ws.creator_key
        size = sizes.get(ws.workspace_id)
        entry = {"workspace_id": ws.workspace_id, "name": ws.name, "url": ws.url,
                 "known_files": size.known_count if size else 0,
                 "size_bytes": str(size.size_bytes) if size and size.known_count else None,
                 "unassigned": ws.owner_department_name.strip() in ("", "未映射", "未登记归属"),
                 "level": level_code, "level_label": WORKSPACE_LEVEL_LABELS.get(level_code, "其他"),
                 "department_name": ws.owner_department_name, "biz_group_name": ws.owner_biz_group_name,
                 "creator": creator_name, "administrators": admins,
                 "reviewers": roles.get(ws.workspace_id, {}).get("reviewer", []),
                 "document_count": doc_counts.get(ws.workspace_id, 0),
                 "source_created_at": ws.source_created_at,
                 "synced_at": ws.synced_at.isoformat() if ws.synced_at else None}
        items.append(entry)

    def keep(entry: dict) -> bool:
        fields = [entry[k] for k in ("name", "department_name", "biz_group_name", "creator")]
        words = " ".join(filter(None, [*fields, *entry["administrators"], *entry["reviewers"]])).casefold()
        if any(term not in words for term in query.casefold().split()[:5]):
            return False
        if missing == "department" and not entry["unassigned"]:
            return False
        if missing == "admin" and entry["administrators"]:
            return False
        if missing == "empty" and entry["document_count"]:
            return False
        if level and entry["level"] != level.upper():
            return False
        if department and department not in (entry["department_name"] or ""):
            return False
        if creator and creator not in (entry["creator"] or ""):
            return False
        if admin and not any(admin in (name or "") for name in entry["administrators"]):
            return False
        return True

    filtered = [entry for entry in items if keep(entry)]
    if sort != "name":
        filtered.sort(key={"files": lambda e: e["document_count"], "size": lambda e: int(e["size_bytes"] or -1),
                           "recent": lambda e: e["synced_at"] or ""}[sort], reverse=True)
    context = metrics.snapshot_context(db)  # 一次请求只解析一次基线快照
    level_facets: dict[str, int] = {}
    for entry in filtered:
        level_facets[entry["level"]] = level_facets.get(entry["level"], 0) + 1
    # The registry page's four headline cards used to cost a second request to
    # /metrics/coverage, whose full per-workspace payload it then threw away.
    return {"total": len(filtered), "total_all": len(items), "offset": offset, "limit": limit,
            "filtered": {"files": sum(e["document_count"] for e in filtered),
                         "unassigned": sum(e["unassigned"] for e in filtered),
                         "no_admin": sum(not e["administrators"] for e in filtered)},
            "levels": [{"level": key, "label": WORKSPACE_LEVEL_LABELS.get(key, "其他"), "count": value}
                       for key, value in sorted(level_facets.items())],
            "summary": metrics.coverage_summary(db, context, doc_counts),
            "org_context": context["definition"].get("org_context", {}),
            "items": filtered[offset:offset + limit]}


@app.get("/api/v1/workspaces/{workspace_id}")
def workspace_detail(workspace_id: str, request: Request, db: Session = Depends(db_session)):
    ws = db.get(Workspace, workspace_id)
    if not ws: raise HTTPException(404, "知识库不存在")
    result = workspace_dict(ws, db)
    try:
        require_admin(request)
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        result["can_manage"] = False
    else:
        result["can_manage"] = True
        roles = list(db.scalars(select(WorkspaceRole).where(WorkspaceRole.workspace_id == workspace_id)))
        result["administrator_keys"] = [r.employee_key for r in roles if r.role == "administrator"]
        result["reviewer_keys"] = [r.employee_key for r in roles if r.role == "reviewer"]
    from . import page_metrics
    from .bi_models import BIUploadDay
    if page_metrics.enabled():
        monthly = select(BIUploadDay.month, func.sum(BIUploadDay.file_count)).where(
            BIUploadDay.workspace_id == workspace_id).group_by(BIUploadDay.month)
    else:
        month = func.substr(Document.source_created_at, 1, 7)
        monthly = select(month, func.count()).where(Document.workspace_id == workspace_id,
                  Document.is_folder == false(), Document.is_deleted == false()).group_by(month)
    result["monthly_document_counts"] = [{"month": m or "未知", "count": int(n)} for m, n in sorted(
        db.execute(monthly), key=lambda row: row[0] or "")]
    return result


@app.patch("/api/v1/workspaces/{workspace_id}/governance")
def patch_governance(workspace_id: str, body: GovernancePatch, request: Request,
                     db: Session = Depends(db_session)):
    require_admin(request)
    ws = db.get(Workspace, workspace_id)
    if not ws: raise HTTPException(404, "知识库不存在")
    ws.owner_department_id, ws.owner_department_name, ws.owner_biz_group_name = body.owner_department_id, body.owner_department_name or "未映射", body.owner_biz_group_name or "未映射"
    wanted = {(role, key.strip()) for role, values in (("administrator", body.administrators),
              ("reviewer", body.reviewers)) for key in values if key.strip()}
    if any(len(key) > 128 for _, key in wanted):
        raise HTTPException(422, "员工标识过长。")
    for role in db.scalars(select(WorkspaceRole).where(WorkspaceRole.workspace_id == workspace_id,
                           WorkspaceRole.role.in_(("administrator", "reviewer")))):
        item = (role.role, role.employee_key)
        if item in wanted:
            wanted.remove(item)
        else:
            db.delete(role)
    db.add_all(WorkspaceRole(workspace_id=workspace_id, employee_key=k, display_name=k, role=r)
               for r, k in sorted(wanted))
    db.commit()
    return workspace_dict(ws, db)


@app.get("/api/v1/documents")
def documents(workspace_id: str = "", query: str = "", db: Session = Depends(db_session)):
    stmt = select(Document).where(Document.is_folder.is_(False), Document.is_deleted.is_(False))
    if workspace_id: stmt = stmt.where(Document.workspace_id == workspace_id)
    if query: stmt = stmt.where(Document.name.contains(query))
    docs = db.scalars(stmt.order_by(Document.discovered_at.desc()).limit(200)).all()
    latest, counts = _latest_reviews(db, [doc.node_id for doc in docs])
    items = [document_dict(doc, latest.get(doc.node_id), max(0, counts.get(doc.node_id, 0) - 1)) for doc in docs]
    return {"items": items}


@app.get("/api/v1/documents/{node_id}")
def document_detail(node_id: str, db: Session = Depends(db_session)):
    doc = db.get(Document, node_id)
    if not doc: raise HTTPException(404, "文档不存在")
    reviews = db.scalars(select(ReviewInstance).where(ReviewInstance.node_id == node_id).order_by(ReviewInstance.created_at.desc())).all()
    data = document_dict(doc, reviews[0] if reviews else None, max(0, len(reviews) - 1))
    data["reviews"] = [review_dict(item, max(0, len(reviews) - 1 - i)) for i, item in enumerate(reviews)]
    return data


@app.post("/api/v1/documents/{node_id}/reviews", status_code=202)
def enqueue_review(node_id: str, body: ReviewRequest, request: Request, db: Session = Depends(db_session)):
    require_admin(request)
    settings = get_settings()
    if not settings.review_enabled and not settings.demo_mode:
        raise HTTPException(423, "评审服务已暂停，不能创建新任务。")
    if not db.get(Document, node_id): raise HTTPException(404, "文档不存在")
    # Lock the document row so simultaneous clicks cannot queue the same node.
    db.execute(select(Document.node_id).where(Document.node_id == node_id).with_for_update()).first()
    job = db.scalar(select(ReviewJob).where(ReviewJob.node_id == node_id,
                    ReviewJob.status.in_(("pending", "running"))).limit(1))
    if job:
        return {"job_id": job.job_id, "status": job.status, "document_body_persistence": "disabled"}
    if (db.scalar(select(func.count()).select_from(ReviewJob).where(ReviewJob.status.in_(("pending", "running")))) or 0) >= settings.review_queue_limit:
        raise HTTPException(429, "评审队列已满，请稍后重试。")
    user = getattr(request.state, "user", None) or {}
    job = ReviewJob(job_id=str(uuid.uuid4()), node_id=node_id, trigger=body.trigger, requested_by=user.get("union_id") or actor())
    db.add(job); db.commit()
    return {"job_id": job.job_id, "status": job.status, "document_body_persistence": "disabled"}


def _latest_reviews(db: Session, ids: list[str]):
    if not ids:
        return {}, {}
    ranked = select(ReviewInstance.review_instance_id,
                    func.row_number().over(partition_by=ReviewInstance.node_id,
                        order_by=(ReviewInstance.created_at.desc(), ReviewInstance.review_instance_id.desc())).label("rank"),
                    func.count().over(partition_by=ReviewInstance.node_id).label("count")).where(
                        ReviewInstance.node_id.in_(ids)).subquery()
    rows = db.execute(select(ReviewInstance, ranked.c.count).join(ranked,
            ranked.c.review_instance_id == ReviewInstance.review_instance_id).where(ranked.c.rank == 1)).all()
    return {rv.node_id: rv for rv, _ in rows}, {rv.node_id: count for rv, count in rows}


@app.get("/api/v1/review-jobs/{job_id}")
def review_job(job_id: str, db: Session = Depends(db_session)):
    job = db.get(ReviewJob, job_id)
    if not job: raise HTTPException(404, "任务不存在")
    return {"job_id": job.job_id, "status": job.status, "review_instance_id": job.result_review_instance_id, "error_code": job.error_code, "created_at": job.created_at.isoformat(), "finished_at": job.finished_at.isoformat() if job.finished_at else None}


def _mask_key(key: str) -> str:
    if not key:
        return ""
    return ("*" * 6 + key[-4:]) if len(key) > 8 else "*" * 8


def _model_dict(x: ModelConfig) -> dict:
    return {"id": x.id, "name": x.name, "provider": x.provider, "base_url": x.base_url,
            "model_name": x.model_name, "api_key_masked": _mask_key(x.api_key), "has_key": bool(x.api_key),
            "api_key_env_name": x.api_key_env_name, "temperature": x.temperature,
            "thinking_mode": x.thinking_mode, "timeout_seconds": x.timeout_seconds,
            "enabled": x.enabled, "version": x.version, "updated_at": x.updated_at.isoformat()}


def _model_snapshot(x: ModelConfig) -> dict:
    return {"name": x.name, "provider": x.provider, "base_url": x.base_url, "model_name": x.model_name,
            "api_key": x.api_key, "api_key_env_name": x.api_key_env_name, "temperature": x.temperature,
            "thinking_mode": x.thinking_mode, "timeout_seconds": x.timeout_seconds,
            "enabled": x.enabled, "version": x.version}


def _record_history(db: Session, item: ModelConfig, action: str) -> None:
    from .db import ModelConfigHistory
    db.add(ModelConfigHistory(config_id=item.id, action=action, snapshot=_model_snapshot(item), saved_by=actor()))


@app.get("/api/v1/model-configs", dependencies=[Depends(require_admin)])
def model_configs(db: Session = Depends(db_session)):
    from .rd_review_rubric import SAMPLE_VERSION
    settings = get_settings()
    return {"items": [_model_dict(x) for x in db.scalars(select(ModelConfig).order_by(ModelConfig.updated_at.desc())).all()],
            "automation_paused": not settings.rd_managed_enabled and (settings.metadata_only or not settings.review_enabled),
            "rule_version": SAMPLE_VERSION,
            "api_key_policy": "API Key 可页面配置（仅存数据库、接口只回掩码）或环境变量注入；留空表示沿用已存密钥。"}


def _apply_model_body(item: ModelConfig, body: "ModelRequest") -> None:
    data = body.model_dump()
    if not data.get("api_key"):
        data.pop("api_key", None)  # blank means keep the stored key
    for key, value in data.items():
        setattr(item, key, value)


@app.post("/api/v1/model-configs", dependencies=[Depends(require_admin)])
def create_model(body: ModelRequest, db: Session = Depends(db_session)):
    if db.scalar(select(ModelConfig).where(ModelConfig.name == body.name)):
        raise HTTPException(409, "模型配置名称已存在")
    if body.enabled:
        db.query(ModelConfig).update({ModelConfig.enabled: False})
    item = ModelConfig()
    _apply_model_body(item, body)
    db.add(item); db.flush()
    _record_history(db, item, "create")
    db.commit(); db.refresh(item)
    return {"id": item.id, "name": item.name, "version": item.version}


@app.put("/api/v1/model-configs/{config_id}", dependencies=[Depends(require_admin)])
def update_model(config_id: int, body: ModelRequest, db: Session = Depends(db_session)):
    item = db.get(ModelConfig, config_id)
    if not item: raise HTTPException(404, "模型配置不存在")
    _record_history(db, item, "update")  # keep the pre-change state
    if body.enabled:
        db.query(ModelConfig).filter(ModelConfig.id != config_id).update({ModelConfig.enabled: False})
    _apply_model_body(item, body)
    db.commit(); return {"id": item.id, "name": item.name, "version": item.version}


@app.get("/api/v1/model-configs/{config_id}/history", dependencies=[Depends(require_admin)])
def model_history(config_id: int, db: Session = Depends(db_session)):
    from .db import ModelConfigHistory
    rows = db.scalars(select(ModelConfigHistory).where(ModelConfigHistory.config_id == config_id)
                      .order_by(ModelConfigHistory.saved_at.desc()).limit(30)).all()
    return {"items": [{"id": h.id, "action": h.action, "saved_by": h.saved_by,
                       "saved_at": h.saved_at.isoformat() if h.saved_at else None,
                       "model_name": (h.snapshot or {}).get("model_name", ""),
                       "base_url": (h.snapshot or {}).get("base_url", ""),
                       "temperature": (h.snapshot or {}).get("temperature"),
                       "thinking_mode": (h.snapshot or {}).get("thinking_mode", ""),
                       "version": (h.snapshot or {}).get("version", ""),
                       "api_key_masked": _mask_key((h.snapshot or {}).get("api_key", ""))} for h in rows]}


@app.post("/api/v1/model-configs/{config_id}/rollback/{history_id}", dependencies=[Depends(require_admin)])
def model_rollback(config_id: int, history_id: int, db: Session = Depends(db_session)):
    from .db import ModelConfigHistory
    item = db.get(ModelConfig, config_id)
    entry = db.get(ModelConfigHistory, history_id)
    if not item or not entry or entry.config_id != config_id:
        raise HTTPException(404, "配置或历史记录不存在")
    _record_history(db, item, "update")
    snapshot = dict(entry.snapshot or {})
    snapshot.pop("name", None)  # name is identity, not part of a rollback
    if snapshot.get("enabled"):
        db.query(ModelConfig).filter(ModelConfig.id != config_id).update({ModelConfig.enabled: False})
    for key, value in snapshot.items():
        setattr(item, key, value)
    _record_history(db, item, "rollback")
    db.commit()
    return {"id": item.id, "rolled_back_to": history_id}


@app.post("/api/v1/model-configs/{config_id}/connection-check", dependencies=[Depends(require_admin)])
async def model_check(config_id: int):
    config = await run_in_threadpool(_load_model_probe_config, config_id)
    from .diagnostics import probe
    return await probe("model", config, get_settings())


def _load_model_probe_config(config_id=None):
    with SessionLocal() as db:
        item = db.get(ModelConfig, config_id) if config_id is not None else db.scalar(select(ModelConfig).where(ModelConfig.enabled.is_(True)).limit(1))
        if config_id is not None and not item:
            raise HTTPException(404, "模型配置不存在")
        return _model_snapshot(item) if item else {"enabled": False}


# ---------------------------------------------------------------------------
# Scoring rule configuration: global default + per-department overrides.
# Viewing is open to every logged-in user (评分标准透明); editing requires the
# global admin list or, for a department row, its registered 维护人.
# ---------------------------------------------------------------------------

def _rule_identity(request: Request) -> dict:
    """Admin follows require_admin semantics; with auth off everything is open."""
    settings = get_settings()
    if not settings.auth_enabled:
        return {"union_id": "", "name": settings.default_actor, "is_admin": True}
    user = getattr(request.state, "user", None) or {}
    admins = {token.strip() for token in settings.admin_union_ids.split(",") if token.strip()}
    return {"union_id": user.get("union_id", ""), "name": user.get("name", ""),
            "is_admin": user.get("union_id", "") in admins}


def _rule_actor(identity: dict) -> str:
    return identity["name"] or identity["union_id"] or get_settings().default_actor


def _is_rule_editor(row: ScoringRuleConfig, union_id: str) -> bool:
    return bool(union_id) and any((e or {}).get("union_id") == union_id for e in (row.editors or []))


def _require_rule_edit(row: ScoringRuleConfig, identity: dict) -> None:
    if identity["is_admin"]:
        return
    if row.scope == "department" and _is_rule_editor(row, identity["union_id"]):
        return
    raise HTTPException(403, "仅管理员可修改全局规则；部门规则还需是该部门登记的维护人。")


def _rule_history(db: Session, row: ScoringRuleConfig, action: str, saved_by: str) -> None:
    db.add(ScoringRuleConfigHistory(config_id=row.id, action=action, saved_by=saved_by,
                                    snapshot={"scope": row.scope, "department_name": row.department_name,
                                              "config": row.config, "editors": row.editors, "version": row.version}))


def _rule_row_dict(row: ScoringRuleConfig) -> dict:
    return {"config_id": row.id, "scope": row.scope, "department_name": row.department_name,
            "config": effective_config(row.config), "editors": row.editors or [], "version": row.version,
            "updated_by": row.updated_by, "updated_at": row.updated_at.isoformat() if row.updated_at else None}


def _department_row(db: Session, department_name: str) -> ScoringRuleConfig:
    row = db.scalar(select(ScoringRuleConfig).where(ScoringRuleConfig.scope == "department",
                                                    ScoringRuleConfig.department_name == department_name))
    if not row:
        raise HTTPException(404, "该部门尚无独立规则配置。")
    return row


def _sanitize_editors(raw: list[dict]) -> list[dict]:
    editors, seen = [], set()
    for item in raw:
        union_id = str((item or {}).get("union_id", "")).strip()[:128]
        if not union_id or union_id in seen:
            continue
        seen.add(union_id)
        editors.append({"union_id": union_id, "name": str((item or {}).get("name", "")).strip()[:128]})
    return editors


@app.get("/api/v1/scoring-rules")
def scoring_rules(request: Request, db: Session = Depends(db_session)):
    identity = _rule_identity(request)
    rows = db.scalars(select(ScoringRuleConfig).order_by(ScoringRuleConfig.department_name)).all()
    global_row = next((r for r in rows if r.scope == "global"), None)
    departments = [r for r in rows if r.scope == "department"]
    candidates = {name for (name,) in db.execute(
        select(func.distinct(EmployeeMap.department_name)).where(EmployeeMap.matched.is_(True))).all()
        if name and name != "未映射"} | {d.department_name for d in departments}
    editable = [d.department_name for d in departments if _is_rule_editor(d, identity["union_id"])]
    return {
        "rule_version": RULE_VERSION,
        "catalog": catalog_dict(),
        "defaults": effective_config(None),
        "settings_rule_weight": get_settings().score_rule_weight,
        "global": _rule_row_dict(global_row) if global_row else
                  {"config_id": None, "scope": "global", "department_name": "", "config": effective_config(None),
                   "editors": [], "version": 0, "updated_by": "", "updated_at": None},
        "departments": [_rule_row_dict(d) for d in departments],
        "department_candidates": sorted(candidates),
        "permissions": {"is_admin": identity["is_admin"], "union_id": identity["union_id"],
                        "editable_departments": editable},
        "match_note": "评审时按上传人一级部门（bi_center 归属）匹配部门规则；无部门配置回落全局默认，再回落内置 V1.1。规则修改仅影响之后的评审。",
    }


@app.put("/api/v1/scoring-rules/global")
def save_global_rules(body: RuleConfigRequest, request: Request, db: Session = Depends(db_session)):
    identity = _rule_identity(request)
    if not identity["is_admin"]:
        raise HTTPException(403, "仅管理员可修改全局评分规则。")
    actor_name = _rule_actor(identity)
    row = db.scalar(select(ScoringRuleConfig).where(ScoringRuleConfig.scope == "global"))
    if row:
        _rule_history(db, row, "update", actor_name)
        row.version += 1
    else:
        row = ScoringRuleConfig(scope="global", department_name="", version=1)
        db.add(row)
    row.config = effective_config(body.config)
    row.updated_by = actor_name
    db.flush()
    if row.version == 1:
        _rule_history(db, row, "create", actor_name)
    db.commit()
    return _rule_row_dict(row)


@app.post("/api/v1/scoring-rules/departments", status_code=201)
def create_department_rules(body: RuleDepartmentCreateRequest, request: Request, db: Session = Depends(db_session)):
    identity = _rule_identity(request)
    if not identity["is_admin"]:
        raise HTTPException(403, "仅管理员可为部门创建独立规则。")
    name = body.department_name.strip()
    if not name or name == "未映射":
        raise HTTPException(400, "部门名称无效。")
    if db.scalar(select(ScoringRuleConfig).where(ScoringRuleConfig.scope == "department",
                                                 ScoringRuleConfig.department_name == name)):
        raise HTTPException(409, "该部门已有独立规则配置。")
    actor_name = _rule_actor(identity)
    global_row = db.scalar(select(ScoringRuleConfig).where(ScoringRuleConfig.scope == "global"))
    # A department starts as a full copy of today's global effective config, so
    # later global edits never silently shift a department that opted out.
    row = ScoringRuleConfig(scope="department", department_name=name,
                            config=effective_config(global_row.config if global_row else None),
                            editors=[], version=1, updated_by=actor_name)
    db.add(row)
    db.flush()
    _rule_history(db, row, "create", actor_name)
    db.commit()
    return _rule_row_dict(row)


@app.put("/api/v1/scoring-rules/departments/{department_name}")
def save_department_rules(department_name: str, body: RuleConfigRequest, request: Request,
                          db: Session = Depends(db_session)):
    identity = _rule_identity(request)
    row = _department_row(db, department_name)
    _require_rule_edit(row, identity)
    actor_name = _rule_actor(identity)
    _rule_history(db, row, "update", actor_name)
    row.config = effective_config(body.config)
    row.version += 1
    row.updated_by = actor_name
    db.commit()
    return _rule_row_dict(row)


@app.put("/api/v1/scoring-rules/departments/{department_name}/editors")
def save_department_editors(department_name: str, body: RuleEditorsRequest, request: Request,
                            db: Session = Depends(db_session)):
    identity = _rule_identity(request)
    if not identity["is_admin"]:
        raise HTTPException(403, "仅管理员可指定部门规则维护人。")
    row = _department_row(db, department_name)
    actor_name = _rule_actor(identity)
    _rule_history(db, row, "update", actor_name)
    row.editors = _sanitize_editors(body.editors)
    row.version += 1
    row.updated_by = actor_name
    db.commit()
    return _rule_row_dict(row)


@app.delete("/api/v1/scoring-rules/departments/{department_name}")
def delete_department_rules(department_name: str, request: Request, db: Session = Depends(db_session)):
    identity = _rule_identity(request)
    if not identity["is_admin"]:
        raise HTTPException(403, "仅管理员可删除部门规则。")
    row = _department_row(db, department_name)
    _rule_history(db, row, "delete", _rule_actor(identity))
    db.delete(row)
    db.commit()
    return {"deleted": department_name, "fallback": "global"}


@app.get("/api/v1/scoring-rules/{config_id}/history")
def scoring_rule_history(config_id: int, db: Session = Depends(db_session)):
    rows = db.scalars(select(ScoringRuleConfigHistory).where(ScoringRuleConfigHistory.config_id == config_id)
                      .order_by(ScoringRuleConfigHistory.saved_at.desc()).limit(30)).all()
    return {"items": [{"id": h.id, "action": h.action, "saved_by": h.saved_by,
                       "saved_at": h.saved_at.isoformat() if h.saved_at else None,
                       "version": (h.snapshot or {}).get("version"),
                       "scope": (h.snapshot or {}).get("scope", ""),
                       "department_name": (h.snapshot or {}).get("department_name", "")} for h in rows]}


@app.post("/api/v1/scoring-rules/{config_id}/rollback/{history_id}")
def scoring_rule_rollback(config_id: int, history_id: int, request: Request, db: Session = Depends(db_session)):
    identity = _rule_identity(request)
    row = db.get(ScoringRuleConfig, config_id)
    entry = db.get(ScoringRuleConfigHistory, history_id)
    if not row or not entry or entry.config_id != config_id:
        raise HTTPException(404, "配置或历史记录不存在。")
    _require_rule_edit(row, identity)
    actor_name = _rule_actor(identity)
    _rule_history(db, row, "update", actor_name)
    # Restore rule parameters only — editor lists stay admin-managed.
    row.config = effective_config((entry.snapshot or {}).get("config"))
    row.version += 1
    row.updated_by = actor_name
    _rule_history(db, row, "rollback", actor_name)
    db.commit()
    return {"config_id": row.id, "rolled_back_to": history_id, "version": row.version}


@app.get('/api/v1/runtime/status')
def runtime_status(db: Session = Depends(db_session)):
    from .api_usage import CST
    from .db import AuditState, ScanCycle, ScanTask
    settings = get_settings()
    audit = db.get(AuditState, 1)
    push = None
    if settings.bi_push_enabled:
        from .bi_models import BIPushState
        push = db.get(BIPushState, 1)
    month = datetime.now(CST).strftime('%Y-%m')
    cycle = db.get(ScanCycle, month)
    counts = dict(db.execute(select(ScanTask.status, func.count()).where(
        ScanTask.month==month, ScanTask.recovery_id==cycle.recovery_id)
        .group_by(ScanTask.status)).all()) if cycle else {}
    return {'registered_workspaces': db.scalar(select(func.count()).select_from(Workspace)),
            'audit_enabled': settings.audit_pull_enabled and settings.bridge_enabled,
            'audit_through': datetime.fromtimestamp(audit.completed_end_ms / 1000, CST).isoformat()
            if audit and audit.completed_end_ms is not None else None,
            'bi_enabled': settings.bi_push_enabled,
            'bi_updated_at': push.last_success_at.isoformat() if push and push.last_success_at else None,
            'review_enabled': settings.review_enabled and not settings.metadata_only,
            'managed_configured': settings.rd_managed_enabled,
            'notify_enabled': settings.notify_enabled and not settings.metadata_only,
            'scan': {'enabled': settings.full_scan_enabled, 'month': month,
                     'status': cycle.status if cycle else 'not_started', 'total': sum(counts.values()),
                     'succeeded': counts.get('succeeded', 0), 'failed': counts.get('dead_letter', 0),
                     'remaining': sum(counts.values())-counts.get('succeeded', 0)}}


@app.get("/api/v1/operations", dependencies=[Depends(require_admin)])
def operations_status(db: Session = Depends(db_session)):
    from .operations import status
    return status(db, get_settings(), runtime_status(db))


@app.get("/api/v1/operations/rules")
def formal_rules():
    from .operations import rules
    return rules(get_settings())


@app.get("/api/v1/diagnostics/connectivity", dependencies=[Depends(require_admin)])
def connectivity(db: Session = Depends(db_session)):
    from .diagnostics import local_status
    return local_status(db, get_settings())


@app.post("/api/v1/diagnostics/connectivity/{target}", dependencies=[Depends(require_admin)])
async def connectivity_probe(target: str):
    if target not in {"dingtalk", "bi_center", "model"}:
        raise HTTPException(404, "连接测试项不存在。")
    from .diagnostics import probe
    config = {}
    if target == "model":
        config = await run_in_threadpool(_load_model_probe_config)
    return await probe(target, config, get_settings())


@app.get("/api/v1/diagnostics/sync-runs", dependencies=[Depends(require_admin)])
def sync_runs(status: str = "", db: Session = Depends(db_session)):
    stmt = select(SyncRun).order_by(SyncRun.created_at.desc()).limit(30)
    if status:
        stmt = stmt.where(SyncRun.status == status)
    return {"items": [{"run_id": x.run_id, "status": x.status, "mode": x.mode,
                       "workspace_id": x.workspace_id, "workspace_name": x.workspace_name,
                       "workspaces_seen": x.workspaces_seen, "documents_seen": x.documents_seen,
                       "documents_new": x.documents_new, "documents_changed": x.documents_changed,
                       "error_code": x.error_code, "error_detail": x.error_detail,
                       "created_at": x.created_at.isoformat(),
                       "finished_at": x.finished_at.isoformat() if x.finished_at else None}
                      for x in db.scalars(stmt).all()]}


@app.get("/api/v1/diagnostics/performance", dependencies=[Depends(require_admin)])
def performance_status():
    return performance.snapshot()


@app.post("/api/v1/sync-runs", status_code=202, dependencies=[Depends(require_admin)])
async def start_sync(mode: str = "incremental", db: Session = Depends(db_session)):
    return await run_watch_now(db)


@app.post("/api/v1/watch/run", dependencies=[Depends(require_admin)])
async def run_watch_now(db: Session = Depends(db_session)):
    """On-demand watch cycle (same code path as the worker tick), for testing
    and for ops after adding a workspace to KG_WATCH_WORKSPACES."""
    settings = get_settings()
    if not settings.full_scan_enabled:
        raise HTTPException(409, "全量校准已暂停。")
    if not settings.watch_workspaces:
        raise HTTPException(400, "未配置 KG_WATCH_WORKSPACES。")
    from .scan_scheduler import run_scan_slice_async
    try:
        return await run_scan_slice_async(db, settings, force=True)
    except IntegrationError as exc:
        raise HTTPException(exc.status_code, {"code": exc.code, "message": str(exc)}) from exc


@app.get("/api/v1/diagnostics/api-usage", dependencies=[Depends(require_admin)])
def api_usage_status(db: Session = Depends(db_session)):
    from .api_usage import usage_status
    from .db import ScanCycle, ScanTask
    settings = get_settings()
    return {**usage_status(db, settings),
            "switches": {"full_scan": settings.full_scan_enabled, "audit_pull": settings.audit_pull_enabled,
                         "bridge": settings.bridge_enabled, "reviews": settings.review_enabled,
                         "event_tree_walks": settings.bridge_walks_enabled},
            "scan_days": settings.scan_days,
            "qps": settings.dingtalk_qps,
            "cycles": [{"month": c.month, "status": c.status} for c in db.scalars(select(ScanCycle)).all()],
            "scan_tasks": [{"month": t.month, "status": t.status, "attempts": t.attempts,
                            "error_code": t.error_code} for t in db.scalars(select(ScanTask)).all()]}


# Read-only DingTalk proxy endpoints for interactive directory browsing; each request supplies the real operator UnionID.
def require_live_browse(request: Request):
    require_admin(request)
    if not get_settings().live_browse_enabled:
        raise HTTPException(423, "实时钉钉目录查询已暂停，请使用本地知识库数据。")


@app.get("/api/v1/dingtalk/knowledge-bases", dependencies=[Depends(require_live_browse)])
async def dingtalk_workspaces(operator_id: str, next_token: str = "", max_results: int = 30):
    try: return await DingtalkClient(get_settings()).list_workspaces(operator_id, next_token, max_results)
    except IntegrationError as exc: raise HTTPException(exc.status_code, {"code": exc.code, "message": str(exc)})


@app.get("/api/v1/dingtalk/knowledge-bases/{workspace_id}", dependencies=[Depends(require_live_browse)])
async def dingtalk_workspace(workspace_id: str, operator_id: str):
    try: return await DingtalkClient(get_settings()).workspace_detail(workspace_id, operator_id)
    except IntegrationError as exc: raise HTTPException(exc.status_code, {"code": exc.code, "message": str(exc)})


@app.get("/api/v1/dingtalk/knowledge-bases/{workspace_id}/nodes", dependencies=[Depends(require_live_browse)])
async def dingtalk_nodes(workspace_id: str, operator_id: str, parent_node_id: str = "", next_token: str = "", max_results: int = 30):
    try: return await DingtalkClient(get_settings()).list_nodes(workspace_id, operator_id, parent_node_id, next_token, max_results)
    except IntegrationError as exc: raise HTTPException(exc.status_code, {"code": exc.code, "message": str(exc)})


REVALIDATE_SUFFIXES = (".html", ".js", ".css")
# Vendor bundles are pinned by the ?v= stamp in index.html and never change
# under a given URL. echarts.min.js alone is 1 MB, and re-sending it on every
# page load was the single largest cost of opening the dashboard.
IMMUTABLE_PARTS = ("vendor",)
ASSET_MAX_AGE = 86400


def _cache_control(path: Path) -> str:
    if any(part in IMMUTABLE_PARTS for part in path.parts):
        return "public, max-age=31536000, immutable"
    if path.suffix in REVALIDATE_SUFFIXES:
        return "no-cache"
    # Everything else (icons) used to ship with no Cache-Control at all, which
    # left the browser guessing a lifetime from Last-Modified.
    return f"public, max-age={ASSET_MAX_AGE}"


def _file_etag(stat_result: os.stat_result) -> str:
    """Same shape as Starlette's own FileResponse etag, computed up front so a
    conditional request can be answered before the body is opened."""
    base = f"{stat_result.st_mtime}-{stat_result.st_size}".encode()
    return f'"{hashlib.md5(base, usedforsecurity=False).hexdigest()}"'


def _static_response(request: Request, path: Path) -> Response:
    """HTML/JS/CSS still revalidate on every load — a stale cached app.js
    against a newer API broke the dashboard once (2026-08-12).

    Starlette's bare FileResponse only implements Range, never a conditional
    request, so "revalidate" meant re-sending the whole body: repeat loads
    measured 1.12 MB with zero cache hits. Answering If-None-Match here keeps
    the freshness guarantee and makes the repeat load a 304.
    """
    stat_result = path.stat()
    etag = _file_etag(stat_result)
    headers = {"Cache-Control": _cache_control(path), "ETag": etag}
    known = {tag.strip().removeprefix("W/") for tag in request.headers.get("if-none-match", "").split(",")}
    if etag in known:
        return Response(status_code=304, headers=headers)
    return FileResponse(path, headers=headers, stat_result=stat_result)


@app.get("/")
def index(request: Request):
    return _static_response(request, ROOT / "static" / "index.html")


# The pilot API is authenticated and never serves or receives document text.
from .rd_review_routes import router as rd_review_router  # noqa: E402
app.include_router(rd_review_router)

from .connector_access import admin as connector_admin  # noqa: E402
from .connector_api import router as connector_api  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.exception_handlers import request_validation_exception_handler  # noqa: E402

app.include_router(connector_admin)
app.include_router(connector_api)


@app.exception_handler(RequestValidationError)
async def safe_validation(request: Request, exc: RequestValidationError):
    if request.url.path.startswith(("/api/open/", "/api/v1/operations/connectors")):
        return JSONResponse({"detail": "invalid_parameters"}, status_code=422)
    return await request_validation_exception_handler(request, exc)

# Install only after route registration; auth/mutation/config routes are never cached.
from . import read_cache  # noqa: E402
read_cache.install(app)
read_cache.register_source(file_inventory, {"snapshot": ""})


@app.get("/{path:path}")
def static_files(request: Request, path: str):
    # API typos must fail as API calls. Returning the SPA shell with HTTP 200
    # makes server-to-server clients treat a misspelled contract route as a
    # successful JSON response until parsing fails much later.
    if path.startswith("api/"):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    if path == "review-pilots.html":
        from fastapi.responses import RedirectResponse
        return RedirectResponse("./#/reviews", status_code=302)
    candidate = ROOT / "static" / path
    if candidate.is_file() and candidate.resolve().is_relative_to((ROOT / "static").resolve()): return _static_response(request, candidate)
    return _static_response(request, ROOT / "static" / "index.html")
