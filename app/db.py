import time
import hashlib
import uuid
from datetime import datetime, timezone
from pathlib import Path
from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint, create_engine, func, case
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.dialects.mysql import DATETIME as MySQLDateTime
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker
from .config import get_settings
from .rd_review_rubric import HELD_SCORE_VERSIONS, SAMPLE_TRIGGER, UPLOAD_MONTH_VERSIONS


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def id_string(length: int = 128):
    """Case-sensitive string type for external identifiers.

    DingTalk node/workspace ids are case-sensitive random strings; under
    MySQL's default *_ci collation, ids differing only in case collide (the
    2026-08 full scan contained 10 such pairs). SQLite keeps the plain type
    because it does not know MySQL collation names.
    """
    return String(length).with_variant(String(length, collation="utf8mb4_bin"), "mysql")


class Base(DeclarativeBase):
    pass


class ByteSize:
    """Exact 64-bit sizes with an instant-add, no-backfill legacy fallback."""
    _legacy_size: Mapped[int] = mapped_column('size', Integer, default=0)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    @hybrid_property
    def size(self):
        return (self.size_bytes or 0) if self._legacy_size == -1 else (self._legacy_size or 0)

    @size.inplace.setter
    def _set_size(self, value):
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2**63-1:
            raise ValueError('invalid_byte_size')
        large = value > 2**31-1
        self.size_bytes = value if large else None
        # -1 is an unambiguous extended-size marker. Old writers replacing it
        # with any legitimate nonnegative size cannot leave a stale new value
        # shadowing their update, including a transition to an empty file.
        self._legacy_size = -1 if large else value

    @size.inplace.expression
    @classmethod
    def _size_expression(cls):
        return case((cls._legacy_size == -1, func.coalesce(cls.size_bytes, 0)), else_=cls._legacy_size).label('size')


