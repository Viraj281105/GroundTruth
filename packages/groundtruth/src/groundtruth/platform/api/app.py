"""FastAPI application exposing the verification pipeline.

**Owner: Bhumi.**

This module talks to the engine through exactly three names — ``run_analysis``,
``describe_engine`` and ``ENGINE_VERSION`` — and otherwise knows nothing about
how an analysis is computed. Swapping the estimator, the solver or the whole
engine internals requires no change here.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

from groundtruth import __version__
from groundtruth.contracts import CONTRACT_VERSION
from groundtruth.contracts.errors import (
    CaseDefinitionError,
    ConfigurationError,
    DataUnavailableError,
)
from groundtruth.contracts.result import AnalysisResult, EngineStatus, ErrorCode
from groundtruth.engine import ENGINE_VERSION, describe_engine, run_analysis
from groundtruth.logging import log_context
from groundtruth.observability import setup_telemetry
from groundtruth.platform.api.auth import router as auth_router
from groundtruth.platform.api.claims import router as claims_router
from groundtruth.platform.api.error_envelope import ErrorEnvelopeMiddleware
from groundtruth.platform.api.errors import ApiErrorBody, case_validation_error
from groundtruth.platform.api.events import router as events_router
from groundtruth.platform.api.exports import router as exports_router
from groundtruth.platform.api.jobs import router as jobs_router
from groundtruth.platform.api.ledger import router as ledger_router
from groundtruth.platform.api.openapi_schema import install_openapi
from groundtruth.platform.api.orgs import router as orgs_router
from groundtruth.platform.api.portfolio import router as portfolio_router
from groundtruth.platform.api.project_claims import router as project_claims_router
from groundtruth.platform.api.project_documents import router as project_documents_router
from groundtruth.platform.api.project_observations import router as project_observations_router
from groundtruth.platform.api.projects import router as projects_router
from groundtruth.platform.api.rate_limits import spend_submission
from groundtruth.platform.api.runs import router as runs_router
from groundtruth.platform.api.schemas import (
    CaseDetail,
    CaseSummary,
    CreateCaseRequest,
    EngineFailureBody,
    HealthResponse,
    MessageErrorBody,
    VerificationRequest,
    VerificationResponse,
)
from groundtruth.platform.api.scope import accessible_projects, audit, case_dependency
from groundtruth.platform.api.security_headers import SecurityHeadersMiddleware
from groundtruth.platform.api.tiles import router as tiles_router
from groundtruth.platform.api.v2 import router as v2_router
from groundtruth.platform.audit.service import record_event
from groundtruth.platform.auth.authz import Action, Capability, Context, ProjectAccess
from groundtruth.platform.auth.csrf import CsrfOriginMiddleware
from groundtruth.platform.auth.deps import UserView, require_role, resolve_sessions
from groundtruth.platform.cases.creator import create_and_register_case
from groundtruth.platform.cases.registry import (
    CaseValidationError,
    get_case,
    load_all_cases,
)
from groundtruth.platform.config import get_settings
from groundtruth.platform.datasets.access import earth_engine_access, synthetic_access
from groundtruth.platform.datasets.evidence_registry import get_global_evidence_registry
from groundtruth.platform.datasets.synthetic import simulation_pin
from groundtruth.platform.metrics import outcome_of_engine_status, record_outcome, stage_timer
from groundtruth.platform.reports.narrative import generate_report

_log = logging.getLogger("groundtruth.auth")


def refuse_unsafe_production(settings: Any) -> None:
    """Stop a production API that would serve writes without sign-in (#51).

    ``AUTH_REQUIRED=false`` turns off the role-only gates, such as the claims workbench's. That
    is a development convenience; in production it is a hole, so the API refuses to start
    instead of logging a warning nobody reads.
    """
    if settings.app_env == "production" and not settings.auth_required:
        raise ConfigurationError(
            "Refusing to start: APP_ENV=production with AUTH_REQUIRED=false would let anyone "
            "who can reach this API use its write endpoints. Set AUTH_REQUIRED=true."
        )


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    refuse_unsafe_production(get_settings())
    if not get_settings().auth_required:
        _log.warning(
            "AUTH_REQUIRED is false: the role-only gates, such as the claims workbench's, are "
            "off for anyone who can reach this API (case creation, project-scoped reads and "
            "runs still require a session). Set AUTH_REQUIRED=true for any shared deployment; "
            "production refuses to start without it."
        )
    yield


app = FastAPI(
    lifespan=_lifespan,
    title="GroundTruth",
    version=__version__,
    description=(
        "Independent causal verification for climate restoration and carbon-credit claims. "
        "This API returns evidence bundles with full provenance, not bare scores. A divergence "
        "between an independent estimate and a developer claim is a trigger for accredited "
        "review, never a finding of fraud."
    ),
)

setup_telemetry(app)  # no-op unless OpenTelemetry is installed and an endpoint is set

# Added before CORS so CORS is outermost and a rejected request still carries CORS headers.
app.add_middleware(CsrfOriginMiddleware, allowed_origins=lambda: get_settings().cors_origins)
# Wraps everything above, so the CSRF rejection gets the same error envelope as any route, and
# sits inside CORS so even an unexpected 500 carries CORS headers (#39).
app.add_middleware(ErrorEnvelopeMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["*"],
    # Without this a browser hides these from page scripts, so a downloaded report's ledger
    # seal could not be read by the web app.
    expose_headers=[
        "Content-Disposition",
        "X-GroundTruth-Data-Mode",
        "X-GroundTruth-Ledger",
        "X-GroundTruth-Ledger-Record",
        "X-GroundTruth-Ledger-Sequence",
        "X-GroundTruth-Ledger-Root",
        "X-GroundTruth-Report-SHA256",
        "X-GroundTruth-SHA256",
    ],
)
# Outermost, so every response carries the security headers: errors, 500s and CORS
# preflights included (#51).
app.add_middleware(SecurityHeadersMiddleware)

# Stored-run endpoints (issue #35). They read the evidence store lazily, so the endpoints
# below keep working with no database configured.
app.include_router(runs_router)
app.include_router(jobs_router)
app.include_router(events_router)
app.include_router(tiles_router)
app.include_router(claims_router)
app.include_router(auth_router)
app.include_router(orgs_router)
app.include_router(portfolio_router)
app.include_router(projects_router)
app.include_router(project_documents_router)
app.include_router(project_claims_router)
app.include_router(ledger_router)
app.include_router(project_observations_router)
app.include_router(v2_router)
app.include_router(exports_router, include_in_schema=False)

# The frontend's TypeScript types are generated from this schema (issue #17); the served
# /openapi.json and the committed snapshot are built by the same function.
install_openapi(app)


def _either(*schemas: str) -> dict[str, Any]:
    """An OpenAPI response body that may be any one of the named schemas."""
    refs = [{"$ref": f"#/components/schemas/{name}"} for name in schemas]
    return {"application/json": {"schema": {"anyOf": refs}}}


_ENGINE_FAILURE = {"model": EngineFailureBody}

ERROR_STATUS: dict[ErrorCode, int] = {
    ErrorCode.INVALID_REQUEST: 422,
    ErrorCode.CONTRACT_VERSION_MISMATCH: 409,
    ErrorCode.DATA_UNAVAILABLE: 503,
    ErrorCode.INSUFFICIENT_DATA: 422,
    ErrorCode.DONOR_POOL_INADEQUATE: 422,
    ErrorCode.ESTIMATION_FAILED: 500,
    ErrorCode.NOT_IMPLEMENTED: 501,
    ErrorCode.INTERNAL_ERROR: 500,
}
"""Maps contract error codes to HTTP status. The UI reads the code, not the prose."""


def _summary(case_id: str) -> CaseSummary:
    case = get_case(case_id)
    return CaseSummary(
        case_id=case.case_id,
        name=case.claim.name,
        country=case.claim.country,
        standard=case.claim.standard.value,
        registry_id=case.claim.registry_id,
        ecosystem=case.ecosystem,
        indicator=case.indicator.value,
        pre_period=f"{case.window.pre_start}-{case.window.pre_end}",
        post_period=f"{case.window.post_start}-{case.window.post_end}",
        status=case.status,
        has_known_reference=bool(case.known_reference),
    )


@app.get("/health", response_model=HealthResponse, tags=["meta"])
def health() -> HealthResponse:
    """Liveness and honest capability reporting."""
    capabilities = describe_engine()
    registry = get_global_evidence_registry()
    stats = registry.get_summary_statistics()
    return HealthResponse(
        version=__version__,
        engine_version=ENGINE_VERSION,
        contract_version=CONTRACT_VERSION,
        earth_observation_implemented=registry.earth_observation_implemented(),
        genai_narration_implemented=get_settings().genai_configured,
        evidence_sources_total=stats["total_registered"],
        evidence_sources_operational=stats["operational_count"],
        evidence_sources_usable_for_production=stats["usable_for_production_count"],
        cases_available=len(load_all_cases()),
        engine_capabilities=capabilities["implemented"],
    )


@app.get(
    "/cases",
    response_model=list[CaseSummary],
    tags=["cases"],
    responses={401: {"model": MessageErrorBody, "description": "Not signed in."}},
)
def list_case_summaries(request: Request, ctx: Context) -> list[CaseSummary]:
    """List the case definitions whose projects the active organization owns or was granted."""
    visible = {p.case_id for p in accessible_projects(request, ctx) if p.case_id is not None}
    return [_summary(cid) for cid in load_all_cases() if cid in visible]


@app.get(
    "/cases/{case_id}",
    response_model=CaseDetail,
    tags=["cases"],
    dependencies=[Depends(case_dependency(Capability.OVERVIEW))],
    responses={404: {"model": MessageErrorBody, "description": "Unknown case, or no access."}},
)
def get_case_detail(case_id: str) -> CaseDetail:
    """Return one case definition in full."""
    return _case_detail(case_id)


def _case_detail(case_id: str) -> CaseDetail:
    try:
        case = get_case(case_id)
    except CaseDefinitionError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    base = _summary(case_id)
    return CaseDetail(
        **base.model_dump(),
        area_ha=case.claim.project_area_ha,
        donor_search_region=case.donor_search_region.strip(),
        donor_pool_size=case.donor_pool_size,
        covariates=list(case.covariates),
        known_reference=case.known_reference,
        notes=case.notes.strip(),
    )


@app.post(
    "/cases",
    response_model=CaseDetail,
    tags=["cases"],
    responses={
        422: {
            "description": "The body is invalid (a validation error), or the case is refused "
            "with a structured code and the offending field: `invalid_case` or "
            "`case_status_requires_review`.",
            "content": _either("HTTPValidationError", "ApiErrorBody"),
        },
    },
)
def create_case(
    body: CreateCaseRequest,
    http_request: Request,
    # Always enforced, even with AUTH_REQUIRED=false: this route writes files (#51).
    user: Annotated[UserView | None, Depends(require_role("user", always=True))],
) -> CaseDetail:
    """Create, calibrate and register a new project case.

    Everything is validated before anything is written. A rejected case answers a structured
    422 (`invalid_case`, with the field named, or `case_status_requires_review`) and leaves
    no file behind. Cases are always created as `scaffolded`. Sign-in is always required, and
    the creation is audited (`case.create`).
    """
    try:
        case = create_and_register_case(
            name=body.name,
            country=body.country,
            ecosystem=body.ecosystem,
            standard=body.standard,
            registry_id=body.registry_id,
            area_ha=body.area_ha,
            crediting_period_start=body.crediting_period_start,
            crediting_period_end=body.crediting_period_end,
            claimed_credits_tco2e=body.claimed_credits_tco2e,
            indicator=body.indicator,
            donor_pool_size=body.donor_pool_size,
            pre_start=body.pre_start,
            pre_end=body.pre_end,
            post_start=body.post_start,
            post_end=body.post_end,
            boundary_geojson=body.boundary_geojson,
            custom_case_id=body.case_id,
            status=body.status,
        )
    except CaseValidationError as exc:
        raise case_validation_error(exc) from exc
    with resolve_sessions(http_request)() as db:
        record_event(
            db,
            action="case.create",
            outcome="success",
            actor_user_id=user.id if user is not None else None,
            organization_id=None,
            resource_type="case",
            resource_id=case.case_id,
            request=http_request,
            details={"status": str(case.status)},
        )
        db.commit()
    return _case_detail(case.case_id)


@app.post(
    "/cases/{case_id}/verify",
    response_model=VerificationResponse,
    tags=["verification"],
    dependencies=[Depends(require_role("user"))],
    responses={
        404: {"model": MessageErrorBody, "description": "Unknown case, or no access."},
        409: {**_ENGINE_FAILURE, "description": "Unsupported contract version."},
        # 422 means two different things here, and both are documented, not one or other.
        422: {
            "description": "Either the request body is invalid (a validation error), or the "
            "engine refused or rejected the request (an engine failure, where `is_refusal` "
            "says which). A refusal is a legitimate outcome, not a malfunction.",
            "content": _either("HTTPValidationError", "EngineFailureBody", "ApiErrorBody"),
        },
        429: {
            "model": ApiErrorBody,
            "description": "Over the per-user analysis submission limit "
            "(`too_many_submissions`, shared with `POST /jobs`). See `Retry-After`.",
        },
        500: {**_ENGINE_FAILURE, "description": "The engine failed to estimate."},
        501: {
            "description": "Not implemented: observed data (a plain message), or a capability "
            "the engine does not have (an engine failure).",
            "content": _either("MessageErrorBody", "EngineFailureBody"),
        },
        503: {**_ENGINE_FAILURE, "description": "A required dataset could not be retrieved."},
    },
)
def verify(
    case_id: str,
    request: VerificationRequest,
    http_request: Request,
    access: Annotated[
        ProjectAccess,
        Depends(case_dependency(Capability.EDIT, action=Action.START_RUN)),
    ],
) -> VerificationResponse:
    """Run the verification pipeline for a case.

    Needs what starting a job needs: a role that may start runs in the organization that owns
    the case's project. The run is audited (`run.start`).

    Synchronous today. The analysis job lifecycle (queue, poll, cancel) is
    tracked separately; this endpoint keeps the same response shape so the
    frontend contract does not change when it moves behind a job.
    """
    try:
        case = get_case(case_id)
    except CaseDefinitionError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    settings = get_settings()
    # Check explicit data_mode or fallback to request.synthetic
    if request.data_mode is not None:
        mode_str = str(request.data_mode).strip().upper()
        if mode_str in ("REAL_OBSERVATIONS", "OBSERVED", "REAL"):
            is_synthetic = False
        elif mode_str in ("SIMULATED", "SYNTHETIC"):
            is_synthetic = True
        else:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Unsupported data_mode {request.data_mode!r}; expected 'observed' or 'simulated'."
                ),
            )
    else:
        is_synthetic = request.synthetic

    try:
        min_donors = case.resolve_min_donors(request.min_donors)
    except CaseValidationError as exc:
        raise case_validation_error(exc) from exc
    analysis_request = case.to_request(
        data_mode="simulated" if is_synthetic else "observed",
        seed=settings.random_seed,
        min_donors=min_donors,
        # The slider's effect is part of the specification, as on POST /jobs (#42, #47).
        datasets=(simulation_pin(request.true_effect),) if is_synthetic else (),
    )

    try:
        data = (
            synthetic_access(analysis_request, true_effect=request.true_effect)
            if is_synthetic
            else earth_engine_access(analysis_request)
        )
    except DataUnavailableError as exc:
        # Observed-data access is refused, never silently served from fixtures.
        raise HTTPException(status_code=501, detail=str(exc)) from exc

    spend_submission(
        http_request,
        user_id=access.ctx.user_id,
        organization_id=access.ctx.org_id,
        path="verify",
        case_id=case_id,
    )
    audit(
        http_request,
        access.ctx,
        action="run.start",
        resource_type="project",
        resource_id=access.project.id,
        details={"case_id": case_id, "path": "verify", "data_mode": analysis_request.data_mode},
    )
    # The engine creates the run id, so lines it logs here carry case and stage; the run id
    # joins once it returns (#50).
    with log_context(case_id=case_id, stage="engine", path="verify"), stage_timer("engine"):
        result: AnalysisResult = run_analysis(analysis_request, data)
    record_outcome(outcome_of_engine_status(result.status.value), path="verify")
    with log_context(run_id=result.run_id, case_id=case_id, stage="record", path="verify"):
        _log.info("verify finished: engine status %s", result.status.value)

    if result.status is not EngineStatus.COMPLETED:
        assert result.error is not None  # guaranteed by the contract validator
        raise HTTPException(
            status_code=ERROR_STATUS.get(result.error.code, 500),
            detail={
                "code": result.error.code.value,
                "message": result.error.message,
                "stage": result.error.stage,
                "is_refusal": result.error.is_refusal,
                "remediation": result.error.remediation,
                "run_id": result.run_id,
            },
        )

    bundle = result.bundle
    assert bundle is not None and bundle.verdict is not None
    report = generate_report(bundle) if request.include_report else None

    return VerificationResponse(
        run_id=result.run_id,
        case_id=result.case_id,
        spec_hash=result.spec_hash,
        engine_version=result.engine.engine_version,
        contract_version=result.contract_version,
        data_mode="simulated" if result.is_simulated else "observed",
        duration_ms=result.metrics.duration_ms,
        verdict_label=bundle.verdict.label,
        verdict_rationale=bundle.verdict.rationale,
        caveats=list(bundle.verdict.caveats),
        warnings=list(bundle.warnings),
        bundle=bundle,
        report_markdown=report.markdown if report else None,
        report_generator=report.generator if report else None,
    )
