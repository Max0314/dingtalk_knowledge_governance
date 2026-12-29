import asyncio
from datetime import datetime, timezone
import hashlib
import json

import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app import bi_export, bi_projection, rd_sample as sample
from app.bi_materialize import _rd_month_parts
from app.bi_models import BIDirtyNode, BIFileFact
from app.config import Settings
from app.db import Base, Document, EmployeeOrgMonth, ModelConfig, ReviewInstance, ReviewJob, Workspace, utcnow
from app.rd_review_model import Completion, FLASH_LATEST, HaikuConfig, PilotModelError, Usage
from app.rd_sample_score import evaluate, prompt
from app.rd_sample_evidence import classify, exemptions
from app.rd_review_rubric import RUBRICS, SAMPLE_TRIGGER, SAMPLE_VERSION
from app.rd_review_db import RDPilotCall


def response(rows=None, **kw):
    fields = {"checks": rows or [["met", "supported", 1]] * 8, "critical": "present", **kw}
    return Completion(json.dumps(fields), "stop", Usage(400, 106, 506), "digest", 20)


def test_grading_and_evidence():
    with pytest.raises(PilotModelError):
        HaikuConfig("https://neoflow-cn.neo-net.com/api/v1", FLASH_LATEST, "synthetic")
    checks = [["met", "supported", 1] for _ in range(8)]
    checks[0] = ["partial", "incomplete", 1]
    checks[6] = ["partial", "hard_to_locate", 1, 2]
    grade = evaluate(response(checks, critical="missing", text="private"), "测试报告", 2)
    assert grade["ai_score"] == 71 and grade["verdict"] == "manual_review"
    assert "private" not in str(grade)
    with pytest.raises(ValueError):
        evaluate(response(checks, genre="合同法务"), "测试报告", 1)
    for row in (["met", "supported", 2], ["partial", "inapplicable", 1], ["missing", "supported", 0]):
        checks[0] = row
        with pytest.raises(ValueError):
            evaluate(response(checks), "测试报告", 1)
    with pytest.raises(ValueError):
        prompt("字" * 25000, "方案设计")


def test_body_is_primary_and_can_abstain():
    text = "阶段交付物\n测试环境和测试范围\n通过率 97%\n遗留问题"
    assert classify(text, "") == classify(text, "方案设计") == ("测试报告", "body")
    for ambiguous in ("只有日期和序号", "测试结果" * 10, "技术方案\n" + text,
                      text + "\n参会人 会议时间 会议决议"):
        with pytest.raises(ValueError, match="classification_pending"):
            classify(ambiguous, "测试报告")
    for restricted in ("机密", "原始附件", "合同", "数据台账"):
        with pytest.raises(ValueError, match="restricted_content"):
            classify(text + restricted, "测试报告")


def test_distinct_advanced_evidence_and_single_sample():
    body = "\n".join(f"合成验证步骤与结果记录{i}" for i in range(8))
    def score(extra, rows=None):
        return evaluate(response(rows, advanced=extra), "测试用例", 8, content=body)["ai_score"]
    assert score([]) == 80
    assert score([[1, 1, 2], [2, 2, 3], [3, 3, 3], [4, 6, 9]]) == 85
    assert score([[1, 1, 2], [2, 3, 4], [3, 5, 6], [4, 7, 8]]) == 100
    rows = [["met", "supported", 1]] * 8
    rows[2] = ["partial", "incomplete", 2]
    assert score([[1, 1, 2]], rows) == 72


def test_corroboration_does_not_override_disagreement():
    from app.rd_sample_score import reconcile_grade
    rows = [["met", "supported", 1]] * 8
    rows[0] = rows[1] = ["partial", "minor", 1]
    first = evaluate(response(rows), "测试用例", 2)
    assert sample.needs_verification(first)
    assert reconcile_grade(first, evaluate(response(), "测试用例", 2))["verdict"] == "manual_review"
    rows[1] = ["partial", "minor", 2]
    assert reconcile_grade(first, evaluate(response(rows), "测试用例", 2))["verdict"] == "pass"
    assert not sample.needs_verification(evaluate(response(rows, critical="missing"), "测试用例", 2))


def test_exemption_requires_proof_and_normalizes_remaining_points():
    body = "测试报告\n\n测试用例全部通过\n数据"
    checks = [["met", "supported", 1]] * 8
    checks[3] = ["met", "inapplicable", 2]
    checks[4] = ["partial", "minor", 3]
    rated = evaluate(response(checks), "测试报告", 3, content=body)
    assert rated["ai_score"] == round(82.5 / 85 * 80, 2)
    assert rated["dimensions"]["check_4"]["cap"] == 0
    assert rated["dimensions"]["check_1"]["applicable_points"] == 85
    for wrong in ("", "预期全部通过", body + "\n失败 2 项", body + "\n未执行部分用例", "全部通过"):
        with pytest.raises(ValueError):
            evaluate(response(checks), "测试报告", 4, content=wrong)
    with pytest.raises(ValueError):
        evaluate(response(checks), "方案设计", 3, content=body)
    assert exemptions("无待办事项", "会议纪要") == {3: 1, 4: 1}
    assert exemptions("无待办事项\n截止时间为明天", "会议纪要") == {}
    assert exemptions("仅供知悉", "通知公告") == {4: 1}