class Workspace(Base):
    __tablename__ = "workspaces"
    workspace_id: Mapped[str] = mapped_column(id_string(), primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(String(1024), default="")
    source_created_at: Mapped[str] = mapped_column(String(64), default="")
    source_updated_at: Mapped[str] = mapped_column(String(64), default="")
    creator_key: Mapped[str] = mapped_column(id_string(), default="")
    owner_department_id: Mapped[str] = mapped_column(String(128), default="")
    owner_department_name: Mapped[str] = mapped_column(String(255), default="未映射")
    owner_biz_group_name: Mapped[str] = mapped_column(String(255), default="未映射")
    # Set only by a COMPLETE seed walk. Inferring "already seeded" from a
    # non-empty mirror mistakes an interrupted seed for done and floods the
    # review queue with stock files on the next walk.
    watch_seeded: Mapped[bool] = mapped_column(Boolean, default=False)
    # False = 当前不可见（连续两次探测缺席/404，如已删除或失权的库）：退出
    # 补种集合、知识库列表与当前统计，历史数据保留；恢复可见后自动回归。
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # 连续缺席计数（整轮全量没见到 / 详情+列表都 404 各计一次）；见到即清零。
    # 两次才判不可见——单次列表不完整不能误停正常库（codex 第八轮 P1）。
    unreachable_misses: Mapped[int] = mapped_column(Integer, default=0)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    metadata_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    documents: Mapped[list["Document"]] = relationship(back_populates="workspace")


class WorkspaceRole(Base):
    __tablename__ = "workspace_roles"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.workspace_id"), index=True)
    employee_key: Mapped[str] = mapped_column(id_string(), index=True)
    role: Mapped[str] = mapped_column(String(32))  # administrator | reviewer
    display_name: Mapped[str] = mapped_column(String(128), default="")


class Document(ByteSize, Base):
    __tablename__ = "documents"
    __table_args__ = (
        Index("ix_documents_storage_dentry_id", "storage_dentry_id"),
        # Unified-file listing: current rows are filtered by both flags and
        # paged newest-first. Without this composite index MySQL filesorts the
        # whole live mirror (~153k rows) for every page.
        Index("ix_documents_current_created", "is_folder", "is_deleted", "source_created_at", "node_id"),
        Index("ix_documents_current_cover", "is_folder", "is_deleted", "source_created_at", "node_id", "workspace_id"),
    )
    node_id: Mapped[str] = mapped_column(id_string(), primary_key=True)
    source_creator_key: Mapped[str | None] = mapped_column(id_string(), nullable=True)
    source_creator_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    metadata_applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.workspace_id"), index=True)
    # 目录架构：walk 遍历时可直接得到父节点；审计直建的文档先记 path、
    # 置 directory_pending，父节点由每月目录校准补准。
    parent_node_id: Mapped[str] = mapped_column(id_string(), default="")
    path: Mapped[str] = mapped_column(String(1024), default="")
    directory_pending: Mapped[bool] = mapped_column(Boolean, default=False)
    name: Mapped[str] = mapped_column(String(512))
    category: Mapped[str] = mapped_column(String(64), default="")
    extension: Mapped[str] = mapped_column(String(32), default="")
    url: Mapped[str] = mapped_column(String(1024), default="")
    word_count: Mapped[int] = mapped_column(Integer, default=0)
    is_folder: Mapped[bool] = mapped_column(Boolean, default=False)
    source_created_at: Mapped[str] = mapped_column(String(64), default="")
    source_updated_at: Mapped[str] = mapped_column(String(64), default="")
    uploader_key: Mapped[str] = mapped_column(id_string(), default="")
    uploader_name: Mapped[str] = mapped_column(String(128), default="未映射")
    department_name: Mapped[str] = mapped_column(String(255), default="未映射")
    biz_group_name: Mapped[str] = mapped_column(String(255), default="未映射")
    org_matched: Mapped[bool] = mapped_column(Boolean, default=False)
    content_fingerprint: Mapped[str] = mapped_column(String(128), default="")
    discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    # Consecutive complete watcher walks that failed to see this node; the
    # watcher soft-deletes at the configured threshold and resets on sight.
    watch_misses: Mapped[int] = mapped_column(Integer, default=0)
    # Asset class from app.fileclass (document/sheet/image/engineering/...).
    # Only configured classes enter the review queue automatically.
    file_class: Mapped[str] = mapped_column(String(32), default="", index=True)
    # 最近一次判定的文体与依据（app.genre）。缓存在文档行上，便于看板按文体
    # 切片，也让"仅登记"文档在不产生评审实例的情况下仍可见分类结果。
    genre: Mapped[str] = mapped_column(String(32), default="", index=True)
    genre_source: Mapped[str] = mapped_column(String(16), default="")
    # Numeric storage dentry id (== the audit trail's bizId for the upload
    # event — verified by cross-download 2026-08-12). The download API only
    # accepts this numeric form; empty means no event seen yet.
    storage_dentry_id: Mapped[str] = mapped_column(String(64), default="")
    # 修改合并窗（2026-08-14 定稿）：正文修改事件只置脏与到期时间，收割器
    # 到点合并评一次；dirty_since + 6h 封顶防止持续编辑永不评审。带索引：
    # 收割查询按到期筛选+排序，绝大多数行为 NULL。
    review_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    dirty_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 最近一次操作人（审计事件）；绝不覆盖 uploader_key——通知归属属于上传人。
    last_modifier_key: Mapped[str] = mapped_column(id_string(), default="")
    workspace: Mapped[Workspace] = relationship(back_populates="documents")
    reviews: Mapped[list["ReviewInstance"]] = relationship(back_populates="document")


class ReviewInstance(Base):
    __tablename__ = "review_instances"
    __table_args__ = (Index("ix_review_instances_node_created", "node_id", "created_at"),
                      Index("ix_review_instances_fingerprint_scope", "content_fingerprint", "review_scope"))
    review_instance_id: Mapped[str] = mapped_column(id_string(64), primary_key=True)
    node_id: Mapped[str] = mapped_column(ForeignKey("documents.node_id"), index=True)
    ai_score: Mapped[float] = mapped_column(Float)
    verdict: Mapped[str] = mapped_column(String(32))
    review_scope: Mapped[str] = mapped_column(String(32))  # full_content | metadata_only
    rule_version: Mapped[str] = mapped_column(String(32), default="V1.1")
    # Which parameter set scored this instance: "builtin"、"global@v3" or
    # "department:研发中心@v2" — reviews stay traceable across rule edits.
    rule_config_ref: Mapped[str] = mapped_column(String(160), default="")
    model_config_version: Mapped[str] = mapped_column(String(64), default="rule-engine")
    # 文体与档位决定了本次用哪套维度和严格度，属于评分口径的一部分，
    # 必须随不可变实例留痕；genre_source 记录凭什么判的（model/filename/default）。
    genre: Mapped[str] = mapped_column(String(32), default="")
    genre_source: Mapped[str] = mapped_column(String(16), default="")
    tier: Mapped[str] = mapped_column(String(4), default="")
    trigger: Mapped[str] = mapped_column(String(32), default="manual")
    content_fingerprint: Mapped[str] = mapped_column(String(128), default="")
    dimensions: Mapped[dict] = mapped_column(JSON, default=dict)
    findings: Mapped[list] = mapped_column(JSON, default=list)
    # Why the body was unavailable when scope is metadata_only
    # (no_numeric_id / unsupported / too_large / disabled / fetch_failed:*).
    content_note: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    document: Mapped[Document] = relationship(back_populates="reviews")

    @hybrid_property
    def formal_score(self):
        if self.trigger == SAMPLE_TRIGGER and self.rule_version in HELD_SCORE_VERSIONS and self.verdict == "manual_review":
            return None
        return self.ai_score

    @formal_score.expression
    def formal_score(cls):
        held = ((cls.trigger == SAMPLE_TRIGGER) & cls.rule_version.in_(HELD_SCORE_VERSIONS)
                & (cls.verdict == "manual_review"))
        return case((held, None), else_=cls.ai_score)

    @hybrid_property
    def sample_month(self):
        if self.trigger == SAMPLE_TRIGGER and self.rule_version in UPLOAD_MONTH_VERSIONS:
            return self.rule_config_ref[:7]
        return None

    @sample_month.expression
    def sample_month(cls):
        sample = (cls.trigger == SAMPLE_TRIGGER) & cls.rule_version.in_(UPLOAD_MONTH_VERSIONS)
        return case((sample, func.substr(cls.rule_config_ref, 1, 7)))


class ReviewDecision(Base):
    __tablename__ = "review_decisions"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    review_instance_id: Mapped[str] = mapped_column(ForeignKey("review_instances.review_instance_id"), index=True)
    decision: Mapped[str] = mapped_column(String(32))
    comment: Mapped[str] = mapped_column(Text, default="")
    reviewer_key: Mapped[str] = mapped_column(id_string())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReviewJob(Base):
    __tablename__ = "review_jobs"
    job_id: Mapped[str] = mapped_column(id_string(64), primary_key=True)
    node_id: Mapped[str] = mapped_column(ForeignKey("documents.node_id"), index=True)
    trigger: Mapped[str] = mapped_column(String(32), default="manual")
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    requested_by: Mapped[str] = mapped_column(String(128), default="")
    result_review_instance_id: Mapped[str] = mapped_column(String(64), default="")
    error_code: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Atomic claim and a bounded lease prevent another process's boot sweep
    # from replaying a running review. Existing legacy jobs have no lease.
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReadCacheEntry(Base):
    """Rebuildable metadata responses, never document bodies or credentials."""
    __tablename__ = "read_cache_entries"
    cache_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    endpoint: Mapped[str] = mapped_column(String(128))
    parameters: Mapped[dict] = mapped_column(JSON, default=dict)
    payload: Mapped[dict | list | None] = mapped_column(JSON, nullable=True)
    generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_owner: Mapped[str] = mapped_column(String(64), default="")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SyncRun(Base):
    __tablename__ = "sync_runs"
    run_id: Mapped[str] = mapped_column(id_string(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(32), index=True)
    mode: Mapped[str] = mapped_column(String(32), default="incremental")
    # Which workspace a watch run walked, and the failure detail — without
    # these a failed run cannot be attributed (2026-08-13 finding).
    workspace_id: Mapped[str] = mapped_column(id_string(), default="")
    workspace_name: Mapped[str] = mapped_column(String(255), default="")
    error_detail: Mapped[str] = mapped_column(String(512), default="")
    workspaces_seen: Mapped[int] = mapped_column(Integer, default=0)
    documents_seen: Mapped[int] = mapped_column(Integer, default=0)
    documents_new: Mapped[int] = mapped_column(Integer, default=0)
    documents_changed: Mapped[int] = mapped_column(Integer, default=0)
    error_code: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    collection_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ModelConfig(Base):
    __tablename__ = "model_configs"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    provider: Mapped[str] = mapped_column(String(64), default="openai_compatible")
    base_url: Mapped[str] = mapped_column(String(1024), default="")
    model_name: Mapped[str] = mapped_column(String(255), default="")
    # Stored key (operator decision 2026-08-07). Never returned in full by any
    # API — reads expose only a masked tail. Empty means fall back to the env
    # variable named below.
    api_key: Mapped[str] = mapped_column(Text, default="")
    api_key_env_name: Mapped[str] = mapped_column(String(128), default="KG_MODEL_API_KEY")
    temperature: Mapped[float | None] = mapped_column(Float, nullable=True)
    thinking_mode: Mapped[str] = mapped_column(String(16), default="")  # "" | on | off
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=30)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    version: Mapped[str] = mapped_column(String(64), default="v1")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ModelConfigHistory(Base):
    """Every save keeps the previous state, so any config can be rolled back."""
    __tablename__ = "model_config_history"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    config_id: Mapped[int] = mapped_column(Integer, index=True)
    action: Mapped[str] = mapped_column(String(32), default="update")  # create | update | rollback
    snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    saved_by: Mapped[str] = mapped_column(String(128), default="")
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ScoringRuleConfig(Base):
    """Parameter overrides for the V1.1 rule engine (app.scoring.RULE_CATALOG).

    One row with scope="global" is the org default; scope="department" rows are
    full independent copies keyed by the bi_center 一级部门名称 — an uploader's
    department picks its row at review time, falling back to global, then to
    builtin defaults. ``config`` stores a complete effective_config() dict so a
    later change to the global row never silently shifts a department's rules.
    ``editors`` ([{"union_id","name"}]) lists who may edit a department row
    besides global admins.
    """
    __tablename__ = "scoring_rule_configs"
    __table_args__ = (UniqueConstraint("scope", "department_name", name="uq_rule_scope_department"),)
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(32), default="global")  # global | department
    department_name: Mapped[str] = mapped_column(String(255), default="")
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    editors: Mapped[list] = mapped_column(JSON, default=list)
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_by: Mapped[str] = mapped_column(String(128), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ScoringRuleConfigHistory(Base):
    """Pre-change snapshots of scoring rule configs, enabling audit and rollback."""
    __tablename__ = "scoring_rule_config_history"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    config_id: Mapped[int] = mapped_column(Integer, index=True)
    action: Mapped[str] = mapped_column(String(32), default="update")  # create | update | rollback | delete
    snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    saved_by: Mapped[str] = mapped_column(String(128), default="")
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class HistoricalSnapshot(Base):
    """An immutable, metadata-only baseline used for historical governance metrics."""
    __tablename__ = "historical_snapshots"
    snapshot_id: Mapped[str] = mapped_column(id_string(64), primary_key=True)
    source: Mapped[str] = mapped_column(String(64), default="dingtalk")
    scope: Mapped[str] = mapped_column(String(128), default="accessible_org_wiki_spaces")
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Shanghai")
    status: Mapped[str] = mapped_column(String(32), default="completed")
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    definition: Mapped[dict] = mapped_column(JSON, default=dict)
    total_file_nodes: Mapped[int] = mapped_column(Integer, default=0)
    created_2025: Mapped[int] = mapped_column(Integer, default=0)
    created_2026: Mapped[int] = mapped_column(Integer, default=0)


class HistoricalFileNode(Base):
    """Metadata only: no document body, attachment bytes, or extracted content."""
    __tablename__ = "historical_file_nodes"
    __table_args__ = (UniqueConstraint("snapshot_id", "workspace_id", "node_id", name="uq_history_snapshot_node"),
                      Index("ix_hfn_snapshot_creator", "snapshot_id", "creator_user_id"),
                      # newest-first paging of the merged document list
                      Index("ix_hfn_snapshot_created", "snapshot_id", "source_created_at"),
                      # /api/v1/files filters one snapshot to file rows, then
                      # pages newest-first before the live anti-join.
                      Index("ix_hfn_snapshot_file_created", "snapshot_id", "node_type", "source_created_at", "node_id"),
                      # anti-join for baseline∪live dedup (metrics aggregation, /api/v1/files)
                      Index("ix_hfn_snapshot_node", "snapshot_id", "node_id"),
                      Index("ix_hfn_file_count_cover", "snapshot_id", "node_type", "node_id", "workspace_id"),
                      Index("ix_hfn_file_page_cover", "snapshot_id", "node_type", "source_created_at", "node_id", "workspace_id"))
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("historical_snapshots.snapshot_id"), index=True)
    workspace_id: Mapped[str] = mapped_column(id_string(), index=True)
    node_id: Mapped[str] = mapped_column(id_string(), index=True)
    parent_node_id: Mapped[str] = mapped_column(id_string(), default="")
    name: Mapped[str] = mapped_column(String(512), default="")
    node_type: Mapped[str] = mapped_column(String(64), default="")
    extension: Mapped[str] = mapped_column(String(32), default="")
    category: Mapped[str] = mapped_column(String(64), default="")
    url: Mapped[str] = mapped_column(String(1024), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    word_count: Mapped[int] = mapped_column(Integer, default=0)
    creator_user_id: Mapped[str] = mapped_column(id_string(), default="")
    modifier_user_id: Mapped[str] = mapped_column(id_string(), default="")
    source_created_at: Mapped[str] = mapped_column(String(64), default="")
    source_updated_at: Mapped[str] = mapped_column(String(64), default="")


class UploaderMonthStat(Base):
    """Pre-aggregated (uploader x workspace x month) file counts.

    Dashboards read ONLY this small table — never the raw node rows — so a
    page load costs a few indexed reads on the shared MySQL, not a scan.
    Rows are rebuilt per workspace when a scan finishes that workspace.
    """
    __tablename__ = "uploader_month_stats"
    __table_args__ = (UniqueConstraint("snapshot_id", "workspace_id", "creator_user_id", "month", name="uq_uploader_ws_month"),)
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    snapshot_id: Mapped[str] = mapped_column(id_string(64), index=True)
    workspace_id: Mapped[str] = mapped_column(id_string(), index=True)
    workspace_name: Mapped[str] = mapped_column(String(255), default="")
    creator_user_id: Mapped[str] = mapped_column(id_string(), index=True)
    month: Mapped[str] = mapped_column(String(7), index=True)
    file_count: Mapped[int] = mapped_column(Integer, default=0)


class EmployeeMap(Base):
    """bi_center identity resolution cache: DingTalk userId -> org attribution."""
    __tablename__ = "employee_map"
    user_id: Mapped[str] = mapped_column(id_string(), primary_key=True)
    employee_key: Mapped[str] = mapped_column(id_string(), default="")
    name: Mapped[str] = mapped_column(String(128), default="")
    department_name: Mapped[str] = mapped_column(String(255), default="")
    biz_group_name: Mapped[str] = mapped_column(String(255), default="")
    matched: Mapped[bool] = mapped_column(Boolean, default=False)
    include_official: Mapped[bool] = mapped_column(Boolean, default=False)
    resolved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class EmployeeOrgMonth(Base):
    """Read-only bi_center monthly organization snapshot cache.

    ``employee_key`` is UnionID.  The R&D-system flag is supplied by
    bi_center; this service deliberately does not copy department-name rules.
    Rows contain organization metadata only, never document content.
    """
    __tablename__ = "employee_org_month_cache"
    __table_args__ = (
        UniqueConstraint("month", "employee_key", name="uq_employee_org_month"),
        Index("ix_employee_org_month_scope", "month", "is_rd_system"),
    )
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    month: Mapped[str] = mapped_column(String(7), index=True)
    employee_key: Mapped[str] = mapped_column(id_string(), index=True)
    employee_name: Mapped[str] = mapped_column(String(128), default="", server_default="")
    details_ready: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0')
    department_name: Mapped[str] = mapped_column(String(255), default="")
    biz_group_name: Mapped[str] = mapped_column(String(255), default="")
    is_rd_system: Mapped[bool] = mapped_column(Boolean, default=False)
    resolved_snapshot_month: Mapped[str] = mapped_column(String(7), default="")
    directory_version: Mapped[str] = mapped_column(String(64), default="")
    policy_version: Mapped[str] = mapped_column(String(64), default="")
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AuthSession(Base):
    """Server-side login sessions. Only the SHA-256 of the cookie token is stored."""
    __tablename__ = "auth_sessions"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    union_id: Mapped[str] = mapped_column(id_string(), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    avatar: Mapped[str] = mapped_column(String(1024), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class StreamEvent(Base):
    """Raw DingTalk push events (Stream mode), kept for processing and audit."""
    __tablename__ = "stream_events"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(128), index=True)
    biz_id: Mapped[str] = mapped_column(String(128), default="")
    payload: Mapped[str] = mapped_column(Text, default="")
    processed: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class FileAuditEvent(ByteSize, Base):
    """Write-type operations from the exclusive audit trail (pillar B CDC)."""
    __tablename__ = "file_audit_events"
    __table_args__ = (
        Index("ux_file_audit_event_key", "event_key", unique=True),
        Index("ix_file_audit_events_biz_id", "biz_id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # bizId is a stable DOCUMENT identity, not an event identity. DingTalk
    # emits creation and rename rows with the same bizId. event_key dedupes
    # overlap pulls while preserving that lifecycle.
    event_key: Mapped[str] = mapped_column(String(64), default=lambda: uuid.uuid4().hex)
    biz_id: Mapped[str] = mapped_column(String(64))
    gmt_create: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"), index=True)
    operator_user_id: Mapped[str] = mapped_column(id_string(), index=True, default="")
    operator_name: Mapped[str] = mapped_column(String(128), default="")
    action: Mapped[str] = mapped_column(String(32), default="")
    action_view: Mapped[str] = mapped_column(String(64), default="", index=True)
    module_view: Mapped[str] = mapped_column(String(64), default="")
    resource: Mapped[str] = mapped_column(String(512), default="")
    extension: Mapped[str] = mapped_column(String(32), default="")
    target_space_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    # Human-readable Wiki workspace name carried by the audit source. Unlike
    # targetSpaceId (an org-wide shared storage scope), this can be resolved
    # exactly against the visible Wiki workspace registry.
    workspace_name: Mapped[str] = mapped_column(String(255), default="", index=True)
    ip_address: Mapped[str] = mapped_column(String(64), default="")
    platform: Mapped[str] = mapped_column(String(32), default="")
    matched_node_id: Mapped[str] = mapped_column(id_string(), default="")  # filled by the future matcher
    # Match confidence: "" (none) / "provisional" (name join — advisory only,
    # never attaches keys: a same-named NEW upload must not be pinned to an
    # old node) / "confirmed" (locator exact node id — authoritative).
    match_status: Mapped[str] = mapped_column(String(16), default="")
    # Terminal outcome when processed: "done" or a dead_letter_* reason —
    # a give-up must be observable, not disguised as success.
    resolution: Mapped[str] = mapped_column(String(32), default="")
    # Fair retry rotation: locator picks the least-recently attempted first.
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    locate_attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_locate_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Retry-window base for dead-letter reopens; received_at stays untouched.
    retry_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processed: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    metadata_applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DirectoryRoot(Base):
    __tablename__ = "kg_directory_roots"
    workspace_id: Mapped[str] = mapped_column(id_string(), primary_key=True)
    node_id: Mapped[str] = mapped_column(id_string())
    cursor: Mapped[dict] = mapped_column(JSON, default=dict)


class BridgePosition(Base):
    """Rotating window over the existing processed, primary-key index."""
    __tablename__ = "kg_bridge_position"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    after_id: Mapped[int] = mapped_column(Integer, default=0)


class MetadataCompensationRun(Base):
    __tablename__ = 'metadata_compensation_runs'
    run_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    since_ms: Mapped[int] = mapped_column(BigInteger)
    until_ms: Mapped[int] = mapped_column(BigInteger)
    max_event_id: Mapped[int] = mapped_column(Integer)
    cursor_id: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(24), default='running', index=True)
    enrolled: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MetadataCompensationItem(Base):
    __tablename__ = 'metadata_compensation_items'
    event_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(String(36), index=True)
    prior_attempts: Mapped[int] = mapped_column(Integer)
    prior_processed: Mapped[bool] = mapped_column(Boolean)
    prior_resolution: Mapped[str] = mapped_column(String(32))
    prior_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MetadataEventWatermark(Base):
    __tablename__ = 'metadata_event_watermarks'
    node_id: Mapped[str] = mapped_column(id_string(), primary_key=True)
    source_event_ms: Mapped[int] = mapped_column(BigInteger)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True).with_variant(MySQLDateTime(fsp=6), 'mysql'))


class WatchPlan(Base):
    """Singleton schedule cursor for org-wide scans. `completed_for` names the
    scan-day (YYYY-MM-DD) whose full walk finished — persisted so a container
    restart during the idle period never re-triggers a whole-org scan."""
    __tablename__ = "watch_plan"
    id: Mapped[int] = mapped_column(primary_key=True)
    completed_for: Mapped[str] = mapped_column(String(10), default="")
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ApiUsage(Base):
    """Atomic reservations before HTTP; no parameters or credentials."""
    __tablename__ = "dingtalk_api_usage"
    period: Mapped[str] = mapped_column(String(24), primary_key=True)
    interface: Mapped[str] = mapped_column(String(64), primary_key=True)
    calls: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ScanCycle(Base):
    __tablename__ = "scan_cycles"
    month: Mapped[str] = mapped_column(String(7), primary_key=True)
    recovery_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    target_workspace_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="running")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ScanTask(Base):
    __tablename__ = "scan_tasks"
    month: Mapped[str] = mapped_column(String(7), primary_key=True)
    recovery_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    workspace_id: Mapped[str] = mapped_column(id_string(), primary_key=True)
    root_node_id: Mapped[str] = mapped_column(id_string(), default="")
    workspace_name: Mapped[str] = mapped_column(String(255), default="")
    status: Mapped[str] = mapped_column(String(32), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    run_id: Mapped[str] = mapped_column(String(64), default="")
    error_code: Mapped[str] = mapped_column(String(64), default="")


class BridgeWalk(Base):
    """Persistent bridge-walk queue: workspaces the audit bridge owes a fast
    targeted walk. Rows survive restarts and per-pass walk budgets — the
    sixth workspace of a burst is walked next pass, not forgotten. Attempted
    rows rotate to the back (least-recently-attempted first), so five
    persistently failing libraries cannot starve the rest."""
    __tablename__ = "bridge_walk_queue"
    workspace_id: Mapped[str] = mapped_column(id_string(), primary_key=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(32), default="pending")


class AuditDailyAgg(Base):
    """Read-op volumes (previews/downloads) aggregated per day and action."""
    __tablename__ = "audit_daily_aggs"
    __table_args__ = (UniqueConstraint("day", "module_view", "action_view", name="uq_audit_agg"),)
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    day: Mapped[str] = mapped_column(String(10), index=True)
    module_view: Mapped[str] = mapped_column(String(64), default="")
    action_view: Mapped[str] = mapped_column(String(64), default="")
    count: Mapped[int] = mapped_column(Integer, default=0)


class SpaceMap(Base):
    """Legacy tally for audit-trail shared storage-space ids.

    Production proved targetSpaceId is org-wide and cannot identify one Wiki
    workspace. workspace_id/name are retained for schema compatibility only;
    routing uses FileAuditEvent.workspace_name instead.
    """
    __tablename__ = "space_map"
    space_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(id_string(), default="", index=True)
    workspace_name: Mapped[str] = mapped_column(String(255), default="")
    source: Mapped[str] = mapped_column(String(32), default="")  # learned | manual | seed
    event_count: Mapped[int] = mapped_column(Integer, default=0)
    last_event_gmt: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"), default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class AuditState(Base):
    """Singleton cursor row for the audit CDC puller."""
    __tablename__ = "audit_state"
    id: Mapped[int] = mapped_column(primary_key=True)
    window_start_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    window_end_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    next_gmt_create: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    next_biz_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    completed_end_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    gap_since_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    gap_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    inventory_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_gmt_create: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"), default=0)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_rows: Mapped[int] = mapped_column(Integer, default=0)
    silence_alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Notification(Base):
    """Outbox for review-result pushes. Rows are auditable and immutable-ish:
    the worker only moves status pending -> sent/failed and stamps the error."""
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(String(32), default="robot_o2o")
    node_id: Mapped[str] = mapped_column(id_string(), default="", index=True)
    review_instance_id: Mapped[str] = mapped_column(id_string(64), default="")
    target_union_id: Mapped[str] = mapped_column(id_string(), default="")
    target_user_id: Mapped[str] = mapped_column(id_string(), default="")
    title: Mapped[str] = mapped_column(String(255), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    error_code: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


def build_engine():
    settings = get_settings()
    if settings.database_url.startswith("sqlite:///"):
        db_path = settings.database_url.removeprefix("sqlite:///")
        if db_path and db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    if settings.database_url.startswith("sqlite"):
        return create_engine(settings.database_url, connect_args={"check_same_thread": False})
    # pool_pre_ping is an engine option, not a DBAPI connect arg; pool_recycle
    # keeps pooled connections younger than MySQL's wait_timeout.
    return create_engine(settings.database_url, pool_pre_ping=True, pool_recycle=1800,
                         pool_size=5, max_overflow=5, pool_timeout=3,
                         connect_args={"connect_timeout": 3, "read_timeout": 15, "write_timeout": 15})


engine = build_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def init_db(max_attempts: int = 30, retry_delay: float = 2.0) -> None:
    """Create tables, waiting for the external database to accept connections.

    The platform stack has no database container, so `depends_on: healthy`
    cannot order startup; the MySQL server may be briefly unreachable while
    containers restart. Retrying here beats crash-looping the whole service.
    """
    from . import rd_review_db  # noqa: F401  Register additive pilot tables before create_all.
    if get_settings().metadata_only or get_settings().bi_push_enabled:
        from .bi_projection import install_change_hooks
        install_change_hooks()
    elif get_settings().search_index_enabled:
        from . import search_index
        search_index.install()
    last_error: Exception | None = None
    for attempt in range(max_attempts):
        try:
            with engine.connect():
                break
        except OperationalError as exc:
            last_error = exc
            if attempt == max_attempts - 1:
                raise RuntimeError(f"数据库在 {max_attempts * retry_delay:.0f} 秒内不可达。") from last_error
            time.sleep(retry_delay)
    if engine.dialect.name == "mysql":
        # api 与 worker 同时启动会并发跑 ALTER/CREATE INDEX（曾出现重复索引
        # 竞争反复重启，codex 第八轮 P1）。MySQL 命名锁串行化迁移段：后到者
        # 等前者做完再进（届时重新 inspect 一切已就位、全部跳过）。拿不到锁
        # （0/NULL）必须报错退出交给容器重启重试——无锁继续就是重新暴露
        # 并发 DDL 竞争（codex 第九轮 P1）。
        from sqlalchemy import text
        with engine.connect() as lock_conn:
            got = lock_conn.execute(text("SELECT GET_LOCK('kg_schema_migration', 60)")).scalar()
            if not got:
                raise RuntimeError("未取得迁移锁 kg_schema_migration（60 秒超时）：疑似另一进程迁移中，退出等容器重试。")
            try:
                Base.metadata.create_all(engine)
                _ensure_columns()
            finally:
                lock_conn.execute(text("SELECT RELEASE_LOCK('kg_schema_migration')"))
    else:
        Base.metadata.create_all(engine)
        _ensure_columns()


# create_all only creates missing tables; columns added to an existing model
# need an explicit ALTER. Keep this list tiny and append-only.
EXTRA_COLUMNS = {
    "kg_rd_pilot_calls": {"sample_department": "VARCHAR(256) NOT NULL DEFAULT ''",
                          "sample_fingerprint": "VARCHAR(64) NULL"},
    "employee_org_month_cache": {"employee_name": "VARCHAR(128) NOT NULL DEFAULT ''", "details_ready": "BOOLEAN NOT NULL DEFAULT 0"},
    "review_jobs": {"lease_until": "DATETIME NULL"},
    "review_instances": {"rule_config_ref": "VARCHAR(160) NOT NULL DEFAULT ''",
                         "content_note": "VARCHAR(64) NOT NULL DEFAULT ''",
                         "genre": "VARCHAR(32) NOT NULL DEFAULT ''",
                         "genre_source": "VARCHAR(16) NOT NULL DEFAULT ''",
                         "tier": "VARCHAR(4) NOT NULL DEFAULT ''"},
    "sync_runs": {"workspace_id": "VARCHAR(128) NOT NULL DEFAULT ''",
                  "workspace_name": "VARCHAR(255) NOT NULL DEFAULT ''",
                  "error_detail": "VARCHAR(512) NOT NULL DEFAULT ''"},
    "workspaces": {"watch_seeded": "TINYINT(1) NOT NULL DEFAULT 0",
                   "is_active": "TINYINT(1) NOT NULL DEFAULT 1",
                   "unreachable_misses": "INTEGER NOT NULL DEFAULT 0"},
    "file_audit_events": {"match_status": "VARCHAR(16) NOT NULL DEFAULT ''",
                          "locate_attempts": "INTEGER NOT NULL DEFAULT 0",
                          "next_locate_at": "DATETIME NULL",
                          "resolution": "VARCHAR(32) NOT NULL DEFAULT ''",
                          "last_attempt_at": "DATETIME NULL",
                          "retry_started_at": "DATETIME NULL",
                          "event_key": "VARCHAR(64) NOT NULL DEFAULT ''",
                          "workspace_name": "VARCHAR(255) NOT NULL DEFAULT ''"},
    "bridge_walk_queue": {"last_attempt_at": "DATETIME NULL",
                          "status": "VARCHAR(32) NOT NULL DEFAULT 'pending'",
                          "failures": "INTEGER NOT NULL DEFAULT 0"},
    "documents": {"parent_node_id": "VARCHAR(128) NOT NULL DEFAULT ''",
                  "path": "VARCHAR(1024) NOT NULL DEFAULT ''",
                  "directory_pending": "TINYINT(1) NOT NULL DEFAULT 0",
                  "review_due_at": "DATETIME NULL",
                  "dirty_since": "DATETIME NULL",
                  "deleted_at": "DATETIME NULL",
                  "last_modifier_key": "VARCHAR(128) NOT NULL DEFAULT ''",
                  "genre": "VARCHAR(32) NOT NULL DEFAULT ''",
                  "genre_source": "VARCHAR(16) NOT NULL DEFAULT ''"},
}


EXTRA_INDEXES = {
    "kg_rd_pilot_calls": {
        "ux_rd_official_fingerprint": "CREATE UNIQUE INDEX ux_rd_official_fingerprint ON kg_rd_pilot_calls (sample_fingerprint)",
    },
    "review_instances": {
        "ix_review_instances_node_created": "CREATE INDEX ix_review_instances_node_created ON review_instances (node_id, created_at)",
        "ix_review_instances_fingerprint_scope": "CREATE INDEX ix_review_instances_fingerprint_scope ON review_instances (content_fingerprint, review_scope)",
    },
    "historical_file_nodes": {
        "ix_hfn_file_page_cover": "CREATE INDEX ix_hfn_file_page_cover ON historical_file_nodes (snapshot_id, node_type, source_created_at, node_id, workspace_id)",
        "ix_hfn_file_count_cover": "CREATE INDEX ix_hfn_file_count_cover ON historical_file_nodes (snapshot_id, node_type, node_id, workspace_id)",
        "ix_hfn_snapshot_node": "CREATE INDEX ix_hfn_snapshot_node ON historical_file_nodes (snapshot_id, node_id)",
        "ix_hfn_snapshot_file_created": "CREATE INDEX ix_hfn_snapshot_file_created ON historical_file_nodes (snapshot_id, node_type, source_created_at, node_id)",
    },
    "documents": {
        "ix_documents_current_cover": "CREATE INDEX ix_documents_current_cover ON documents (is_folder, is_deleted, source_created_at, node_id, workspace_id)",
        "ix_documents_review_due_at": "CREATE INDEX ix_documents_review_due_at ON documents (review_due_at)",
        "ix_documents_current_created": "CREATE INDEX ix_documents_current_created ON documents (is_folder, is_deleted, source_created_at, node_id)",
    },
}


def _ensure_columns() -> None:
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    for table, columns in EXTRA_COLUMNS.items():
        if not inspector.has_table(table):
            continue
        existing = {col["name"] for col in inspector.get_columns(table)}
        for column, ddl in columns.items():
            if column not in existing:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
    _ensure_audit_event_identity()
    # create_all only builds indexes for NEW tables; existing tables get
    # model-declared indexes here (idempotent by name).
    for table, indexes in EXTRA_INDEXES.items():
        if not inspector.has_table(table):
            continue
        existing_indexes = {idx["name"] for idx in inspector.get_indexes(table)}
        for name, ddl in indexes.items():
            if name not in existing_indexes:
                with engine.begin() as conn:
                    conn.execute(text(ddl))


def _audit_event_key(biz_id: object, gmt_create: object, action: object, action_view: object) -> str:
    # action is accepted for call-site compatibility but deliberately omitted:
    # the persisted action column is length-limited and must hash identically
    # to the raw overlap row. bizId + timestamp + localized action name is the
    # observed stable event identity.
    canonical = "\x1f".join((str(biz_id or "")[:64], str(gmt_create or ""),
                              str(action_view or "")[:64]))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _rebuild_sqlite_audit_events() -> None:
    """Remove the legacy SQLite UNIQUE(biz_id) table constraint.

    SQLite cannot drop an unnamed table-level unique constraint. The local
    shared test database predates event_key, so rebuild this FK-free audit
    table in place while preserving every row and its primary key.
    """
    from sqlalchemy import inspect, text

    legacy = "file_audit_events_legacy_identity"
    old_inspector = inspect(engine)
    old_indexes = [idx["name"] for idx in old_inspector.get_indexes("file_audit_events") if idx.get("name")]
    with engine.begin() as conn:
        conn.execute(text(f"DROP TABLE IF EXISTS {legacy}"))
        conn.execute(text(f"ALTER TABLE file_audit_events RENAME TO {legacy}"))
        # Named indexes keep their names after ALTER TABLE and would collide
        # with the model-declared indexes on the replacement table.
        for name in old_indexes:
            conn.execute(text(f'DROP INDEX IF EXISTS "{name}"'))
    FileAuditEvent.__table__.create(engine, checkfirst=False)
    new_columns = {column.name for column in FileAuditEvent.__table__.columns}
    legacy_columns = {column["name"] for column in inspect(engine).get_columns(legacy)}
    common = [column.name for column in FileAuditEvent.__table__.columns
              if column.name in new_columns and column.name in legacy_columns]
    quoted = ", ".join(f'"{name}"' for name in common)
    with engine.begin() as conn:
        conn.execute(text(f'INSERT INTO file_audit_events ({quoted}) SELECT {quoted} FROM {legacy}'))
        conn.execute(text(f"DROP TABLE {legacy}"))


def _ensure_audit_event_identity() -> None:
    """Migrate bizId from event-unique to lifecycle correlation identity."""
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    if not inspector.has_table("file_audit_events"):
        return
    with engine.begin() as conn:
        if engine.dialect.name == "mysql":
            # One set-based update keeps the 42k-row production migration well
            # below the schema-lock timeout and matches _audit_event_key.
            conn.execute(text(
                "UPDATE file_audit_events SET event_key = SHA2(CONCAT("
                "LEFT(COALESCE(biz_id, ''), 64), CHAR(31), "
                "COALESCE(CAST(gmt_create AS CHAR), ''), CHAR(31), "
                "LEFT(COALESCE(action_view, ''), 64)), 256) "
                "WHERE event_key IS NULL OR event_key = ''"
            ))
        else:
            rows = conn.execute(text(
                "SELECT id, biz_id, gmt_create, action, action_view FROM file_audit_events "
                "WHERE event_key IS NULL OR event_key = ''"
            )).mappings().all()
            if rows:
                conn.execute(text("UPDATE file_audit_events SET event_key=:event_key WHERE id=:id"), [
                    {"id": row["id"], "event_key": _audit_event_key(
                        row["biz_id"], row["gmt_create"], row["action"], row["action_view"])}
                    for row in rows
                ])

    inspector = inspect(engine)
    legacy_unique = [constraint for constraint in inspector.get_unique_constraints("file_audit_events")
                     if constraint.get("column_names") == ["biz_id"]]
    legacy_unique += [index for index in inspector.get_indexes("file_audit_events")
                      if index.get("unique") and index.get("column_names") == ["biz_id"]]
    if engine.dialect.name == "sqlite" and legacy_unique:
        _rebuild_sqlite_audit_events()
        return
    if engine.dialect.name == "mysql" and legacy_unique:
        names = {item.get("name") for item in legacy_unique if item.get("name")}
        with engine.begin() as conn:
            quote = conn.dialect.identifier_preparer.quote
            for name in names:
                conn.execute(text(f"ALTER TABLE file_audit_events DROP INDEX {quote(name)}"))

    indexes = {index["name"]: index for index in inspect(engine).get_indexes("file_audit_events")}
    with engine.begin() as conn:
        if "ux_file_audit_event_key" not in indexes:
            conn.execute(text("CREATE UNIQUE INDEX ux_file_audit_event_key ON file_audit_events (event_key)"))
        if "ix_file_audit_events_biz_id" not in indexes:
            conn.execute(text("CREATE INDEX ix_file_audit_events_biz_id ON file_audit_events (biz_id)"))
        if "ix_file_audit_events_workspace_name" not in indexes:
            conn.execute(text("CREATE INDEX ix_file_audit_events_workspace_name ON file_audit_events (workspace_name)"))
