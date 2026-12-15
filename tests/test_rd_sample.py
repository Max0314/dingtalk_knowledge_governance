import asyncio
from datetime import datetime, timezone
import json

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import bi_export, bi_projection, rd_sample as sample
from app.bi_materialize import _rd_month_parts
from app.bi_models import BIDirtyNode, BIFileFact
from app.config import Settings
from app.db import Base, Document, EmployeeOrgMonth, ModelConfig, ReviewInstance, ReviewJob, Workspace, utcnow
from app.rd_review_model import Completion, FLASH_LATEST, HaikuConfig, PilotModelError, Usage
from app.rd_sample_score import evaluate, prompt


def response(rows=None, **kw):
    fields = {"checks": rows or [["met", "supported", 1]] * 8, "critical": "present", **kw}
    return Completion(json.dumps(fields), "stop", Usage(400, 106, 506), "digest", 20)


def test_grading_and_evidence():
    with pytest.raises(PilotModelError):
        HaikuConfig("https://neoflow-cn.neo-net.com/api/v1", FLASH_LATEST, "synthetic")
    checks = [["met", "supported", 1] for _ in range(8)]
    checks[0] = checks[6] = ["partial", "incomplete", 1]
    grade = evaluate(response(checks, critical="missing", text="private"), "测试报告", 1)
    assert grade["ai_score"] == 88.75 and grade["verdict"] == "manual_review"
    assert "private" not in str(grade)
    with pytest.raises(ValueError):
        evaluate(response(checks, genre="合同法务"), "测试报告", 1)
    for row in (["met", "supported", 2], ["partial", "inapplicable", 1], ["missing", "supported", 0]):
        checks[0] = row
        with pytest.raises(ValueError):
            evaluate(response(checks), "测试报告", 1)
    with pytest.raises(ValueError):
        prompt("字" * 25000, "方案设计")


@pytest.fixture
def data(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'sample.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False)
    s = Settings(_env_file=None, metadata_only=True, review_enabled=False, notify_enabled=False,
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
        return "合成测试的结果与记录。" * 16, "test"

    monkeypatch.setattr(sample.NeoFlowChat, "catalogue_row", catalog)
    monkeypatch.setattr(sample.DingtalkClient, "search_dentries", lookup)
    monkeypatch.setattr(sample, "fetch_document_content", content)
    yield sessions
    engine.dispose()


def run(manifest=None):
    return asyncio.run(sample.execute("2026-11", node_scope=True, approved=manifest))


def test_approved_real_flow_with_synthetic_transport(data, monkeypatch):
    async def complete(self, messages, **kw):
        assert kw["structured"] and self.config.model_id == FLASH_LATEST
        return response([["met", "supported", 1]] * 7 + [["missing", "missing", 0]])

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
        assert review.ai_score == 95 and review.model_config_version == "v2"
        assert review.content_fingerprint and "合成测试" not in str(review.dimensions)
        assert db.get(BIDirtyNode, "a") and db.scalars(select(ReviewJob)).one().status == "succeeded"
        assert review.created_at.date() == utcnow().date()
        rows, _ = bi_projection._projection_rows(db, ["a"], None)
        assert rows["a"]["quality"]["month"] == "2026-11"
        db.delete(db.get(BIFileFact, "a"))
        db.flush()
        bi_projection.apply_projections(db, rows)
        parts, missing = _rd_month_parts(db, {"2026-11"}, {"a"})
        assert not missing and parts["rd-month/2026-11"]["scoreSum"] == "95.0000"
        assert parts["rd-month/2026-11"]["scoredDocumentCount"] == 1
        legacy = bi_export._latest_review_subquery({"a"})
        assert bi_export._review_qualities_by_month(db, legacy)["2026-11"]["averageAiScore"] == 95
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
