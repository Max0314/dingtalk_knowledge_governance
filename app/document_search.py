"""Read-only, cursor-paged search over the local document and directory mirror."""
from __future__ import annotations

import base64
import binascii
import json
from datetime import date, timedelta

from fastapi import HTTPException
from sqlalchemy import Integer, and_, case, cast, exists, false, func, literal, literal_column, or_, select, true, union_all
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import aliased

from . import metrics
from .bi_models import BIIdentityMonth
from .bi_snapshot import local_day
from .db import Document, EmployeeMap, EmployeeOrgMonth, HistoricalFileNode, HistoricalSnapshot, ReviewInstance, Workspace
from .page_metrics import enabled as use_projected_statistics
from .service import workspace_level, workspace_level_selected, workspace_name_is_ignored
from .config import get_settings


def date_window(year, month, day, date_from, date_to):
    try:
        if day:
            first = last = date.fromisoformat(day)
        elif month:
            first = date.fromisoformat(month + "-01")
            last = first.replace(day=28) + timedelta(days=4)
            last = last.replace(day=1) - timedelta(days=1)
        elif year:
            first, last = date(int(year), 1, 1), date(int(year), 12, 31)
        else:
            first = date.fromisoformat(date_from) if date_from else None
            last = date.fromisoformat(date_to) if date_to else None
        if (first and last and first > last) or any(value.year < 1900 or value.year > 9998 for value in (first, last) if value):
            raise ValueError
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "请选择有效的创建日期范围。") from exc
    return first, last


def _business_day(column, dialect):
    # Offset-bearing ISO times are instants. Naive times and dates already use CST.
    sign = func.substr(column, -6, 1)
    has_offset = and_(sign.in_(("+", "-")), func.substr(column, -3, 1) == ":")
    utc = func.upper(func.substr(column, -1, 1)) == "Z"
    if dialect == "sqlite":
        return case((or_(utc, has_offset), func.date(column, "+8 hours")), else_=func.date(column))
    offset = cast(func.substr(column, -5, 2), Integer) * 60 + cast(func.substr(column, -2, 2), Integer)
    correction = case((utc, 480), (has_offset, 480 - offset * case((sign == "-", -1), else_=1)), else_=0)
    timestamp = func.replace(func.substr(column, 1, 19), "T", " ")
    return func.date(func.timestampadd(literal_column("MINUTE"), correction, timestamp))


def _encode_cursor(row):
    raw = json.dumps([row.created_at, row.node_id, row.workspace_id, row.origin], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(text):
    try:
        value = json.loads(base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True))
        if not isinstance(value, list) or len(value) != 4 or not all(isinstance(part, str) for part in value):
            raise ValueError
        if len(value[0]) > 64 or not 0 < len(value[1]) <= 128 or not 0 < len(value[2]) <= 128 or value[3] not in {"baseline", "live"}:
            raise ValueError
        return value
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise HTTPException(422, "分页位置已失效，请返回第一页。") from exc


def _cursor_filter(columns, marker, previous):
    # Expanded comparison allows the date prefix to use an index on MySQL.
    terms = []
    for index, column in enumerate(columns):
        comparison = column > marker[index] if previous else column < marker[index]
        terms.append(and_(*(columns[i] == marker[i] for i in range(index)), comparison))
    return or_(*terms)


def _workspace_map(db):
    settings = get_settings()
    return {ws.workspace_id: ws for ws in db.scalars(select(Workspace).where(Workspace.is_active.is_(True)))
            if not workspace_name_is_ignored(settings, ws.name)}


