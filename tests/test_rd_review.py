import asyncio
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import auth, rd_review as pilot
from app.config import Settings
from app.content import MAX_CHARS, extract_complete_text
from app.db import Base, Document, EmployeeOrgMonth, ModelConfig, ReviewInstance, Workspace, WorkspaceRole, utcnow
from app.integrations import DingtalkClient, IntegrationError
from app.main import app
from app.rd_review_db import RDPilotCall, RDPilotSample
from app.rd_review_model import Completion, HAIKU_55, HaikuConfig, NeoFlowHaiku, PilotModelError, UTF8_ESTIMATE, Usage, evaluate
from app.rd_review_rubric import metadata_hint, score


def assessment():
    return [["met", "supported", 1] for _ in range(8)]


@pytest.fixture()
def store(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'pilot.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(pilot, "SessionLocal", sessions)
    now = utcnow()
    document_day = (now - timedelta(minutes=2)).astimezone(pilot.CST)
    with sessions() as db:
        for month in {document_day.strftime("%Y-%m"), now.astimezone(pilot.CST).strftime("%Y-%m")}:
            for n in range(7):
                db.add(EmployeeOrgMonth(month=month, employee_key=f"synthetic-{n}", details_ready=True,
                                        department_name=f"部门{n}", is_rd_system=True, directory_version="d1", policy_version="p1"))
        for level in ("D", "I"):
            db.add(Workspace(workspace_id=level, name=f"{level}-测试库", owner_department_name="部门0",
                             is_active=True, metadata_confirmed_at=now))
            db.add(Document(node_id=level, workspace_id=level, name="测试操作手册", extension="adoc",
                            source_created_at=document_day.isoformat(), source_updated_at=document_day.isoformat(),
                            uploader_key="synthetic-author"))
        db.add(Document(node_id="D-registry", workspace_id="D", name="原始明细", extension="adoc",
                        source_created_at=document_day.isoformat(), source_updated_at=document_day.isoformat()))
        db.add(ModelConfig(name="synthetic", model_name="old-model", version="store-1", enabled=True,
                           base_url="https://neoflow.neo-net.com/api/v1", api_key="synthetic-fixture"))
        db.add_all(WorkspaceRole(workspace_id="D", employee_key=p, role="reviewer") for p in ("one", "two", "judge"))
        db.commit()
    yield sessions
    engine.dispose()


def draft(db, nodes=("D",), mode="recent"):
    return pilot.make_draft(db, node_ids=list(nodes), model_id="anthropic/claude-haiku-example", token_cap=14000,
                            attempt_cap=4, request_key="request-1", actor="synthetic-manager", sample_mode=mode)


def approved(db, nodes=("D",), mode="recent"):
    batch = draft(db, nodes, mode)
    return pilot.approve(db, batch.id, batch.manifest_hash, "synthetic-manager", "approval-1")


def test_genre_exceptions_critical_math_and_complete_extraction():
    assert metadata_hint("接口协议", "研发资料") == "接口与数据契约"
    assert metadata_hint("部署回滚方案", "已发布") == "部署变更与回滚"
    assert metadata_hint("操作手册", "保密协议") == "合同法务"
    assert not metadata_hint("草稿测试用例", "研发资料")
    values = assessment()
    values[3] = ["missing", "missing", 0]
    result = score("部署变更与回滚", values, "missing", max_position=1)
    assert result["score"] == 85 and result["suggestion"] == "manual_review"
    with pytest.raises(ValueError):
        score("操作手册", assessment(), "present", max_position=0)
    assert extract_complete_text("txt", b"a" * MAX_CHARS) == ""
    assert extract_complete_text("txt", "合成文本".encode()) == "合成文本"


def test_recent_scope_approval_idempotency_and_frozen_version(store):
    with store() as db:
        items = pilot.recent_candidates(db, Settings(), limit=20)["items"]
        assert [r["nodeId"] for r in items] == ["D"]
        batch = draft(db)
        assert draft(db).id == batch.id
        with pytest.raises(pilot.PilotError, match="pilot_manifest_mismatch"):
            pilot.approve(db, batch.id, "wrong", "manager", "test")
        db.rollback()
        db.get(Document, "D").name = "后来修改的操作手册"
        db.commit()
        with pytest.raises(pilot.PilotError, match="approved_document_changed"):
            pilot.approve(db, batch.id, batch.manifest_hash, "manager", "test")


def test_recent_candidates_advance_across_filtered_pages(store):
    with store() as db:
        doc = db.get(Document, "D")
        newest = (utcnow() - timedelta(minutes=1)).astimezone(pilot.CST).isoformat()
        db.add_all(Document(node_id=f"synthetic-ignored-{i:03d}", workspace_id=doc.workspace_id,
                            name="无明确用途", extension="adoc", source_created_at=newest, source_updated_at=newest)
                   for i in range(80))
        db.commit()
        result = pilot.recent_candidates(db, Settings(), limit=1)
        assert [item["nodeId"] for item in result["items"]] == ["D"]
        assert result["checked"] > 75
        assert pilot.recent_candidates(db, Settings(), limit=1, before=result["before"])["items"] == []


def test_missing_haiku_in_catalog_blocks_before_any_generation():
    calls = []

    def handle(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"data": [{"id": "openai/gpt-6-luna"}]})

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            model = NeoFlowHaiku(HaikuConfig("https://neoflow.neo-net.com/api/v1", "anthropic/haiku-example", "fixture"), client)
            with pytest.raises(PilotModelError, match="haiku_not_in_application_catalog"):
                await model.check_capability()

    asyncio.run(check())
    assert calls == ["/api/v1/models"]


