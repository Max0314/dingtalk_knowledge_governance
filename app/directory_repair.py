"""Resolve only confirmed, same-workspace ancestry. Never infer a link from a name."""
from collections import defaultdict
from datetime import timedelta

import httpx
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


def _signature(doc):
    return (doc.workspace_id, doc.node_id, doc.storage_dentry_id, doc.name, doc.source_updated_at,
            doc.parent_node_id, doc.directory_pending, doc.metadata_applied_at)


def _attach(chain, root, wiki, signature, storage=None):
    """Commit a complete, same-library path or nothing. No HTTP while rows are locked."""
    ws, node = signature[:2]
    if not chain or chain[0] != node or root in chain or len(set(chain)) != len(chain):
        return False
    for index, key in enumerate(chain):
        hit = wiki.get(key)
        if (not hit or hit.get("workspace_id") != ws or not (hit.get("name") or "").strip()
                or len(hit["name"]) > 512 or hit.get("type") != ("FOLDER" if index else "FILE")):
            return False
    if not signature[4] or (wiki[node]["name"], wiki[node].get("updated_at")) != signature[3:5]:
        return False
    with SessionLocal.begin() as db:
        anchor = db.get(DirectoryRoot, ws, with_for_update=True)
        if not anchor or anchor.node_id != root:
            return False
        existing = {d.node_id: d for d in db.scalars(select(Document).where(
            Document.node_id.in_(chain)).order_by(Document.node_id).with_for_update())}
        doc = existing.get(node)
        if not doc or doc.is_folder or doc.is_deleted or _signature(doc) != signature:
            return False
        edges = list(zip(chain, chain[1:] + [root]))
        for key, parent in edges[1:]:
            folder = existing.get(key)
            if folder and (folder.workspace_id != ws or not folder.is_folder or folder.is_deleted
                           or folder.name != wiki[key]["name"] or (not folder.directory_pending
                           and folder.parent_node_id and folder.parent_node_id != parent)):
                return False
        for key, parent in edges:
            row = existing.get(key)
            if row is None:
                row = Document(node_id=key, workspace_id=ws, is_folder=True, name=wiki[key]["name"],
                               source_created_at=wiki[key].get("created_at") or "",
                               source_updated_at=wiki[key].get("updated_at") or "")
                db.add(row)
            if row.parent_node_id != parent or row.directory_pending:
                row.path = ""
            row.parent_node_id, row.directory_pending = parent, False
            if key != node and storage and not row.storage_dentry_id:
                row.storage_dentry_id = storage.get(key, "")
        return True


def known_parents(db, settings, links):
    """Resolve only the direct metadata batch, with one indexed lookup per batch."""
    if not getattr(settings, "search_index_enabled", False):
        return {}
    keys = {link["parent"] for link in links.values() if link and link.get("kind") == "FILE"
            and not link.get("deleted") and link.get("parent")}
    if not keys:
        return {}
    parents = {}
    rows = db.execute(select(Document.storage_dentry_id, Document.node_id, Document.workspace_id,
                             Document.is_folder, Document.is_deleted, Document.directory_pending)
                      .where(Document.storage_dentry_id.in_(keys)).limit(2 * len(keys) + 1))
    for i, row in enumerate(rows):
        if i >= 2 * len(keys):
            return {}  # Never infer uniqueness from a truncated result.
        key = row.storage_dentry_id
        parents[key] = row if key not in parents else None
    return parents


def apply_known_parent(doc, link, parents):
    """Reuse an exact edge already returned for an audited item. Never request a page."""
    if (not link or link.get("deleted") or not link.get("parent") or link.get("node") != doc.node_id
            or doc.is_folder or doc.is_deleted or link.get("kind") != "FILE"):
        return
    # Reject ambiguous IDs even if only one of them happens to be in this library.
    parent = parents.get(link["parent"])
    if not parent:
        return
    if (parent.workspace_id != doc.workspace_id or not parent.is_folder or parent.is_deleted
            or parent.directory_pending or parent.node_id == doc.node_id):
        return
    # Ancestors are resolved and checked separately on every authorized read.
    if doc.directory_pending or not doc.parent_node_id or doc.parent_node_id != parent.node_id:
        doc.parent_node_id, doc.path, doc.directory_pending = parent.node_id, "", False


