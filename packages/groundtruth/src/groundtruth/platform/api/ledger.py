"""Audit-ledger and report routes, all scoped to the caller's own projects.

* ``GET /projects/{project_id}/ledger``: the project's ledger, verified on every read.
* ``POST /projects/{project_id}/ledger/verify-report``: check a file against the record that sealed it.
* ``GET /orgs/{slug}/reports``: the reports an organization can actually download, built from its
  own projects (owned or granted) and their real ledger state. Nothing is listed unless it exists.

The status shown to users is always the result of :meth:`AuditLedger.verify_project`; it is never
a stored flag.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from groundtruth.platform.api.errors import ApiErrorBody
from groundtruth.platform.api.scope import audit
from groundtruth.platform.audit.ledger import (
    KIND_REPORT_SEALED,
    AuditLedger,
    AuditRecord,
    LedgerVerification,
)
from groundtruth.platform.auth.authz import (
    AccessContext,
    Action,
    Capability,
    ProjectAccess,
    level_allows,
    require_org_action,
    require_project,
)
from groundtruth.platform.auth.deps import resolve_sessions
from groundtruth.platform.projects import service

router = APIRouter(tags=["audit-ledger"])

_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ApiErrorBody, "description": "Not signed in."},
    403: {"model": ApiErrorBody, "description": "Your role does not allow this."},
    404: {"model": ApiErrorBody, "description": "Unknown project."},
}


def ledger_for(request: Request) -> AuditLedger:
    """The ledger over the same database the request's store uses."""
    return AuditLedger(resolve_sessions(request))


Reader = Annotated[ProjectAccess, Depends(require_project(Capability.OVERVIEW))]
Viewer = Annotated[AccessContext, Depends(require_org_action(Action.VIEW_ORG))]

LedgerStatus = Literal["empty", "verified", "failed", "legacy_unverifiable"]

LIMITATIONS = (
    "Records are recomputed from stored content and chained to each other. The ledger is not "
    "externally timestamped or digitally signed, so it detects alteration, deletion and "
    "reordering but cannot by itself prove when a record was written."
)


class LedgerRecordView(BaseModel):
    """One ledger record."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    record_id: str
    """The record's id."""
    sequence: int | None
    """Position in the project's chain; null for a legacy record written before chaining."""
    record_kind: str
    """`assessment`, `report.sealed` or `observation.ingested`."""
    timestamp: str
    """When the record was written (ISO 8601, UTC)."""
    git_commit_sha: str
    """Commit of the code that wrote the record."""
    merkle_root_hash: str
    """Hash of the record's content, chained to the previous record's."""
    prev_root_hash: str | None
    """`merkle_root_hash` of the previous record; null for the first."""
    report_version: str
    """Version of the content recorded."""
    report_sha256: str | None = Field(
        default=None, description="SHA-256 of the sealed report file, for report records."
    )


class LedgerFailureView(BaseModel):
    """One place where the ledger no longer matches what was written."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    record_id: str | None
    """The record that failed, when one can be named."""
    sequence: int | None
    """Its position in the chain."""
    reason: str
    """What did not match."""


class LedgerView(BaseModel):
    """A project's audit ledger, recomputed and checked on this read."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    project_id: str
    """The project."""
    status: LedgerStatus
    """`verified` (chain intact), `failed` (altered), `legacy_unverifiable` (only records written
    before chaining) or `empty`. Always the result of this check, never a stored flag."""
    message: str
    """The check's result in one sentence."""
    record_count: int
    """Chained records checked."""
    legacy_record_count: int
    """Records written before chaining, which cannot be checked."""
    head_sequence: int | None
    """Sequence number of the newest chained record."""
    head_record_id: str | None
    """Id of the newest chained record."""
    ledger_root: str | None
    """One hash over the whole chain; changes if any record changes."""
    verified_at: str
    """When this check ran (ISO 8601, UTC)."""
    durable: bool = Field(description="True when records are stored in the database.")
    failures: list[LedgerFailureView]
    """Every mismatch found; empty when the chain is intact."""
    records: list[LedgerRecordView]
    """Every record, oldest first."""
    limitations: str = LIMITATIONS
    """What the ledger can and cannot prove. Show it with the status."""


class VerifyReportForm(BaseModel):
    """Multipart fields of a report check (a named model keeps the OpenAPI name plain)."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    record_id: str = Field(min_length=1, max_length=128)
    """The `report.sealed` record to check the file against."""
    file: UploadFile = Field(description="The report file to check (the ZIP you were given).")


class VerifyReportResult(BaseModel):
    """Whether a file is byte for byte the report a record sealed."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    verified: bool
    """True only when the file matches and the ledger is intact."""
    message: str
    """The result in one sentence."""
    record_id: str
    """The record checked against."""


