"""One-process runtime bootstrap with a narrow API model profile.

The default remains the project-wide model set used by jobs and workflows.
The Markets Analytics API passes ``markets_analytics_models()`` so its lazy
runtime attaches only the tables that application consumes.

Under ms-markets ADR 0047 the API reads portfolio groups, selection, values and
weights, Index Studio and the pricing registries through the Markets API
(``markets_api``). This runtime remains for the routes the Markets API cannot
serve yet: Valmer-backed fixed income and maturity data, curve scenarios and
single security (pricing stage), and the holders lookup and values requests
above the values frame's limit (core stage). It attaches only when one of
those routes, or the runtime status route, asks for it.

Pass **concrete** SQLAlchemy/storage classes — string selectors do NOT resolve
through this path (they'd raise ``Unknown markets MetaTable model``).
"""

from __future__ import annotations

from threading import Lock
from typing import Any

_BOOTSTRAPPED = False
_BOOTSTRAP_RESULT: Any = None
_STATIC_ROWS_SEEDED = False
_BOOTSTRAP_LOCK = Lock()


def _project_extra_models() -> list[Any]:
    """Concrete model classes required by project jobs and workflows."""
    from msm.models import markets_sqlalchemy_models
    from msm_portfolios.models import portfolio_sqlalchemy_models
    from msm_pricing.meta_tables import pricing_sqlalchemy_models

    return list(
        dict.fromkeys(
            [
                *markets_sqlalchemy_models(),
                *portfolio_sqlalchemy_models(),
                *pricing_sqlalchemy_models(),
            ]
        )
    )


def markets_analytics_models() -> list[Any]:
    """Concrete markets tables required by the routes that still read the runtime.

    Valmer adds its asset-detail/vector tables and four core asset/index tables.
    ``msm`` expands the foreign-key dependencies of ``PortfolioTable``. Pricing
    tables are attached by Valmer's pricing runtime and are not duplicated here.
    The row calls the curve-scenario and fixed-income routes run on this runtime
    need the portfolio, group and Index formula tables; the holders lookup reads
    ``PortfolioWeightsStorage``; ``AssetSnapshots.latest``, run on this runtime by
    the pricing routes, reads ``AssetSnapshotsStorage``; a
    values request above the Markets values frame's limit reads the portfolio
    dataset catalog (``PortfolioDatasetAvailabilityTable``) and ``PortfoliosStorage``.
    """
    from msm.models import (
        IndexDatasetAvailabilityTable,
        IndexFormulaDefinitionTable,
        IndexFormulaInputTable,
        PortfolioDatasetAvailabilityTable,
        PortfolioGroupMembershipTable,
        PortfolioGroupTable,
        PortfolioTable,
    )
    from msm.time_index.assets.storage import AssetSnapshotsStorage
    from msm_portfolios.time_index.portfolios.storage import (
        PortfoliosStorage,
        PortfolioWeightsStorage,
    )

    return [
        PortfolioTable,
        PortfolioGroupTable,
        PortfolioGroupMembershipTable,
        AssetSnapshotsStorage,
        PortfolioWeightsStorage,
        PortfoliosStorage,
        PortfolioDatasetAvailabilityTable,
        IndexFormulaDefinitionTable,
        IndexFormulaInputTable,
        IndexDatasetAvailabilityTable,
    ]


def markets_analytics_market_model_selectors() -> list[Any]:
    """Return Valmer's markets startup configuration with project extras.

    The API attaches this configuration before pricing so portfolio reads can
    proceed while pricing schemas continue attaching in the background.
    ``msm.start_engine`` permits only one configuration per process, so the
    Valmer-owned model list must be composed by Valmer instead of copied here.
    """

    from valmer_connectors.instruments.bootstrap import _valmer_markets_models

    return [
        "AssetType",
        "Asset",
        "IndexType",
        "Index",
        *_valmer_markets_models(extra_markets_models=markets_analytics_models()),
    ]


def markets_analytics_runtime_schema_batches() -> dict[str, list[str]]:
    """Return the exact resolved model batches attached by the analytics API."""

    from msm.models.registration import resolve_markets_meta_table_models
    from valmer_connectors.instruments.curve_bootstrap import (
        valmer_pricing_runtime_models,
    )

    core_models = resolve_markets_meta_table_models(markets_analytics_market_model_selectors())
    return {
        "core": [model.__name__ for model in core_models],
        "pricing": [model.__name__ for model in valmer_pricing_runtime_models()],
    }


def bootstrap_markets_analytics_core(
    *,
    timeout: int | float | tuple[float, float] | None = None,
) -> Any:
    """Attach portfolio/Valmer markets tables without waiting for pricing."""

    import msm

    return msm.start_engine(
        models=markets_analytics_market_model_selectors(),
        timeout=timeout,
    )


def bootstrap(
    *,
    override: bool = False,
    timeout: int | float | tuple[float, float] | None = None,
    seed_static_rows: bool = False,
    extra_markets_models: list[Any] | None = None,
) -> Any:
    """Bring up markets + pricing + portfolios in one engine. Idempotent."""
    global _BOOTSTRAPPED, _BOOTSTRAP_RESULT, _STATIC_ROWS_SEEDED
    from valmer_connectors.instruments.bootstrap import bootstrap_runtime

    with _BOOTSTRAP_LOCK:
        if _BOOTSTRAPPED and not override and (not seed_static_rows or _STATIC_ROWS_SEEDED):
            return _BOOTSTRAP_RESULT

        _BOOTSTRAP_RESULT = bootstrap_runtime(
            extra_markets_models=(
                _project_extra_models()
                if extra_markets_models is None
                else list(extra_markets_models)
            ),
            override=override,
            seed_static_rows=seed_static_rows,
            timeout=timeout,
        )
        _BOOTSTRAPPED = True
        if seed_static_rows:
            _STATIC_ROWS_SEEDED = True
        return _BOOTSTRAP_RESULT