@pytest.mark.parametrize("http_status", [404, 429])
def test_haiku_55_uses_local_reservation_only_if_count_endpoint_is_unsupported(http_status):
    import json

    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": HAIKU_55}]})
        if request.url.path.endswith("/count_tokens"):
            return httpx.Response(http_status)
        assert json.loads(request.content)["max_tokens"] == 8
        return httpx.Response(200, json={"usage": {"prompt_tokens": 2048, "completion_tokens": 8, "total_tokens": 2056},
                                         "choices": [{"finish_reason": "length", "message": {"content": "1 2 3"}}]})

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False, verify=False) as client:
            config = HaikuConfig("https://neoflow.neo-net.com/api/v1", HAIKU_55, "fixture")
            model = NeoFlowHaiku(config, client)
            if http_status == 429:
                with pytest.raises(PilotModelError, match="model_rate_limited"):
                    await model.check_capability()
                return
            _, usage = await model.check_capability()
            assert model.input_meter == UTF8_ESTIMATE and usage.total_tokens == 2056
            run_model = NeoFlowHaiku(config, client, input_meter=model.input_meter)
            assert await run_model.reserve_input([{"content": "短文"}]) > 6
            with pytest.raises(PilotModelError, match="input_over_limit"):
                await run_model.reserve_input([{"content": "长" * 2000}])

    asyncio.run(check())
    expected = ["/api/v1/models", "/api/v1/messages/count_tokens"]
    if http_status == 404:
        expected.append("/api/v1/chat/completions")
    assert calls == expected


