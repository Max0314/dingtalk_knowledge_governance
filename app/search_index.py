"""Incremental local name index. A directory is an edge, never a copied subtree."""
import logging
import threading
import unicodedata
from datetime import datetime

from sqlalchemy import (BigInteger, Boolean, DateTime, Index, Integer, String, Text,
                        delete, event, inspect, select, text, tuple_)
from sqlalchemy.orm import Mapped, Session, mapped_column

from .config import get_settings
from .db import (Base, DirectoryRoot, Document, HistoricalFileNode, ScanTask, SessionLocal,
                 id_string, utcnow)
from .bi_snapshot import local_day


class SearchNode(Base):
    __tablename__ = "kg_search_nodes"
    __table_args__ = (
        Index("ix_search_terms", "terms", mysql_prefix="FULLTEXT").ddl_if(dialect="mysql"),
        Index("ix_search_children", "workspace", "parent", "id"),
        Index("ix_search_folders", "parent", "folder", "node"),
        Index("ix_search_gap", "pending", "node"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node: Mapped[str] = mapped_column(id_string(), unique=True)
    workspace: Mapped[str] = mapped_column(id_string())
    parent: Mapped[str] = mapped_column(id_string())
    folder: Mapped[bool] = mapped_column(Boolean)
    pending: Mapped[bool] = mapped_column(Boolean)
    repair_due: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    live: Mapped[bool] = mapped_column(Boolean)
    created: Mapped[str] = mapped_column(String(10))
    live_created: Mapped[str] = mapped_column(String(10))
    updated: Mapped[str] = mapped_column(String(10))
    ext: Mapped[str] = mapped_column(String(64))
    terms: Mapped[str] = mapped_column(Text)


class SearchChange(Base):
    __tablename__ = "kg_search_changes"
    node_id: Mapped[str] = mapped_column(id_string(), primary_key=True)
    generation: Mapped[int] = mapped_column(BigInteger)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class SearchState(Base):
    __tablename__ = "kg_search_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    snapshot: Mapped[str] = mapped_column(id_string(64))
    phase: Mapped[str] = mapped_column(String(12), default="live")
    after: Mapped[str] = mapped_column(id_string(), default="")
    indexed: Mapped[int] = mapped_column(Integer, default=0)
    pending: Mapped[int] = mapped_column(Integer, default=0)
    refreshed: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


@event.listens_for(SearchNode.__table__, "after_create")
def _sqlite_index(table, connection, **kw):
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("CREATE VIRTUAL TABLE kg_terms USING fts5(terms)")
        for action, body in (
            ("INSERT", "INSERT INTO kg_terms(rowid,terms) VALUES(new.id,new.terms);"),
            ("UPDATE OF terms", "UPDATE kg_terms SET terms=new.terms WHERE rowid=old.id;"),
            ("DELETE", "DELETE FROM kg_terms WHERE rowid=old.id;"),
        ):
            connection.exec_driver_sql(f"CREATE TRIGGER kg_terms_{action.split()[0]} AFTER {action} "
                                       f"ON kg_search_nodes BEGIN {body} END")


@event.listens_for(SearchNode.__table__, "after_drop")
def _drop_sqlite(table, connection, **kw):
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("DROP TABLE IF EXISTS kg_terms")


def normalize(value):
    return unicodedata.normalize("NFKC", value or "").casefold().strip()


def grams(value):
    # Plain alphanumeric tokens work with the default InnoDB parser and FTS5.
    # Never interpolate a user keyword into the full-text query language.
    s = normalize(value)
    singles = {f"u{ord(a):06x}" for a in s}
    pairs = {f"p{ord(a):x}z{ord(b):x}" for a, b in zip(s, s[1:])}
    return " ".join(sorted(singles | pairs))


def match_terms(db, stmt, keyword):
    parts = grams(keyword).split()
    pairs = [p for p in parts if p.startswith("p")]
    tokens = (pairs or parts)[:20]
    if not tokens:
        return stmt.where(False)
    if db.get_bind().dialect.name == "mysql":
        return stmt.where(text("MATCH(kg_search_nodes.terms) AGAINST (:words IN BOOLEAN MODE)")
                          .bindparams(words=" ".join("+" + x for x in tokens)))
    return stmt.where(text("kg_search_nodes.id IN (SELECT rowid FROM kg_terms WHERE kg_terms MATCH :words)")
                      .bindparams(words=" ".join(tokens)))


WATCH = ("workspace_id", "parent_node_id", "name", "directory_pending", "is_deleted", "is_folder", "storage_dentry_id",
         "source_created_at", "source_updated_at", "extension")


def _queue(db, *_):
    if not get_settings().search_index_enabled:
        return
    from .bi_projection import enqueue
    keys = {d.node_id for d in [*db.new, *db.dirty, *db.deleted] if isinstance(d, Document)
            and d.node_id and (d in db.new or d in db.deleted or
                               any(inspect(d).attrs[k].history.has_changes() for k in WATCH))}
    if keys:
        enqueue(db, SearchChange, keys)


def install():
    if not event.contains(Session, "before_flush", _queue):
        event.listen(Session, "before_flush", _queue)


def baseline(db):
    from . import metrics
    from .page_metrics import enabled
    return (metrics.primary_snapshot_id(db) if enabled() else
            metrics.uploader_snapshot_id(db) or metrics.primary_snapshot_id(db))


def _recover_roots(db):
    # Only an unambiguous successful scan may supply a missing local anchor.
    from sqlalchemy import func
    roots = set(db.scalars(select(DirectoryRoot.workspace_id)))
    for ws, lo, hi in db.execute(select(ScanTask.workspace_id, func.min(ScanTask.root_node_id),
                                        func.max(ScanTask.root_node_id))
                                 .where(ScanTask.status == "succeeded", ScanTask.root_node_id != "")
                                 .group_by(ScanTask.workspace_id)):
        if ws not in roots and lo == hi:
            db.add(DirectoryRoot(workspace_id=ws, node_id=lo))


def _project(db, state, ids):
    if not ids:
        return
    current = {x.node_id: x for x in db.scalars(select(Document).where(Document.node_id.in_(ids)))}
    old = {x.node: x for x in db.scalars(select(SearchNode).where(SearchNode.node.in_(ids)))}
    history = {}
    if state.snapshot:
        h = HistoricalFileNode
        for item in db.scalars(select(h).where(h.snapshot_id == state.snapshot, h.node_id.in_(ids)).order_by(h.id)):
            history.setdefault(item.node_id, item)
    for key in ids:
        doc, base, row = current.get(key), history.get(key), old.get(key)
        item = doc or base
        if item is None or (doc and doc.is_deleted):
            if row:
                state.indexed -= 1
                state.pending -= int(row.pending)
                db.delete(row)
            continue
        pending = bool(doc and doc.directory_pending)
        if not row:
            row = SearchNode(node=key)
            db.add(row)
            state.indexed += 1
        state.pending += int(pending) - int(bool(row.pending))
        row.workspace = item.workspace_id
        row.parent = "" if pending else item.parent_node_id
        row.folder = doc.is_folder if doc else base.node_type.lower() == "folder"
        row.pending, row.live = pending, bool(doc)
        storage = (doc.storage_dentry_id or "") if doc else ""
        if pending and not row.folder and storage.isascii() and storage.isdecimal():
            if not row.repair_due:
                row.repair_due = utcnow()
        else:
            row.repair_due = None
        row.created = local_day((base or doc).source_created_at)
        row.live_created = local_day(item.source_created_at)
        row.updated = local_day(item.source_updated_at)
        row.ext = (item.extension or "").casefold()[:64]
        row.terms = grams(item.name or (base.name if base else ""))


def advance(db, limit=150):
    """One bounded, transactional step. Coalescing changes survive a concurrent refresh."""
    state = db.get(SearchState, 1, with_for_update=True)
    if not state:
        _recover_roots(db)
        state = SearchState(id=1, snapshot=baseline(db))
        db.add(state)
        db.flush()
    changed = db.execute(select(SearchChange.node_id, SearchChange.generation)
                         .order_by(SearchChange.requested_at).limit(limit)).all()
    keys = {r.node_id for r in changed}
    if state.phase != "ready":
        if state.phase == "live":
            stmt = select(Document.node_id).where(Document.node_id > state.after).order_by(Document.node_id)
        else:
            h = HistoricalFileNode
            stmt = (select(h.node_id).where(h.snapshot_id == state.snapshot, h.node_id > state.after)
                    .order_by(h.node_id))
        batch = list(db.scalars(stmt.limit(limit)))
        # Nodes shared with the immutable baseline were already hydrated in the live pass.
        if state.phase == "history" and batch:
            existing = set(db.scalars(select(SearchNode.node).where(SearchNode.node.in_(batch))))
            keys.update(set(batch) - existing)
        else:
            keys.update(batch)
        if len(batch) < limit:
            state.phase = "history" if state.phase == "live" and state.snapshot else "ready"
            state.after = ""
        else:
            state.after = batch[-1]
    elif not changed:
        return 0
    _project(db, state, sorted(keys))
    if changed:
        db.execute(delete(SearchChange).where(tuple_(SearchChange.node_id, SearchChange.generation)
                                              .in_([tuple(r) for r in changed]))
                   .execution_options(synchronize_session=False))
    state.refreshed = utcnow()
    return len(keys)


def run(stop: threading.Event):
    settings = get_settings()
    while not stop.is_set():
        delay = settings.search_index_interval
        try:
            with SessionLocal.begin() as db:
                state = db.get(SearchState, 1)
                idle = state and state.phase == "ready" and not db.scalar(select(SearchChange.node_id).limit(1))
                throttled = False
                if not idle and db.bind.dialect.name == "mysql":
                    busy = dict(db.execute(text("SHOW GLOBAL STATUS WHERE Variable_name IN "
                                                "('Threads_running','Innodb_row_lock_current_waits')")).all())
                    if int(busy.get("Threads_running", 0)) > 6 or int(busy.get("Innodb_row_lock_current_waits", 0)):
                        delay, throttled = 30, True
                if not idle and not throttled:
                    advance(db, settings.search_index_batch)
        except Exception as exc:
            logging.getLogger(__name__).warning("Search indexing delayed (%s)", type(exc).__name__)
            delay = 60
        stop.wait(delay)
