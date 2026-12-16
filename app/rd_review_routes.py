"""Authenticated pilot administration and blind human assessment."""
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from . import rd_review as service
from .config import get_settings
from .db import Document
from .main import db_session, require_admin
from .rd_review_db import RDPilotAssessment, RDPilotBatch, RDPilotSample
from .rd_review_model import PilotModelError
from .rd_review_rubric import RUBRICS, WEIGHTS, fixed_checks


router = APIRouter(prefix="/api/v1/review-pilots")
admin_only = [Depends(require_admin)]


class Draft(BaseModel):
    node_ids: list[str] = Field(min_length=1, max_length=70)
    model_id: str = Field(min_length=1, max_length=128)
    sample_mode: str = Field(default="recent", pattern="^(recent|comparison)$")
    token_cap: int = Field(default=140000, ge=7000, le=454000)
    attempt_cap: int = Field(default=40, ge=2, le=138)


class Manifest(BaseModel):
    manifest: str = Field(pattern=r"^[0-9a-f]{64}$")


class Approve(Manifest):
    approval_ref: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


class Assignment(BaseModel):
    reviewers: list[str] = Field(min_length=2, max_length=2)
    adjudicator: str = Field(min_length=1, max_length=128)


class Assessment(BaseModel):
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    genre: str = Field(min_length=1, max_length=32)
    checks: list[list] = Field(default_factory=list, max_length=8)
    critical: str = Field(default="not_applicable", max_length=32)


def _actor(request):
    return (getattr(request.state, "user", None) or {}).get("union_id", "")


def _is_admin(request):
    try:
        require_admin(request)
        return True
    except HTTPException:
        return False


def _run(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except service.PilotError as exc:
        raise HTTPException(exc.status, {"code": exc.code}) from None
    except PilotModelError as exc:
        raise HTTPException(409, {"code": exc.code}) from None


@router.get("")
def list_pilots(request: Request, db=Depends(db_session)):
    if _is_admin(request):
        batches = db.execute(select(RDPilotBatch.id, RDPilotBatch.state, RDPilotBatch.model_id, RDPilotBatch.created_at)
                             .order_by(RDPilotBatch.created_at.desc()).limit(20)).all()
        return {"admin": True, "items": [{"batchId": r.id, "state": r.state, "modelId": r.model_id, "createdAt": r.created_at} for r in batches]}
    actor = _actor(request)
    # The table is bounded by pilot batch sizes and documented retention. Limit
    # non-admin polling to the most recent batches and never read doc bodies.
    batches = list(db.scalars(select(RDPilotBatch.id).where(RDPilotBatch.state.in_(("approved", "running", "complete", "paused")))
                             .order_by(RDPilotBatch.created_at.desc()).limit(10)))
    assigned = {s.batch_id for s in db.scalars(select(RDPilotSample).where(RDPilotSample.batch_id.in_(batches)))
                if actor and actor in [*s.assignments.get("reviewers", []), s.assignments.get("adjudicator")]}
    return {"admin": False, "items": [{"batchId": b} for b in batches if b in assigned]}


@router.get("/candidates", dependencies=admin_only)
def candidates(limit: int = Query(default=20, ge=1, le=70), db=Depends(db_session)):
    return _run(service.recent_candidates, db, get_settings(), limit=limit)


@router.get("/rubric")
def rubric():
    return {"items": [{"genre": title, "tier": entry.tier, "critical": entry.critical,
                      "checks": [{"label": word, "points": weight} for word, weight in zip(fixed_checks(title), WEIGHTS)] if entry.tier != "D" else []}
                      for title, entry in RUBRICS.items()]}


@router.post("", status_code=201, dependencies=admin_only)
def draft(payload: Draft, request: Request, request_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=96),
          db=Depends(db_session)):
    if not get_settings().demo_mode:
        raise HTTPException(410, "试点评审已停用，请使用正式抽评。")
    batch = _run(service.make_draft, db, **payload.model_dump(), request_key=request_key, actor=_actor(request))
    return {"batchId": batch.id, "state": batch.state, "manifest": batch.manifest_hash}


@router.post("/{batch_id}/approve", dependencies=admin_only)
def approve(batch_id: str, payload: Approve, request: Request, db=Depends(db_session)):
    if not get_settings().demo_mode:
        raise HTTPException(410, "试点评审已停用。")
    batch = _run(service.approve, db, batch_id, payload.manifest, _actor(request), payload.approval_ref)
    return {"batchId": batch.id, "state": batch.state}


@router.post("/{batch_id}/start", dependencies=admin_only, status_code=202)
@router.post("/{batch_id}/resume", dependencies=admin_only, status_code=202)
def start(batch_id: str, payload: Manifest, db=Depends(db_session)):
    # The web API runs metadata-only. Sending is performed by the isolated
    # operator command, never by an ASGI request/background task.
    return _run(service.start, db, batch_id, payload.manifest, execution_enabled=False)


@router.post("/{batch_id}/stop", dependencies=admin_only, status_code=202)
def stop(batch_id: str, db=Depends(db_session)):
    batch = _run(service.stop, db, batch_id)
    return {"batchId": batch.id, "state": batch.state}


@router.get("/{batch_id}")
def detail(batch_id: str, request: Request, db=Depends(db_session)):
    actor = _actor(request)
    items = list(db.scalars(select(RDPilotSample).where(RDPilotSample.batch_id == batch_id).order_by(RDPilotSample.position)))
    assigned = [s for s in items if actor and actor in [*s.assignments.get("reviewers", []), s.assignments.get("adjudicator")]]
    if _is_admin(request) and not assigned:
        return _run(service.report, db, batch_id)
    inputs = []
    for item in assigned:
        if not service.allowed_assessor(db, item, actor):
            continue
        doc = db.get(Document, item.node_id)
        own = db.get(RDPilotAssessment, (item.id, actor))
        estimate, pending = service.reference(db, item)
        inputs.append({"sampleId": item.id, "name": item.source_name, "url": doc.url, "version": item.node_version,
                       "locked": own is not None, "mode": "adjudicate" if item.assignments["adjudicator"] == actor else "assessment",
                       "needsAdjudication": pending, "referenceLocked": estimate is not None})
    if not inputs:
        raise HTTPException(403, {"code": "not_assigned_to_pilot"})
    return {"batchId": batch_id, "assessmentOnly": True, "items": inputs}


@router.post("/{batch_id}/samples/{sample_id}/assign", dependencies=admin_only)
def assign(batch_id: str, sample_id: str, payload: Assignment, db=Depends(db_session)):
    _run(service.assign, db, batch_id, sample_id, payload.reviewers, payload.adjudicator)
    return {"assigned": True}


@router.post("/{batch_id}/samples/{sample_id}/assessment")
def assess(batch_id: str, sample_id: str, payload: Assessment, request: Request, db=Depends(db_session)):
    _run(service.submit_assessment, db, batch_id, sample_id, _actor(request), payload.version, payload.genre, payload.checks, payload.critical)
    return {"locked": True}


@router.post("/{batch_id}/samples/{sample_id}/adjudicate")
def adjudicate(batch_id: str, sample_id: str, payload: Assessment, request: Request, db=Depends(db_session)):
    _run(service.submit_assessment, db, batch_id, sample_id, _actor(request), payload.version, payload.genre, payload.checks, payload.critical, adjudicate=True)
    return {"referenceLocked": True}
