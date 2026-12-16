"""Local contracts only. No DingTalk, BI, network or model access."""
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from app import connector_access as access, main, search_index as idx
from app.config import get_settings
from app.db import (Base, Document, HistoricalFileNode, HistoricalSnapshot,
                    ScanTask, Workspace)
from app.directory_repair import apply_known_parent, known_parents

ADMIN = "/api/v1/operations/connectors"
API = "/api/open/v1/"
HEADERS = {"X-KG-Admin": "1"}
GRANT = dict(name="示例连接器", workspaceIds=["s"], scopes=list(access.SCOPES), enabled=True, approved=True, qps=5)


@pytest.fixture
def env(tmp_path, monkeypatch):
    s = get_settings()
    for field, value in dict(demo_mode=True, search_index_enabled=True, open_search_enabled=True,
                             auth_enabled=False, bi_push_enabled=False, metadata_only=False).items():
        monkeypatch.setattr(s, field, value)
    engine = create_engine("sqlite:///" + (tmp_path / "local.db").as_posix(), connect_args={"check_same_thread": False})
    factory = sessionmaker(engine, autoflush=False)
    Base.metadata.create_all(engine)
    idx.install()
    monkeypatch.setattr(access, "SessionLocal", factory)
    monkeypatch.setattr(main, "SessionLocal", factory)
    with factory.begin() as db:
        for ws in ["s", "other", "personal"]:
            db.add(Workspace(workspace_id=ws, name="I-笔记" if ws == "personal" else "D-资料"+ws))
        db.add(ScanTask(workspace_id="s", root_node_id="r", month="2026-12", status="succeeded"))
        for node, name, parent, folder in [
            ("a", "升级", "r", True), ("b", "操作说明", "a", True), ("c", "回滚手册", "b", False),
            ("d", "升级说明", "a", False), ("e", "敏感资料", "r", True), ("f", "升级记录", "e", False),
            ("g", "升级待核实", "missing", False), ("h", "升级孤儿", "", False),
            ("i", "升级孤儿二", "r", False), ("j", "升级循环", "j", True), ("k", "升级跨库", "foreign", False),
            ("foreign", "升级", "r", True), ("l", "100%_A+", "r", False)
        ]:
            db.add(Document(node_id=node, workspace_id="other" if node == "foreign" else "s",
                            parent_node_id=parent, directory_pending=node == "i", name=name, is_folder=folder,
                            size=7000000000, extension="" if folder else "pdf", url="https://unexpected.invalid",
                            source_created_at="2026-12-01", source_updated_at="2026-12-03"))
        db.add(HistoricalSnapshot(snapshot_id="base", collected_at=datetime.now(timezone.utc)))
        for node, name in [("c", "历史旧名"), ("history", "历史资料")]:
            db.add(HistoricalFileNode(node_id=node, snapshot_id="base", workspace_id="s",
                                      name=name, node_type="file", source_created_at="2025-01-01"))
    for step in range(25):
        with factory.begin() as db:
            idx.advance(db, 3)
            if db.get(idx.SearchState, 1).phase == "ready" and not db.scalar(select(idx.SearchChange.node_id)):
                break
    else:
        pytest.fail("index did not finish")
    client = TestClient(main.app)
    yield client, factory
    client.close()
    engine.dispose()


def create(client, **patch):
    r = client.post(ADMIN, headers=HEADERS, json={**GRANT, **patch})
    assert r.status_code == 201, r.status_code
    return r.json()["app"], {"Authorization": "Bearer " + r.json()["token"]}


