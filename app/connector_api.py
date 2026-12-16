"""Read-only v1 connector. Metadata is authorized before matching or paging."""
import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import date
from typing import Literal
from urllib.parse import parse_qsl, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from .connector_access import connection, shareable
from .db import DirectoryRoot, Workspace
from .search_index import normalize
from .search_query import lookup

router = APIRouter(prefix="/api/open/v1")
_SIGNING_KEY = secrets.token_bytes(32)


class Paging(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    pageSize: int = Field(default=20, ge=1, le=50, strict=True)
    cursor: str = Field(default="", max_length=2048)


class Spaces(Paging):
    keyword: str = Field(default="", max_length=80)


class Search(Paging):
    keyword: str = Field(min_length=2, max_length=140)
    searchFields: list[Literal["name", "path"]] = Field(default=["name"], min_length=1, max_length=2)
    nodeType: Literal["file", "folder", "all"] = "all"
    workspaceIds: list[str] = Field(default=[], max_length=100)
    extensions: list[str] = Field(default=[], max_length=12)
    ownerDepartment: str = Field(default="", max_length=120)
    createdFrom: date | None = None
    createdTo: date | None = None
    sort: Literal["relevance", "newest", "updated"] = "relevance"

    @field_validator("extensions")
    @classmethod
    def valid_ext(cls, value):
        if any(not x.isascii() or not x.isalnum() or len(x) > 16 for x in value):
            raise ValueError("invalid extension")
        return [x.lower() for x in value]

    @model_validator(mode="after")
    def valid_search(self):
        if (self.createdFrom and self.createdTo and self.createdFrom > self.createdTo
                or any(not k or len(k) > 128 for k in self.workspaceIds)
                or len(set(self.searchFields)) != len(self.searchFields)
                or not self.keyword.strip("/\\ ")):
            raise ValueError("invalid filter")
        return self


class Children(Paging):
    workspaceId: str = Field(min_length=1, max_length=128)
    parentId: str = Field(default="", max_length=128)


class Detail(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspaceId: str = Field(min_length=1, max_length=128)
    nodeId: str = Field(min_length=1, max_length=128)


class Node(BaseModel):
    nodeId: str
    workspaceId: str
    workspaceName: str
    nodeType: Literal["FILE", "FOLDER"]
    name: str
    parentId: str
    path: str
    pathStatus: Literal["complete"]
    extension: str
    size: int | None
    createdAt: str | None
    updatedAt: str | None
    matchedFields: list[Literal["name", "path"]]
    url: str | None


class NodePage(BaseModel):
    items: list[Node]
    hasMore: bool
    nextCursor: str


class Library(BaseModel):
    workspaceId: str
    name: str
    ownerDepartment: str


class LibraryPage(BaseModel):
    items: list[Library]
    hasMore: bool
    nextCursor: str


def _spaces(db, request, ids=()):
    granted = set(request.state.connector.workspaces)
    if set(ids) - granted:
        raise HTTPException(403, "workspace_denied")
    return {w.workspace_id: w for w in db.scalars(select(Workspace).where(
        Workspace.workspace_id.in_(list(ids) or granted))) if shareable(w)}


def _fingerprint(req, body):
    app = req.state.connector
    params = [app.id, app.revision, req.url.path, body.model_dump(mode="json", exclude={"cursor"})]
    return hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()


def _cursor(req, body, after):
    if not after:
        return ""
    raw = json.dumps([_fingerprint(req, body), int(time.time()) + 900, after]).encode()
    return base64.urlsafe_b64encode(hmac.digest(_SIGNING_KEY, raw, "sha256") + raw).decode()


def _after(req, body):
    if not body.cursor:
        return ""
    try:
        data = base64.b64decode(body.cursor, altchars=b"-_", validate=True)
        raw = data[32:]
        if not hmac.compare_digest(hmac.digest(_SIGNING_KEY, raw, "sha256"), data[:32]):
            raise ValueError
        fp, expiry, after = json.loads(raw)
        if fp != _fingerprint(req, body) or expiry < time.time():
            raise ValueError
        return after
    except (ValueError, TypeError):
        raise HTTPException(422, "invalid_cursor") from None


def _page(req, body, items, key):
    after = _after(req, body)
    start = 0
    if after:
        start = next((i + 1 for i, item in enumerate(items) if item[key] == after), None)
        if start is None:
            raise HTTPException(422, "invalid_cursor")
    end = start + body.pageSize
    rows = items[start:end]
    nxt = _cursor(req, body, rows[-1][key]) if end < len(items) else ""
    return dict(items=rows, hasMore=bool(nxt), nextCursor=nxt)


def _link(value):
    try:
        u = urlsplit(value)
        if (u.scheme == "https" and u.hostname and not u.username and not u.password and u.port in (None, 443)
                and all(k.lower() in {"nodeid", "workspaceid", "dentryid", "spaceid", "docid"}
                        for k, _ in parse_qsl(u.query, keep_blank_values=True))
                and not u.fragment
                and not any(ord(c) < 33 or c == "\\" for c in value)
                and (u.hostname == "dingtalk.com" or u.hostname.endswith(".dingtalk.com"))):
            return value
    except ValueError:
        pass
    return None


def _item(hit, spaces):
    d = hit.doc
    return dict(nodeId=d.node_id, workspaceId=d.workspace_id, workspaceName=spaces[d.workspace_id].name,
                nodeType="FOLDER" if d.is_folder else "FILE", name=d.name, parentId=d.parent_node_id,
                path="/".join(part["name"] for part in hit.path), pathStatus="complete",
                extension=d.extension, size=d.size if d.size > 0 and not d.is_folder else None,
                createdAt=d.source_created_at or None, updatedAt=d.source_updated_at or None,
                matchedFields=hit.matches, url=_link(d.url))


@router.post("/workspaces", response_model=LibraryPage, summary="检索授权知识库")
def workspaces(body: Spaces, request: Request, db: Session = Depends(connection)):
    items = [dict(workspaceId=w.workspace_id, name=w.name, ownerDepartment=w.owner_department_name)
             for w in _spaces(db, request).values() if normalize(body.keyword) in normalize(w.name)]
    return _page(request, body, sorted(items, key=lambda x: (x["name"], x["workspaceId"])), "workspaceId")


@router.post("/search", response_model=NodePage, summary="按名称或目录路径搜索")
def search(body: Search, request: Request, db: Session = Depends(connection)):
    _after(request, body)
    spaces = {key: w for key, w in _spaces(db, request, body.workspaceIds).items()
              if not body.ownerDepartment or w.owner_department_name == body.ownerDepartment}
    hits, _ = lookup(db, spaces=spaces, external=True, keyword=body.keyword, fields=body.searchFields,
                     kind=body.nodeType, extensions=body.extensions, first=str(body.createdFrom or ""),
                     last=str(body.createdTo or ""))

    def order(h):
        return (h.rank if body.sort == "relevance" else 0,
                h.created if body.sort == "newest" else h.updated, h.doc.node_id)
    page = _page(request, body, [{"nodeId": h.doc.node_id} for h in sorted(hits.values(), key=order, reverse=True)],
                 "nodeId")
    page["items"] = [_item(hits[x["nodeId"]], spaces) for x in page["items"]]
    return page


def _one(db, spaces, node, kind="all"):
    hits, _ = lookup(db, spaces=spaces, external=True, keyword="", fields=[], kind=kind, exact=node)
    if node not in hits:
        raise HTTPException(404, "node_unavailable")
    return hits[node]


@router.post("/detail", response_model=Node, summary="查询节点元数据")
def detail(body: Detail, request: Request, db: Session = Depends(connection)):
    spaces = _spaces(db, request, [body.workspaceId])
    return _item(_one(db, spaces, body.nodeId), spaces)


@router.post("/children", response_model=NodePage, summary="浏览一级目录")
def children(body: Children, request: Request, db: Session = Depends(connection)):
    after = _after(request, body)
    spaces = _spaces(db, request, [body.workspaceId])
    root = db.get(DirectoryRoot, body.workspaceId)
    if not root or not spaces:
        raise HTTPException(404, "node_unavailable")
    if body.parentId and body.parentId != root.node_id:
        _one(db, spaces, body.parentId, "folder")
    hits, next_key = lookup(db, spaces=spaces, external=True, keyword="", fields=[], kind="all",
                            children=body.parentId or root.node_id, after=after, limit=body.pageSize)
    items = [_item(hit, spaces) for hit in hits.values()]
    return dict(items=items, hasMore=bool(next_key), nextCursor=_cursor(request, body, next_key))


def specification():
    from fastapi.openapi.utils import get_openapi
    doc = get_openapi(title="知识库只读检索", version="1.0.0", routes=router.routes)
    doc["components"]["securitySchemes"] = {"connector": {"type": "http", "scheme": "bearer"}}
    doc["security"] = [{"connector": []}]
    for route in doc["paths"].values():
        for code, reason in [(401, "凭据无效"), (403, "不在授权范围"), (404, "节点不可用"), (413, "请求体长度无效"),
                             (422, "参数无效或命中范围过大"), (429, "请求频率过高"), (503, "暂时不可用")]:
            route["post"]["responses"][str(code)] = {"description": reason, "content": {"application/json": {
                "schema": {"type": "object", "properties": {"detail": {"type": "string"}}}}}}
    return doc
