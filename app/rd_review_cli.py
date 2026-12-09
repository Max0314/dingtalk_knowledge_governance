"""Operator-only entry point for a short-lived, isolated pilot container."""
import argparse
import asyncio
from collections import Counter
import json
import sys

from sqlalchemy import select

from . import rd_review as pilot
from .config import get_settings
from .db import SessionLocal
from .rd_review_db import RDPilotBatch, RDPilotSample
from .rd_review_model import PilotModelError


def arguments():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="operation", required=True)
    for name in ("preview", "prepare"):
        command = sub.add_parser(name)
        command.add_argument("--limit", type=int, default=20)
        command.add_argument("--after-batch")
        if name == "prepare":
            command.add_argument("--model", required=True)
            command.add_argument("--request-key", required=True)
            command.add_argument("--token-cap", type=int, default=140000)
    command = sub.add_parser("probe")
    command.add_argument("--model", required=True)
    for name in ("approve", "run", "report", "stop"):
        command = sub.add_parser(name)
        command.add_argument("--batch", required=True)
        if name in ("approve", "run"):
            command.add_argument("--manifest", required=True)
        if name == "approve":
            command.add_argument("--approval-ref", required=True)
        if name == "run":
            command.add_argument("--current-content", action="store_true")
    return parser.parse_args()


def status(batch):
    return {"batchId": batch.id, "manifest": batch.manifest_hash, "state": batch.state, "modelId": batch.model_id}


def safe_report(db, batch_id):
    report = pilot.report(db, batch_id)
    items = report.pop("items")
    report["scores"] = [{k: row[k] for k in ("position", "department", "state", "code", "tokens")} |
                        {"old": (row["old"] or {}).get("score"), "new": (row["new"] or {}).get("score"),
                         "basicScore": (row["new"] or {}).get("basicScore"),
                         "fallbackReason": (row["new"] or {}).get("fallbackReason"),
                         "genre": (row["new"] or {}).get("genre", row["genreHint"]),
                         "suggestion": (row["new"] or {}).get("suggestion"),
                         "newStatus": (row["new"] or {}).get("status"),
                         "sourceMode": (row["new"] or row["old"] or {}).get("sourceMode")} for row in items]
    return report


def execute(args):
    settings = get_settings()
    if args.operation == "probe":
        return asyncio.run(pilot.probe(args.model, settings))
    if args.operation == "run":
        asyncio.run(pilot.run(args.batch, args.manifest, settings, current_content=args.current_content))
        with SessionLocal() as db:
            return safe_report(db, args.batch)
    with SessionLocal() as db:
        if args.operation in {"preview", "prepare"}:
            exclude = []
            if args.after_batch:
                parent = db.get(RDPilotBatch, args.after_batch)
                if not parent or parent.parent_batch:
                    raise pilot.PilotError("expansion_not_eligible")
                previous = pilot.report(db, args.after_batch)
                paid = previous["usage"]["totalTokens"]
                if (previous["state"] != "complete" or previous["sampleCount"] != 20 or previous["scored"] < 16
                        or previous["comparison"]["pairedModelScores"] < 16 or previous["usage"]["unsettledTokens"]
                        or paid > 100000 or max((x["tokens"] for x in previous["items"]), default=0) > 7000):
                    raise pilot.PilotError("expansion_gate_not_met")
                if args.limit > 20:
                    raise pilot.PilotError("expansion_limit_invalid", 422)
                if args.operation == "prepare" and args.model != previous["modelId"]:
                    raise pilot.PilotError("expansion_model_changed")
                exclude = list(db.scalars(select(RDPilotSample.node_id).where(RDPilotSample.batch_id == args.after_batch)))
            elif args.limit > 20:
                raise pilot.PilotError("first_batch_limit_invalid", 422)
            selection = pilot.recent_candidates(db, settings, limit=args.limit, exclude=exclude)
            items = selection["items"]
            summary = {"requested": args.limit, "eligible": len(items), "checked": selection["checked"],
                       "byDepartment": dict(Counter(i["department"] for i in items)),
                       "byGenre": dict(Counter(i["genre"] for i in items)),
                       "oldest": items[-1]["createdAt"] if items else None, "newest": items[0]["createdAt"] if items else None}
            if args.operation == "preview":
                return summary
            if len(items) != args.limit:
                raise pilot.PilotError("not_enough_eligible_candidates")
            batch = pilot.make_draft(db, node_ids=[i["nodeId"] for i in items], model_id=args.model,
                                     token_cap=args.token_cap, attempt_cap=2 * args.limit,
                                     request_key=args.request_key, actor="authorized-operations", settings=settings,
                                     parent_batch=args.after_batch)
            return {**summary, **status(batch)}
        if args.operation == "approve":
            return status(pilot.approve(db, args.batch, args.manifest, "authorized-operations", args.approval_ref, settings))
        if args.operation == "stop":
            return status(pilot.stop(db, args.batch))
        return safe_report(db, args.batch)


def main():
    args = arguments()
    try:
        output = execute(args)
    except (pilot.PilotError, PilotModelError) as exc:
        print(json.dumps({"status": "blocked", "code": exc.code}), flush=True)
        return 2
    except Exception as exc:
        # Do not let traceback arguments include credentials or document text.
        print(json.dumps({"status": "failed", "errorType": type(exc).__name__}), flush=True)
        return 1
    print(json.dumps(output, ensure_ascii=True), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