def test_no_default_language_penalty_or_generic_reason():
    for name, item in RUBRICS.items():
        if item.tier != "D":
            assert evaluate(response(), name, 2)["ai_score"] == 80
    checks = [["met", "supported", 1]] * 8
    for row in (["partial", "incomplete", 1], ["partial", "unit_conflict", 1, 1],
                ["partial", "hard_to_locate", 1, 2], ["partial", "term_conflict", 1, 3],
                ["missing", "missing", 0], ["partial", "unit_conflict", True, 2]):
        checks[7] = row
        with pytest.raises(ValueError, match="invalid_check_evidence"):
            evaluate(response(checks), "测试报告", 2)
    checks[7] = ["partial", "term_conflict", 1, 2]
    assert evaluate(response(checks), "测试报告", 2)["ai_score"] == 79
    with pytest.raises(ValueError):
        evaluate(response(checks), "测试报告", 2, content="重复段落\n重复段落")
    checks[0] = checks[1] = ["partial", "minor", 1]
    assert evaluate(response(checks), "测试报告", 2)["verdict"] == "manual_review"


def test_critical_block_precedes_total():
    for genre in ("方案设计", "测试报告", "测试用例", "部署变更与回滚"):
        checks = [["met", "supported", 1]] * 8
        checks[3] = ["missing", "missing", 0]
        rated = evaluate(response(checks), genre, 1)
        assert rated["ai_score"] == 68 and rated["verdict"] == "manual_review"
        assert rated["dimensions"]["check_1"]["review_items"] == [4]
    checks = [["met", "supported", 1]] * 8
    checks[4] = ["missing", "conflicting", 1]
    assert evaluate(response(checks), "测试报告", 1)["verdict"] == "manual_review"
    with pytest.raises(ValueError):
        evaluate(response(critical="not_applicable"), "测试报告", 1)


def test_department_tiers_and_fair_order():
    settings = Settings(_env_file=None)
    assert [sample.department_target(n, settings) for n in (0, 99, 100, 299, 300, 999)] == [10, 10, 20, 20, 30, 30]
    assert sample.closed(dict(calls=14), 10) and not sample.closed(dict(calls=14), 20)
    assert sample.closed(dict(scored=20), 20) and not sample.closed(dict(scored=20), 30)
    assert sample.closed(dict(tokens=144000), 30)
    assert set(list(sample.interleave({"a": [1, 3, 4], "b": [2]}, "2026-12"))[:2]) == {1, 2}
    with pytest.raises(ValueError):
        Settings(_env_file=None, rd_sample_expand_20=300, rd_sample_expand_30=300)


