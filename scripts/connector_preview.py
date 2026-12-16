"""Loopback-only UI sandbox. No external credentials, workers or real data."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
preview = ROOT / "runtime" / "connector-preview"
preview.mkdir(parents=True, exist_ok=True)
os.chdir(preview)
for key in list(os.environ):
    if key.startswith(("KG_", "DINGTALK_", "BI_CENTER_")):
        os.environ.pop(key)
os.environ.update(KG_DATABASE_URL="sqlite:///./sandbox-v2.db", KG_DEMO_MODE="true",
                  KG_READ_CACHE_ENABLED="false", KG_AUTH_ENABLED="false",
                  KG_SEARCH_INDEX_ENABLED="true", KG_OPEN_SEARCH_ENABLED="true",
                  KG_DEFAULT_ACTOR="本地预览", KG_REVIEW_ENABLED="false", KG_NOTIFY_ENABLED="false")

from app.db import DirectoryRoot, Document, SessionLocal, Workspace, init_db
from app.main import app
from app.connector_access import Connector
from app.search_index import advance
from app.service import seed_demo
import uvicorn


def seed(db):
    if db.get(Workspace, "sample-hub"):
        return
    for key, title, owner in [
        ("sample-hub", "D-终端研发知识库", "终端研发部"),
        ("sample-qa", "P-产品验证与交付", "测试部"),
        ("sample-platform", "D-平台技术中心", "平台研发部"),
        ("sample-personal", "I-个人工作记录", "个人"),
    ]:
        db.add(Workspace(workspace_id=key, name=title, owner_department_name=owner))
        db.add(DirectoryRoot(workspace_id=key, node_id=key + "-root"))
    db.flush()
    for ws, node, title, parent in [
        ("hub", "kits", "产品资料", ""), ("hub", "firmware", "固件升级", "kits"),
        ("hub", "guide", "固件升级操作手册.pdf", "firmware"), ("hub", "rollback", "异常恢复指南.docx", "firmware"),
        ("hub", "pending", "固件升级兼容清单.xlsx", None), ("hub", "archive", "机密资料", ""),
        ("hub", "internal", "固件升级风险说明.pdf", "archive"),
        ("qa", "qa-kit", "固件升级验证", ""), ("qa", "cases", "V3.2 测试用例.xlsx", "qa-kit"),
        ("qa", "report", "回归测试报告.pdf", "qa-kit"),
        ("platform", "dev", "工程规范", ""), ("platform", "api", "固件升级接口说明.md", "dev"),
        ("personal", "personal", "固件升级学习记录.md", ""),
        *[("platform", f"ref-{i}", f"服务接入指南 {i:02d}.md", "dev") for i in range(1, 35)],
    ]:
        workspace = "sample-" + ws
        idx = 16 - len(node) % 15
        folder = "." not in title
        db.add(Document(node_id=node, name=title, workspace_id=workspace,
                        parent_node_id=(parent or workspace+"-root") if parent is not None else "",
                        is_folder=folder, directory_pending=parent is None, size=0 if folder else 2048 * idx,
                        source_created_at=f"2026-12-{idx:02d}", source_updated_at="2026-12-16",
                        extension="" if folder else title.rsplit(".", 1)[-1], uploader_name="示例成员"))
    db.add(Connector(id="000000000000000000000000", name="产品资料助手 · 示例", workspaces=["sample-hub", "sample-qa"],
                     scopes=["search", "detail"], digest="", qps=2, enabled=False))


if __name__ == "__main__":
    init_db()
    with SessionLocal() as db:
        seed_demo(db)
        seed(db)
        db.commit()
    with SessionLocal.begin() as db:
        advance(db)
    uvicorn.run(app, host="127.0.0.1", port=39024, access_log=False)
