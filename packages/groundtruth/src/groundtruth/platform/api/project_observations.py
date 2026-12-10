"""Observation-ingestion routes: request satellite observations for a project, and watch them.

A request is validated against the project's own boundary and queued; the worker process runs it
(see ``platform/projects/ingestion.py``). These routes never fetch anything themselves, so a slow
or unreachable satellite provider cannot hang the API, and a request can only ever target a
project the caller may edit. Status is always the row the worker last wrote, never a guess.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from groundtruth.platform.api.errors import ApiErrorBody
from groundtruth.platform.api.scope import audit
from groundtruth.platform.auth.authz import Action, Capability, ProjectAccess, require_project
from groundtruth.platform.auth.deps import resolve_sessions
from groundtruth.platform.auth.service import auth_error
from groundtruth.platform.config import get_settings
from groundtruth.platform.projects import ingestion
from groundtruth.platform.store.models import ObservationIngestionRow

router = APIRouter(tags=["project-observations"])

_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ApiErrorBody, "description": "Not signed in."},
    403: {"model": ApiErrorBody, "description": "Your access level or role does not allow this."},
    404: {"model": ApiErrorBody, "description": "Unknown project or ingestion."},
    409: {"model": ApiErrorBody, "description": "An ingestion is already queued or running."},
    422: {"model": ApiErrorBody, "description": "The request cannot be accepted."},
    503: {"model": ApiErrorBody, "description": "No database, or ingestion is switched off."},
}

Viewer = Annotated[ProjectAccess, Depends(require_project(Capability.OVERVIEW))]
Editor = Annotated[
    ProjectAccess, Depends(require_project(Capability.EDIT, action=Action.EDIT_PROJECT))
]

WAITING_HINT_AFTER_SECONDS = 300

IngestionStatus = Literal["queued", "running", "succeeded", "partial", "failed", "cancelled"]
YearState = Literal["observed", "partial_coverage", "no_usable_data"]


class IngestionRequest(BaseModel):
    """What to ingest. Every field has a default, and the server re-validates all of them."""

    start_year: int = Field(description="First calendar year (Sentinel-2 L2A starts in 2017).")
    end_year: int | None = Field(default=None, description="Last year; defaults to start_year.")
    window_start: str = Field(default="06-01", description="Season start, MM-DD.")
    window_end: str = Field(default="06-30", description="Season end, MM-DD (same calendar year).")
    max_cloud_cover: float = Field(default=25.0, description="Scene cloud cover limit, percent.")
    indicators: list[str] | None = Field(
        default=None, description="Subset of ndvi, evi, ndmi, nbr. NDVI is always stored."
    )
    resolution_m: float = Field(default=100.0, description="Analysis grid size in metres.")
    max_scenes_per_year: int = Field(default=3, description="Scenes combined per year.")


class IngestionParamsView(BaseModel):
    """The parameters a request was accepted with, after server validation."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    start_year: int
    """First calendar year."""
    end_year: int
    """Last calendar year."""
    window_start: str
    """Season start in each year, MM-DD."""
    window_end: str
    """Season end in each year, MM-DD."""
    max_cloud_cover: float
    """Scene cloud cover limit, percent."""
    indicators: list[str]
    """Indicators computed: some of ndvi, evi, ndmi, nbr."""
    resolution_m: float
    """Analysis grid size in metres."""
    max_scenes_per_year: int
    """Most scenes combined per year."""
    platform: str = "sentinel-2"
    """Satellite platform."""


class IngestionYearView(BaseModel):
    """What one requested year produced."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    year: int
    """The calendar year."""
    state: YearState = Field(
        description="observed: value and coverage ok; partial_coverage: value exists but the "
        "area is not fully covered; no_usable_data: left empty, never estimated."
    )
    n_scenes: int | None = None
    """Scenes combined for the year."""
    scene_ids: list[str] = []
    """Identifiers of those scenes in the catalogue."""
    acquisition_dates: list[str] = []
    """When each scene was acquired."""
    contributing_tiles: list[str] = []
    """Satellite tiles the scenes came from."""
    aoi_coverage_pct: float | None = None
    """Percent of the project area the scenes cover."""
    clear_pixel_fraction: float | None = None
    """Fraction of grid cells inside the area that were clear of cloud."""
    is_spatially_complete: bool | None = None
    """True when coverage reaches the threshold."""
    values: dict[str, float | None] = {}
    """One value per indicator for the area; null when it could not be measured."""


class IngestionCoverageView(BaseModel):
    """How completely the requested years were covered."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    threshold_pct: float
    """Coverage of the area a year needs to count as complete, percent."""
    complete_years: list[int]
    """Years at or above the threshold."""
    partial_years: list[int]
    """Years with a value but below the threshold."""
    years_without_data: list[int]
    """Years left empty; never estimated."""


