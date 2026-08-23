"""Valmer M-Bond snapshot and persisted TIIE curve composition."""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from typing import Any

import pandas as pd
from msm_pricing.api.market_data_bindings import (
    PricingMarketDataSet,
    PricingMarketDataSetBinding,
)
from msm_pricing.scenarios.curves import CurveScenario
from msm_pricing.settings import PRICING_CONCEPT_DISCOUNT_CURVES
from sqlalchemy import asc, select
from valmer_connectors.data_nodes.valmer_vector_storage import ValmerVectorPricesStorage
from valmer_connectors.meta_tables.valmer_asset_details import (
    ValmerAssetDetailsTable,
    ensure_valmer_asset_detail_runtime,
)

from api.app.contracts.fixed_income_analytics.tiie_m_bond_relative_value import (
    TiieMBondRelativeValueRequest,
    TiieMBondRelativeValueResponse,
)
from api.app.services.fixed_income_analytics import bonds
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
    datetime_visual,
    field,
    number,
)
from src.marketsanalytics.curve_analytics.scenarios import (
    ResolvedCurve,
    curve_nodes_table,
)
from src.marketsanalytics.fixed_income.tiie_m_bond_relative_value import (
    TiieMBondRelativeValueAnalysis,
    build_tiie_m_bond_relative_value,
)
from src.marketsanalytics.local_ms_markets.curve_data import (
    discount_curve_data_interface,
    latest_discount_curve_observations,
)

M_BOND_SECURITY_TYPE = "M"
M_BOND_QUERY_LIMIT = 100
TIIE_CURVE_IDENTIFIER = "VALMER_TIIE_OVERNIGHT"


def tiie_m_bond_relative_value(
    request: TiieMBondRelativeValueRequest,
) -> TiieMBondRelativeValueResponse:
    """Compare current M-Bond yields with maturity-matched TIIE swap rates."""

    context = ensure_valmer_asset_detail_runtime()
    valuation_time = bonds.resolve_valuation_time(context, request.valuation_date)
    bond_rows = pd.DataFrame(_current_m_bonds(context, valuation_time=valuation_time))
    observation, curve_effective_time, source_binding = _curve_observation(
        valuation_time=valuation_time,
        market_data_set=request.market_data_set,
    )
    key_nodes = observation.get("key_nodes") if isinstance(observation, Mapping) else None
    resolved_curve = ResolvedCurve(
        index_uid=None,
        role_key="tiie_m_bond_relative_value_benchmark",
        curve_identifier=TIIE_CURVE_IDENTIFIER,
        market_data_set=request.market_data_set,
        curve_storage_table_uid=str(getattr(source_binding, "data_node_uid", "") or ""),
        curve_storage_table_identifier=getattr(source_binding, "storage_table_identifier", None),
        effective_curve_date=curve_effective_time,
        curve_observation=dict(observation),
        key_nodes=[dict(node) for node in key_nodes] if isinstance(key_nodes, list) else [],
        status="ready",
        message="ready",
    )
    projected_curve_nodes = curve_nodes_table(
        [resolved_curve],
        CurveScenario(name="Base"),
        leg="base",
        scenario_name="Base",
    )
    analysis = build_tiie_m_bond_relative_value(
        bond_rows,
        projected_curve_nodes,
        valuation_date=valuation_time.date(),
        curve_effective_date=curve_effective_time.date(),
        curve_identifier=TIIE_CURVE_IDENTIFIER,
    )
    source_context = _source_context(
        request=request,
        analysis=analysis,
        valuation_time=valuation_time,
        curve_effective_time=curve_effective_time,
        source_binding=source_binding,
    )
    return TiieMBondRelativeValueResponse(
        valuation_date=valuation_time.date(),
        curve_effective_date=curve_effective_time.date(),
        curve_identifier=TIIE_CURVE_IDENTIFIER,
        curve_nodes=_curve_nodes_frame(analysis, source_context=source_context),
        relative_value=_relative_value_frame(analysis, source_context=source_context),
        summary=_summary_frame(analysis, source_context=source_context),
        source_status=_source_status_frame(
            analysis,
            valuation_time=valuation_time,
            curve_effective_time=curve_effective_time,
            source_context=source_context,
        ),
    )


def _current_m_bonds(
    context: object,
    *,
    valuation_time: dt.datetime,
) -> list[dict[str, object]]:
    details = ValmerAssetDetailsTable.__table__
    vector = ValmerVectorPricesStorage.__table__
    statement = (
        select(
            details.c.valmer_unique_identifier.label("asset_identifier"),
            details.c.series.label("series"),
            details.c.full_name.label("name"),
            details.c.maturity_date.label("maturity_date"),
            vector.c.yield_rate.label("yield_rate"),
            vector.c.clean_price.label("clean_price"),
            vector.c.dirty_price.label("dirty_price"),
            vector.c.duration.label("duration"),
            vector.c.liquidity.label("liquidity"),
            vector.c.time_index.label("valuation_date"),
        )
        .select_from(
            details.join(
                vector,
                details.c.valmer_unique_identifier == vector.c.asset_identifier,
            )
        )
        .where(
            details.c.security_type == M_BOND_SECURITY_TYPE,
            vector.c.time_index == valuation_time,
            vector.c.yield_rate.is_not(None),
            details.c.maturity_date > valuation_time.date(),
        )
        .order_by(asc(details.c.maturity_date), asc(details.c.valmer_unique_identifier))
        .limit(M_BOND_QUERY_LIMIT)
    )
    return bonds.execute_rows(
        context,
        statement,
        models=[ValmerVectorPricesStorage, ValmerAssetDetailsTable],
    )