async def _by_id(targets, settings, client, limit):
    """Follow storage IDs upwards, then confirm every UUID and display name through Wiki."""
    with SessionLocal() as db:
        known = {x.workspace_id: x.node_id for x in db.scalars(select(DirectoryRoot).where(
            DirectoryRoot.workspace_id.in_({t[0] for t in targets})))}
    operator = settings.dingtalk_sync_operator_id
    calls = repaired = 0
    try:
        for ws in dict.fromkeys(t[0] for t in targets):
            if ws in known or calls + 3 > limit:
                continue
            calls += 1
            try:
                info = await client.workspace_detail(ws, operator)
            except IntegrationError as exc:
                if exc.status_code in (403, 404):
                    continue
                raise
            if info.get("workspace_id") == ws and info.get("root_node_id"):
                with SessionLocal.begin() as db:
                    if not db.get(DirectoryRoot, ws):
                        db.add(DirectoryRoot(workspace_id=ws, node_id=info["root_node_id"]))
                known[ws] = info["root_node_id"]

        pending = [(t, t[2], []) for t in targets if t[0] in known]
        links, complete = {}, []
        for _ in range(14):  # file + up to 12 ancestors + root
            missing = list(dict.fromkeys(k for _, k, _ in pending if k not in links))
            if missing:
                if calls + 2 > limit:
                    break
                calls += 1
                links.update(await client.storage_links(missing))
            following = []
            for target, key, chain in pending:
                link = links.get(key)
                if not link or link["deleted"] or link["node"] in chain:
                    continue
                if not chain and (link["node"] != target[1] or link["kind"] != "FILE"):
                    continue
                if chain and link["kind"] != "FOLDER":
                    continue
                if chain and link["node"] == known[target[0]]:
                    complete.append((target, chain))
                elif link["parent"]:
                    following.append((target, link["parent"], chain + [link["node"]]))
            pending = following
            if not pending:
                break

        storage = {}
        for key, link in links.items():
            if not link["deleted"] and link["kind"] == "FOLDER":
                node = link["node"]
                storage[node] = key if node not in storage else ""
        wiki, duplicates = {}, set()
        for target, chain in complete:
            needed = [key for key in chain if key not in wiki]
            if needed:
                if calls >= limit:
                    continue
                # Coalesce the remaining paths, keeping the first path intact.
                ids = list(dict.fromkeys(needed + [k for _, path in complete for k in path if k not in wiki]))[:20]
                calls += 1
                wiki.update(dict.fromkeys(ids))
                for hit in await client.batch_query_wiki_nodes(ids, operator):
                    key = hit.get("node_id")
                    if key in ids:
                        if wiki[key] is not None:
                            duplicates.add(key)
                        wiki[key] = hit
            if not duplicates.intersection(chain) and _attach(chain, known[target[0]], wiki, target, storage):
                repaired += 1
    except (IntegrationError, httpx.RequestError, TimeoutError):
        return dict(calls=calls, repaired=repaired, directory_wait=True)
    return dict(calls=calls, repaired=repaired)


async def reconcile(items, settings, client, limit):
    if not items or not limit:
        return dict(calls=0, repaired=0)
    with SessionLocal() as db:
        docs = {d.node_id: d for d in db.scalars(select(Document).where(
            Document.node_id.in_([i["node"] for i in items]), Document.is_folder == false(),
            Document.is_deleted == false()))}
        known = paths(db, docs.values())
        exact, other = [], []
        for item in items:
            doc = docs.get(item["node"])
            if not doc or (not doc.directory_pending and (doc.workspace_id, doc.parent_node_id) in known):
                continue
            key = doc.storage_dentry_id
            if settings.wiki_storage_space_id and key and key.isascii() and key.isdecimal():
                exact.append(_signature(doc))
            else:
                other.append(item)
    result = dict(calls=0, repaired=0)
    if exact:
        offset = (utcnow().astimezone(CST).date().toordinal() * 11) % len(exact)
        result = await _by_id((exact[offset:] + exact[:offset])[:10], settings, client, limit)
    if other and result["calls"] < limit and not result.get("directory_wait"):
        fallback = await _by_page(other, settings, client, limit - result["calls"])
        for key in ("calls", "repaired"):
            result[key] += fallback[key]
        if fallback.get("directory_wait"):
            result["directory_wait"] = True
    return result


async def repair_spare(settings, limit):
    """Use only a remainder of the existing daily budget, never the page request path."""
    from .search_index import SearchNode, SearchState
    from .integrations import DingtalkClient
    from .connector_access import shareable
    from .db import Workspace
    if limit < 4 or not settings.wiki_storage_space_id:
        return {}
    targets = []
    with SessionLocal.begin() as db:
        state = db.get(SearchState, 1)
        if not state or state.phase != "ready":
            return {}
        now = utcnow()
        due = list(db.scalars(select(SearchNode).where(SearchNode.repair_due <= now)
                    .order_by(SearchNode.repair_due, SearchNode.id).limit(10).with_for_update()))
        if not due:
            return {}
        docs = {d.node_id: d for d in db.scalars(select(Document).where(Document.node_id.in_([n.node for n in due])))}
        spaces = {w.workspace_id: w for w in db.scalars(select(Workspace).where(
            Workspace.workspace_id.in_({n.workspace for n in due})))}
        for n in due:
            doc = docs.get(n.node)
            # Claim before HTTP. No immediate loop on absent/ambiguous storage entries.
            n.repair_due = now + timedelta(days=7)
            if not doc or not doc.directory_pending or doc.is_deleted or doc.is_folder:
                n.repair_due = None
                continue
            key = doc.storage_dentry_id or ""
            if (doc.workspace_id == n.workspace and shareable(spaces.get(n.workspace))
                    and key.isascii() and key.isdecimal()):
                targets.append(_signature(doc))
    return await _by_id(targets, settings, DingtalkClient(settings), limit) if targets else {}


async def _by_page(items, settings, client, limit):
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
            today = utcnow().astimezone(CST).date().toordinal()
            checked = {key: day for key, day in cursor.get("checked", {}).items()
                       if key in choices and today - day < 7}
            start = cursor.get("index", 0) % len(choices)
            index = next((i for i in [*range(start, len(choices)), *range(start)]
                          if choices[i] not in checked), None)
            if index is None:
                del targets[ws]
                continue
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
                checked[parent] = today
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
                row.cursor = dict(index=(index+1) % len(choices), pages=pages, checked=checked)
                if not targets[ws]:
                    del targets[ws]
        if calls == before:
            break
    result = dict(calls=calls, repaired=repaired)
    if waiting:
        result["directory_wait"] = True
    return result