class SealedReportView(BaseModel):
    """The newest report sealed in a project's ledger."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    record_id: str
    """The sealing record."""
    sequence: int | None
    """Its position in the chain."""
    timestamp: str
    """When the report was sealed (ISO 8601, UTC)."""
    report_kind: str
    """What kind of report was sealed, e.g. the technical dossier."""
    report_sha256: str | None
    """SHA-256 of the sealed file."""
    size_bytes: int | None
    """Size of the sealed file in bytes."""


class ReportLedgerSummary(BaseModel):
    """A project's ledger state, checked when the list was built."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    status: LedgerStatus
    """`verified`, `failed`, `legacy_unverifiable` or `empty`."""
    message: str
    """The check's result in one sentence."""
    record_count: int
    """Chained records checked."""
    ledger_root: str | None
    """One hash over the whole chain."""
    head_record_id: str | None
    """Id of the newest chained record."""
    verified_at: str
    """When the check ran (ISO 8601, UTC)."""


class ReportEntry(BaseModel):
    """What one project offers for download, and its ledger state."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    project_id: str
    """The project's id."""
    project_slug: str
    """The project's slug."""
    project_name: str
    """The project's name."""
    data_mode: str
    """Whether the project's data is observed or simulated."""
    access_level: str
    """Your access level to the project."""
    dossier_available: bool = Field(
        description="True when the caller's access level may download the technical dossier."
    )
    dossier_path: str | None
    """API path that exports the dossier; null when you may not download it."""
    dossier_note: str
    """What the dossier is, or why it is not available to you."""
    last_sealed: SealedReportView | None
    """The newest sealed report; null when none was sealed yet."""
    ledger: ReportLedgerSummary
    """The project's ledger state."""


class ReportsView(BaseModel):
    """Reports an organization can download, one entry per project it can see."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    organization_slug: str
    """The organization listed."""
    reports: list[ReportEntry]
    """One entry per project owned or granted."""


def _record_view(rec: AuditRecord) -> LedgerRecordView:
    sha = rec.final_findings.get("report_sha256") if rec.record_kind == KIND_REPORT_SEALED else None
    return LedgerRecordView(
        record_id=rec.record_id,
        sequence=rec.sequence,
        record_kind=rec.record_kind,
        timestamp=rec.timestamp,
        git_commit_sha=rec.git_commit_sha,
        merkle_root_hash=rec.merkle_root_hash,
        prev_root_hash=rec.prev_root_hash,
        report_version=rec.report_version,
        report_sha256=sha if isinstance(sha, str) else None,
    )


def _failures(result: LedgerVerification) -> list[LedgerFailureView]:
    return [
        LedgerFailureView(record_id=f.record_id, sequence=f.sequence, reason=f.reason)
        for f in result.failures
    ]


@router.get(
    "/projects/{project_id}/ledger",
    response_model=LedgerView,
    summary="The project's audit ledger, verified on read",
    responses=_ERRORS,
)
def get_project_ledger(request: Request, access: Reader) -> LedgerView:
    """Every record of the project's ledger, and the result of recomputing each record from its
    stored content and checking the chain. `status` is always this check's result. The ledger
    detects alteration, deletion and reordering; it is not externally timestamped or signed."""
    ledger = ledger_for(request)
    project_id = access.project.id
    result = ledger.verify_project(project_id)
    records = ledger.get_records(project_id)
    return LedgerView(
        project_id=project_id,
        status=result.status,  # type: ignore[arg-type]
        message=result.message,
        record_count=result.record_count,
        legacy_record_count=result.legacy_record_count,
        head_sequence=result.head_sequence,
        head_record_id=result.head_record_id,
        ledger_root=result.ledger_root,
        verified_at=result.verified_at,
        durable=ledger.durable,
        failures=_failures(result),
        records=[_record_view(r) for r in records],
    )


MAX_REPORT_VERIFY_BYTES = 25 * 1024 * 1024
_READ_CHUNK_BYTES = 1024 * 1024


async def _read_bounded_upload(file: UploadFile, max_bytes: int | None = None) -> bytes:
    limit = MAX_REPORT_VERIFY_BYTES if max_bytes is None else max_bytes
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(
                status_code=413,
                detail={
                    "code": "payload_too_large",
                    "message": (
                        f"Uploaded report exceeds maximum size of {limit // (1024 * 1024)} MB."
                    ),
                    "hint": None,
                },
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.post(
    "/projects/{project_id}/ledger/verify-report",
    response_model=VerifyReportResult,
    summary="Check that a file is exactly the report a ledger record sealed",
    responses=_ERRORS,
)
async def verify_report(
    request: Request,
    access: Reader,
    form: Annotated[VerifyReportForm, Form()],
) -> VerifyReportResult:
    """Upload a report (at most 25 MB, else 413) and the id of the record that sealed it. The
    answer says whether the file is byte for byte what was sealed and whether the ledger is still
    intact. A record of another project is reported exactly like a missing one. Each check is
    written to the audit log."""
    record_id, file = form.record_id, form.file
    ledger = ledger_for(request)
    rec = ledger.get_record_by_id(record_id)
    # A record from another project is reported exactly like a missing one.
    if rec is None or rec.project_id != access.project.id:
        return VerifyReportResult(
            verified=False,
            message="No sealing record with that id exists for this project.",
            record_id=record_id,
        )
    content = await _read_bounded_upload(file)
    ok, message = ledger.verify_report(record_id, content)
    audit(
        request,
        access.ctx,
        action="ledger.verify_report",
        resource_type="project",
        resource_id=access.project.id,
        details={"record_id": record_id, "verified": ok},
    )
    return VerifyReportResult(verified=ok, message=message, record_id=record_id)


class ReproducibilityRequest(BaseModel):
    """Findings from a re-run, to compare with a record's stored findings."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    record_id: str = Field(min_length=1, max_length=128)
    """The record whose findings to compare with."""
    recomputed_findings: dict[str, Any]
    """The re-run's findings, keyed as in the record."""