def _curve_observation(
    *,
    valuation_time: dt.datetime,
    market_data_set: str,
) -> tuple[Mapping[str, Any], dt.datetime, Any]:
    market_data_set_uid = PricingMarketDataSet.resolve_uid(market_data_set)
    source_binding = PricingMarketDataSetBinding.get_by_set_and_concept(
        market_data_set_uid=market_data_set_uid,
        concept_key=PRICING_CONCEPT_DISCOUNT_CURVES,
    )
    if source_binding is None:
        raise LookupError(
            f"No discount-curve storage binding exists for market_data_set={market_data_set!r}."
        )
    interface = discount_curve_data_interface(source_binding)
    latest = latest_discount_curve_observations(
        interface,
        (TIIE_CURVE_IDENTIFIER,),
    ).get(TIIE_CURVE_IDENTIFIER)
    if latest is not None and latest[1] <= valuation_time:
        return latest[0], latest[1], source_binding
    historical = interface.get_historical_discount_curve_observations(
        (TIIE_CURVE_IDENTIFIER,),
        valuation_time,
    )
    selected = historical.get(TIIE_CURVE_IDENTIFIER)
    if selected is None:
        raise LookupError(
            "No persisted TIIE curve observation is available on or before "
            f"{valuation_time.date().isoformat()}."
        )
    return selected[0], selected[1], source_binding


def _source_context(
    *,
    request: TiieMBondRelativeValueRequest,
    analysis: TiieMBondRelativeValueAnalysis,
    valuation_time: dt.datetime,
    curve_effective_time: dt.datetime,
    source_binding: Any,
) -> dict[str, object]:
    return {
        "provider": "Valmer",
        "security_type": M_BOND_SECURITY_TYPE,
        "valuation_date": valuation_time.date().isoformat(),
        "curve_identifier": TIIE_CURVE_IDENTIFIER,
        "curve_effective_date": curve_effective_time.date().isoformat(),
        "market_data_set": request.market_data_set,
        "curve_storage_table_uid": str(getattr(source_binding, "data_node_uid", "") or ""),
        "curve_storage_table_identifier": getattr(source_binding, "storage_table_identifier", None),
        "m_bond_query_limit": M_BOND_QUERY_LIMIT,
        "available_m_bonds": len(analysis.relative_value),
        "curve_nodes": len(analysis.curve_nodes),
        "formula": "(m_bond_yield_decimal - tiie_swap_rate_decimal) * 10000",
        "spread_engine": "msm_pricing.analytics.spreads.build_spread_series",
        "hedge_ratio": 1.0,
        "maturity_matching": ("linear_between_tiie_curve_nodes_rebased_to_valmer_valuation_date"),
        "extrapolation": False,
        "forward_fill": False,
    }


def _curve_nodes_frame(
    analysis: TiieMBondRelativeValueAnalysis,
    *,
    source_context: Mapping[str, object],
):
    return dataframe_to_tabular_frame(
        analysis.curve_nodes,
        frame_id="fixed_income_analytics.tiie_m_bond_relative_value.curve_nodes",
        operation_id="debtAnalysisTiieMBondRelativeValueCurveNodes",
        source_context=source_context,
        field_specs=[
            field("curve_identifier", "string", label="Curve", nullable=False),
            field("node_index", "integer", label="Node"),
            field("tenor", "string", label="Tenor"),
            field("asset_identifier", "string", label="Construction Instrument"),
            field("helper_type", "string", label="Helper Type"),
            field("maturity_date", "date", label="Maturity"),
            field("days_to_maturity", "integer", label="Remaining Days", nullable=False),
            field("years_to_maturity", "number", label="Remaining Years", nullable=False),
            field("tiie_rate_decimal", "number", label="TIIE Rate (decimal)", nullable=False),
            field("tiie_rate_percent", "number", label="TIIE Rate (%)", nullable=False),
            field("rate_type", "string", label="Rate Type"),
            field("quote", "number", label="Source Quote"),
            field("quote_type", "string", label="Quote Type"),
            field("quote_unit", "string", label="Quote Unit"),
            field("quote_side", "string", label="Quote Side"),
        ],
        visual_specs={
            "years_to_maturity": number(3),
            "tiie_rate_decimal": number(6),
            "tiie_rate_percent": number(4),
            "quote": number(6),
        },
    )