def test_legacy_ledger_migration_is_repeatable_and_allows_multiple_pilot_rows(monkeypatch):
    from app import db as schema
    engine = create_engine("sqlite://")
    monkeypatch.setattr(schema, "engine", engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE kg_rd_pilot_calls (sample_id TEXT PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO kg_rd_pilot_calls VALUES ('pilot-1'), ('pilot-2')")
        conn.exec_driver_sql("CREATE TABLE review_instances (node_id TEXT, created_at DATETIME, "
                             "content_fingerprint TEXT, review_scope TEXT)")
    schema._ensure_columns()
    schema._ensure_columns()
    indexes = inspect(engine).get_indexes("review_instances")
    assert any(i["column_names"] == ["content_fingerprint", "review_scope"] for i in indexes)
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT sample_department, sample_fingerprint FROM kg_rd_pilot_calls").all() == [
            ("", None), ("", None)]
        conn.exec_driver_sql("INSERT INTO kg_rd_pilot_calls (sample_id,sample_fingerprint) VALUES ('s1','fp')")
        with pytest.raises(IntegrityError):
            conn.exec_driver_sql("INSERT INTO kg_rd_pilot_calls (sample_id,sample_fingerprint) VALUES ('s2','fp')")
    engine.dispose()


@pytest.fixture
def data(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'sample.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False)
    s = Settings(_env_file=None, demo_mode=False, metadata_only=True, review_enabled=False, notify_enabled=False,
                 content_extract_enabled=False, rd_sample_execute=True).model_copy(
                     update={"dingtalk_sync_operator_id": "service", "bi_push_enabled": True})
    monkeypatch.setattr(sample, "SessionLocal", sessions)
    monkeypatch.setattr(sample, "get_settings", lambda: s)
    monkeypatch.setattr(bi_projection, "get_settings", lambda: s)
    bi_projection.install_change_hooks()
    with sessions.begin() as db:
        for i in range(7):
            db.add(EmployeeOrgMonth(month="2026-11", employee_key=f"synthetic{i}", is_rd_system=True,
                                    department_name=f"dept{i}", details_ready=True, directory_version="v", policy_version="p"))
        for key, name, owner in (("a", "D-测试", "dept1"), ("b", "I-个人", "dept1"), ("c", "P-其他", "outside")):
            db.add(Workspace(workspace_id=key, name=name, owner_department_name=owner, metadata_confirmed_at=utcnow()))
            db.add(Document(node_id=key, workspace_id=key, name="合成测试报告", extension="adoc", directory_pending=True,
                            source_created_at="2026-10-31T18:00:00Z", source_updated_at="2026-11-04", uploader_key="author"))
            db.add(BIFileFact(node_id=key, projection_json=json.dumps({"workspaceId": key, "day": "2026-11-01"}),
                              content_hash="test"))
        db.add(ModelConfig(name="test", model_name=FLASH_LATEST, enabled=True, version="v2", thinking_mode="off", temperature=0,
                           api_key="synthetic", base_url="https://neoflow-cn.neo-net.com/api/v1"))
    with sessions.begin() as db:
        db.query(BIDirtyNode).delete()

    async def catalog(self):
        return {}

    async def lookup(self, *args, **kwargs):
        return [{"name": "合成测试报告", "dentry_uuid": "a", "path": ""}]

    async def content(settings, doc, *, complete):
        assert complete and not settings.notify_enabled and not settings.review_enabled
        return "合成测试报告\n测试范围和环境。\n测试结果与遗留问题。\n" + "合成数据。" * 20, "test"

    monkeypatch.setattr(sample.NeoFlowChat, "catalogue_row", catalog)
    monkeypatch.setattr(sample.DingtalkClient, "search_dentries", lookup)
    monkeypatch.setattr(sample, "fetch_document_content", content)
    yield sessions
    engine.dispose()


def managed_setup(data, monkeypatch):
    from app import directory_repair, managed_reviews as manager
    settings = sample.get_settings().model_copy(update=dict(rd_managed_enabled=True))
    for mod in (manager, sample, directory_repair):
        monkeypatch.setattr(mod, "SessionLocal", data)
    for mod in (manager, sample):
        monkeypatch.setattr(mod, "get_settings", lambda: settings)
    return manager, settings


def test_managed_disabled_and_no_path_exceptions(data, monkeypatch):
    from app import managed_reviews as manager
    with pytest.raises(sample.PilotError):
        manager.verify(sample.get_settings())
    manager, settings = managed_setup(data, monkeypatch)
    for key in ("notify_enabled", "review_enabled", "rd_pilot_execute", "demo_mode", "stream_enabled"):
        with pytest.raises(sample.PilotError):
            manager.verify(settings.model_copy(update={key: True}))
    with pytest.raises(sample.PilotError):
        asyncio.run(sample.execute("2026-11", managed=True, node_scope=True))
    assert manager.due_months(datetime(2026, 12, 31, 17, 59, tzinfo=timezone.utc), 2) == []
    assert manager.due_months(datetime(2026, 12, 31, 18, tzinfo=timezone.utc), 2) == ["2027-01", "2026-12"]
    assert manager.due_months(datetime(2027, 1, 3, 18, tzinfo=timezone.utc), 2) == ["2027-01"]


def test_daily_managed_sample_reconciles_once_and_marks_bi_dirty(data, monkeypatch):
    from app.rd_review_db import ManagedReviewRun
    manager, settings = managed_setup(data, monkeypatch)
    calls = []
    class Client:
        async def workspace_detail(self, ws, operator):
            calls.append("root")
            assert operator == "service"
            return dict(workspace_id=ws, root_node_id="root")
        async def list_nodes(self, ws, operator, parent, token, max_results):
            calls.append("nodes")
            assert ws == "a" and operator == "service" and parent == "root" and not token
            return dict(parent_node_id=parent, items=[dict(node_id="a", workspace_id=ws, type="FILE",
                        name="合成测试报告", updated_at="2026-11-04")])
    async def complete(*args, **kw):
        calls.append("model")
        return response()
    monkeypatch.setattr(manager, "DingtalkClient", lambda _: Client())
    monkeypatch.setattr(sample.NeoFlowChat, "complete", complete)
    for day in (15, 15, 16):
        asyncio.run(manager.tick(datetime(2026, 11, day, tzinfo=timezone.utc)))
    assert calls == ["root", "nodes", "model"]
    with data() as db:
        assert db.get(ManagedReviewRun, ("2026-11-15", "2026-11")).summary["scored"] == 1
        assert db.get(ManagedReviewRun, ("2026-11-16", "2026-11")).state == "idle"
        assert db.get(BIDirtyNode, "a")
        assert db.scalars(select(ReviewInstance)).one().sample_month == "2026-11"
        assert db.scalars(select(RDPilotCall)).one().total_tokens == 506
        assert not db.get(Document, "a").directory_pending


def test_path_requires_same_workspace_verified_root_and_current_ancestors(data, monkeypatch):
    from app.db import DirectoryRoot
    from app.directory_repair import paths
    manager, settings = managed_setup(data, monkeypatch)
    with data.begin() as db:
        doc = db.get(Document, "a")
        doc.directory_pending, doc.parent_node_id, doc.path = False, "parent", "/temporary"
        db.add(Document(name="合成目录", workspace_id="a", node_id="parent", is_folder=True, parent_node_id="root"))
        db.flush()
        assert paths(db, [doc]) == {}
        db.add(DirectoryRoot(workspace_id="a", node_id="root"))
        db.flush()
        assert paths(db, [doc]) == {("a","parent"): "/合成目录"}
        items, _ = sample.select_sample(db, settings, "2026-11")
        assert len(items) == 1
        parent = db.get(Document, "parent")
        parent.name = "内部机密"
        db.flush()
        assert not sample.select_sample(db, settings, "2026-11")[0]
        with pytest.raises(sample.PilotError, match="candidate_changed"):
            sample.frozen(db, items[0], settings, False)
        parent.parent_node_id = "parent"
        db.flush()
        assert paths(db,[doc]) == {}
        parent.workspace_id, parent.parent_node_id = "b", "root"
        db.flush()
        assert paths(db, [doc]) == {}


def test_only_abandoned_unsent_jobs_can_resume(data, monkeypatch):
    from datetime import timedelta
    _, settings = managed_setup(data, monkeypatch)
    job_id = sample.sample_id("2026-11", "a")
    with data.begin() as db:
        def candidates():
            db.flush()
            return sample.select_sample(db, settings, "2026-11", node_scope=True, exclude_jobs=True)[0]
        job = ReviewJob(job_id=job_id, node_id="a", trigger=sample.SAMPLE_TRIGGER, status="sampling",
                        lease_until=utcnow() + timedelta(hours=1))
        db.add(job)
        assert not candidates()
        job.lease_until = utcnow() - timedelta(hours=1)
        assert len(candidates()) == 1
        db.add(RDPilotCall(batch_id="rd-sample-2026-11", sample_id=job_id, variant="official",
                           attempt=1, state="sent", reserved=4000))
        assert not candidates()


def test_managed_daily_budget_defers_before_send_and_resumes(data, monkeypatch):
    from app.db import DirectoryRoot
    manager, settings = managed_setup(data, monkeypatch)
    with data.begin() as db:
        doc = db.get(Document, "a")
        doc.directory_pending, doc.parent_node_id = False, "root"
        db.add(DirectoryRoot(workspace_id="a", node_id="root"))
    async def complete(*args, **kw):
        return response()
    monkeypatch.setattr(sample.NeoFlowChat, "complete", complete)
    monkeypatch.setattr(sample, "spent_today", lambda db: settings.rd_managed_daily_tokens-1)
    report = asyncio.run(sample.execute("2026-11", managed=True))
    assert report["outcomes"]["daily_budget"] == 1 and report["calls"] == 0
    with data() as db:
        assert db.scalars(select(ReviewJob)).one().status == "deferred"
    monkeypatch.setattr(sample, "spent_today", lambda db: 0)
    assert asyncio.run(sample.execute("2026-11", managed=True))["scored"] == 1
    assert asyncio.run(sample.execute("2026-11", managed=True))["calls"] == 1


def test_directory_cursor_resume_and_mismatch_never_builds_links(data, monkeypatch):
    from app.directory_repair import reconcile
    manager, settings = managed_setup(data, monkeypatch)
    class Client:
        async def workspace_detail(self, ws, operator):
            return dict(workspace_id=ws, root_node_id="root")
        async def list_nodes(self, ws, operator, parent, token, max_results):
            return dict(parent_node_id=parent, next_token="next", items=[
                dict(node_id="a", workspace_id="b", name="合成测试报告", updated_at="2026-11-04", type="FILE"),
                dict(node_id="a", workspace_id=ws, name="合成测试报告", updated_at="old", type="FILE")])
    items = [dict(node="a")]
    assert asyncio.run(reconcile(items, settings, Client(), 1)) == dict(calls=1, repaired=0)
    assert asyncio.run(reconcile(items, settings, Client(), 1)) == dict(calls=1, repaired=0)
    with data() as db:
        assert db.get(Document, "a").directory_pending
    class Resume(Client):
        async def list_nodes(self, ws, operator, parent, token, max_results):
            assert token == "next"
            return dict(parent_node_id=parent, items=[dict(node_id="a", workspace_id=ws,
                        name="合成测试报告", updated_at="2026-11-04", type="FILE")])
    assert asyncio.run(reconcile(items, settings, Resume(), 1)) == dict(calls=1, repaired=1)


def test_folder_edge_repaired_after_four_pages_without_a_tree_walk(data, monkeypatch):
    from app.db import DirectoryRoot
    from app.directory_repair import reconcile, paths
    _, settings = managed_setup(data, monkeypatch)
    with data.begin() as db:
        doc = db.get(Document, "a")
        doc.directory_pending, doc.parent_node_id = False, "p"
        db.add(DirectoryRoot(workspace_id="a", node_id="root"))
        db.add(Document(node_id="p", workspace_id="a", name="合成目录", is_folder=True,
                        directory_pending=True, source_updated_at="2026-11-04"))
    tokens = []
    class Client:
        async def list_nodes(self, ws, operator, parent, token, max_results):
            assert ws == "a" and parent == "root"
            tokens.append(token)
            if token != "3":
                return dict(parent_node_id=parent, next_token=str(len(tokens)), items=[])
            return dict(parent_node_id=parent, items=[dict(node_id="p", workspace_id=ws,
                        name="合成目录", updated_at="2026-11-04", type="FOLDER")])
    for _ in range(4):
        asyncio.run(reconcile([dict(node="a")], settings, Client(), 1))
    assert tokens == ["", "1", "2", "3"]
    with data() as db:
        assert paths(db, [db.get(Document, "a")]) == {("a", "p"): "/合成目录"}


@pytest.mark.parametrize("fault", ["", "ws", "deleted", "cycle", "renamed", "changed", "sensitive", "duplicate"])
def test_storage_ancestry_requires_live_wiki_and_exact_root(data, monkeypatch, fault):
    from app.directory_repair import reconcile, paths
    _, settings = managed_setup(data, monkeypatch)
    settings = settings.model_copy(update=dict(wiki_storage_space_id="shared"))
    with data.begin() as db:
        doc = db.get(Document, "a")
        doc.storage_dentry_id, doc.extension = "123", "docx"
    calls = []
    class Client:
        async def workspace_detail(self, ws, op):
            calls.append("root")
            return dict(workspace_id=ws, root_node_id="root")
        async def storage_links(self, keys):
            calls.append("details")
            values = {"123": ("a", "456"), "456": ("p", "456" if fault == "cycle" else "789"),
                      "789": ("root", "")}
            return {k:dict(node=values[k][0], parent=values[k][1], kind="FILE" if k == "123" else "FOLDER",
                           deleted=fault == "deleted" and k == "456") for k in keys}
        async def batch_query_wiki_nodes(self, ids, operator):
            calls.append("wiki")
            assert set(ids) == {"a", "p"} and operator == "service"
            if fault == "changed":
                with data.begin() as db:
                    db.get(Document, "a").storage_dentry_id = "999"
            nodes = [dict(node_id="a", workspace_id="a", type="FILE", name="合成测试报告", updated_at="2026-11-04"),
                     dict(node_id="p", workspace_id="b" if fault == "ws" else "a", type="FOLDER",
                          name="合同" if fault == "sensitive" else "合成目录")]
            if fault == "renamed":
                nodes[0]["name"] = "其他"
            return nodes + (nodes[:1] if fault == "duplicate" else [])
    result = asyncio.run(reconcile([dict(node="a")], settings, Client(), 5))
    ok = fault in ("", "sensitive")
    assert result == dict(calls=len(calls), repaired=int(ok)) and len(calls) <= 5
    with data() as db:
        doc = db.get(Document, "a")
        assert doc.directory_pending != ok
        assert bool(paths(db, [doc])) == ok
        assert bool(sample.select_sample(db, settings, "2026-11")[0]) == (not fault)
    if ok:
        assert asyncio.run(reconcile([dict(node="a")], settings, Client(), 5))["calls"] == 0


@pytest.mark.parametrize("fault", ["none", "wrong_ws", "wrong_root", "limit", "permission", "missing"])
def test_paused_batch_follows_proven_edges_only(data, monkeypatch, fault):
    from app import directory_repair as repair
    from app.integrations import IntegrationError
    from app.db import DirectoryRoot
    _, settings = managed_setup(data, monkeypatch)
    monkeypatch.setattr(repair, "upstream_wait", lambda *_: (None, "dingtalk_upstream_unavailable"))
    with data.begin() as db:
        db.add(DirectoryRoot(workspace_id="a", node_id="root"))
        doc = db.get(Document, "a")
        doc.storage_dentry_id = "123"
        target = repair._signature(doc)
    calls = []
    class Client:
        async def storage_links(self, keys):
            calls.append("storage")
            edges = {"123": ("a", "456"), "456": ("p", "789"),
                     "789": ("other" if fault == "wrong_root" else "root", "")}
            return {k: dict(node=edges[k][0], parent=edges[k][1], kind="FILE" if k == "123" else "FOLDER",
                            deleted=False) for k in keys}
        async def list_nodes(self, ws, operator, parent, token, max_results):
            calls.append(parent)
            if fault == "permission":
                raise IntegrationError("dingtalk_permission_denied", "拒绝", 403)
            if parent == "p" and not token:
                return dict(parent_node_id=parent, items=[], next_token="next")
            hit = dict(node_id="a" if parent == "p" else "p", workspace_id="b" if fault == "wrong_ws" else "a",
                       type="FILE" if parent == "p" else "FOLDER", name=target[3] if parent == "p" else "合成目录",
                       updated_at=target[4])
            return dict(parent_node_id=parent, items=[] if fault == "missing" else [hit])
    result = asyncio.run(repair._by_id([target], settings, Client(), 4 if fault == "limit" else 6))
    assert result["calls"] == len(calls) <= 6
    assert result["repaired"] == int(fault == "none")
    if fault == "none":
        assert calls[3:] == ["p", "p", "root"]
    if fault == "limit":
        assert len(calls) == 4
        result = asyncio.run(repair._by_id([target], settings, Client(), 5))
        assert result["repaired"] == 1 and calls[7:] == ["p", "root"]


def test_managed_second_check_accounted_once(data, monkeypatch):
    from app.db import DirectoryRoot
    manager, settings = managed_setup(data, monkeypatch)
    with data.begin() as db:
        db.add(DirectoryRoot(workspace_id="a", node_id="root"))
        doc = db.get(Document, "a")
        doc.directory_pending, doc.parent_node_id = False, "root"
    calls = []
    async def complete(*args, **kwargs):
        calls.append(1)
        rows = [["met", "supported", 1]] * 8
        rows[0], rows[1] = ["partial", "minor", 1], ["partial", "minor", len(calls)]
        return response(rows)
    monkeypatch.setattr(sample.NeoFlowChat, "complete", complete)
    report = asyncio.run(sample.execute("2026-11", managed=True))
    assert len(calls) == 2
    assert (report["scored"], report["calls"], report["tokens"], report["pending"]) == (1, 2, 1012, 0)
    with data() as db:
        r = db.scalars(select(ReviewInstance)).one()
        assert r.dimensions["check_1"]["verification"] == "corroborated"
    assert asyncio.run(sample.execute("2026-11", managed=True))["calls"] == 2


@pytest.mark.parametrize("mode", ["resolved", "changed", "invalid_again", "unsettled"])
def test_output_recovery_is_indexed_once_only_and_fingerprint_bound(data, monkeypatch, mode):
    from app.db import DirectoryRoot
    _, settings = managed_setup(data, monkeypatch)
    with data.begin() as db:
        db.add(DirectoryRoot(workspace_id="a", node_id="root"))
        doc = db.get(Document, "a")
        doc.directory_pending, doc.parent_node_id = False, "root"
    sent = []
    async def complete(*args, **kwargs):
        sent.append(1)
        return response()
    async def broken(*args, **kwargs):
        sent.append(1)
        return Completion("{}", "stop", Usage(400, 106, 506), "digest", 20)
    monkeypatch.setattr(sample.NeoFlowChat, "complete", broken)
    asyncio.run(sample.execute("2026-11", managed=True))
    if mode == "changed":
        async def content(*args, **kwargs):
            return "合成测试报告\n测试范围和环境。\n测试结果与遗留问题。\n" + "新合成材料。" * 20, "test"
        monkeypatch.setattr(sample, "fetch_document_content", content)
    if mode == "unsettled":
        with data.begin() as db:
            db.scalars(select(RDPilotCall)).one().state = "sent"
    if mode == "resolved":
        monkeypatch.setattr(sample.NeoFlowChat, "complete", complete)
    def no_scan(*args, **kwargs):
        raise AssertionError("monthly rescan")
    monkeypatch.setattr(sample, "select_sample", no_scan)
    for _ in range(2):
        report = asyncio.run(sample.execute("2026-11", managed=True, recover_only=True))
    assert report["candidates"] == 0
    assert len(sent) == (2 if mode in {"resolved", "invalid_again"} else 1)
    with data() as db:
        ledger = db.scalars(select(RDPilotCall).order_by(RDPilotCall.attempt)).all()
        assert len(ledger) == len(sent) and ledger[0].code == "invalid_response"
        assert report["scored"] == (1 if mode == "resolved" else 0)


def test_only_zero_attempt_directory_run_can_resume_once(data, monkeypatch):
    from app.rd_review_db import ManagedReviewRun
    manager, settings = managed_setup(data, monkeypatch)
    with data.begin() as db:
        db.add(ManagedReviewRun(day="2026-11-15", month="2026-11", state="waiting_directory",
            summary=dict(tokens=0, attempted=0, calls=20)))
    monkeypatch.setattr(manager, "utcnow", lambda: datetime(2026,11,15,6,tzinfo=timezone.utc))
    async def run_month(m, s, limit, result):
        assert limit == 20 and m == "2026-11"
        result.update(tokens=0, attempted=0, calls=5)
        return "waiting_directory"
    monkeypatch.setattr(manager, "run_month", run_month)
    state, result = asyncio.run(manager.retry_directory_once("2026-11"))
    assert state == "waiting_directory" and result["initial"]["calls"] == 20
    with pytest.raises(sample.PilotError):
        asyncio.run(manager.retry_directory_once("2026-11"))


def run(manifest=None):
    return asyncio.run(sample.execute("2026-11", node_scope=True, approved=manifest))


def test_held_review_is_audited_but_not_a_score(data, monkeypatch):
    async def complete(*args, **kwargs):
        rows = [["met", "supported", 1]] * 8
        rows[3] = ["missing", "missing", 0]
        return response(rows)

    monkeypatch.setattr(sample.NeoFlowChat, "complete", complete)
    report = run(run()["manifest"])
    assert (report["scored"], report["held"], report["pending"]) == (0, 1, 0)
    assert report["byDepartment"]["dept1"]["held"] == 1
    with data.begin() as db:
        review = db.scalars(select(ReviewInstance)).one()
        assert review.rule_version == SAMPLE_VERSION and review.genre_source == "body"
        assert review.ai_score == 68 and review.formal_score is None
        assert db.scalar(select(ReviewInstance.formal_score)) is None
        from app import main, metrics
        pending = main.reviews_list(verdict="manual_review", month="2026-11", offset=0, limit=10, db=db)
        assert pending["total"] == 1 and pending["items"][0]["ai_score"] is None
        assert not metrics._latest_review_scores_by_period(db, "month", "2026")
        rows, _ = bi_projection._projection_rows(db, ["a"], None)
        quality = rows["a"]["quality"]
        assert quality["manualReviewCount"] == 1 and quality["month"] == "2026-11"
        assert quality["scoredDocumentCount"] == 0 and quality["scoreSum"] == "0.0000"
        db.delete(db.get(BIFileFact, "a"))
        db.flush()
        bi_projection.apply_projections(db, rows)
        parts, _ = _rd_month_parts(db, {"2026-11"}, {"a"})
        assert parts["rd-month/2026-11"]["scoredDocumentCount"] == 0
        assert not bi_export._review_qualities_by_month(db, bi_export._latest_review_subquery({"a"}))


def test_legacy_preserved_and_cross_run_duplicate_never_sent(data, monkeypatch):
    body = "测试报告\n测试环境\n测试结论\n" + "合成数据。" * 25

    async def content(*args, **kwargs):
        return body, "test"

    async def forbidden(*args, **kwargs):
        pytest.fail("duplicate was sent")

    monkeypatch.setattr(sample, "fetch_document_content", content)
    monkeypatch.setattr(sample.NeoFlowChat, "complete", forbidden)
    with data.begin() as db:
        db.add(ReviewInstance(review_instance_id="old", node_id="b", ai_score=92, verdict="pass",
                              review_scope="full_content", rule_version="RD-S1.0", trigger=SAMPLE_TRIGGER,
                              content_fingerprint=hashlib.sha256(body.encode()).hexdigest(),
                              rule_config_ref="2026-11/rd-sample/old", created_at=datetime(2026, 12, 10)))
        db.add(ReviewJob(job_id="historic", node_id="b", result_review_instance_id="old", trigger=SAMPLE_TRIGGER))
        db.add(RDPilotCall(sample_id="historic", variant="official", attempt=1, batch_id="rd-sample-2026-11",
                           state="settled", code="scored", reserved=800, total_tokens=506))
        db.flush()
        assert sample.status(db, "2026-11")["byDepartment"]["dept1"]["scored"] == 1
        rows, _ = bi_projection._projection_rows(db, ["b"], None)
        assert rows["b"]["quality"]["month"] == "2026-11"
        assert db.scalar(select(bi_export._latest_review_subquery({"b"}).c.quality_month)) == "2026-11"
    report = run(run()["manifest"])
    assert report["calls"] == 1 and report["outcomes"] == {"duplicate_content": 1}


def test_history_pattern_is_flagged_without_changing_scores(data):
    # Replay only the aggregate shape of the earlier ten expression deductions.
    with data.begin() as db:
        for i in range(10):
            key = f"prior-{i}"
            db.add(ReviewInstance(review_instance_id=key, node_id="a", ai_score=82, verdict="pass", trigger=SAMPLE_TRIGGER,
                                  rule_version="RD-S1.0", model_config_version="example", review_scope="full_content",
                                  dimensions={"check_8": {"deduction": 1.25, "reason": "incomplete"},
                                              "check_4": {"deduction": 15 if i < 2 else 0}}))
            db.add(ReviewJob(job_id=key, node_id="a", result_review_instance_id=key, trigger=SAMPLE_TRIGGER))
            db.add(RDPilotCall(sample_id=key, variant="official", attempt=1, batch_id="rd-sample-2026-11",
                               state="settled", code="scored", reserved=500, total_tokens=450))
        db.flush()
        assert sample.recurring_deductions(db, "2026-11") == [
            dict(rule="RD-S1.0", modelVersion="example", check=8, deducted=10, applicable=10)]
        assert not sample.recurring_deductions(db, "2026-12")
        assert list(db.scalars(select(ReviewInstance.formal_score))) == [82] * 10


def test_prior_sent_fingerprint_from_another_month_blocks_another_charge(data, monkeypatch):
    body = "测试范围\n测试结论\n" + "合成数据。" * 25

    async def content(*args, **kwargs):
        return body, "test"

    monkeypatch.setattr(sample, "fetch_document_content", content)
    with data.begin() as db:
        db.add(RDPilotCall(sample_id="prior", variant="official", attempt=1, batch_id="rd-sample-2026-10",
                           sample_fingerprint=hashlib.sha256(body.encode()).hexdigest(), state="sent", reserved=506))
    report = run(run()["manifest"])
    assert report["calls"] == 0 and report["outcomes"] == {"duplicate_content": 1}


def test_two_departments_independent_and_retry_idempotent(data, monkeypatch):
    with data.begin() as db:
        db.get(Document, "a").uploader_name = "数字员工-合成"
        db.add(Workspace(workspace_id="second", name="C-合成", owner_department_name="dept2", metadata_confirmed_at=utcnow()))
        for ws, count in (("a", 12), ("second", 3)):
            for i in range(count):
                key = f"{ws}-{i}"
                db.add(Document(node_id=key, workspace_id=ws, name=key, extension="adoc", path="/合成",
                                source_created_at="2026-11-03", source_updated_at="2026-11-04", uploader_key="author"))
                db.add(BIFileFact(node_id=key, projection_json=json.dumps({"workspaceId": ws, "day": "2026-11-03"}),
                                  content_hash="test"))

    async def lookup(self, key, *args, **kwargs):
        return [{"name": key, "dentry_uuid": key, "path": "/合成"}]

    async def content(settings, doc, *, complete):
        return "测试范围\n测试环境及测试结果\n" + "合成记录。" * 25 + doc.node_id, "test"

    async def complete(*args, **kwargs):
        return response()

    monkeypatch.setattr(sample.DingtalkClient, "search_dentries", lookup)
    monkeypatch.setattr(sample, "fetch_document_content", content)
    monkeypatch.setattr(sample.NeoFlowChat, "complete", complete)
    preview = run()
    assert len(preview["plan"]) == 7 and preview["candidates"] == 15
    result = run(preview["manifest"])
    assert result["byDepartment"]["dept1"]["scored"] == 10
    assert result["byDepartment"]["dept2"]["scored"] == 3
    assert result["calls"] == run(preview["manifest"])["calls"] == 13


@pytest.mark.parametrize("path", ["合同", "台账", "原始附件", "敏感"])
def test_unknown_filename_does_not_bypass_exclusions(data, monkeypatch, path):
    with data.begin() as db:
        db.get(Document, "a").path = path
    assert run()["candidates"] == 0
    with data.begin() as db:
        db.get(Document, "a").path = ""

    async def lookup(*args, **kwargs):
        return [{"name": "合成测试报告", "dentry_uuid": "a", "path": path}]

    monkeypatch.setattr(sample.DingtalkClient, "search_dentries", lookup)
    assert run(run()["manifest"])["calls"] == 0


def test_approved_real_flow_with_synthetic_transport(data, monkeypatch):
    async def complete(self, messages, **kw):
        assert kw["structured"] and self.config.model_id == FLASH_LATEST
        rows = [["met", "supported", 1]] * 8
        rows[4] = ["partial", "incomplete", 2]
        return response(rows)

    monkeypatch.setattr(sample.NeoFlowChat, "complete", complete)
    assert asyncio.run(sample.execute("2026-11"))["candidates"] == 0
    preview = run()
    assert preview["candidates"] == 1 and preview["calls"] == 0
    with pytest.raises(sample.PilotError):
        run("different")
    actual = run(preview["manifest"])
    assert actual["tokens"] == 506 and actual["scored"] == 1
    assert run(preview["manifest"])["calls"] == 1
    with data.begin() as db:
        review = db.scalars(select(ReviewInstance)).one()
        assert review.ai_score == 76 and review.model_config_version == "v2"
        assert review.content_fingerprint and "合成测试" not in str(review.dimensions)
        assert db.get(BIDirtyNode, "a") and db.scalars(select(ReviewJob)).one().status == "succeeded"
        assert review.created_at.date() == utcnow().date()
        rows, _ = bi_projection._projection_rows(db, ["a"], None)
        assert rows["a"]["quality"]["month"] == "2026-11"
        db.delete(db.get(BIFileFact, "a"))
        db.flush()
        bi_projection.apply_projections(db, rows)
        parts, missing = _rd_month_parts(db, {"2026-11"}, {"a"})
        assert not missing and parts["rd-month/2026-11"]["scoreSum"] == "76.0000"
        assert parts["rd-month/2026-11"]["sample"] == dict(
            departmentCount=7, coveredDepartments=1, minimumPerDepartment=0, pendingReviews=0)
        assert parts["rd-month/2026-11"]["scoredDocumentCount"] == 1
        legacy = bi_export._latest_review_subquery({"a"})
        assert bi_export._review_qualities_by_month(db, legacy)["2026-11"]["averageAiScore"] == 76
        from app import main, metrics
        results = main.reviews_list(verdict="", month="2026-11", offset=0, limit=10, db=db)
        assert results["items"][0]["upload_month"] == "2026-11"
        assert metrics._latest_review_scores_by_period(db, "month", "2026") == {"2026-11": (76, 1)}
        db.add(ReviewInstance(review_instance_id="next", node_id="a", ai_score=90, verdict="pass",
                              review_scope="full_content", created_at=datetime(2040, 1, 1, tzinfo=timezone.utc)))
        db.flush()
        rows, _ = bi_projection._projection_rows(db, ["a"], None)
        assert rows["a"]["quality"]["month"] == "2040-01"


@pytest.mark.parametrize("mode", ["missing", "sensitive", "timeout", "changed", "skip", "budget"])
def test_no_false_scores(data, monkeypatch, mode):
    if mode in {"missing", "sensitive"}:
        async def empty(*args, **kwargs):
            return ("机密" * 100 if mode == "sensitive" else ""), "extract_incomplete"
        monkeypatch.setattr(sample, "fetch_document_content", empty)
    if mode == "budget":
        monkeypatch.setattr(sample, "MAX_TOKENS", 10)

    async def complete(*args, **kwargs):
        if mode == "timeout":
            raise PilotModelError("model_transport_failed", billed_unknown=True)
        if mode == "changed":
            with data.begin() as db:
                db.get(Document, "a").source_updated_at = "2026-11-10"
        return response(skip=mode == "skip")

    monkeypatch.setattr(sample.NeoFlowChat, "complete", complete)
    result = run(run()["manifest"])
    assert not result["scored"] and result["pending"] == int(mode == "timeout")
    if mode in {"budget", "missing", "sensitive"}:
        assert result["calls"] == 0
    if mode == "timeout":
        with pytest.raises(sample.PilotError):
            run(run()["manifest"])
    with data() as db:
        assert not db.scalar(select(ReviewInstance))
        assert db.scalar(select(ReviewJob)).status in ("skipped", "failed")