def test_permissions_and_lifecycle(env):
    c, factory = env
    assert c.post(API+"search", json={}).status_code == 401
    assert c.post(ADMIN, json=GRANT).status_code == 403
    for patch in [dict(approved=False), dict(scopes=["*"]), dict(workspaceIds=["personal"]), dict(workspaceIds=[])]:
        assert c.post(ADMIN, headers=HEADERS, json={**GRANT, **patch}).status_code == 422
    app, auth = create(c, scopes=["search"])
    key = app["id"]
    assert auth["Authorization"][7:] not in c.get(ADMIN).text
    with factory() as db:
        assert auth["Authorization"][7:] != db.get(access.Connector, key).digest
    assert c.post(API+"workspaces", headers=auth, json={}).status_code == 403
    assert c.post(API+"search", headers=auth, json={"keyword":"升级", "workspaceIds":["other"]}).status_code == 403
    r = c.post(API+"search", headers=auth, json={"keyword":"升级", "unknown":"not-reflected"})
    assert r.status_code == 422 and "not-reflected" not in r.text
    rotated = c.post(f"{ADMIN}/{key}/rotate?revision=1", headers=HEADERS)
    assert rotated.status_code == 200 and rotated.headers["cache-control"] == "no-store"
    assert c.post(API+"search", headers=auth, json={"keyword":"升级"}).status_code == 401
    auth = {"Authorization":"Bearer "+rotated.json()["token"]}
    assert c.put(f"{ADMIN}/{key}?revision=1", headers=HEADERS, json=GRANT).status_code == 409
    assert c.put(f"{ADMIN}/{key}?revision=2", headers=HEADERS, json=GRANT).status_code == 200
    assert c.post(API+"workspaces", headers=auth, json={}).status_code == 200
    assert c.post(f"{ADMIN}/{key}/disable?revision=3", headers=HEADERS).status_code == 200
    assert c.post(API+"search", headers=auth, json={"keyword":"升级"}).status_code == 401


def test_search_no_leakage_and_bound_cursor(env):
    c, _ = env
    _, auth = create(c)
    q = dict(keyword="升级", searchFields=["path","name"])
    result = c.post(API+"search", headers=auth, json=q)
    assert result.status_code == 200
    hits = result.json()["items"]
    assert [r["nodeId"] for r in hits] == ["a","d","c","b"]
    assert hits[1]["matchedFields"] == ["name","path"]
    assert hits[2]["path"] == "升级/操作说明" and hits[2]["size"] == 7000000000
    assert all(h["url"] is None and "uploader_name" not in h for h in hits)
    q["pageSize"] = 2
    page = c.post(API+"search", headers=auth, json=q).json()
    q["cursor"] = page["nextCursor"]
    assert c.post(API+"search", headers=auth, json=q).json()["items"] == hits[2:]
    assert c.post(API+"search", headers=auth, json={**q,"sort":"newest"}).status_code == 422
    _, auth2 = create(c)
    assert c.post(API+"search", headers=auth2, json=q).status_code == 422
    assert c.post(API+"search", headers=auth2, json=dict(keyword="升级/操作", searchFields=["path"])).json()["items"] == [hits[2]]


def test_children_detail_and_revocation(env):
    c, factory = env
    _, auth = create(c)
    body = {"workspaceId":"s"}
    children = c.post(API+"children", headers=auth, json={**body, "parentId":"a"}).json()
    assert {r["nodeId"] for r in children["items"]} == {"b","d"}
    assert c.post(API+"children", headers=auth, json={**body, "parentId":"e"}).status_code == 404
    assert c.post(API+"detail", headers=auth, json={**body, "nodeId":"c"}).json()["name"] == "回滚手册"
    with factory.begin() as db:
        db.get(Document,"a").name = "合同资料"
    assert c.post(API+"detail", headers=auth, json={**body, "nodeId":"c"}).status_code == 404
    with factory.begin() as db:
        db.get(Workspace,"s").is_active = False
    assert not c.post(API+"workspaces", headers=auth, json={}).json()["items"]


