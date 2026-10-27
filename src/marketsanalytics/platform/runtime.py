"""One-process runtime bootstrap with a narrow API model profile.

The Markets Analytics API attaches only the tables it consumes: the core stage
starts the markets engine with ``markets_analytics_market_model_selectors()``
and the pricing stage attaches ``markets_analytics_pricing_models()`` on it.

Under ms-markets ADR 0047 the API reads portfolio groups, selection, values and
weights, Index Studio and the pricing registries through the Markets API
(``markets_api``). This runtime remains for the routes the Markets API cannot
serve yet: Valmer-backed fixed income and maturity data, curve scenarios and
single security (pricing stage), and the holders lookup (core stage). It
attaches only when one of those routes, or the runtime status route, asks
for it.

Pass **concrete** SQLAlchemy/storage classes — string selectors do NOT resolve
through this path (they'd raise ``Unknown markets MetaTable model``).
"""

from __future__ import annotations

from threading import Lock
from typing import Any

_BOOTSTRAPPED = False
_BOOTSTRAP_RESULT: Any = None
_BOOTSTRAP_LOCK = Lock()


def markets_analytics_models() -> list[Any]:
    """Concrete markets tables required by the routes that still read the runtime.

    Valmer adds its own tables and the core stage four core asset/index tables.
    ``msm`` expands the foreign-key dependencies of ``PortfolioTable``. Pricing
    tables are attached by the pricing stage (``markets_analytics_pricing_models``).
    The row calls the curve-scenario and fixed-income routes run on this runtime
    need the portfolio, group and Index formula tables; the holders lookup reads
    ``PortfolioWeightsStorage``; ``AssetSnapshots.latest``, run on this runtime by
    the pricing routes, reads ``AssetSnapshotsStorage``. Portfolio values come from
    the Markets API on every route, so ``PortfoliosStorage`` is not attached.
    """
    from msm.models import (
        IndexDatasetAvailabilityTable,
        IndexFormulaDefinitionTable,
        IndexFormulaInputTable,
        PortfolioGroupMembershipTable,
        PortfolioGroupTable,
        PortfolioTable,
    )
    from msm.time_index.assets.storage import AssetSnapshotsStorage
    from msm_portfolios.time_index.portfolios.storage import PortfolioWeightsStorage

    return [
        PortfolioTable,
        PortfolioGroupTable,
        PortfolioGroupMembershipTable,
        AssetSnapshotsStorage,
        PortfolioWeightsStorage,
        IndexFormulaDefinitionTable,
        IndexFormulaInputTable,
        IndexDatasetAvailabilityTable,
    ]


def markets_analytics_pricing_models() -> list[Any]:
    """Markets registry and pricing tables the pricing-stage routes read on this runtime.

    Valmer 0.2.0 attaches only its own tables (its curves, fixings, daily Index
    values, vector and asset details); a process on ms-markets' runtime backend
    attaches the Markets tables it reads itself. Curves and fixings are read
    through the market-data set bindings, which name Valmer's tables, so the core
    discount-curve and Index-fixing storages are not attached.
    """
    from msm.models import AssetTable, IndexTable, IndexTypeTable
    from msm_pricing.models.curve_building_details import CurveBuildingDetailsTable
    from msm_pricing.models.curves import CurveTable
    from msm_pricing.models.index_convention_details import IndexConventionDetailsTable
    from msm_pricing.models.market_data_bindings import (
        PricingMarketDataSetBindingTable,
        PricingMarketDataSetCurveBindingTable,
        PricingMarketDataSetTable,
    )
    from msm_pricing.models.pricing_details import AssetCurrentPricingDetailsTable
    from msm_pricing.time_index.pricing_details.storage import AssetPricingDetailsStorage

    return [
        AssetTable,
        IndexTypeTable,
        IndexTable,
        IndexConventionDetailsTable,
        CurveTable,
        CurveBuildingDetailsTable,
        AssetCurrentPricingDetailsTable,
        PricingMarketDataSetTable,
        PricingMarketDataSetBindingTable,
        PricingMarketDataSetCurveBindingTable,
        AssetPricingDetailsStorage,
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

    core_models = resolve_markets_meta_table_models(markets_analytics_market_model_selectors())
    return {
        "core": [model.__name__ for model in core_models],
        "pricing": [model.__name__ for model in markets_analytics_pricing_models()],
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
) -> Any:
    """Attach the pricing stage on the core runtime. Idempotent.

    ``msm.start_engine`` accepts one configuration per process, so this reuses the
    core stage's; Valmer's static rows are seeded by its ``registry-seed`` Job,
    never here.
    """
    global _BOOTSTRAPPED, _BOOTSTRAP_RESULT
    from msm_pricing.bootstrap import attach_pricing_schemas
    from valmer_connectors.meta_tables.valmer_asset_details import (
        ensure_valmer_asset_detail_runtime,
    )

    with _BOOTSTRAP_LOCK:
        if _BOOTSTRAPPED and not override:
            return _BOOTSTRAP_RESULT

        bootstrap_markets_analytics_core(timeout=timeout)
        _BOOTSTRAP_RESULT = {
            "pricing_context": attach_pricing_schemas(
                models=markets_analytics_pricing_models(),
                timeout=timeout,
            ),
            "valmer_asset_details_context": ensure_valmer_asset_detail_runtime(timeout=timeout),
        }
        _BOOTSTRAPPED = True
        return _BOOTSTRAP_RESULT
