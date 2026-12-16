"""One explicitly scoped list of failed audit IDs. Never enumerate or reopen the queue."""
import asyncio
from collections import Counter

from sqlalchemy import select

from . import audit_bridge as bridge
from .bi_projection import install_change_hooks
from .db import Document, FileAuditEvent as Event, SessionLocal
from .dingtalk_rate import shared_lock
from .integrations import DingtalkClient
from .metadata_compensation import _mode


def _eligible(e):
    if (not e or not e.processed or e.metadata_applied_at or e.matched_node_id or not e.biz_id
            or not e.biz_id.isascii() or not e.biz_id.isdecimal() or not bridge._is_wiki_write(e)):
        return False
    action = bridge._action_kind(e)
    return ((action == "delete" and e.resolution == "dead_letter_unmatched")
            or (action in {"review", "metadata", "modify"} and e.resolution == "dead_letter_locator_limit"))


def _apply(db, settings, eid, biz, link, node):
    event = db.get(Event, eid, with_for_update=True)
    if not _eligible(event) or event.biz_id != biz:
        return "changed"
    if bridge.workspace_name_is_ignored(settings, event.workspace_name):
        return "excluded"
    if bridge._action_kind(event) == "delete":
        key = bridge.verified_deleted_node(db, event, link)
        if not key:
            return "delete_unconfirmed"
        event.matched_node_id, event.match_status = key, "confirmed"
        bridge._handle_delete_restore(db, settings, event, "delete", {})
        return event.resolution
    if link["deleted"]:
        return "source_deleted"
    if (not node or not node.get("workspace_id") or node.get("type") != link["kind"]
            or node.get("node_id") != link["node"] or node.get("name") not in bridge._name_candidates(db, event)
            or not bridge._event_matches_node(db, event, node)):
        return "not_proven"
    doc = db.get(Document, link["node"], with_for_update=True)
    if doc and (doc.is_deleted or doc.workspace_id != node["workspace_id"]
                or (doc.storage_dentry_id and doc.storage_dentry_id != biz)
                or bridge._metadata_source_ms(db, doc) >= event.gmt_create):
        return "newer_or_conflicting"
    event.matched_node_id, event.match_status = link["node"], "confirmed"
    if bridge._upsert_audit_document(db, settings, event, node, "") is not None:
        bridge._finish(db, event, "metadata_recovered")
    return event.resolution


async def repair(settings, ids):
    """At most one storage and one Wiki lookup per page. No names, bodies or IDs in output."""
    _mode(settings)
    if (not settings.bi_push_enabled or settings.demo_mode or settings.notify_on_pass
            or not 1 <= len(ids) <= 20 or any(type(k) is not int or k <= 0 for k in ids)):
        raise ValueError("invalid_incident_scope")
    install_change_hooks()
    with SessionLocal() as db:
        selected = [(e.id, e.biz_id, bridge._action_kind(e)) for e in db.scalars(
            select(Event).where(Event.id.in_(ids)).order_by(Event.gmt_create.desc())) if _eligible(e)]
    result = Counter(excluded=len(set(ids))-len(selected))
    if not selected:
        return result
    client = DingtalkClient(settings)
    links = await client.storage_links([biz for _, biz, _ in selected])
    result["storage_calls"] += 1
    needed = sorted({links[biz]["node"] for _, biz, kind in selected if kind != "delete"
                     and biz in links and not links[biz]["deleted"]})
    nodes = {}
    if needed:
        for node in await client.batch_query_wiki_nodes(needed, settings.dingtalk_sync_operator_id):
            key = node["node_id"]
            nodes[key] = node if key not in nodes else None
        result["wiki_calls"] += 1
    # The worker shares this lock. Never hold it or a transaction over HTTP.
    for _ in range(60):
        with shared_lock(settings, "metadata-bridge") as lock:
            if lock is not None:
                with SessionLocal.begin() as db:
                    for eid, biz, _ in selected:
                        link = links.get(biz)
                        if not link:
                            result["no_storage_record"] += 1
                            continue
                        code = _apply(db, settings, eid, biz, link, nodes.get(link["node"]))
                        result[code] += 1
                return result
        await asyncio.sleep(1)
    raise RuntimeError("bridge_busy")