def _org_match(event_month, source, source_kind, employee, department, group):
    identity, org = aliased(BIIdentityMonth), aliased(EmployeeOrgMonth)
    conditions = [identity.month == event_month, identity.source_key == source, identity.identity_kind == source_kind,
                  identity.resolve_status == "matched", identity.include_official.is_(True)]
    if employee:
        conditions.append(identity.employee_key == employee)
    if department and department not in {"未映射", "系统/机器人"}:
        conditions.append(org.department_name == department)
    if group and group not in {"未映射", "系统/机器人"}:
        conditions.append(org.biz_group_name.in_((group, "")) if group == "未分配业务组" else org.biz_group_name == group)
    join = and_(org.month == identity.month, org.employee_key == identity.employee_key,
                org.directory_version == identity.directory_version, org.policy_version == identity.policy_version)
    robots = metrics.robot_ids()
    robot = source.in_(robots) | exists(select(1).where(identity.month == event_month,
            identity.source_key == source, identity.identity_kind == source_kind, identity.employee_key.in_(robots)))
    matched = exists(select(1).select_from(identity).join(org, join).where(*conditions))
    if "系统/机器人" in (department, group):
        return robot
    if "未映射" in (department, group):
        return and_(~matched, ~robot)
    return and_(matched, ~robot)


def _parent_paths(db, snapshot, seeds, *, require_root=False):
    """Hydrate only the returned page and its ancestors. Missing ancestors stay unknown."""
    from .db import DirectoryRoot
    roots = {(r.workspace_id, r.node_id) for r in db.scalars(
        select(DirectoryRoot).where(DirectoryRoot.workspace_id.in_({w for w, _ in seeds})))} if seeds else set()
    found = {}
    frontier = {key for key in seeds if key[1]} - roots
    for _ in range(12):
        if not frontier:
            break
        ids = {node for _, node in frontier}
        rows = db.execute(select(Document.workspace_id, Document.node_id, Document.parent_node_id, Document.name,
                                 Document.is_folder, Document.is_deleted, Document.directory_pending)
                          .where(Document.node_id.in_(ids)))
        live = set()
        for ws, node, parent, name, folder, deleted, pending in rows:
            live.add(node)
            if (ws, node) in frontier and folder and not deleted and not pending:
                found[ws, node] = (parent, name)
        # Never replace a moved, deleted or uncertain live edge with a historical one.
        remaining = {key for key in frontier if key[1] not in live}
        if remaining and not require_root and snapshot:
            rows = db.execute(select(HistoricalFileNode.workspace_id, HistoricalFileNode.node_id, HistoricalFileNode.parent_node_id,
                                     HistoricalFileNode.name).where(HistoricalFileNode.snapshot_id == snapshot,
                         HistoricalFileNode.node_type == "folder", HistoricalFileNode.node_id.in_({node for _, node in remaining})))
            for ws, node, parent, name in rows:
                if (ws, node) in remaining:
                    found[ws, node] = (parent, name)
        frontier = {(ws, found[ws, node][0]) for ws, node in frontier if (ws, node) in found and found[ws, node][0]} - found.keys() - roots

    paths = {}
    for ws, node in seeds:
        chain, visited = [], set()
        current = node
        while current and current not in visited and (ws, current) not in roots:
            visited.add(current)
            if (ws, current) not in found:
                break
            parent, name = found[ws, current]
            chain.append({"node_id": current, "name": name})
            current = parent
        complete = (ws, current) in roots or (not current and not require_root)
        paths[ws, node] = list(reversed(chain)) if complete else None
    return paths


