"""One-process runtime bootstrap with a narrow API model profile.

The Markets Analytics API attaches only the tables it consumes: the core stage
starts the markets engine with ``markets_analytics_market_model_selectors()``
and the pricing stage attaches ``markets_analytics_pricing_models()`` on it.

Under ms-markets ADR 0047 the API reads portfolio groups, selection, values and
weights, Index Studio and the pricing registries through the Markets API
(``markets_api``), and under valmer-connectors ADR 0010 it reads Valmer data through
the Valmer data API (``valmer_api``), so no Valmer table is attached here. This
runtime remains for the routes the Markets API cannot serve yet: curve scenarios,
single security and the CETE and TIIE relative-value screens (pricing stage), and
the holders lookup (core stage). It attaches only when one of those routes, or the
runtime status route, asks for it.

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

    The core stage adds four core asset/index tables. ``msm`` expands the foreign-key dependencies of ``PortfolioTable``. Pricing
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

    Curves and fixings are read by table uid through the market-data set bindings
    (``MSDataInterface`` resolves the bound storage table), which name Valmer's tables,
    so neither the core discount-curve and Index-fixing storages nor Valmer's tables are
    attached.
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
    """Return the core-stage markets startup configuration.

    The API attaches this configuration before pricing so portfolio reads can
    proceed while pricing schemas continue attaching in the background.
    ``msm.start_engine`` permits only one configuration per process; it is this
    application's own model list.
    """

    from msm.models import AssetTable, AssetTypeTable, IndexTable, IndexTypeTable

    return [
        AssetTypeTable,
        AssetTable,
        IndexTypeTable,
        IndexTable,
        *markets_analytics_models(),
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
    """Attach the core-stage markets tables without waiting for pricing."""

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
    core stage's.
    """
    global _BOOTSTRAPPED, _BOOTSTRAP_RESULT
    from msm_pricing.bootstrap import attach_pricing_schemas

    with _BOOTSTRAP_LOCK:
        if _BOOTSTRAPPED and not override:
            return _BOOTSTRAP_RESULT

        bootstrap_markets_analytics_core(timeout=timeout)
        _BOOTSTRAP_RESULT = {
            "pricing_context": attach_pricing_schemas(
                models=markets_analytics_pricing_models(),
                timeout=timeout,
            ),
        }
        _BOOTSTRAPPED = True
        return _BOOTSTRAP_RESULT