@pytest.mark.parametrize(("current_content", "valid_checks"), [(False, True), (True, True), (True, False)])
def test_pair_uses_one_ephemeral_body_and_only_pilot_results(store, monkeypatch, current_content, valid_checks):
    import json

    preflight, counted, downloads = [], [], []

    async def upstream(*_):
        preflight.append("version")

    async def fetch(*_, complete):
        assert complete
        downloads.append("body")
        return "合成操作步骤", "synthetic"

    class Model:
        async def reserve_input(self, messages):
            assert "合成操作步骤" in messages[1]["content"]
            counted.append("count")
            return 256

        async def complete(self, messages, *, structured):
            assert len(counted) == 2
            value = {"checks": assessment(), "critical": "present"} if valid_checks else {}
            if not structured:
                value = {"genre": "操作手册", "score": 80}
            return Completion(json.dumps(value), "stop", Usage(100, 20, 120), "", 3)

    monkeypatch.setattr(pilot, "_check_upstream", upstream)
    monkeypatch.setattr(pilot, "fetch_document_content", fetch)
    with store() as db:
        batch = approved(db, ("D", "D-registry"), "comparison")
        # A live edit to scoring parameters must not change the approved comparison.
        monkeypatch.setattr(pilot, "resolve_rule_config", lambda *_: pytest.fail("frozen rules were reloaded"))
        with pytest.raises(pilot.PilotError, match="pilot_execution_disabled"):
            pilot.start(db, batch.id, batch.manifest_hash)
        pilot.start(db, batch.id, batch.manifest_hash, execution_enabled=True)
        batch_id = batch.id
        claim = pilot._lease(db, batch_id)
        with pytest.raises(pilot.PilotError, match="pilot_worker_already_running"):
            pilot._lease(db, batch_id)
    asyncio.run(pilot.run_one(batch_id, *claim, Model(), Settings(), current_content=current_content))
    with store() as db:
        claim = pilot._lease(db, batch_id)
    asyncio.run(pilot.run_one(batch_id, *claim, Model(), Settings()))
    with store() as db:
        assert pilot._lease(db, batch_id) is None
        report = pilot.report(db, batch_id)
        assert report["state"] == "complete"
        assert report["scoreAverage"] == (100 if valid_checks else None)
        assert report["scored"] == int(valid_checks)
        assert report["comparison"]["pairedModelScores"] == int(valid_checks)
        assert report["usage"]["totalTokens"] == 240
        assert report["counts"] == {"complete": 1, "registry_only": 1}
        assert report["items"][0]["old"]["ruleConfigRef"] == "builtin"
        assert db.scalar(select(func.count(ReviewInstance.review_instance_id))) == 0
        assert db.scalar(select(func.count(RDPilotCall.sample_id))) == 2
        assert preflight == ([] if current_content else ["version", "version"])
        assert downloads == ["body"]
        new = report["items"][0]["new"]
        assert new.get("sourceMode") == ("current" if current_content else None)
        if valid_checks:
            assert new["genreSource"] == "approved"
        else:
            assert new["status"] == "basic_compliance_only" and isinstance(new["basicScore"], int)
            assert new["fallbackReason"] == "missing_check_results" and "score" not in new


def test_new_rule_preserves_conflicts_and_marks_unverified_critical():
    import json

    def grade(payload, hint="操作手册", finish="stop"):
        return evaluate("new", Completion(json.dumps(payload), finish, Usage(100, 20, 120), "", 3),
                        name="合成操作手册", content="合成操作步骤", file_class="text", rule_config={},
                        genre_hint=hint, positions=1)

    mismatch = grade({"genre": "管理制度", "checks": assessment()})
    assert mismatch["status"] == "classification_pending" and mismatch["genre"] == "规范制度"
    registry = grade({"genre": "参考资料", "checks": assessment()})
    assert registry["status"] == "classification_pending" and registry["tier"] == "D"
    generic = grade({"genre": "未收录文体", "checks": assessment()}, hint="")
    assert generic["score"] == 100 and generic["genre"] == "其他工程知识" and generic["genreSource"] == "general"
    assert generic["critical"] == "unverified" and generic["suggestion"] == "manual_review"
    numeric_strings = grade({"checks": [["partial", "incomplete", "1"]] * 8, "critical": "present"})
    assert numeric_strings["score"] == 50 and numeric_strings["checks"][0][2] == 1
    incomplete = grade({"checks": assessment()}, finish="length")
    assert incomplete["status"] == "basic_compliance_only" and incomplete["fallbackReason"] == "model_output_incomplete"
    invalid = grade({"checks": [["met", "supported", "2"]] * 8})
    assert invalid["status"] == "basic_compliance_only" and invalid["fallbackReason"] == "invalid_check_results"