def search(db, *, query, kind, workspace_id, folder, year, month, day, date_from, date_to, scope,
           owner, uploader_department, biz_group, employee, uploader, cursor, previous, limit, levels=None,
           match="name", sort="newest", extension=""):
    first, last = date_window(year, month, day, date_from, date_to)
    marker = _decode_cursor(cursor) if cursor else None
    previous = bool(previous and marker)
    spaces = _workspace_map(db)
    scoped = {key: ws for key, ws in spaces.items()
              if (not workspace_id or workspace_id == key) and (not owner or (ws.owner_department_name or "未登记归属") == owner)
              and workspace_level_selected(workspace_level(ws.name), levels, scope)}
    if not scoped:
        return {"items": [], "next_cursor": "", "previous_cursor": ""}
    hits = None
    if query and get_settings().search_index_enabled:
        from .search_query import lookup
        hits, _ = lookup(db, spaces=scoped, keyword=query, kind=kind,
                         fields=("name", "path") if match == "both" else (match,),
                         extensions=[extension.lower()] if extension else (),
                         folder=folder if folder != "(根目录)" else "",
                         first=first.isoformat() if first else "", last=last.isoformat() if last else "")
        if not hits:
            return {"items": [], "next_cursor": "", "previous_cursor": ""}
    elif query and match != "name":
        raise HTTPException(503, "目录索引未启用，请先按名称检索。")
    parents = ("",) if folder == "(根目录)" else (folder,)
    indexed_folder = bool(folder and not query and get_settings().search_index_enabled)
    if indexed_folder:
        from .search_index import SearchNode
        from .search_query import require_index
        snapshot = require_index(db)
    else:
        snapshot = metrics.primary_snapshot_id(db) if use_projected_statistics() else metrics.uploader_snapshot_id(db) or metrics.primary_snapshot_id(db)
    if folder == "(根目录)" and workspace_id:
        from .db import DirectoryRoot
        root = db.get(DirectoryRoot, workspace_id)
        if root and root.node_id:
            parents = ("", root.node_id)
    baseline = db.get(HistoricalSnapshot, snapshot) if snapshot else None
    baseline_kind = (baseline.definition or {}).get("creator_identity_kind", "unknown") if baseline else "unknown"
    if baseline_kind not in {"user_id", "union_id"}:
        baseline_kind = "unknown"
    dialect = db.get_bind().dialect.name
    live_creator = func.coalesce(func.nullif(Document.source_creator_key, ""), Document.uploader_key)
    live_kind = case((Document.source_creator_kind.in_(("union_id", "user_id")), Document.source_creator_kind), else_="unknown")
    base_kind = case((and_(literal(baseline_kind) == "unknown", Document.source_creator_key == HistoricalFileNode.creator_user_id,
                                Document.source_creator_kind.in_(("union_id", "user_id"))), live_kind), else_=baseline_kind)
    baseline_title = func.coalesce(func.nullif(Document.name, ""), HistoricalFileNode.name)
    baseline_node = aliased(HistoricalFileNode)
    first_snapshot_row = select(func.min(baseline_node.id)).where(baseline_node.snapshot_id == snapshot,
                                                                 baseline_node.node_id == HistoricalFileNode.node_id).scalar_subquery()
    base = select(HistoricalFileNode.node_id, HistoricalFileNode.source_created_at.label("created_at"),
                  HistoricalFileNode.workspace_id, literal("baseline").label("origin"))\
        .outerjoin(Document, Document.node_id == HistoricalFileNode.node_id)\
        .where(HistoricalFileNode.snapshot_id == snapshot, HistoricalFileNode.id == first_snapshot_row,
               or_(Document.node_id.is_(None), Document.is_deleted.is_(False)))
    # IS FALSE/TRUE prevents MySQL from using both equality columns of the
    # chronological index. A scalar probe also avoids materialising the entire
    # baseline twice (once per kind) before returning the first page.
    baseline_id = (select(baseline_node.id).where(baseline_node.snapshot_id == snapshot,
                   baseline_node.node_id == Document.node_id).limit(1).scalar_subquery())
    live = select(Document.node_id, Document.source_created_at.label("created_at"), Document.workspace_id,
                  literal("live").label("origin")).where(Document.is_deleted == false(), baseline_id.is_(None))
    arms = []
    for origin, stmt, model, title, creator, identity_kind in (
        ("baseline", base, HistoricalFileNode, baseline_title, HistoricalFileNode.creator_user_id, base_kind),
        ("live", live, Document, Document.name, live_creator, live_kind),
    ):
        created, ws_id, node_id = model.source_created_at, model.workspace_id, model.node_id
        business_day = _business_day(created, dialect)
        event_month = func.substr(business_day, 1, 7)
        stmt = stmt.where(ws_id.in_(scoped))
        if hits is not None:
            stmt = stmt.where(node_id.in_(list(hits)))
        elif query:
            stmt = stmt.where(title.contains(query, autoescape=True))
        if extension:
            stmt = stmt.where(func.lower(Document.extension if origin == "live" else
                                          func.coalesce(Document.extension, model.extension)) == extension.lower())
        if folder:
            if indexed_folder:
                # Start at the indexed edge, then probe by primary or snapshot/node key.
                edges = SearchNode.__table__.join(model.__table__, SearchNode.node == node_id)
                stmt = (stmt.select_from(edges)
                        .where(SearchNode.workspace.in_(scoped), SearchNode.parent.in_(parents),
                               SearchNode.pending == false())
                        .prefix_with("STRAIGHT_JOIN", dialect="mysql"))
            if origin == "live":
                stmt = stmt.where(Document.parent_node_id.in_(parents), Document.directory_pending.is_(False))
            else:
                live_parent_known = and_(Document.workspace_id == ws_id, Document.directory_pending.is_(False))
                stmt = stmt.where(or_(Document.node_id.is_(None), live_parent_known),
                                  case((live_parent_known, Document.parent_node_id), else_=model.parent_node_id).in_(parents))
        if first:
            stmt = stmt.where(created >= (first - timedelta(days=2)).isoformat(), business_day >= first.isoformat())
        if last:
            stmt = stmt.where(created < (last + timedelta(days=3)).isoformat(), business_day <= last.isoformat())
        if scope == "rd_system":
            stmt = stmt.join(Workspace, Workspace.workspace_id == ws_id)
            org_month = event_month if use_projected_statistics() else select(func.max(EmployeeOrgMonth.month)).scalar_subquery()
            stmt = stmt.where(exists(select(1).where(EmployeeOrgMonth.month == org_month, EmployeeOrgMonth.is_rd_system.is_(True),
                                                    EmployeeOrgMonth.department_name == Workspace.owner_department_name)))
        if any((employee, uploader_department, biz_group)):
            stmt = stmt.where(_org_match(event_month, creator, identity_kind, employee, uploader_department, biz_group))
        if uploader:
            named = exists(select(1).where(EmployeeMap.user_id == creator, EmployeeMap.name.contains(uploader, autoescape=True)))
            stmt = stmt.where(or_(creator == uploader, named, Document.uploader_name.contains(uploader, autoescape=True)))
        if marker and hits is None:
            stmt = stmt.where(_cursor_filter((created, node_id, ws_id, literal(origin)), marker, previous))
        direction = lambda column: column.asc() if previous else column.desc()
        for node_type in (("file", "folder") if kind == "all" else (kind,)):
            type_filter = (HistoricalFileNode.node_type == node_type if origin == "baseline"
                           else Document.is_folder == (true() if node_type == "folder" else false()))
            page = stmt.where(type_filter).order_by(direction(created), direction(node_id), direction(ws_id)).limit(len(hits) if hits else limit + 1)
            if hits is not None or indexed_folder:
                index = "ix_hfn_snapshot_node" if origin == "baseline" else "PRIMARY"
                page = page.with_hint(model, f"FORCE INDEX ({index})", dialect_name="mysql")
            elif not workspace_id:
                index = "ix_hfn_file_page_cover" if origin == "baseline" else "ix_documents_current_cover"
                page = page.with_hint(model, f"FORCE INDEX ({index})", dialect_name="mysql")
            arms.append(page.subquery())
    merged = union_all(*(select(arm) for arm in arms)).subquery()
    try:
        rows = db.execute(select(merged).order_by(*(direction(merged.c[key]) for key in ("created_at", "node_id", "workspace_id", "origin")))
                          .limit(len(hits) if hits else limit + 1).prefix_with("/*+ MAX_EXECUTION_TIME(3000) */", dialect="mysql")).all()
    except DBAPIError as exc:
        if getattr(exc.orig, "args", ())[:1] == (3024,):
            raise HTTPException(503, "匹配范围较大，请选择知识库或日期后再搜索。") from exc
        raise
    if hits is not None:
        def rank(row):
            hit = hits[row.node_id]
            return (hit.rank if sort == "relevance" else 0, hit.updated if sort == "updated" else row.created_at,
                    row.node_id, row.workspace_id, row.origin)
        rows = sorted(rows, key=rank, reverse=True)
        if marker:
            offset = next((i for i, row in enumerate(rows)
                           if [row.created_at, row.node_id, row.workspace_id, row.origin] == marker), None)
            if offset is None:
                raise HTTPException(422, "检索结果已变化，请重新搜索。")
            rows = list(reversed(rows[:offset])) if previous else rows[offset + 1:]
    has_extra = len(rows) > limit
    rows = rows[:limit]
    if previous:
        rows.reverse()
    if not rows:
        return {"items": [], "next_cursor": "", "previous_cursor": ""}
    ids = {row.node_id for row in rows}
    docs = {doc.node_id: doc for doc in db.scalars(select(Document).where(Document.node_id.in_(ids)))}
    historical = {}
    history_ids = {row.node_id for row in rows if row.origin == "baseline"}
    if history_ids:
        for row in db.scalars(select(HistoricalFileNode).where(HistoricalFileNode.snapshot_id == snapshot,
                              HistoricalFileNode.node_id.in_(history_ids), HistoricalFileNode.id == first_snapshot_row)):
            historical[row.node_id, row.workspace_id] = row
    creators = {row.creator_user_id for row in historical.values() if row.creator_user_id}
    names = dict(db.execute(select(EmployeeMap.user_id, EmployeeMap.name).where(EmployeeMap.user_id.in_(creators))).all()) if creators else {}
    ranked = select(ReviewInstance.node_id, ReviewInstance.formal_score.label("ai_score"),
                    func.row_number().over(partition_by=ReviewInstance.node_id,
                        order_by=(ReviewInstance.created_at.desc(), ReviewInstance.review_instance_id.desc())).label("rank"))\
        .where(ReviewInstance.node_id.in_(ids), ReviewInstance.review_scope == "full_content").subquery()
    scores = dict(db.execute(select(ranked.c.node_id, ranked.c.ai_score).where(ranked.c.rank == 1)).all())
    seeds, items = set(), []
    for row in rows:
        doc, base_row = docs.get(row.node_id), historical.get((row.node_id, row.workspace_id))
        if not doc and not base_row:
            continue
        node = doc or base_row
        path_known = doc and not doc.directory_pending and doc.workspace_id == row.workspace_id
        parent = doc.parent_node_id if path_known else base_row.parent_node_id if not doc and base_row else None
        if parent is not None:
            seeds.add((row.workspace_id, parent))
        score = scores.get(row.node_id)
        items.append({"node_id": row.node_id, "workspace_id": row.workspace_id, "workspace_name": spaces[row.workspace_id].name,
                      "owner_department": spaces[row.workspace_id].owner_department_name, "parent_node_id": parent,
                      "name": node.name, "kind": "folder" if (base_row.node_type == "folder" if base_row else doc.is_folder) else "file",
                      "extension": node.extension, "url": node.url or (base_row.url if base_row else ""),
                      "created_day": local_day(row.created_at), "path_text": doc.path if path_known else "",
                      "uploader_name": (doc.uploader_name if doc else "") or (names.get(base_row.creator_user_id, "") if base_row else ""),
                      "uploader_department": doc.department_name if doc else "", "ai_score": round(score, 1) if score is not None else None,
                      "has_detail": bool(doc)})
    paths = _parent_paths(db, snapshot, seeds) if hits is None else {}
    for item in items:
        hit = hits.get(item["node_id"]) if hits else None
        item["path"] = ((hit.path if hit else paths.get((item["workspace_id"], item["parent_node_id"])))
                        if item["parent_node_id"] is not None else None)
        item["matched_fields"] = hit.matches if hit else (["name"] if query else [])
        item["updated_day"] = hit.updated if hit else ""
    return {"items": items, "next_cursor": _encode_cursor(rows[-1]) if (bool(marker) if previous else has_extra) else "",
            "previous_cursor": _encode_cursor(rows[0]) if (has_extra if previous else bool(marker)) else ""}


def uploader_choices(db, query, month):
    if not month:
        month = db.scalar(select(func.max(EmployeeOrgMonth.month))) or ""
    rows = db.execute(select(EmployeeOrgMonth.employee_key, EmployeeOrgMonth.employee_name, EmployeeOrgMonth.department_name,
                            EmployeeOrgMonth.biz_group_name).where(EmployeeOrgMonth.month == month,
                EmployeeOrgMonth.employee_name != "", EmployeeOrgMonth.employee_name.contains(query, autoescape=True))
                .order_by(EmployeeOrgMonth.employee_name, EmployeeOrgMonth.employee_key).limit(12))
    return [{"employee_key": key, "name": name, "department": department, "group": group} for key, name, department, group in rows]