class StoredBundleView(BaseModel):
    """One evidence file the ingestion stored."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    file: str
    """File name in the project's evidence cache."""
    sha256: str
    """SHA-256 of the file as stored."""


class IngestionResultView(BaseModel):
    """What a finished ingestion produced, with its provenance."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    catalog_url: str | None = None
    """STAC catalogue the scenes were found in."""
    platform: str | None = None
    """Satellite platform."""
    collection: str | None = None
    """Catalogue collection, e.g. `sentinel-2-l2a`."""
    bbox: list[float] = []
    """Bounding box searched: west, south, east, north (degrees)."""
    years_requested: list[int] = []
    """Every year asked for."""
    years: list[IngestionYearView] = []
    """What each year produced."""
    coverage: IngestionCoverageView | None = None
    """Coverage across the years."""
    stored_bundles: dict[str, StoredBundleView] = {}
    """Evidence file stored per indicator."""
    limitations: list[str] = []
    """What these values cannot show."""
    code_version: str | None = None
    """Version of the code that processed the scenes."""
    method: str | None = None
    """How scenes were masked and reduced."""


class IngestionView(BaseModel):
    """One request for satellite observations, as the worker last recorded it."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    id: str
    """The request's id."""
    project_id: str
    """The project."""
    status: IngestionStatus
    """`queued`, `running`, `succeeded`, `partial`, `failed` or `cancelled`."""
    status_detail: str | None
    """What happened, in plain language."""
    error_code: str | None
    """Why it failed, as a stable code; null unless failed."""
    params: IngestionParamsView
    """The parameters accepted."""
    requested_by: str | None
    """Id of the user who requested it."""
    created_at: datetime
    """When it was requested."""
    started_at: datetime | None
    """When the worker started it."""
    finished_at: datetime | None
    """When it finished."""
    age_seconds: int = Field(description="Seconds since the request was made (or finished).")
    waiting_hint: str | None = Field(
        default=None, description="Set when a queued request has waited unusually long."
    )
    result: IngestionResultView | None
    """What it produced; null until it finishes."""
    ledger_record_id: str | None
    """The ledger record that recorded the stored evidence."""


class IngestionLimitsView(BaseModel):
    """The limits a request is checked against."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    first_year: int
    """Earliest year that can be requested."""
    last_year: int
    """Latest year that can be requested (the current year)."""
    max_years: int
    """Most years in one request."""
    max_total_scenes: int
    """Most scenes in one request, across all years."""
    min_resolution_m: float
    """Finest grid size, metres."""
    max_resolution_m: float
    """Coarsest grid size, metres."""
    max_grid_pixels: int
    """Most grid cells the project area may need at the chosen grid size."""
    coverage_threshold_pct: float
    """Coverage a year needs to count as complete, percent."""
    indicators: list[str]
    """Indicators that can be requested."""
    default_indicators: list[str]
    """Indicators computed when none are named."""


class IngestionListView(BaseModel):
    """The project's ingestion requests, with the limits for a new one."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    project_id: str
    """The project."""
    enabled: bool
    """Whether this deployment accepts ingestion requests."""
    active: bool = Field(description="True while a request is queued or running.")
    limits: IngestionLimitsView
    """The limits a new request is checked against."""
    ingestions: list[IngestionView]
    """The 20 newest requests, newest first."""
    explanation: str
    """How requests are processed. Show it with the list."""


EXPLANATION = (
    "Requests are processed by the GroundTruth worker, not by this page. Sentinel-2 scenes are "
    "downloaded for your boundary, cloud-masked and reduced to one value per year. Years that "
    "cannot be measured stay empty and are never estimated, and partial coverage is reported as "
    "partial."
)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _view(row: ObservationIngestionRow) -> IngestionView:
    created = _aware(row.created_at) or datetime.now(UTC)
    finished = _aware(row.finished_at)
    ref = finished or datetime.now(UTC)
    age = max(int((ref - created).total_seconds()), 0)
    hint = None
    if row.status == "queued" and age > WAITING_HINT_AFTER_SECONDS:
        hint = (
            f"This request has been waiting {age // 60} minutes. No worker has picked it up; "
            "ask your operator whether the GroundTruth worker is running."
        )
    params = dict(row.params or {})
    params.setdefault("end_year", params.get("start_year"))
    return IngestionView(
        id=row.id,
        project_id=row.project_id,
        status=row.status,  # type: ignore[arg-type]
        status_detail=row.status_detail,
        error_code=row.error_code,
        params=IngestionParamsView(**params),
        requested_by=row.requested_by,
        created_at=created,
        started_at=_aware(row.started_at),
        finished_at=finished,
        age_seconds=age,
        waiting_hint=hint,
        result=IngestionResultView(**row.result) if row.result else None,
        ledger_record_id=row.ledger_record_id,
    )


