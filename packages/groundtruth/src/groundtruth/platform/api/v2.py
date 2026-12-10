"""GroundTruth 2.0 API Endpoints.

Provides REST endpoints for:
1. Evidence Registry & Source Lifecycles
2. Claim-Level Verification Engine (8 structured claim dimensions)
3. Groq LPU Environmental Intelligence & Due Diligence
4. Independent Validation Benchmark Suite
5. Cryptographic Audit Ledger & Reproducibility
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from groundtruth.claims.verification_engine import (
    verify_project_claims,
)
from groundtruth.engine import run_independent_benchmark_suite
from groundtruth.platform.api.errors import ApiErrorBody
from groundtruth.platform.api.rate_limiting import RateLimiter
from groundtruth.platform.auth.authz import (
    AccessContext,
    Capability,
    Context,
    ProjectAccess,
    authorize_project,
    get_access_context,
    require_project,
)
from groundtruth.platform.auth.deps import resolve_sessions
from groundtruth.platform.config import get_settings
from groundtruth.platform.datasets.evidence_registry import (
    SourceLifecycle,
    get_global_evidence_registry,
)
from groundtruth.platform.intelligence.groq_service import (
    IntelligenceMode,
    get_global_intelligence_service,
)
from groundtruth.platform.projects.claim_gaps import claim_gaps
from groundtruth.platform.store.models import ProjectRow

router = APIRouter(tags=["v2-intelligence-evidence"])

_SIGNED_IN: dict[int | str, dict[str, Any]] = {
    401: {"model": ApiErrorBody, "description": "Not signed in."},
    409: {"model": ApiErrorBody, "description": "No active organization chosen."},
}


# ---------------------------------------------------------------------------
# 1. Evidence Registry
# ---------------------------------------------------------------------------


class EvidenceSourceResponse(BaseModel):
    """Truthful classification of one dataset. Public reference metadata only (no tenant data)."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    source_id: str
    """The source's identifier."""
    title: str
    """The dataset's name."""
    provider: str
    """Who publishes it."""
    source_url: str
    """Where the dataset is published."""
    dataset_identifier: str
    """The publisher's identifier, or the local path, of the dataset."""
    version: str
    """Dataset version."""
    license: str
    """The dataset's licence."""
    permitted_usage: str
    """What the licence allows."""
    modality: str
    """Kind of data, e.g. `optical_surface_reflectance`, `gridded_meteorology`,
    `synthetic_benchmark`."""
    spatial_coverage: str
    """Area the dataset covers."""
    temporal_coverage_start: str
    """Start of the period the dataset covers."""
    temporal_coverage_end: str
    """End of the period the dataset covers."""
    spatial_resolution: str
    """Ground size of one cell or pixel."""
    temporal_resolution: str
    """Time between observations."""
    acquisition_date: str | None = None
    """When the data held locally was acquired, when known."""
    retrieval_timestamp: str | None = Field(
        default=None, description="Null when the dataset was never retrieved."
    )
    processing_history: list[dict[str, Any]]
    """Each transformation applied to the raw data: step name, algorithm, parameters, output."""
    data_quality_score: float | None = Field(
        default=None, description="Null unless measured from retrieved data."
    )
    completeness_percentage: float | None = Field(
        default=None, description="Null unless measured from retrieved data."
    )
    missingness_summary: str
    """What is missing from the data held, in plain language."""
    content_hash: str | None = Field(
        default=None, description="sha256 of a real local artefact; null otherwise."
    )
    lifecycle: str
    """`discovered`, `accessible`, `integrated`, `validated` or `quarantined`."""
    is_operational_integration: bool = Field(
        description="True only with a validated automated ingestion path."
    )
    sutva_compliant: bool
    """Whether the source suits the causal design's no-interference assumption (SUTVA)."""
    quarantine_reason: str | None = None
    """Why the source is quarantined; null otherwise."""
    notes: str = ""
    """Anything else a user of the source should know."""
    ingestion_mode: str = Field(
        description="automated_operational | manual_staging | curated_vector | "
        "accessible_unvalidated | scaffolded | quarantined | synthetic_simulated"
    )
    validation_status: str = Field(description="validated | unvalidated | failed | not_applicable")
    validation_evidence: str = "none"
    """What the validation rests on; `none` when not validated."""
    blocked_for_production_analysis: bool = True
    """True when the source may not feed a production analysis."""
    blocked_reason: str | None = None
    """Why it is blocked."""
    quality_measured: bool = False
    """Whether any quality figure was computed from retrieved data."""
    quality_note: str = ""
    """How quality was measured, or why it was not."""
    retrieval_status: str = "not_retrieved"
    """`retrieved` or `not_retrieved`."""
    retrieval_provenance: str | None = None
    """How the retrieved data was obtained."""
    content_hash_scope: str | None = None
    """Which file `content_hash` is computed over."""
    retrieved_temporal_coverage: str | None = None
    """The period actually retrieved, which may be shorter than the dataset's."""
    local_artifact_paths: list[str] = Field(default_factory=list)
    """Repository paths of the local files declared for this source."""
    artifacts_present: bool | None = None
    """Whether those files exist on this server; null when none are declared."""