def test_internal_baseline_filter_order_and_literal(env):
    c, factory = env
    def search(**q):
        return c.get("/api/v1/search/nodes", params=q).json()
    assert [r["node_id"] for r in search(query="历史")["items"]] == ["history"]
    assert [r["node_id"] for r in search(query="%_a+")["items"]] == ["l"]
    assert [r["node_id"] for r in search(query="升级/操作", match="path",year="2025")["items"]] == ["c"]
    q = dict(query="升级",match="both",sort="relevance",limit=2)
    p = search(**q)
    p2 = search(**q,cursor=p["next_cursor"])
    assert p2["items"] and p2["items"] != p["items"]
    assert search(**q,cursor=p2["previous_cursor"],previous=True)["items"] == p["items"]
    with factory.begin() as db:
        db.get(Document,"c").is_deleted = True
    with factory.begin() as db:
        assert idx.advance(db) == 1
    assert not search(query="回滚")["items"]


def test_internal_folder_and_root_use_indexed_edges(env):
    from sqlalchemy.dialects.mysql import dialect
    c, factory = env
    sql = []

    def statements(con, cur, statement, args, context, many):
        if "UNION ALL" in statement and "kg_search_nodes" in statement:
            sql.append(str(context.compiled.statement.compile(dialect=dialect())))

    event.listen(factory.kw["bind"], "before_cursor_execute", statements)
    root = c.get("/api/v1/search/nodes", params=dict(workspace_id="s", folder="(根目录)"))
    assert root.status_code == 200
    assert "a" in {row["node_id"] for row in root.json()["items"]}
    children = c.get("/api/v1/search/nodes", params=dict(workspace_id="s", folder="b"))
    assert [row["node_id"] for row in children.json()["items"]] == ["c"]
    assert len(sql) == 2
    assert all("STRAIGHT_JOIN" in q and "FROM kg_search_nodes INNER JOIN" in q
               and "FORCE INDEX (ix_hfn_snapshot_node)" in q for q in sql)


def test_changes_only_no_idle_scans_or_subtree_writes(env):
    c, factory = env
    with factory.begin() as db:
        db.get(Document,"a").name = "维护"
    with factory.begin() as db:
        assert idx.advance(db) == 1
    queries=[]
    with factory.begin() as db:
        event.listen(db.connection(), "before_cursor_execute", lambda con,cur,sql,*args:queries.append(sql.lower()))
        assert idx.advance(db) == 0
    assert not any("documents " in q or "historical_file_nodes" in q or q.startswith(("insert","update","delete")) for q in queries)
    _, auth = create(c)
    q=dict(keyword="维护",searchFields=["path"],nodeType="file")
    assert {r["nodeId"] for r in c.post(API+"search", headers=auth,json=q).json()["items"]} == {"c","d"}
    with factory.begin() as db:
        db.get(Document,"a").storage_dentry_id = "12"
        db.flush()
        d=db.get(Document,"i")
        link = dict(parent="12", node="i", kind="FILE")
        parents = known_parents(db, get_settings(), {"demo": link})
        apply_known_parent(d, link, parents)
        assert d.parent_node_id=="a" and not d.directory_pending


def test_rate_limit_and_admin_protection(env,monkeypatch):
    c, _ = env
    _, auth = create(c,qps=1)
    assert c.post(API+"workspaces", headers=auth, json={}).status_code == 200
    r=c.post(API+"workspaces", headers=auth, json={})
    assert r.status_code == 429 and r.headers["retry-after"]=="1"
    assert set(c.get(ADMIN+"/spec").json()["paths"])=={API+k for k in access.SCOPES}
    monkeypatch.setattr(get_settings(),"auth_enabled",True)
    assert c.get(ADMIN).status_code==401
    from app import auth as login
    monkeypatch.setattr(login,"resolve_session",lambda token:dict(union_id="viewer"))
    assert c.get(ADMIN).status_code==403


