"""Small isolated ledgers. Pilot results never enter production quality aggregation."""
from datetime import datetime
from sqlalchemy import DateTime, Index, Integer, JSON, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from .db import Base, id_string, utcnow


class ManagedReviewRun(Base):
    __tablename__ = "kg_managed_review_runs"
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    month: Mapped[str] = mapped_column(String(7), primary_key=True)
    state: Mapped[str] = mapped_column(String(24), default="running")
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RDPilotControl(Base):
    __tablename__ = "kg_rd_pilot_control"
    id: Mapped[int] = mapped_column(primary_key=True)
    active_batch: Mapped[str] = mapped_column(id_string(36), default="")


class RDPilotProbe(Base):
    __tablename__ = "kg_rd_pilot_probes"
    model_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    config_ref: Mapped[str] = mapped_column(String(64), primary_key=True)
    catalogue_hash: Mapped[str] = mapped_column(String(64), default="")
    state: Mapped[str] = mapped_column(String(20))
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RDPilotBatch(Base):
    __tablename__ = "kg_rd_pilot_batches"
    id: Mapped[str] = mapped_column(id_string(36), primary_key=True)
    request_key: Mapped[str] = mapped_column(id_string(96), unique=True)
    parent_batch: Mapped[str | None] = mapped_column(id_string(36), nullable=True, unique=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    manifest_hash: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(24), index=True, default="draft")
    code: Mapped[str] = mapped_column(String(64), default="")
    model_id: Mapped[str] = mapped_column(String(128))
    model_config_ref: Mapped[str] = mapped_column(String(64))
    old_revision: Mapped[str] = mapped_column(String(40))
    rubric_version: Mapped[str] = mapped_column(String(16))
    sample_mode: Mapped[str] = mapped_column(String(16), default="recent")
    timezone_month: Mapped[str] = mapped_column(String(7))
    token_cap: Mapped[int] = mapped_column(Integer)
    attempt_cap: Mapped[int] = mapped_column(Integer)
    requested_by: Mapped[str] = mapped_column(id_string(), default="")
    approved_by: Mapped[str] = mapped_column(id_string(), default="")
    approval_ref: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RDPilotSample(Base):
    __tablename__ = "kg_rd_pilot_samples"
    __table_args__ = (UniqueConstraint("batch_id", "node_id"), Index("ix_kg_rd_samples_due", "batch_id", "state", "position"))
    id: Mapped[str] = mapped_column(id_string(36), primary_key=True)
    batch_id: Mapped[str] = mapped_column(id_string(36))
    node_id: Mapped[str] = mapped_column(id_string())
    workspace_id: Mapped[str] = mapped_column(id_string())
    source_name: Mapped[str] = mapped_column(String(512))
    node_version: Mapped[str] = mapped_column(String(64))
    department: Mapped[str] = mapped_column(String(255))
    org_month: Mapped[str] = mapped_column(String(7))
    directory_version: Mapped[str] = mapped_column(String(128))
    policy_version: Mapped[str] = mapped_column(String(128))
    old_rule_ref: Mapped[str] = mapped_column(String(160))
    old_rule_config: Mapped[dict] = mapped_column(JSON)
    position: Mapped[int] = mapped_column(Integer)
    genre_hint: Mapped[str] = mapped_column(String(32))
    assignments: Mapped[dict] = mapped_column(JSON, default=dict)
    state: Mapped[str] = mapped_column(String(24), default="queued")
    code: Mapped[str] = mapped_column(String(64), default="")
    fingerprint: Mapped[str] = mapped_column(String(64), default="")
    lease: Mapped[str] = mapped_column(id_string(36), default="")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RDPilotResult(Base):
    __tablename__ = "kg_rd_pilot_results"
    sample_id: Mapped[str] = mapped_column(id_string(36), primary_key=True)
    variant: Mapped[str] = mapped_column(String(8), primary_key=True)
    details: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RDPilotCall(Base):
    __tablename__ = "kg_rd_pilot_calls"
    __table_args__ = (Index("ix_kg_rd_pilot_calls_batch", "batch_id", "created_at"),
                      Index("ix_kg_rd_pilot_calls_created", "created_at"),
                      Index("ux_rd_official_fingerprint", "sample_fingerprint", unique=True))
    sample_id: Mapped[str] = mapped_column(id_string(36), primary_key=True)
    variant: Mapped[str] = mapped_column(String(8), primary_key=True)
    attempt: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[str] = mapped_column(id_string(36), index=True)
    sample_department: Mapped[str] = mapped_column(String(256), default="", server_default="")
    sample_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state: Mapped[str] = mapped_column(String(24))
    reserved: Mapped[int] = mapped_column(Integer)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cached_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reasoning_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider_ref: Mapped[str] = mapped_column(String(64), default="")
    code: Mapped[str] = mapped_column(String(64), default="")
    elapsed_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RDPilotAssessment(Base):
    __tablename__ = "kg_rd_pilot_assessments"
    sample_id: Mapped[str] = mapped_column(id_string(36), primary_key=True)
    reviewer_key: Mapped[str] = mapped_column(id_string(), primary_key=True)
    kind: Mapped[str] = mapped_column(String(12))
    details: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
