"""Project claim routes: promote a statement, correct it, withdraw it, and see how it matches evidence.

A claim exists only because a person promoted a candidate statement (or typed one). Promotion
re-reads the source document and records exactly what was extracted; later edits never change that
record. Each claim is matched against the evidence on file and reported as supported, partially
supported, contradicted, or insufficiently evidenced, with reasons. No route marks anything
"verified".
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from groundtruth.claims.evidence_match import CHECKABLE_KINDS, KIND_LABELS, ClaimOutcome, kind_note
from groundtruth.platform.api.errors import ApiErrorBody
from groundtruth.platform.api.scope import audit
from groundtruth.platform.auth.authz import Action, Capability, ProjectAccess, require_project
from groundtruth.platform.auth.deps import resolve_sessions
from groundtruth.platform.auth.service import auth_error
from groundtruth.platform.config import get_settings
from groundtruth.platform.projects import claims_service as svc
from groundtruth.platform.store.models import ProjectRow

router = APIRouter(tags=["project-claims"])

_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ApiErrorBody, "description": "Not signed in."},
    403: {"model": ApiErrorBody, "description": "Your access level or role does not allow this."},
    404: {"model": ApiErrorBody, "description": "Unknown project or claim."},
    409: {"model": ApiErrorBody, "description": "Conflicts with the current state."},
    422: {"model": ApiErrorBody, "description": "The claim cannot be accepted."},
}

Viewer = Annotated[ProjectAccess, Depends(require_project(Capability.OVERVIEW))]
Editor = Annotated[
    ProjectAccess, Depends(require_project(Capability.EDIT, action=Action.EDIT_PROJECT))
]

Outcome = Literal["SUPPORTED", "PARTIALLY_SUPPORTED", "CONTRADICTED", "UNVERIFIED"]

NOTE = (
    "A claim is what someone said, not a finding. Each one is compared with the evidence on file. "
    "UNVERIFIED means the evidence needed to test it is missing or of a kind that cannot establish "
    "it; it does not mean the claim is false."
)


class ClaimCreate(BaseModel):
    """Promote a statement from a document (document_id + start + end) or type one (statement_text)."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    document_id: str | None = Field(default=None, description="The source document.")
    start: int | None = Field(
        default=None, description="Start of the statement in the document text."
    )
    end: int | None = Field(default=None, description="End of the statement in the document text.")
    statement_text: str | None = Field(
        default=None, description="Corrected or typed claim wording."
    )
    kind: str | None = Field(default=None, description="Claim type; defaults to the extracted one.")
    value: float | None = None
    """The claimed figure; defaults to the extracted one."""
    unit: str | None = None
    """Unit of `value`; defaults to the extracted one."""
    period: str | None = None
    """Time period the claim covers; defaults to the extracted one."""


class ClaimPatch(BaseModel):
    """Corrections. Only the fields sent change; the original extraction is never altered."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    statement_text: str | None = None
    """Corrected wording of the claim."""
    kind: str | None = None
    """Corrected claim type, one of the kinds `GET .../claims` lists."""
    value: float | None = None
    """Corrected claimed figure."""
    unit: str | None = None
    """Corrected unit of `value`."""
    period: str | None = None
    """Corrected time period."""


class ClaimSourceView(BaseModel):
    """Where a claim came from, and the claim as it is now tested."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    project_claim_id: str
    """The claim's id."""
    document_id: str | None
    """The source document; null for a typed claim."""
    document_name: str | None
    """File name of the source document."""
    document_sha256: str | None
    """SHA-256 of the source document when the claim was promoted."""
    start: int | None
    """Start of the statement in the document text."""
    end: int | None
    """End of the statement in the document text."""
    original_text: str = Field(description="Exactly what the document said. Never edited.")
    original_kind: str | None
    """Claim type as first extracted."""
    original_value: float | None
    """Figure as first extracted."""
    original_unit: str | None
    """Unit as first extracted."""
    original_period: str | None
    """Period as first extracted."""
    statement_text: str
    """The wording now tested, after any correction."""
    kind: str
    """The claim type now tested."""
    value: float | None
    """The figure now tested."""
    unit: str | None
    """Unit of `value`."""
    period: str | None
    """The period now tested."""
    edited: bool = Field(description="True when the tested claim differs from what was extracted.")
    created_at: str | None
    """When the claim was promoted (ISO 8601, UTC)."""
    updated_at: str | None
    """When the claim was last corrected (ISO 8601, UTC)."""


