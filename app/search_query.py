"""Bounded, literal keyword/ancestor matching over the local search index."""
from dataclasses import dataclass
from time import monotonic

from fastapi import HTTPException
from sqlalchemy import false, select, true
from sqlalchemy.exc import DBAPIError

from .db import Document, HistoricalFileNode
from .search_index import SearchNode as N, SearchState, baseline, match_terms, normalize

MAX_HITS = 720
MAX_FOLDERS = 500


@dataclass
class Hit:
    doc: object
    path: list | None
    matches: list[str]
    rank: int
    created: str
    updated: str


def require_index(db):
    state = db.get(SearchState, 1)
    if not state or state.phase != "ready" or state.snapshot != baseline(db):
        raise HTTPException(503, "检索索引正在准备，请稍后重试。", headers={"Retry-After": "30"})
    return state.snapshot


def narrow():
    raise HTTPException(422, "命中范围过大，请限定知识库、日期或输入更具体的关键词。")


def _read(db, stmt, budget, deadline):
    remaining = int((deadline - monotonic()) * 1000)
    if remaining <= 0:
        raise HTTPException(503, "检索超时，请缩小范围。")
    stmt = stmt.limit(budget + 1).prefix_with(f"/*+ MAX_EXECUTION_TIME({remaining}) */", dialect="mysql")
    rows = db.execute(stmt).all()
    if len(rows) > budget:
        narrow()
    return rows


def _parents(db, spaces, word, external, deadline):
    """Index only folder names. A rename or a move never rewrites all descendants."""
    first = word.split("/", 1)[0]
    stmt = select(N.node).where(N.workspace.in_(spaces), N.folder == true())
    if external:
        stmt = stmt.where(N.live == true(), N.pending == false())
    frontier = {row.node for row in _read(db, match_terms(db, stmt, first), MAX_FOLDERS, deadline)}
    found = set(frontier)
    for _ in range(12):
        if not frontier:
            break
        levels = _read(db, stmt.where(N.parent.in_(frontier)), MAX_FOLDERS, deadline)
        frontier = {row.node for row in levels} - found
        found.update(frontier)
        if len(found) > MAX_FOLDERS:
            narrow()
    return found


def _hydrate(db, ids, snapshot, external):
    docs = {x.node_id: x for x in db.scalars(select(Document).where(Document.node_id.in_(ids)))}
    if not external and snapshot and ids - docs.keys():
        h = HistoricalFileNode
        for x in db.scalars(select(h).where(h.snapshot_id == snapshot, h.node_id.in_(ids - docs.keys())).order_by(h.id)):
            docs.setdefault(x.node_id, x)
    return {k: d for k, d in docs.items() if not getattr(d, "is_deleted", False)}


def lookup(db, *, spaces, keyword, fields, kind, external=False, first="", last="",
           extensions=(), folder="", exact="", children=None, after="", limit=MAX_HITS):
    from .document_search import _parent_paths
    from .connector_access import private_metadata
    from .bi_snapshot import local_day
    snapshot = require_index(db)
    deadline = monotonic() + 3
    word = normalize(keyword)
    path_word = word.replace("\\", "/").strip("/")
    if not spaces:
        return {}, None
    day = N.live_created if external else N.created
    stmt = select(N.id, N.node, N.workspace, day.label("created"), N.updated, N.folder, N.parent).where(
        N.workspace.in_(spaces))
    if external:
        stmt = stmt.where(N.live == true(), N.pending == false())
    if kind != "all":
        stmt = stmt.where(N.folder == (true() if kind == "folder" else false()))
    if first:
        stmt = stmt.where(day >= first)
    if last:
        stmt = stmt.where(day != "", day <= last)
    if extensions:
        stmt = stmt.where(N.ext.in_(extensions))
    if folder:
        stmt = stmt.where(N.parent == folder, N.pending == false())
    pool, next_key = {}, None
    try:
        if exact:
            rows = _read(db, stmt.where(N.node == exact), 1, deadline)
            pool.update((x.node, x) for x in rows)
        elif children is not None:
            rows = db.execute(stmt.where(N.parent == children, N.id > int(after or 0))
                              .order_by(N.id).limit(limit + 1)
                              .prefix_with("/*+ MAX_EXECUTION_TIME(3000) */", dialect="mysql")).all()
            if len(rows) > limit:
                next_key = rows[limit - 1].id
            pool.update((x.node, x) for x in rows[:limit])
        else:
            if not word:
                raise HTTPException(422, "请填写关键词。")
            if "name" in fields:
                for x in _read(db, match_terms(db, stmt, word), MAX_HITS, deadline):
                    pool[x.node] = x
            if "path" in fields and path_word:
                parents = _parents(db, spaces, path_word, external, deadline)
                if parents:
                    for x in _read(db, stmt.where(N.parent.in_(parents), N.pending == false()), MAX_HITS, deadline):
                        pool[x.node] = x
            if len(pool) > MAX_HITS:
                narrow()
    except DBAPIError as exc:
        raise HTTPException(503, "索引暂时不可用，请稍后重试。") from exc
    if not pool:
        return {}, next_key
    docs = _hydrate(db, set(pool), snapshot, external)
    seeds = {(d.workspace_id, d.parent_node_id) for d in docs.values()
             if d.workspace_id in spaces and not getattr(d, "directory_pending", False)}
    paths = _parent_paths(db, snapshot, seeds, require_root=external)
    hits = {}
    for key, row in pool.items():
        d = docs.get(key)
        if not d:
            continue
        ws = spaces.get(d.workspace_id)
        is_folder = d.is_folder if isinstance(d, Document) else d.node_type.lower() == "folder"
        if not ws or row.workspace != d.workspace_id or is_folder != row.folder:
            continue
        if (children is not None and d.parent_node_id != children) or (folder and d.parent_node_id != folder):
            continue
        chain = None if getattr(d, "directory_pending", False) else paths.get((d.workspace_id, d.parent_node_id))
        path = "/".join(part["name"] for part in chain or [])
        if external:
            if (chain is None or not d.name.strip() or any(not p["name"].strip() for p in chain)
                    or d.parent_node_id != row.parent or private_metadata(ws.name, d.name, path, d.path)
                    or local_day(d.source_created_at) != row.created):
                continue
            if extensions and (d.extension or "").lower() not in extensions:
                continue
        matches, rank = [], 0
        if word:
            title = normalize(d.name)
            if "name" in fields and word in title:
                matches.append("name")
                rank = 3 if title == word else 2 if title.startswith(word) else 1
            if "path" in fields and path_word and path_word in normalize(path):
                matches.append("path")
            if not matches:
                continue
        hits[key] = Hit(d, chain, matches, rank, row.created, row.updated)
    return hits, next_key
