"""Shared fixtures."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

# Point PROJ_DATA / PROJ_LIB at bundled rasterio/pyproj data before any geospatial
# library initializes so host PostGIS installations never shadow compatible proj.db.
for _pkg, _rel in (("rasterio", ("proj_data",)), ("pyproj", ("proj_dir", "share", "proj"))):
    _spec = importlib.util.find_spec(_pkg)
    if _spec is not None and _spec.origin is not None:
        _proj_dir = Path(_spec.origin).parent.joinpath(*_rel)
        if _proj_dir.is_dir():
            os.environ["PROJ_DATA"] = str(_proj_dir)
            os.environ["PROJ_LIB"] = str(_proj_dir)
            break

import numpy as np  # noqa: E402
import pytest  # noqa: E402

from groundtruth.contracts.evidence import Evidence, EvidenceBundle  # noqa: E402
from groundtruth.contracts.provenance import Provenance  # noqa: E402
from groundtruth.contracts.types import (  # noqa: E402
    STANDARD_CAVEATS,
    DonorMatch,
    VerdictLabel,
    VerificationVerdict,
)
from groundtruth.engine.assembler import AssemblyInputs  # noqa: E402
from groundtruth.engine.causal.synthetic_control import fit_synthetic_control  # noqa: E402
from groundtruth.engine.matching.donors import DonorPool  # noqa: E402
from groundtruth.engine.uncertainty.placebo import in_space_placebo  # noqa: E402
from groundtruth.engine.uncertainty.robustness import leave_one_out  # noqa: E402
from groundtruth.platform.cases.registry import get_case  # noqa: E402


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-network",
        action="store_true",
        default=False,
        help="run tests marked `network`, which call real external services (needs credentials)",
    )


_REPO_ROOT = Path(__file__).resolve().parents[1]


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # Tests over data that is not in git (it lives under data/processed/ on the machine that
    # produced it) skip with the missing file named, and run wherever the file exists. They
    # are never given stand-in data.
    for item in items:
        marker = item.get_closest_marker("requires_local_data")
        if marker is None:
            continue
        missing = [path for path in marker.args if not (_REPO_ROOT / path).exists()]
        if missing:
            item.add_marker(
                pytest.mark.skip(
                    reason=f"requires local data not in the repository: {', '.join(missing)}"
                )
            )

    # Network tests are opt-in: skipped by default and in CI, so the suite never
    # depends on credentials, quotas or someone else's uptime.
    if config.getoption("--run-network"):
        return
    skip = pytest.mark.skip(reason="network test: pass --run-network to run it")
    for item in items:
        if "network" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _isolate_auth_settings(monkeypatch):
    """Ensure tests run unauthenticated by default, regardless of ambient .env."""
    from groundtruth.platform.config import get_settings

    s = get_settings()
    monkeypatch.setattr(s, "auth_required", False)
    monkeypatch.setattr(s, "rate_limit_enabled", False)


@pytest.fixture(autouse=True)
def _fresh_submission_budget():
    """Each test starts with an unused analysis submission budget (#51), so a test that
    submits many runs can never be refused because of what an earlier test did."""
    from groundtruth.platform.api.rate_limits import reset_submission_limits

    reset_submission_limits()
    yield
    reset_submission_limits()


@pytest.fixture(autouse=True)
def _closed_circuit_breakers():
    """Each test starts with every provider's circuit breaker closed (#48), so failures a test
    provokes on purpose can never open a breaker for the next test."""
    from groundtruth.platform.datasets.resilience import reset_breakers

    reset_breakers()
    yield
    reset_breakers()


@pytest.fixture
def tenant_world(tmp_path, monkeypatch):
    """A seeded multi-tenant world with signed-in HTTP clients (see ``tests/tenancy/world.py``).

    For route tests outside ``tests/tenancy``: the read and run routes are project-scoped, so
    they are driven by a signed-in persona, e.g. ``tenant_world.client("ref")`` (owner of every
    seeded case project).
    """
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent / "tenancy"))
    from world import tenant_world_iter

    yield from tenant_world_iter(tmp_path, monkeypatch)


@pytest.fixture
def rng() -> np.random.Generator:
    return np.random.default_rng(20260101)


@pytest.fixture
def factor_panel(rng: np.random.Generator):
    """A latent-factor panel with a known injected effect.

    Returns ``(outcomes, unit_ids, n_pre, true_effect)`` where ``outcomes`` is
    ``(n_periods, n_units)`` and column 0 is the treated unit.
    """
    n_periods, n_units, n_factors = 22, 25, 3
    factors = rng.normal(size=(n_factors, n_periods)).cumsum(axis=1) * 0.04 + 0.6
    loadings = rng.dirichlet(np.ones(n_factors), size=n_units)
    outcomes = (loadings @ factors).T + rng.normal(0.0, 0.004, size=(n_periods, n_units))
    n_pre = 12
    true_effect = 0.07
    outcomes[n_pre:, 0] += true_effect
    unit_ids = tuple(f"unit-{i:02d}" for i in range(n_units))
    return outcomes, unit_ids, n_pre, true_effect


@pytest.fixture
def null_panel(rng: np.random.Generator):
    """A panel with no treatment effect at all."""
    n_periods, n_units, n_factors = 22, 25, 3
    factors = rng.normal(size=(n_factors, n_periods)).cumsum(axis=1) * 0.04 + 0.6
    loadings = rng.dirichlet(np.ones(n_factors), size=n_units)
    outcomes = (loadings @ factors).T + rng.normal(0.0, 0.004, size=(n_periods, n_units))
    return outcomes, tuple(f"unit-{i:02d}" for i in range(n_units)), 12


@pytest.fixture
def provenance() -> Provenance:
    return Provenance.computed(source="test", method="fixture", stage="causal")


@pytest.fixture
def bundle(provenance: Provenance) -> EvidenceBundle:
    """A small bundle with a verdict, used by the grounding tests."""
    items = (
        Evidence(
            id="effect.point_estimate",
            label="Estimated incremental effect on ndvi",
            value=0.0421,
            unit="ndvi",
            provenance=provenance,
        ),
        Evidence(
            id="placebo.p_value",
            label="Permutation p-value",
            value=0.0385,
            provenance=provenance,
        ),
        Evidence(
            id="matching.n_donors_admitted",
            label="Donors admitted",
            value=32,
            provenance=provenance,
        ),
    )
    verdict = VerificationVerdict(
        label=VerdictLabel.DIVERGENT_FROM_CLAIM,
        rationale="Test verdict.",
        caveats=STANDARD_CAVEATS,
    )
    return EvidenceBundle(case_id="test-case", items=items, verdict=verdict)


@pytest.fixture
def kariba_case():
    return get_case("kariba-redd")


def _assembly_inputs(outcomes: np.ndarray, unit_ids: tuple[str, ...], n_pre: int) -> AssemblyInputs:
    """Run the estimation stages on a panel whose column 0 is treated."""
    treated, donors = outcomes[:, 0], outcomes[:, 1:]
    donor_ids = unit_ids[1:]
    fit = fit_synthetic_control(treated, donors, donor_ids, n_pre)
    pool = DonorPool(
        project_unit_id=unit_ids[0],
        matches=tuple(DonorMatch(unit_id=uid, distance=0.1) for uid in donor_ids),
        covariates=("x",),
        standardised_mean_differences={"x": 0.0},
    )
    return AssemblyInputs(
        request=get_case("kariba-redd").to_request(seed=20260101),
        indicator_unit="ndvi",
        donor_pool=pool,
        fit=fit,
        placebo=in_space_placebo(outcomes, unit_ids, 0, n_pre),
        leave_one_out=leave_one_out(
            treated,
            donors,
            donor_ids,
            n_pre,
            baseline_effect=fit.average_effect,
            only_contributing=fit.contributing_donors(),
        ),
    )


@pytest.fixture
def assembly_inputs():
    """Build ``AssemblyInputs`` from a panel whose column 0 is treated."""
    return _assembly_inputs
