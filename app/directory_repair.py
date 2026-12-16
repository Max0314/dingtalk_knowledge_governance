"""Resolve only confirmed, same-workspace ancestry. Never infer a link from a name."""
from collections import defaultdict
from datetime import timedelta

from sqlalchemy import false, select, true

from .bi_snapshot import CST
from .db import DirectoryRoot, Document, SessionLocal, utcnow
from .document_search import _parent_paths
from .integrations import IntegrationError


def paths(db, docs):
    seeds = {(d.workspace_id, d.parent_node_id) for d in docs if d.parent_node_id and not d.directory_pending}
    chains = _parent_paths(db, "", seeds, require_root=True)
    return {key: "/" + "/".join(folder["name"] for folder in chain)
            for key, chain in chains.items() if chain is not None and all(f["name"].strip() for f in chain)}


def nearby_folders(db, workspaces):
    # At most 500 recently created folders across ALL libraries, via the time index.
    d = Document
    stmt = (select(d.workspace_id, d.node_id).where(d.is_folder == true(), d.is_deleted == false(),
            d.source_created_at >= (utcnow() - timedelta(days=60)).date().isoformat())
            .with_hint(d, "FORCE INDEX (ix_documents_current_cover)", dialect_name="mysql")
            .order_by(d.source_created_at.desc(), d.node_id.desc()).limit(500))
    found = defaultdict(list)
    for ws, node in db.execute(stmt):
        if ws in workspaces and len(found[ws]) < 12:
            found[ws].append(node)
    return found


async def reconcile(items, settings, client, limit):
    """Bounded round-robin probes, never a recursive walk. Cursor holds opaque metadata only."""
    if not items or not limit:
        return dict(calls=0, repaired=0)
    operator = settings.dingtalk_sync_operator_id
    targets = defaultdict(dict)
    with SessionLocal() as db:
        docs = db.scalars(select(Document).where(Document.node_id.in_([i["node"] for i in items]))).all()
        known = paths(db, docs)
        ancestors = set()
        for doc in docs:
            if doc.directory_pending or (doc.workspace_id, doc.parent_node_id) not in known:
                targets[doc.workspace_id][doc.node_id] = (doc.name, doc.source_updated_at, False)
                if not doc.directory_pending and doc.parent_node_id:
                    ancestors.add((doc.workspace_id, doc.parent_node_id))
        # Follow only local links. A verified folder edge can repair many paths at once.
        visited = set()
        for _ in range(12):
            if not ancestors:
                break
            visited.update(ancestors)
            todo = set()
            rows = db.scalars(select(Document).where(Document.node_id.in_({n for _, n in ancestors}),
                              Document.is_folder == true(), Document.is_deleted == false()))
            for row in rows:
                if (row.workspace_id, row.node_id) not in ancestors:
                    continue
                if row.directory_pending or not row.parent_node_id:
                    targets[row.workspace_id][row.node_id] = (row.name, row.source_updated_at, True)
                else:
                    todo.add((row.workspace_id, row.parent_node_id))
            ancestors = todo - visited
        folders = nearby_folders(db, targets) if targets else {}
    order = sorted(targets)
    offset = (utcnow().astimezone(CST).date().toordinal() * limit) % max(1, len(order))
    order = order[offset:] + order[:offset]
    calls = repaired = 0
    attempted = set()
    waiting = False
    while targets and calls < limit:
        before = calls
        for ws in order:
            if ws not in targets:
                continue
            if calls >= limit:
                break
            with SessionLocal() as db:
                row = db.get(DirectoryRoot, ws)
                root, cursor = (row.node_id, row.cursor or {}) if row else ("", {})
            if not root:
                calls += 1
                try:
                    detail = await client.workspace_detail(ws, operator)
                except IntegrationError:
                    waiting = True
                    del targets[ws]
                    continue
                root = detail.get("root_node_id")
                if not root or detail.get("workspace_id") != ws:
                    del targets[ws]
                    continue
                with SessionLocal.begin() as db:
                    db.merge(DirectoryRoot(workspace_id=ws, node_id=root))
                continue
            choices = list(dict.fromkeys([root, *folders.get(ws, [])]))
            index = cursor.get("index", 0) % len(choices)
            parent = choices[index]
            pages = {key: value for key, value in cursor.get("pages", {}).items() if key in choices}
            token = pages.get(parent, "")
            if (ws, parent, token) in attempted:
                del targets[ws]
                continue
            attempted.add((ws, parent, token))
            calls += 1
            try:
                page = await client.list_nodes(ws, operator, parent, token, max_results=30)
            except IntegrationError:
                waiting = True
                del targets[ws]
                continue
            if page.get("parent_node_id") != parent:
                del targets[ws]
                continue
            nxt = page.get("next_token") or ""
            if nxt and nxt != token:
                pages[parent] = nxt
            else:
                pages.pop(parent, None)
            with SessionLocal.begin() as db:
                row = db.get(DirectoryRoot, ws, with_for_update=True)
                if not row or row.node_id != root or (row.cursor or {}) != cursor:
                    del targets[ws]
                    continue
                for hit in page["items"]:
                    node = hit.get("node_id")
                    if node not in targets[ws] or hit.get("workspace_id") != ws or node == parent:
                        continue
                    doc = db.get(Document, node, with_for_update=True)
                    if (not doc or doc.workspace_id != ws or doc.is_deleted
                            or (doc.name, doc.source_updated_at, doc.is_folder) != targets[ws][node]
                            or hit.get("name") != doc.name or hit.get("type", "").lower() != ("folder" if doc.is_folder else "file")
                            or not doc.source_updated_at
                            or hit.get("updated_at") != doc.source_updated_at):
                        continue
                    if doc.directory_pending or doc.parent_node_id != parent:
                        doc.parent_node_id, doc.directory_pending, doc.path = parent, False, ""
                        repaired += 1
                    del targets[ws][node]
                row.cursor = dict(index=(index+1) % len(choices), pages=pages)
                if not targets[ws]:
                    del targets[ws]
        if calls == before:
            break
    result = dict(calls=calls, repaired=repaired)
    if waiting:
        result["directory_wait"] = True
    return result