def test_new_haiku_review_preserves_budget_and_requests_json_without_reasoning():
    import json

    def handle(request):
        body = json.loads(request.content)
        assert body["max_tokens"] == 1000 and body["reasoning"] == {"enabled": False}
        assert body["response_format"] == {"type": "json_object"}
        return httpx.Response(200, json={"usage": {"prompt_tokens": 100, "completion_tokens": 4, "total_tokens": 104},
                                         "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]})

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False, verify=False) as client:
            model = NeoFlowHaiku(HaikuConfig("https://neoflow.neo-net.com/api/v1", HAIKU_55, "fixture"), client)
            result = await model.complete([{"role": "user", "content": "synthetic"}], structured=True)
            assert result.finish_reason == "stop" and result.usage.total_tokens == 104

    asyncio.run(check())


def test_uncertain_charges_stop_resume_and_never_retry(store, monkeypatch):
    async def upstream(*_):
        return None

    async def fetch(*_, **__):
        return "合成演练内容", "synthetic"

    class Model:
        async def reserve_input(self, messages):
            return 256

        async def complete(self, messages, *, structured):
            raise PilotModelError("model_transport_failed", billed_unknown=True)

    monkeypatch.setattr(pilot, "_check_upstream", upstream)
    monkeypatch.setattr(pilot, "fetch_document_content", fetch)
    with store() as db:
        batch = approved(db)
        pilot.start(db, batch.id, batch.manifest_hash, execution_enabled=True)
        batch_id, manifest = batch.id, batch.manifest_hash
        claim = pilot._lease(db, batch_id)
    asyncio.run(pilot.run_one(batch_id, *claim, Model(), Settings()))
    with store() as db:
        state = pilot.report(db, batch_id)
        assert state["state"] == "paused" and state["usage"]["attempts"] == 1
        assert state["usage"]["unsettledTokens"] == 1256
        with pytest.raises(pilot.PilotError, match="pilot_usage_unreconciled"):
            pilot.start(db, batch_id, manifest, execution_enabled=True)


def test_human_double_blind_independent_result(store):
    with store() as db:
        batch = approved(db)
        sample = db.scalar(select(RDPilotSample).where(RDPilotSample.batch_id == batch.id))
        pilot.assign(db, batch.id, sample.id, ["one", "two"], "judge")
        with pytest.raises(pilot.PilotError, match="not_assigned"):
            pilot.submit_assessment(db, batch.id, sample.id, "other", sample.node_version, "操作手册", assessment(), "present")
        db.rollback()
        pilot.submit_assessment(db, batch.id, sample.id, "one", sample.node_version, "操作手册", assessment(), "present")
        assert pilot.reference(db, sample) == (None, False)
        pilot.submit_assessment(db, batch.id, sample.id, "two", sample.node_version, "操作手册", assessment(), "missing")
        assert pilot.reference(db, sample) == (None, True)
        pilot.submit_assessment(db, batch.id, sample.id, "judge", sample.node_version, "操作手册", assessment(), "present", adjudicate=True)
        assert pilot.reference(db, sample)[0]["score"] == 100


def test_metadata_read_routes_auth_and_manual_notification_closed(monkeypatch):
    monkeypatch.setattr(auth, "get_settings", lambda: Settings(auth_enabled=True))
    client = TestClient(app)
    assert client.get("/api/v1/review-pilots").status_code == 401
    assert client.get("/review-pilots.html").status_code == 200
    with pytest.raises(IntegrationError, match="消息通知已关闭"):
        asyncio.run(DingtalkClient(Settings(notify_enabled=False)).send_robot_markdown(["test"], "test", "test"))