class ClaimOutcomeView(BaseModel):
    """How a claim compares with the evidence on file. An outcome is not a finding about anyone."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    status: Outcome
    """`SUPPORTED`, `PARTIALLY_SUPPORTED`, `CONTRADICTED` or `UNVERIFIED` (evidence missing or
    unable to establish the claim; not the same as false)."""
    headline: str
    """One plain sentence stating the outcome."""
    reasons: list[str]
    """Why this outcome, and (for `UNVERIFIED`) why the claim cannot be established."""
    supporting: list[str]
    """Evidence that agrees with the claim."""
    contradicting: list[str]
    """Evidence that disagrees with the claim."""
    required_evidence: list[str]
    """What evidence would be needed to test the claim."""
    available_evidence: list[str]
    """Which of that evidence is on file."""
    missing_evidence: list[str]
    """Which of that evidence is missing."""
    limitations: list[str]
    """What the comparison cannot show."""
    observed_value: float | None
    """The value the evidence gives, when there is one."""
    observed_unit: str | None
    """Unit of `observed_value`."""
    discrepancy_percentage: float | None
    """(claimed - observed) / observed x 100, when both are known."""
    methodology: str
    """How the comparison was made."""


class ClaimView(BaseModel):
    """One claim, its source and how it compares with the evidence."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    id: str
    """The claim's id."""
    kind_label: str
    """Readable name of the claim type."""
    checkable: bool = Field(
        description="Whether the platform has any check for this kind of claim."
    )
    source: ClaimSourceView
    """Where the claim came from, and its current wording."""
    outcome: ClaimOutcomeView
    """How it compares with the evidence on file."""


class KindView(BaseModel):
    """A claim type a claim may have."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    kind: str
    """The type's identifier."""
    label: str
    """Its readable name."""
    checkable: bool
    """Whether the platform has any check for it."""
    note: str
    """What a check of this type can and cannot show."""