def _reject(exc: ingestion.IngestionRequestError) -> HTTPException:
    status = {ingestion.E_BUSY: 409, ingestion.E_DISABLED: 503}.get(exc.code, 422)
    return HTTPException(
        status_code=status,
        detail={"code": exc.code, "message": exc.message, "hint": exc.hint},
    )


@router.get(
    "/projects/{project_id}/observations/ingestions",
    response_model=IngestionListView,
    summary="Observation ingestion requests for a project, newest first",
    responses=_ERRORS,
)
def list_ingestions(request: Request, access: Viewer) -> IngestionListView:
    """The project's 20 newest ingestion requests, each as the worker last recorded it, whether
    one is active, and the limits a new request is checked against. Any access level may list."""
    with resolve_sessions(request)() as db:
        rows = (
            db.execute(
                sa.select(ObservationIngestionRow)
                .where(ObservationIngestionRow.project_id == access.project.id)
                .order_by(ObservationIngestionRow.created_at.desc())
                .limit(20)
            )
            .scalars()
            .all()
        )
        views = [_view(r) for r in rows]
    return IngestionListView(
        project_id=access.project.id,
        enabled=get_settings().observation_ingestion_enabled,
        active=any(v.status in ingestion.ACTIVE_STATUSES for v in views),
        limits=IngestionLimitsView(**ingestion.limits()),
        ingestions=views,
        explanation=EXPLANATION,
    )


@router.post(
    "/projects/{project_id}/observations/ingestions",
    response_model=IngestionView,
    status_code=202,
    summary="Request satellite observations for the project boundary",
    responses=_ERRORS,
)
def request_ingestion(body: IngestionRequest, request: Request, access: Editor) -> IngestionView:
    """Validates the request against the project's own boundary and the limits, then queues it
    for the worker (202). Nothing is fetched here. One request per project may be active at a
    time (409 otherwise); 503 when this deployment has ingestion switched off. Needs edit
    access."""
    raw = body.model_dump()
    raw["end_year"] = body.end_year if body.end_year is not None else body.start_year
    with resolve_sessions(request)() as db:
        from groundtruth.platform.store.models import ProjectRow

        project = db.get(ProjectRow, access.project.id)
        if project is None:
            raise auth_error("not_found", "Project not found.")
        try:
            row = ingestion.enqueue(db, project, access.ctx.user_id, raw)
        except ingestion.IngestionRequestError as exc:
            raise _reject(exc) from exc
        db.commit()
        view = _view(row)
    audit(
        request,
        access.ctx,
        action="observations.ingest_requested",
        resource_type="project",
        resource_id=access.project.id,
        details={"ingestion_id": view.id, **view.params.model_dump()},
    )
    return view


@router.get(
    "/projects/{project_id}/observations/ingestions/{ingestion_id}",
    response_model=IngestionView,
    summary="One ingestion request",
    responses=_ERRORS,
)
def get_ingestion(ingestion_id: str, request: Request, access: Viewer) -> IngestionView:
    """One request as the worker last recorded it, with its result once finished. A request of
    another project is reported exactly like a missing one (404)."""
    with resolve_sessions(request)() as db:
        row = db.get(ObservationIngestionRow, ingestion_id)
        # An ingestion of another project is reported exactly like a missing one.
        if row is None or row.project_id != access.project.id:
            raise auth_error("not_found", "Ingestion not found.")
        return _view(row)


@router.post(
    "/projects/{project_id}/observations/ingestions/{ingestion_id}/cancel",
    response_model=IngestionView,
    summary="Cancel a request that has not started",
    responses=_ERRORS,
)
def cancel_ingestion(ingestion_id: str, request: Request, access: Editor) -> IngestionView:
    """Cancels a request that is still queued. A running or finished request cannot be cancelled
    (409 `cannot_cancel`). Needs edit access."""
    with resolve_sessions(request)() as db:
        row = db.get(ObservationIngestionRow, ingestion_id)
        if row is None or row.project_id != access.project.id:
            raise auth_error("not_found", "Ingestion not found.")
        if not ingestion.cancel_queued(db, row):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "cannot_cancel",
                    "message": "Only a request that has not started can be cancelled.",
                    "hint": "A running request cannot be interrupted safely; wait for it to finish.",
                },
            )
        db.commit()
        view = _view(row)
    audit(
        request,
        access.ctx,
        action="observations.ingest_cancelled",
        resource_type="project",
        resource_id=access.project.id,
        details={"ingestion_id": ingestion_id},
    )
    return view
