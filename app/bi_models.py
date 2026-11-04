"""Additive tables for aggregate delivery; migrated explicitly before release."""
from datetime import datetime
from sqlalchemy import BigInteger, Boolean, DateTime, Index, Integer, String, Text
from sqlalchemy.dialects.mysql import BIGINT, LONGTEXT
from sqlalchemy.orm import Mapped, mapped_column
from .db import Base, id_string, utcnow

SEQUENCE = BigInteger().with_variant(BIGINT(unsigned=True), "mysql").with_variant(Integer, "sqlite")
PAYLOAD = Text().with_variant(LONGTEXT(), "mysql")


class BIIdentityMonth(Base):
    __tablename__ = "kg_bi_identity_month"
    month: Mapped[str] = mapped_column(String(7), primary_key=True)
    identity_kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    source_key: Mapped[str] = mapped_column(id_string(), primary_key=True)
    employee_key: Mapped[str] = mapped_column(id_string(), default="")
    resolve_status: Mapped[str] = mapped_column(String(32), default="unmatched")
    include_official: Mapped[bool] = mapped_column(Boolean, default=False)
    directory_version: Mapped[str] = mapped_column(String(128), default="")
    policy_version: Mapped[str] = mapped_column(String(128), default="")
    resolved_snapshot_month: Mapped[str] = mapped_column(String(7), default="")
    resolved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BIPushState(Base):
    __tablename__ = "kg_bi_push_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[str] = mapped_column(String(64), default="kg-internal-production")
    last_issued_sequence: Mapped[int] = mapped_column(SEQUENCE, default=0)
    send_blocked_code: Mapped[str] = mapped_column(String(64), default="")
    send_not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    send_failures: Mapped[int] = mapped_column(Integer, default=0)
    workspace_registry_ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_build_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str] = mapped_column(String(64), default="")


class BIPushOutbox(Base):
    __tablename__ = "kg_bi_push_outbox"
    __table_args__ = (Index("ix_kg_bi_outbox_due", "status", "next_attempt_at"),)
    snapshot_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    sequence: Mapped[int] = mapped_column(SEQUENCE, unique=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    request_json: Mapped[str | None] = mapped_column(PAYLOAD, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str] = mapped_column(String(64), default="")


class ScanRecoveryRun(Base):
    __tablename__ = "scan_recovery_runs"
    recovery_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    month: Mapped[str] = mapped_column(String(7))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    requested_by: Mapped[str] = mapped_column(String(128))
    reason: Mapped[str] = mapped_column(String(255))
    target_workspace_ids_json: Mapped[str] = mapped_column(PAYLOAD)
    prior_tasks_json: Mapped[str] = mapped_column(PAYLOAD)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