class ReproducibilityResult(BaseModel):
    """Whether a re-run reproduced a record's findings."""

    model_config = ConfigDict(use_attribute_docstrings=True)
    record_id: str
    """The record compared with."""
    reproducibility_verified: bool
    """True when every finding present in both is identical (numbers within 1e-6) and at least
    one is shared."""
    message: str
    """The result in one sentence."""


@router.post(
    "/projects/{project_id}/ledger/verify-reproducibility",
    response_model=ReproducibilityResult,
    summary="Compare re-run findings with the findings a ledger record stored",
    responses=_ERRORS,
)
def verify_reproducibility(
    body: ReproducibilityRequest, request: Request, access: Reader
) -> ReproducibilityResult:
    """Compares findings from a re-run with those a ledger record stored. Only keys present in
    both are compared, and at least one must be; numbers match within 1e-6. A record of another
    project is reported exactly like a missing one."""
    ledger = ledger_for(request)
    rec = ledger.get_record_by_id(body.record_id)
    if rec is None or rec.project_id != access.project.id:
        return ReproducibilityResult(
            record_id=body.record_id,
            reproducibility_verified=False,
            message="No record with that id exists for this project.",
        )
    ok = ledger.verify_reproducibility(body.record_id, body.recomputed_findings)
    return ReproducibilityResult(
        record_id=body.record_id,
        reproducibility_verified=ok,
        message=(
            "Every finding present in both the record and the re-run is identical."
            if ok
            else "The re-run differs from the recorded findings, or shares no findings with them."
        ),
    )


@router.get(
    "/orgs/{slug}/reports",
    response_model=ReportsView,
    summary="Reports the organization can download, with their real ledger state",
    responses={**_ERRORS, 503: {"model": ApiErrorBody, "description": "No database."}},
)
def list_reports(slug: str, request: Request, ctx: Viewer) -> ReportsView:
    """One entry per project your organization owns or has been granted: whether your access
    level may download the technical dossier, the newest sealed report, and the ledger state
    checked now. Nothing is listed that does not exist."""
    ledger = ledger_for(request)
    entries: list[ReportEntry] = []
    with resolve_sessions(request)() as db:
        items = service.list_org_projects(db, ctx)
    verified_by_project = ledger.verify_projects([p.id for p, _ in items])
    for project, level in items:
        verification, records = verified_by_project[project.id]
        sealed = [
            r for r in records if r.record_kind == KIND_REPORT_SEALED and r.hash_scheme is not None
        ]
        last = sealed[-1] if sealed else None
        can_export = level_allows(level, Capability.DOSSIER_EXPORT)
        entries.append(
            ReportEntry(
                project_id=project.id,
                project_slug=project.slug,
                project_name=project.name,
                data_mode=project.data_mode,
                access_level=level.value,
                dossier_available=can_export,
                dossier_path=f"/projects/{project.id}/export/dossier" if can_export else None,
                dossier_note=(
                    "Technical dossier (ZIP of JSON/CSV with a checksum manifest) for audit use. "
                    "It is not a stakeholder summary report."
                    if can_export
                    else "Your access level does not include the technical dossier."
                ),
                last_sealed=(
                    SealedReportView(
                        record_id=last.record_id,
                        sequence=last.sequence,
                        timestamp=last.timestamp,
                        report_kind=str(
                            last.final_findings.get("report_kind", last.report_version)
                        ),
                        report_sha256=last.final_findings.get("report_sha256"),
                        size_bytes=last.final_findings.get("report_size_bytes"),
                    )
                    if last
                    else None
                ),
                ledger=ReportLedgerSummary(
                    status=verification.status,  # type: ignore[arg-type]
                    message=verification.message,
                    record_count=verification.record_count,
                    ledger_root=verification.ledger_root,
                    head_record_id=verification.head_record_id,
                    verified_at=verification.verified_at,
                ),
            )
        )
    return ReportsView(organization_slug=slug, reports=entries)