def test_spare_budget_consumed_once_per_pending_edge(env, monkeypatch):
    import asyncio
    from app import directory_repair as repair
    c, factory = env
    monkeypatch.setattr(repair, "SessionLocal", factory)
    monkeypatch.setattr(get_settings(), "wiki_storage_space_id", "local")
    with factory.begin() as db:
        db.get(Document, "i").storage_dentry_id = "123"
    with factory.begin() as db:
        assert idx.advance(db) == 1
    observed = []

    async def fake(targets, settings, client, limit):
        observed.append((len(targets), limit))
        return {"repaired": 0, "calls": 2}

    monkeypatch.setattr(repair, "_by_id", fake)
    for limit in (3, 6, 6):
        asyncio.run(repair.repair_spare(get_settings(), limit))
    assert observed == [(1, 6)]


def test_index_compiles_for_mysql_without_like():
    from sqlalchemy.dialects.mysql import dialect
    from sqlalchemy.schema import CreateIndex
    mysql = dialect()
    index = next(x for x in idx.SearchNode.__table__.indexes if x.name == "ix_search_terms")
    assert "FULLTEXT" in str(CreateIndex(index).compile(dialect=mysql))
    from types import SimpleNamespace
    db = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=mysql))
    sql = idx.match_terms(db, select(idx.SearchNode.node), "中文_%*+")
    statement = str(sql.compile(dialect=mysql))
    assert "MATCH(" in statement and "LIKE" not in statement and "中文" not in statement


def test_cursor_rechecks_revoked_ancestor_and_root_pages(env):
    c, factory = env
    app, auth = create(c)
    data = {"pageSize": 1, "workspaceId": "s", "parentId": "a"}
    first = c.post(API+"children", headers=auth, json=data).json()
    assert first["nextCursor"] and len(first["items"]) == 1
    data["cursor"] = first["nextCursor"]
    second = c.post(API+"children", headers=auth, json=data).json()
    assert first["items"] != second["items"] and not second["hasMore"]
    c.put(f"{ADMIN}/{app['id']}?revision=1", headers=HEADERS, json=GRANT).raise_for_status()
    assert c.post(API+"children", headers=auth, json=data).status_code == 422
    with factory.begin() as db:
        db.get(Document, "a").is_deleted = True
    assert c.post(API+"detail", headers=auth, json={"nodeId":"c","workspaceId":"s"}).status_code == 404


def test_directory_edges_reject_ambiguous_parents_and_resolve_batch_once(env):
    _, factory = env
    with factory.begin() as db:
        for node in ("a", "b"):
            db.get(Document, node).storage_dentry_id = "12"
        db.flush()
        doc = db.get(Document, "i")
        links = {"doc": dict(parent="12", node="i", kind="FILE"), "another": dict(parent="12", kind="FILE")}
        reads = []
        event.listen(db.connection(), "before_cursor_execute", lambda con,cur,sql,*args: reads.append(sql))
        parents = known_parents(db, get_settings(), links)
        apply_known_parent(doc, links["doc"], parents)
        assert doc.directory_pending and len(reads) == 1


def test_external_date_matches_current_metadata_and_private_moves_are_hidden(env):
    c, factory = env
    _, auth = create(c)
    query = dict(keyword="回滚", createdFrom="2026-12-01", createdTo="2026-12-01")
    found = c.post(API+"search", headers=auth, json=query).json()["items"]
    assert [row["createdAt"] for row in found] == ["2026-12-01"]
    with factory.begin() as db:
        db.get(Document, "a").name = "私密"
    assert not c.post(API+"search", headers=auth, json=query).json()["items"]


def test_checked_in_openapi_matches_routes():
    import json
    from pathlib import Path
    from app.connector_api import specification
    contract = Path(__file__).resolve().parents[1] / "docs" / "knowledge-search-v1.openapi.json"
    assert json.loads(contract.read_text(encoding="utf-8")) == specification()


def test_no_admin_without_login_outside_demo(env, monkeypatch):
    c, _ = env
    monkeypatch.setattr(get_settings(), "demo_mode", False)
    assert c.get(ADMIN).status_code == 403
    assert c.post(API+"search", json={}).status_code == 503