def _relative_value_frame(
    analysis: TiieMBondRelativeValueAnalysis,
    *,
    source_context: Mapping[str, object],
):
    return dataframe_to_tabular_frame(
        analysis.relative_value,
        frame_id="fixed_income_analytics.tiie_m_bond_relative_value.results",
        operation_id="debtAnalysisTiieMBondRelativeValueResults",
        source_context=source_context,
        field_specs=[
            field("asset_identifier", "string", label="M-Bond", nullable=False),
            field("series", "string", label="Series"),
            field("name", "string", label="Name"),
            field("maturity_date", "date", label="Maturity", nullable=False),
            field("remaining_days", "integer", label="Remaining Days", nullable=False),
            field("remaining_years", "number", label="Remaining Years", nullable=False),
            field("bond_yield_percent", "number", label="M-Bond Yield (%)", nullable=False),
            field("bond_yield_decimal", "number", label="M-Bond Yield (decimal)", nullable=False),
            field("tiie_rate_percent", "number", label="Matched TIIE Rate (%)"),
            field("tiie_rate_decimal", "number", label="Matched TIIE Rate (decimal)"),
            field(
                "bond_minus_tiie_bp",
                "number",
                label="M-Bond minus TIIE (bp)",
                description="M-Bond yield minus maturity-matched TIIE swap rate.",
            ),
            field("relative_value", "string", label="Relative Value"),
            field("status", "string", label="Status", nullable=False),
            field("lower_curve_tenor", "string", label="Lower TIIE Node"),
            field("lower_curve_days", "integer", label="Lower Node Days"),
            field("upper_curve_tenor", "string", label="Upper TIIE Node"),
            field("upper_curve_days", "integer", label="Upper Node Days"),
            field("clean_price", "number", label="Clean Price"),
            field("dirty_price", "number", label="Dirty Price"),
            field("duration", "number", label="Duration"),
            field("liquidity", "number", label="Liquidity"),
            field("valuation_date", "date", label="Valuation Date", nullable=False),
        ],
        visual_specs={
            "remaining_years": number(3),
            "bond_yield_percent": number(4),
            "bond_yield_decimal": number(6),
            "tiie_rate_percent": number(4),
            "tiie_rate_decimal": number(6),
            "bond_minus_tiie_bp": number(2),
            "clean_price": number(6),
            "dirty_price": number(6),
            "duration": number(4),
            "liquidity": number(4),
        },
    )


def _summary_frame(
    analysis: TiieMBondRelativeValueAnalysis,
    *,
    source_context: Mapping[str, object],
):
    return dataframe_to_tabular_frame(
        analysis.summary,
        frame_id="fixed_income_analytics.tiie_m_bond_relative_value.summary",
        operation_id="debtAnalysisTiieMBondRelativeValueSummary",
        source_context=source_context,
        visual_specs={
            "average_spread_bp": number(2),
            "cheapest_spread_bp": number(2),
            "richest_spread_bp": number(2),
        },
    )


def _source_status_frame(
    analysis: TiieMBondRelativeValueAnalysis,
    *,
    valuation_time: dt.datetime,
    curve_effective_time: dt.datetime,
    source_context: Mapping[str, object],
):
    difference_days = (valuation_time.date() - curve_effective_time.date()).days
    frame = pd.DataFrame(
        [
            {
                "capability": "M-Bond snapshot",
                "status": "ready",
                "source": "ValmerVectorPricesStorage + ValmerAssetDetailsTable",
                "effective_date": valuation_time,
                "detail": (f"{len(analysis.relative_value)} quoted, unexpired type-M bonds."),
            },
            {
                "capability": "TIIE swap curve",
                "status": "ready" if difference_days <= 7 else "stale",
                "source": "DiscountCurvesStorage.key_nodes",
                "effective_date": curve_effective_time,
                "detail": (
                    f"{len(analysis.curve_nodes)} rate-bearing nodes from "
                    f"{TIIE_CURVE_IDENTIFIER}; curve is {difference_days} calendar days "
                    "behind the Valmer snapshot."
                ),
            },
            {
                "capability": "Maturity matching",
                "status": "ready",
                "source": "Persisted TIIE construction nodes",
                "effective_date": curve_effective_time,
                "detail": (
                    "Node maturities are rebased to the Valmer valuation date, then "
                    "linearly interpolated; no extrapolation."
                ),
            },
            {
                "capability": "Spread calculation",
                "status": "ready",
                "source": "msm_pricing.analytics.spreads.build_spread_series",
                "effective_date": valuation_time,
                "detail": (
                    "M-Bond yield minus matched TIIE rate with hedge ratio 1.0; "
                    "decimal spread converted to basis points."
                ),
            },
        ]
    )
    return dataframe_to_tabular_frame(
        frame,
        frame_id="fixed_income_analytics.tiie_m_bond_relative_value.source_status",
        operation_id="debtAnalysisTiieMBondRelativeValueSourceStatus",
        source_context=source_context,
        field_specs=[
            field("capability", "string", label="Capability", nullable=False),
            field("status", "string", label="Status", nullable=False),
            field("source", "string", label="Source", nullable=False),
            field("effective_date", "datetime", label="Effective Date"),
            field("detail", "string", label="Detail", nullable=False),
        ],
        visual_specs={"effective_date": datetime_visual()},
    )


__all__ = ["tiie_m_bond_relative_value"]