class ClaimListView(BaseModel):
    """The project's claims, and the claim types that exist."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    project_id: str
    """The project listed."""
    claims: list[ClaimView]
    """Every claim not withdrawn, each with its outcome."""
    kinds: list[KindView]
    """Every claim type, for a form that adds or corrects claims."""
    note: str = NOTE
    """How to read claims and outcomes. Show it with them."""


def _outcome(o: ClaimOutcome) -> ClaimOutcomeView:
    return ClaimOutcomeView(
        status=o.status,  # type: ignore[arg-type]
        headline=o.headline,
        reasons=o.reasons,
        supporting=o.supporting,
        contradicting=o.contradicting,
        required_evidence=o.required_evidence,
        available_evidence=o.available_evidence,
        missing_evidence=o.missing_evidence,
        limitations=o.limitations,
        observed_value=o.observed_value,
        observed_unit=o.observed_unit,
        discrepancy_percentage=o.discrepancy_percentage,
        methodology=o.methodology,
    )


def _view(row: Any, outcome: ClaimOutcome) -> ClaimView:
    return ClaimView(
        id=row.id,
        kind_label=KIND_LABELS.get(row.kind, row.kind),
        checkable=row.kind in CHECKABLE_KINDS,
        source=ClaimSourceView(**svc.source_view(row)),
        outcome=_outcome(outcome),
    )


def _kinds() -> list[KindView]:
    return [
        KindView(
            kind=k, label=KIND_LABELS.get(k, k), checkable=k in CHECKABLE_KINDS, note=kind_note(k)
        )
        for k in svc.ALLOWED_KINDS
    ]


def _reject(exc: svc.ClaimInputError) -> HTTPException:
    return HTTPException(
        status_code=exc.status,
        detail={"code": exc.code, "message": exc.message, "hint": exc.hint},
    )


def _evaluate_one(db: Any, project_id: str, row: Any) -> ClaimView:
    project = db.get(ProjectRow, project_id)
    if project is None:
        raise auth_error("not_found", "Project not found.")
    ((r, outcome),) = svc.evaluate(project, [row], get_settings().data_dir)
    return _view(r, outcome)


@router.get(
    "/projects/{project_id}/claims",
    response_model=ClaimListView,
    summary="Claims promoted for this project, each matched against the evidence on file",
    responses=_ERRORS,
)
def list_claims(request: Request, access: Viewer) -> ClaimListView:
    """Every claim of the project that has not been withdrawn, each compared afresh with the
    evidence on file, plus the list of claim types. Any access level may list."""
    with resolve_sessions(request)() as db:
        project = db.get(ProjectRow, access.project.id)
        if project is None:
            raise auth_error("not_found", "Project not found.")
        rows = svc.list_claims(db, access.project.id)
        pairs = svc.evaluate(project, rows, get_settings().data_dir)
        views = [_view(r, o) for r, o in pairs]
    return ClaimListView(project_id=access.project.id, claims=views, kinds=_kinds())


@router.post(
    "/projects/{project_id}/claims",
    response_model=ClaimView,
    status_code=201,
    summary="Promote a statement from a document, or add a claim, for verification",
    responses=_ERRORS,
)
def create_claim(body: ClaimCreate, request: Request, access: Editor) -> ClaimView:
    """Send `document_id`, `start` and `end` to promote a statement found in a document: the
    document is read again and exactly what it says is recorded. Or send `statement_text` to add
    a claim by hand. Either may correct the wording, type, value, unit or period. The new claim
    is compared with the evidence at once. Needs edit access; a bad span or kind is 422."""
    payload = {
        "document_id": body.document_id,
        "start": body.start,
        "end": body.end,
        "statement_text": body.statement_text,
        "kind": body.kind,
        "value": body.value,
        "unit": body.unit,
        "period": body.period,
    }
    with resolve_sessions(request)() as db:
        project = db.get(ProjectRow, access.project.id)
        if project is None:
            raise auth_error("not_found", "Project not found.")
        try:
            row = svc.create_claim(db, project, access.ctx.user_id, payload)
        except svc.ClaimInputError as exc:
            raise _reject(exc) from exc
        db.commit()
        view = _evaluate_one(db, access.project.id, row)
    audit(
        request,
        access.ctx,
        action="claim.promote",
        resource_type="project_claim",
        resource_id=view.id,
        details={
            "project_id": access.project.id,
            "document_id": view.source.document_id,
            "kind": view.source.kind,
            "edited": view.source.edited,
        },
    )
    return view


@router.patch(
    "/projects/{project_id}/claims/{claim_id}",
    response_model=ClaimView,
    summary="Correct a claim's wording, type, value, unit or period",
    responses=_ERRORS,
)
def edit_claim(claim_id: str, body: ClaimPatch, request: Request, access: Editor) -> ClaimView:
    """Changes only the fields sent and compares the claim with the evidence again. What was
    originally extracted is kept unchanged in `source.original_*`. Needs edit access."""
    patch = body.model_dump(exclude_unset=True)
    with resolve_sessions(request)() as db:
        row = svc.get_claim(db, access.project.id, claim_id)
        if row is None:
            raise auth_error("not_found", "Claim not found.")
        try:
            svc.update_claim(db, row, access.ctx.user_id, patch)
        except svc.ClaimInputError as exc:
            raise _reject(exc) from exc
        db.commit()
        view = _evaluate_one(db, access.project.id, row)
    audit(
        request,
        access.ctx,
        action="claim.edit",
        resource_type="project_claim",
        resource_id=claim_id,
        details={"project_id": access.project.id, "fields": sorted(patch)},
    )
    return view


@router.delete(
    "/projects/{project_id}/claims/{claim_id}",
    status_code=204,
    summary="Withdraw a claim (the record and its history remain)",
    responses=_ERRORS,
)
def withdraw_claim(claim_id: str, request: Request, access: Editor) -> Response:
    """Removes the claim from the project's list. Its record and history stay in the database
    and the audit log. Needs edit access; an already withdrawn claim is 404."""
    with resolve_sessions(request)() as db:
        row = svc.get_claim(db, access.project.id, claim_id)
        if row is None or row.withdrawn_at is not None:
            raise auth_error("not_found", "Claim not found.")
        svc.withdraw_claim(row, access.ctx.user_id)
        db.commit()
    audit(
        request,
        access.ctx,
        action="claim.withdraw",
        resource_type="project_claim",
        resource_id=claim_id,
        details={"project_id": access.project.id},
    )
    return Response(status_code=204)