class EvidenceRegistryResponse(BaseModel):
    """Every registered dataset, with counts by lifecycle and use."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    total_registered: int
    """Sources registered."""
    discovered: int
    """Sources in the `discovered` lifecycle state."""
    accessible: int
    """Sources in the `accessible` state."""
    integrated: int
    """Sources in the `integrated` state."""
    validated: int
    """Sources in the `validated` state."""
    quarantined: int
    """Sources in the `quarantined` state."""
    operational_count: int
    """Sources with a validated automated ingestion path."""
    usable_for_production_count: int = 0
    """Sources not blocked for production analysis."""
    blocked_count: int = 0
    """Sources blocked for production analysis."""
    synthetic_count: int = 0
    """Simulated sources."""
    ingestion_mode_counts: dict[str, int] = Field(default_factory=dict)
    """Sources per ingestion mode."""
    average_completeness: float | None = Field(
        default=None, description="Mean over sources with measured completeness; null if none."
    )
    completeness_measured_count: int = 0
    """Sources whose completeness was measured."""
    sources: list[EvidenceSourceResponse]
    """The sources listed, after any filter."""


@router.get(
    "/evidence-registry", response_model=EvidenceRegistryResponse, summary="List evidence sources"
)
@router.get(
    "/api/v1/evidence-registry",
    response_model=EvidenceRegistryResponse,
    summary="List evidence sources (v1)",
)
def list_evidence_sources(
    lifecycle: SourceLifecycle | None = Query(
        default=None, description="Filter by lifecycle state"
    ),
    operational_only: bool = Query(
        default=False, description="Filter to operational integrations only"
    ),
) -> EvidenceRegistryResponse:
    """Every dataset the platform knows of, each with an honest classification: whether it was
    retrieved, validated, or is blocked for production analysis and why. Counts cover the whole
    registry; `sources` respects the filters. Public reference metadata, so no sign-in is
    needed."""
    # Public reference metadata only: no tenant/project/user data is held in the registry,
    # so these endpoints are intentionally unauthenticated (documented, tested).
    registry = get_global_evidence_registry()
    sources = registry.list_sources(lifecycle=lifecycle, operational_only=operational_only)
    stats = registry.get_summary_statistics()
    return EvidenceRegistryResponse(
        total_registered=stats["total_registered"],
        discovered=stats["discovered"],
        accessible=stats["accessible"],
        integrated=stats["integrated"],
        validated=stats["validated"],
        quarantined=stats["quarantined"],
        operational_count=stats["operational_count"],
        usable_for_production_count=stats["usable_for_production_count"],
        blocked_count=stats["blocked_count"],
        synthetic_count=stats["synthetic_count"],
        ingestion_mode_counts=stats["ingestion_mode_counts"],
        average_completeness=stats["average_completeness"],
        completeness_measured_count=stats["completeness_measured_count"],
        sources=[EvidenceSourceResponse(**s.to_dict()) for s in sources],
    )


@router.get(
    "/evidence-registry/{source_id}",
    response_model=EvidenceSourceResponse,
    summary="Get single evidence source",
)
@router.get(
    "/api/v1/evidence-registry/{source_id}",
    response_model=EvidenceSourceResponse,
    summary="Get single evidence source (v1)",
)
def get_evidence_source(source_id: str) -> EvidenceSourceResponse:
    """One registered dataset with its full classification. An unknown id is 404. Public
    reference metadata, so no sign-in is needed."""
    registry = get_global_evidence_registry()
    source = registry.get_source(source_id)
    if not source:
        raise HTTPException(status_code=404, detail=f"Evidence source '{source_id}' not found.")
    return EvidenceSourceResponse(**source.to_dict())


# ---------------------------------------------------------------------------
# 2. Claim-Level Verification Engine
# ---------------------------------------------------------------------------


class ClaimVerificationRequest(BaseModel):
    """A project to verify claims for, optionally with claims to verify instead of its own."""

    project_id: str = Field(default="kariba-redd", description="Project UUID or slug")
    custom_claims: list[dict[str, Any]] | None = Field(
        default=None, description="Optional custom claim list"
    )


KARIBA_CASE_ID = "kariba-redd"
"""The only project whose claims may be the demonstration suite (the seeded Kariba case)."""

ClaimsReader = Annotated[ProjectAccess, Depends(require_project(Capability.OVERVIEW))]


def _portfolio_for(
    project: ProjectRow, custom_claims: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Project-scoped portfolio. Kariba demo data only for the seeded Kariba project."""
    is_kariba = project.case_id == KARIBA_CASE_ID and not custom_claims
    mode = "synthetic" if project.data_mode == "simulated" else "observed"
    missing: list[dict[str, Any]] = []
    steps: list[str] = []
    if not is_kariba:
        missing, steps = claim_gaps(
            project, get_settings().data_dir, has_claims=bool(custom_claims)
        )
    try:
        portfolio = verify_project_claims(
            project_id=project.id,
            custom_claims=custom_claims,
            project_name=project.name,
            demo_kariba=is_kariba,
            data_mode=mode,
            missing_information=missing,
            next_steps=steps,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return portfolio.to_dict()


@router.get("/claims/structured/{project_id}", summary="Get structured claim verifications")
@router.get(
    "/api/v1/claims/structured/{project_id}", summary="Get structured claim verifications (v1)"
)
def get_structured_claims(request: Request, access: ClaimsReader) -> dict[str, Any]:
    """The project's promoted claims, each matched against the evidence on file, with what
    information is missing and the next steps. Only the seeded Kariba case shows its
    demonstration suite, which is labelled simulated. Any access level may read."""
    from groundtruth.platform.projects import claims_service

    # Claims a person promoted (never auto-created) are matched against the evidence on file.
    with resolve_sessions(request)() as db:
        rows = claims_service.list_claims(db, access.project.id)
        project = db.get(ProjectRow, access.project.id) or access.project
        promoted = claims_service.custom_claims_for_portfolio(
            project, rows, get_settings().data_dir
        )
    return _portfolio_for(access.project, promoted or None)


@router.post("/claims/verify-structured", summary="Run claim-level verification")
@router.post("/api/v1/claims/verify-structured", summary="Run claim-level verification (v1)")
def verify_claims_structured(
    req: ClaimVerificationRequest, request: Request, ctx: Context
) -> dict[str, Any]:
    """Verifies the claims sent in `custom_claims` (or the project's own) against the evidence
    on file for a project you can see. Invalid claims are 422."""

    def lookup(db: Session) -> ProjectRow | None:
        return db.execute(
            select(ProjectRow).where(
                (ProjectRow.id == req.project_id) | (ProjectRow.slug == req.project_id)
            )
        ).scalar_one_or_none()

    access = authorize_project(request, ctx, lookup, Capability.OVERVIEW)
    return _portfolio_for(access.project, req.custom_claims)


# ---------------------------------------------------------------------------
# 3. Groq Intelligence Integration
# ---------------------------------------------------------------------------


class IntelligenceQueryRequest(BaseModel):
    """A question for the language-model assistant about one project."""

    query: str = Field(min_length=3, max_length=1000, description="Intelligence inquiry topic")
    mode: IntelligenceMode = Field(
        default=IntelligenceMode.CSR_DUE_DILIGENCE, description="Research mode"
    )
    project_id: str = Field(min_length=1, max_length=64, description="Project id (UUID)")
    stakeholder_role: str | None = Field(
        default=None, description="Optional stakeholder lens: csr | auditor | ngo"
    )


def _intelligence_project(request: Request, ctx: AccessContext, project_ref: str) -> ProjectAccess:
    """Authorize the body's ``project_id`` through the one project authorization path."""
    from sqlalchemy import select

    from groundtruth.platform.store.models import ProjectRow

    def lookup(db: Any) -> Any:
        return db.execute(
            select(ProjectRow).where(
                (ProjectRow.id == project_ref) | (ProjectRow.slug == project_ref)
            )
        ).scalar_one_or_none()

    return authorize_project(request, ctx, lookup, Capability.OVERVIEW)


@router.get(
    "/intelligence/status",
    summary="Whether the Groq intelligence provider is configured (no secrets)",
    dependencies=[Depends(get_access_context)],
    responses=_SIGNED_IN,
)
@router.get(
    "/api/v1/intelligence/status",
    summary="Whether the Groq intelligence provider is configured (v1)",
    dependencies=[Depends(get_access_context)],
    responses=_SIGNED_IN,
)
def intelligence_status() -> dict[str, Any]:
    """Whether the assistant can answer: `status` (`configured` or `unavailable`), the reason
    when it cannot, the provider and the model. Never returns the key."""
    return get_global_intelligence_service().status()


@router.post(
    "/intelligence/research",
    summary="Project-scoped intelligence inquiry over the project's own retrieved records",
    dependencies=[Depends(RateLimiter(limit=10, window_seconds=60, scope_prefix="intelligence"))],
)
@router.post(
    "/api/v1/intelligence/research",
    summary="Project-scoped intelligence inquiry (v1)",
    dependencies=[Depends(RateLimiter(limit=10, window_seconds=60, scope_prefix="intelligence"))],
)
def research_intelligence(
    req: IntelligenceQueryRequest, request: Request, ctx: Context
) -> dict[str, Any]:
    """Answers a question about one project you can see, from that project's own records only
    (document names and statuses, never their contents). The model narrates; it computes no
    figures. At most 10 questions a minute (429)."""
    from groundtruth.platform.config import get_settings
    from groundtruth.platform.intelligence.context import build_project_context
    from groundtruth.platform.projects import documents as project_documents
    from groundtruth.platform.projects import service as project_service

    access = _intelligence_project(request, ctx, req.project_id)
    with resolve_sessions(request)() as db:
        project = project_service.get_project(db, access.project.id)
        if project is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "Project not found.", "hint": None},
            )
        # Real uploaded documents (filename/status only: contents never reach the model).
        documents = [
            project_documents.document_dict(d)
            for d in project_documents.list_documents(db, access.project.id)
        ]
        db.expunge(project)
    context = build_project_context(
        project, access.level, get_settings().data_dir, documents=documents
    )
    return get_global_intelligence_service().execute_intelligence_query(
        query=req.query,
        context=context,
        mode=req.mode,
        stakeholder_role=req.stakeholder_role,
    )


# ---------------------------------------------------------------------------
# 4. Independent Validation Benchmark Suite
# ---------------------------------------------------------------------------


@router.get(
    "/benchmarks",
    summary="Run and return independent validation benchmark suite",
    responses=_SIGNED_IN,
)
@router.get(
    "/api/v1/benchmarks",
    summary="Run and return independent validation benchmark suite (v1)",
    responses=_SIGNED_IN,
)
def get_benchmarks(ctx: Context) -> dict[str, Any]:
    """Runs a compute suite, so it needs a signed-in user (it was previously open to anyone)."""
    summary = run_independent_benchmark_suite()
    return summary.to_dict()


# ---------------------------------------------------------------------------
# 5. Audit ledger
# ---------------------------------------------------------------------------
# The ledger routes live in ``platform/api/ledger.py`` and are scoped to the caller's own
# projects. The former global, unauthenticated ``/audit/ledger/{project_id}`` routes served an
# invented Kariba record for any id and were removed.
