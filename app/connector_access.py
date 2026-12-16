"""Application grants for shared metadata only. No OAuth cookie or BI key grants access."""
import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import Counter, deque
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import Boolean, DateTime, Integer, JSON, String, select
from sqlalchemy.orm import Mapped, mapped_column

from .config import get_settings
from .db import Base, SessionLocal, Workspace, id_string, utcnow
from .rd_sample import restricted_metadata
from .search_index import SearchChange, SearchState, baseline, normalize
from .service import workspace_level, workspace_name_is_ignored


class Connector(Base):
    __tablename__ = "kg_connectors"
    id: Mapped[str] = mapped_column(id_string(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    digest: Mapped[str] = mapped_column(String(64))
    scopes: Mapped[list] = mapped_column(JSON)
    workspaces: Mapped[list] = mapped_column(JSON)
    enabled: Mapped[bool] = mapped_column(Boolean)
    qps: Mapped[int] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    changed: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


SCOPES = {"search": "文档搜索", "workspaces": "知识库列表", "children": "目录浏览", "detail": "节点详情"}


class Grant(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    name: str = Field(min_length=1, max_length=80)
    scopes: list[str] = Field(min_length=1, max_length=4)
    workspaceIds: list[str] = Field(min_length=1, max_length=100)
    qps: int = Field(default=2, ge=1, le=5)
    enabled: bool = False
    approved: bool

    @field_validator("scopes")
    @classmethod
    def check_scopes(cls, values):
        if set(values) - SCOPES.keys() or len(values) != len(set(values)):
            raise ValueError("无效权限")
        return values


_PRIVATE = re.compile(r"保密|私密|受限|机要|内部专用|禁止外传|禁止分享|confidential|restricted")


def private_metadata(*values):
    return restricted_metadata(*values) or any(_PRIVATE.search(normalize(v)) for v in values if v)


def shareable(ws):
    return (ws and ws.is_active and workspace_level(ws.name) != "I" and ws.name.strip()
            and not ws.name.strip().startswith(("个人知识库", "个人空间"))
            and ws.name != ws.workspace_id and not workspace_name_is_ignored(get_settings(), ws.name)
            and not private_metadata(ws.name))


def enabled():
    s = get_settings()
    return s.open_search_enabled and s.search_index_enabled and (s.auth_enabled or s.demo_mode)


def _admin(request: Request, response: Response):
    from .main import require_admin
    require_admin(request)
    s = get_settings()
    if not s.auth_enabled and not s.demo_mode:
        raise HTTPException(403, "启用登录后才可管理接入应用。")
    if request.method != "GET" and request.headers.get("x-kg-admin") != "1":
        raise HTTPException(403, "请通过开放平台管理授权。")
    response.headers["Cache-Control"] = "no-store"


admin = APIRouter(prefix="/api/v1/operations/connectors", dependencies=[Depends(_admin)])
_lock = threading.Lock()
_windows = {}
_metrics = {}
_slots = threading.BoundedSemaphore(3)


@admin.get("/spec", include_in_schema=False)
def specification():
    from .connector_api import specification as build
    return build()


def _stats(key):
    with _lock:
        return dict(_metrics.get(key, {}))


def _record(key, event):
    with _lock:
        _metrics.setdefault(key, Counter())[event] += 1


def _admit(key, qps):
    now = time.monotonic()
    with _lock:
        window = _windows.setdefault(key, deque())
        while window and now - window[0] >= 1:
            window.popleft()
        if len(window) >= qps:
            return False
        window.append(now)
        return True


def _secret(conn):
    token = "kg_" + conn.id + "." + secrets.token_urlsafe(32)
    conn.digest = hashlib.sha256(token.encode()).hexdigest()
    return token


def _describe(conn):
    return dict(id=conn.id, name=conn.name, revision=conn.revision, enabled=conn.enabled, qps=conn.qps,
                scopes=conn.scopes, workspaceIds=conn.workspaces, stats=_stats(conn.id))


@admin.get("")
def overview():
    with SessionLocal() as db:
        apps = [_describe(c) for c in db.scalars(select(Connector).order_by(Connector.changed.desc()))]
        spaces = [dict(id=w.workspace_id, name=w.name) for w in db.scalars(select(Workspace).order_by(Workspace.name))
                  if shareable(w)]
        state = db.get(SearchState, 1)
        phase = "disabled" if not get_settings().search_index_enabled else (
            "starting" if not state else "stale" if state.snapshot != baseline(db) else state.phase)
        return dict(apps=apps, workspaces=spaces, scopes=SCOPES, enabled=enabled(),
                    index=dict(phase=phase, indexed=state.indexed if state else 0,
                               pending=state.pending if state else 0,
                               updating=bool(db.scalar(select(SearchChange.node_id).limit(1)))))


def _apply(db, conn, data):
    if not data.approved:
        raise HTTPException(422, "请确认所选库允许向该应用共享目录与标题。")
    ids = sorted(set(data.workspaceIds))
    spaces = db.scalars(select(Workspace).where(Workspace.workspace_id.in_(ids))).all()
    if len(ids) != len(spaces) or not all(shareable(w) for w in spaces):
        raise HTTPException(422, "部分知识库不可授权，请刷新可选范围。")
    conn.name, conn.workspaces, conn.scopes = data.name, ids, data.scopes
    conn.qps, conn.enabled = data.qps, data.enabled


@admin.post("", status_code=201)
def create(data: Grant):
    with SessionLocal.begin() as db:
        conn = Connector(id=secrets.token_hex(12), revision=1)
        _apply(db, conn, data)
        token = _secret(conn)
        db.add(conn)
        return dict(app=_describe(conn), token=token)


def _locked(db, key, revision):
    conn = db.get(Connector, key, with_for_update=True)
    if not conn:
        raise HTTPException(404, "应用不存在。")
    if conn.revision != revision:
        raise HTTPException(409, "授权已变更，请刷新后重试。")
    conn.revision += 1
    conn.changed = utcnow()
    return conn


@admin.put("/{key}")
def replace(key: str, data: Grant, revision: int):
    with SessionLocal.begin() as db:
        conn = _locked(db, key, revision)
        _apply(db, conn, data)
        return dict(app=_describe(conn))


@admin.post("/{key}/disable")
def disable(key: str, revision: int):
    with SessionLocal.begin() as db:
        conn = _locked(db, key, revision)
        conn.enabled = False
        return dict(app=_describe(conn))


@admin.post("/{key}/rotate")
def rotate(key: str, revision: int):
    with SessionLocal.begin() as db:
        conn = _locked(db, key, revision)
        return dict(app=_describe(conn), token=_secret(conn))


def authorize(request: Request):
    if not enabled():
        raise HTTPException(503, "connector_disabled")
    value = request.headers.get("authorization", "")
    match = re.fullmatch(r"Bearer (kg_([0-9a-f]{24})\.[A-Za-z0-9_-]{43})", value)
    if not match or len(request.headers.getlist("authorization")) != 1:
        raise HTTPException(401, "invalid_credential")
    token, key = match.groups()
    with SessionLocal() as db:
        app = db.get(Connector, key)
        if not app or not app.enabled or not hmac.compare_digest(app.digest, hashlib.sha256(token.encode()).hexdigest()):
            raise HTTPException(401, "invalid_credential")
        scope = request.url.path.rsplit("/", 1)[-1]
        if scope not in SCOPES or scope not in app.scopes:
            _record(key, "forbidden")
            raise HTTPException(403, "scope_denied")
        if not _admit(key, app.qps):
            _record(key, "limited")
            raise HTTPException(429, "rate_limited", headers={"Retry-After": "1"})
        # A separate request-local object; never attach credentials to a response.
        db.expunge(app)
        return app


def connection(request: Request):
    key = request.state.connector.id
    if not _slots.acquire(blocking=False):
        _record(key, "limited")
        raise HTTPException(503, "search_busy", headers={"Retry-After": "2"})
    try:
        with SessionLocal() as db:
            yield db
    finally:
        _slots.release()
