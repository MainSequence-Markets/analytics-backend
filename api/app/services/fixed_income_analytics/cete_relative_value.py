"""CETE snapshot and canonical F-TIIE discount-curve comparison."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from concurrent.futures import Future
from typing import Any

import pandas as pd
from msm_pricing.api.curve_building_details import CurveBuildingDetails
from msm_pricing.api.curves import Curve
from msm_pricing.api.market_data_bindings import (
    PricingMarketDataSet,
    PricingMarketDataSetBinding,
)
from msm_pricing.settings import PRICING_CONCEPT_DISCOUNT_CURVES
from msm_pricing.utils import to_ql_date
from sqlalchemy import asc, select
from valmer_connectors.data_nodes.valmer_vector_storage import ValmerVectorPricesStorage
from valmer_connectors.meta_tables.valmer_asset_details import (
    ValmerAssetDetailsTable,
    ensure_valmer_asset_detail_runtime,
)

from api.app.contracts.fixed_income_analytics.cete_relative_value import (
    CeteRelativeValueRequest,
    CeteRelativeValueResponse,
)
from api.app.services.fixed_income_analytics import bonds
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
    datetime_visual,
    field,
    number,
)
from src.marketsanalytics.fixed_income.cete_relative_value import (
    CeteRelativeValueAnalysis,
    build_cete_relative_value,
)
from src.marketsanalytics.local_ms_markets.curve_data import (
    discount_curve_data_interface,
    latest_discount_curve_observations,
)
from src.marketsanalytics.local_valmer.curve_runtime import (
    build_valmer_curve_handle_from_observation,
)

CETE_SECURITY_TYPE = "BI"
CETE_QUERY_LIMIT = 500
FTTIIE_CURVE_IDENTIFIER = "VALMER_TIIE_OVERNIGHT"
ACTUAL_360_BASIS = 360.0
CURVE_HANDLE_CACHE_SIZE = 8
CETE_RESPONSE_CACHE_SECONDS = 30.0
CETE_RESPONSE_CACHE_SIZE = 64
_CURVE_HANDLE_CACHE_LOCK = threading.Lock()
_CURVE_HANDLE_CACHE: OrderedDict[tuple[str, str, str], Any] = OrderedDict()
_RESPONSE_CACHE_LOCK = threading.Lock()
_RESPONSE_CACHE: dict[tuple[str, dt.date | None], tuple[float, CeteRelativeValueResponse]] = {}
_RESPONSE_IN_FLIGHT: dict[tuple[str, dt.date | None], Future[CeteRelativeValueResponse]] = {}


def cete_relative_value(request: CeteRelativeValueRequest) -> CeteRelativeValueResponse:
    """Compare current CETE yields with F-TIIE discount-implied fair yields."""

    cache_key = (request.market_data_set, request.valuation_date)
    now = time.monotonic()
    with _RESPONSE_CACHE_LOCK:
        cached = _RESPONSE_CACHE.get(cache_key)
        if cached is not None and now - cached[0] <= CETE_RESPONSE_CACHE_SECONDS:
            return cached[1]
        if cached is not None:
            _RESPONSE_CACHE.pop(cache_key, None)
        future = _RESPONSE_IN_FLIGHT.get(cache_key)
        owns_request = future is None
        if future is None:
            future = Future()
            _RESPONSE_IN_FLIGHT[cache_key] = future
    if not owns_request:
        return future.result()

    try:
        response = _compute_cete_relative_value(request)
    except Exception as exc:
        with _RESPONSE_CACHE_LOCK:
            _RESPONSE_IN_FLIGHT.pop(cache_key, None)
            future.set_exception(exc)
        raise
    with _RESPONSE_CACHE_LOCK:
        _RESPONSE_CACHE[cache_key] = (time.monotonic(), response)
        while len(_RESPONSE_CACHE) > CETE_RESPONSE_CACHE_SIZE:
            _RESPONSE_CACHE.pop(next(iter(_RESPONSE_CACHE)))
        _RESPONSE_IN_FLIGHT.pop(cache_key, None)
        future.set_result(response)
    return response


def _compute_cete_relative_value(
    request: CeteRelativeValueRequest,
) -> CeteRelativeValueResponse:
    """Execute one uncached, governed CETE/F-TIIE source workflow."""

    context = ensure_valmer_asset_detail_runtime()
    source_binding, interface = _curve_source(request.market_data_set)
    latest_curve = latest_discount_curve_observations(
        interface,
        (FTTIIE_CURVE_IDENTIFIER,),
    ).get(FTTIIE_CURVE_IDENTIFIER)
    if latest_curve is None:
        raise LookupError(f"No persisted {FTTIIE_CURVE_IDENTIFIER} observation is available.")
    valuation_time = _resolve_valuation_time(
        context,
        requested_date=request.valuation_date,
        latest_curve_time=latest_curve[1],
    )
    cete_rows = pd.DataFrame(_current_cetes(context, valuation_time=valuation_time))
    observation, curve_effective_time = _curve_observation(
        interface=interface,
        valuation_time=valuation_time,
        latest=latest_curve,
    )
    curve_handle = _build_fttiie_curve_handle(
        observation,
        curve_effective_time=curve_effective_time,
    )
    curve_points = _fttiie_curve_points(
        cete_rows,
        curve_handle=curve_handle,
        observation=observation,
        valuation_date=valuation_time.date(),
        curve_effective_time=curve_effective_time,
    )
    analysis = build_cete_relative_value(
        cete_rows,
        curve_points,
        valuation_date=valuation_time.date(),
        curve_identifier=FTTIIE_CURVE_IDENTIFIER,
    )
    source_context = _source_context(
        request=request,
        analysis=analysis,
        valuation_time=valuation_time,
        curve_effective_time=curve_effective_time,
        source_binding=source_binding,
    )
    return CeteRelativeValueResponse(
        valuation_date=valuation_time.date(),
        curve_effective_date=curve_effective_time.date(),
        curve_identifier=FTTIIE_CURVE_IDENTIFIER,
        curve_nodes=_curve_nodes_frame(analysis, source_context=source_context),
        cete_relative_value=_cete_relative_value_frame(analysis, source_context=source_context),
        summary=_summary_frame(analysis, source_context=source_context),
        source_status=_source_status_frame(
            analysis,
            valuation_time=valuation_time,
            curve_effective_time=curve_effective_time,
            source_context=source_context,
        ),
    )


def _current_cetes(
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
            details.c.security_type == CETE_SECURITY_TYPE,
            vector.c.time_index == valuation_time,
            vector.c.yield_rate.is_not(None),
            details.c.maturity_date > valuation_time.date(),
        )
        .order_by(asc(details.c.maturity_date), asc(details.c.valmer_unique_identifier))
        .limit(CETE_QUERY_LIMIT)
    )
    return bonds.execute_rows(
        context,
        statement,
        models=[ValmerVectorPricesStorage, ValmerAssetDetailsTable],
    )


def _curve_source(market_data_set: str) -> tuple[Any, Any]:
    market_data_set_uid = PricingMarketDataSet.resolve_uid(market_data_set)
    source_binding = PricingMarketDataSetBinding.get_by_set_and_concept(
        market_data_set_uid=market_data_set_uid,
        concept_key=PRICING_CONCEPT_DISCOUNT_CURVES,
    )
    if source_binding is None:
        raise LookupError(
            f"No discount-curve storage binding exists for market_data_set={market_data_set!r}."
        )
    return source_binding, discount_curve_data_interface(source_binding)


def _resolve_valuation_time(
    context: Any,
    *,
    requested_date: dt.date | None,
    latest_curve_time: dt.datetime,
) -> dt.datetime:
    if requested_date is not None:
        return bonds.resolve_valuation_time(context, requested_date)
    eligible = [
        value
        for value in bonds.valuation_times(context)
        if value.date() <= latest_curve_time.date()
    ]
    if not eligible:
        raise LookupError(
            "No Valmer CETE snapshot exists on or before the latest persisted "
            f"{FTTIIE_CURVE_IDENTIFIER} observation ({latest_curve_time.date().isoformat()})."
        )
    return max(eligible)


def _curve_observation(
    *,
    interface: Any,
    valuation_time: dt.datetime,
    latest: tuple[Mapping[str, Any], dt.datetime],
) -> tuple[Mapping[str, Any], dt.datetime]:
    if latest[1].date() <= valuation_time.date():
        return latest
    historical = interface.get_historical_discount_curve_observations(
        (FTTIIE_CURVE_IDENTIFIER,),
        valuation_time,
    )
    selected = historical.get(FTTIIE_CURVE_IDENTIFIER)
    if selected is None:
        raise LookupError(
            "No persisted F-TIIE curve observation is available on or before "
            f"{valuation_time.date().isoformat()}."
        )
    return selected[0], selected[1]


def _build_fttiie_curve_handle(
    observation: Mapping[str, Any],
    *,
    curve_effective_time: dt.datetime,
) -> Any:
    cache_key = (
        FTTIIE_CURVE_IDENTIFIER,
        curve_effective_time.isoformat(),
        _curve_observation_fingerprint(observation),
    )
    with _CURVE_HANDLE_CACHE_LOCK:
        cached = _CURVE_HANDLE_CACHE.get(cache_key)
        if cached is not None:
            _CURVE_HANDLE_CACHE.move_to_end(cache_key)
            return cached

        curve = Curve.get_by_unique_identifier(FTTIIE_CURVE_IDENTIFIER)
        if curve is None:
            raise LookupError(f"No Curve row exists for {FTTIIE_CURVE_IDENTIFIER}.")
        building_details = CurveBuildingDetails.get_by_curve_uid(curve.uid)
        if building_details is None:
            raise LookupError(f"No CurveBuildingDetails row exists for {FTTIIE_CURVE_IDENTIFIER}.")
        handle = build_valmer_curve_handle_from_observation(
            curve=curve,
            building_details=building_details,
            observation=observation,
            effective_curve_date=curve_effective_time,
        )
        _CURVE_HANDLE_CACHE[cache_key] = handle
        _CURVE_HANDLE_CACHE.move_to_end(cache_key)
        while len(_CURVE_HANDLE_CACHE) > CURVE_HANDLE_CACHE_SIZE:
            _CURVE_HANDLE_CACHE.popitem(last=False)
        return handle


def _curve_observation_fingerprint(observation: Mapping[str, Any]) -> str:
    payload = {
        "nodes": observation.get("nodes"),
        "key_nodes": observation.get("key_nodes"),
        "metadata_json": observation.get("metadata_json"),
    }
    serialized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def _clear_curve_handle_cache() -> None:
    with _CURVE_HANDLE_CACHE_LOCK:
        _CURVE_HANDLE_CACHE.clear()


def _clear_response_cache() -> None:
    with _RESPONSE_CACHE_LOCK:
        _RESPONSE_CACHE.clear()
        _RESPONSE_IN_FLIGHT.clear()


def _fttiie_curve_points(
    cetes: pd.DataFrame,
    *,
    curve_handle: Any,
    observation: Mapping[str, Any],
    valuation_date: dt.date,
    curve_effective_time: dt.datetime,
) -> pd.DataFrame:
    """Evaluate one materialized-node F-TIIE handle on chart and CETE maturities."""

    cete_maturities = {
        value.date()
        for value in pd.to_datetime(cetes.get("maturity_date"), errors="coerce").dropna()
        if value.date() > valuation_date
    }
    if not cete_maturities:
        raise LookupError("No unexpired CETE maturities are available for F-TIIE evaluation.")
    maximum_curve_date = _quantlib_date_to_date(curve_handle.maxDate())
    display_end = min(max(cete_maturities), maximum_curve_date)

    source_node_dates: set[dt.date] = set()
    raw_nodes = observation.get("nodes")
    if isinstance(raw_nodes, list):
        for node in raw_nodes:
            if not isinstance(node, Mapping):
                continue
            days = pd.to_numeric(node.get("days_to_maturity"), errors="coerce")
            if pd.isna(days) or int(days) <= 0:
                continue
            maturity = curve_effective_time.date() + dt.timedelta(days=int(days))
            if valuation_date < maturity <= display_end:
                source_node_dates.add(maturity)

    sample_dates = sorted(
        source_node_dates
        | {
            maturity
            for maturity in cete_maturities
            if valuation_date < maturity <= maximum_curve_date
        }
    )
    if not sample_dates:
        raise LookupError("All CETE maturities are beyond the supported F-TIIE curve range.")

    valuation_discount = float(curve_handle.discount(to_ql_date(valuation_date)))
    if valuation_discount <= 0:
        raise ValueError("F-TIIE curve returned a non-positive valuation-date discount factor.")
    rows: list[dict[str, object]] = []
    for maturity_date in sample_dates:
        remaining_days = (maturity_date - valuation_date).days
        maturity_discount = float(curve_handle.discount(to_ql_date(maturity_date)))
        discount_factor = maturity_discount / valuation_discount
        if discount_factor <= 0:
            raise ValueError(
                "F-TIIE curve returned a non-positive forward discount factor at "
                f"{maturity_date.isoformat()}."
            )
        fair_yield = (1.0 / discount_factor - 1.0) * (ACTUAL_360_BASIS / remaining_days)
        rows.append(
            {
                "maturity_date": maturity_date,
                "days_to_maturity": remaining_days,
                "discount_factor": discount_factor,
                "fttiie_fair_yield_decimal": fair_yield,
                "is_source_node": maturity_date in source_node_dates,
                "valuation_date": valuation_date,
                "effective_curve_date": curve_effective_time.date(),
            }
        )
    return pd.DataFrame(rows)


def _quantlib_date_to_date(value: Any) -> dt.date:
    return dt.date(value.year(), value.month(), value.dayOfMonth())


def _source_context(
    *,
    request: CeteRelativeValueRequest,
    analysis: CeteRelativeValueAnalysis,
    valuation_time: dt.datetime,
    curve_effective_time: dt.datetime,
    source_binding: Any,
) -> dict[str, object]:
    return {
        "provider": "Valmer",
        "security_type": CETE_SECURITY_TYPE,
        "valuation_date": valuation_time.date().isoformat(),
        "curve_identifier": FTTIIE_CURVE_IDENTIFIER,
        "curve_effective_date": curve_effective_time.date().isoformat(),
        "market_data_set": request.market_data_set,
        "curve_storage_table_uid": str(getattr(source_binding, "data_node_uid", "") or ""),
        "curve_storage_table_identifier": getattr(source_binding, "storage_table_identifier", None),
        "cete_query_limit": CETE_QUERY_LIMIT,
        "available_cetes": len(analysis.cete_relative_value),
        "curve_points": len(analysis.curve_nodes),
        "formula": "(cete_yield_decimal - fttiie_fair_yield_decimal) * 10000",
        "fttiie_fair_yield_formula": "(1 / discount_factor - 1) * 360 / remaining_days",
        "spread_engine": "msm_pricing.analytics.spreads.build_spread_series",
        "curve_builder": "fundcompetition.local_valmer.build_valmer_curve_handle_from_observation",
        "curve_runtime_nodes": "persisted_materialized_zero_nodes",
        "curve_handle_cache": "observation_fingerprint_lru",
        "response_cache_seconds": CETE_RESPONSE_CACHE_SECONDS,
        "maturity_alignment": "exact_curve_discount_evaluation_at_each_cete_maturity",
        "extrapolation": False,
    }


def _curve_nodes_frame(
    analysis: CeteRelativeValueAnalysis,
    *,
    source_context: Mapping[str, object],
):
    return dataframe_to_tabular_frame(
        analysis.curve_nodes,
        frame_id="fixed_income_analytics.cete_relative_value.curve_nodes",
        operation_id="debtAnalysisCeteRelativeValueCurveNodes",
        source_context=source_context,
        field_specs=[
            field("curve_identifier", "string", label="Curve", nullable=False),
            field("point_index", "integer", label="Point", nullable=False),
            field("maturity_date", "date", label="Maturity", nullable=False),
            field("days_to_maturity", "integer", label="Remaining Days", nullable=False),
            field("years_to_maturity", "number", label="Remaining Years", nullable=False),
            field("discount_factor", "number", label="F-TIIE Discount Factor", nullable=False),
            field(
                "fttiie_fair_yield_decimal",
                "number",
                label="F-TIIE Fair Yield (decimal)",
                nullable=False,
            ),
            field(
                "fttiie_fair_yield_percent",
                "number",
                label="F-TIIE Fair Yield (%)",
                nullable=False,
            ),
            field("plot_panel", "string", label="Plot Panel", nullable=False),
            field("plot_value", "number", label="Plot Value", nullable=False),
            field("plot_unit", "string", label="Plot Unit", nullable=False),
            field("rate_type", "string", label="Rate Type", nullable=False),
            field("rate_unit", "string", label="Rate Unit", nullable=False),
            field("is_source_node", "boolean", label="Persisted Curve Node", nullable=False),
            field("valuation_date", "date", label="Valuation Date", nullable=False),
            field("effective_curve_date", "date", label="Curve Effective Date", nullable=False),
        ],
        visual_specs={
            "years_to_maturity": number(3),
            "discount_factor": number(6),
            "fttiie_fair_yield_decimal": number(6),
            "fttiie_fair_yield_percent": number(4),
            "plot_value": number(6),
        },
    )


def _cete_relative_value_frame(
    analysis: CeteRelativeValueAnalysis,
    *,
    source_context: Mapping[str, object],
):
    return dataframe_to_tabular_frame(
        analysis.cete_relative_value,
        frame_id="fixed_income_analytics.cete_relative_value.results",
        operation_id="debtAnalysisCeteRelativeValueResults",
        source_context=source_context,
        field_specs=[
            field("asset_identifier", "string", label="CETE", nullable=False),
            field("series", "string", label="Series"),
            field("name", "string", label="Name"),
            field("maturity_date", "date", label="Maturity", nullable=False),
            field("remaining_days", "integer", label="Remaining Days", nullable=False),
            field("remaining_years", "number", label="Remaining Years", nullable=False),
            field("yield_rate", "number", label="Valmer CETE Yield (%)", nullable=False),
            field("yield_decimal", "number", label="CETE Yield (decimal)", nullable=False),
            field("cete_yield_percent", "number", label="CETE Yield (%)", nullable=False),
            field("cete_yield_decimal", "number", label="CETE Yield (decimal)", nullable=False),
            field("fttiie_discount_factor", "number", label="F-TIIE Discount Factor"),
            field("fttiie_fair_yield_percent", "number", label="F-TIIE Fair Yield (%)"),
            field("fttiie_fair_yield_decimal", "number", label="F-TIIE Fair Yield (decimal)"),
            field(
                "rv_bp",
                "number",
                label="CETE − F-TIIE (bp)",
                description=(
                    "Observed CETE yield minus the F-TIIE discount-implied simple yield "
                    "at the exact CETE maturity. Positive is cheap; negative is rich."
                ),
            ),
            field("relative_value", "string", label="Relative Value"),
            field("status", "string", label="Status", nullable=False),
            field("clean_price", "number", label="Clean Price"),
            field("dirty_price", "number", label="Dirty Price"),
            field("liquidity", "number", label="Liquidity"),
            field("valuation_date", "date", label="Valuation Date", nullable=False),
        ],
        visual_specs={
            "remaining_years": number(3),
            "yield_rate": number(4),
            "yield_decimal": number(6),
            "cete_yield_percent": number(4),
            "cete_yield_decimal": number(6),
            "fttiie_discount_factor": number(6),
            "fttiie_fair_yield_percent": number(4),
            "fttiie_fair_yield_decimal": number(6),
            "rv_bp": number(2),
            "clean_price": number(6),
            "dirty_price": number(6),
            "liquidity": number(4),
        },
    )


def _summary_frame(
    analysis: CeteRelativeValueAnalysis,
    *,
    source_context: Mapping[str, object],
):
    return dataframe_to_tabular_frame(
        analysis.summary,
        frame_id="fixed_income_analytics.cete_relative_value.summary",
        operation_id="debtAnalysisCeteRelativeValueSummary",
        source_context=source_context,
        field_specs=[
            field("valuation_date", "date", label="Valuation Date", nullable=False),
            field("curve_identifier", "string", label="Curve", nullable=False),
            field("curve_node_count", "integer", label="Curve Points", nullable=False),
            field("available_cete_count", "integer", label="Available CETES", nullable=False),
            field("ranked_cete_count", "integer", label="Ranked CETES", nullable=False),
            field("cheap_count", "integer", label="Cheap", nullable=False),
            field("rich_count", "integer", label="Rich", nullable=False),
            field("on_curve_count", "integer", label="On Curve", nullable=False),
            field("outside_curve_count", "integer", label="Outside Curve", nullable=False),
            field("largest_cheap_identifier", "string", label="Cheapest CETE"),
            field("largest_cheap_bp", "number", label="Largest Cheap (bp)"),
            field("largest_rich_identifier", "string", label="Richest CETE"),
            field("largest_rich_bp", "number", label="Largest Rich (bp)"),
        ],
        visual_specs={"largest_cheap_bp": number(2), "largest_rich_bp": number(2)},
    )


def _source_status_frame(
    analysis: CeteRelativeValueAnalysis,
    *,
    valuation_time: dt.datetime,
    curve_effective_time: dt.datetime,
    source_context: Mapping[str, object],
):
    difference_days = (valuation_time.date() - curve_effective_time.date()).days
    frame = pd.DataFrame(
        [
            {
                "capability": "CETE snapshot",
                "status": "ready",
                "source": "ValmerVectorPricesStorage + ValmerAssetDetailsTable",
                "effective_date": valuation_time,
                "detail": (f"{len(analysis.cete_relative_value)} quoted, unexpired type-BI CETES."),
            },
            {
                "capability": "F-TIIE discount curve",
                "status": "ready",
                "source": "DiscountCurvesStorage + canonical msm_pricing curve builder",
                "effective_date": curve_effective_time,
                "detail": (
                    f"{len(analysis.curve_nodes)} comparison points evaluated from "
                    f"{FTTIIE_CURVE_IDENTIFIER}."
                ),
            },
            {
                "capability": "Source-date alignment",
                "status": "ready" if difference_days == 0 else "mixed_dates",
                "source": "Valmer vector + persisted F-TIIE curve",
                "effective_date": curve_effective_time,
                "detail": (
                    "Sources share the same effective date."
                    if difference_days == 0
                    else f"F-TIIE observation is {difference_days} calendar days older than the CETE snapshot."
                ),
            },
            {
                "capability": "Relative-value ranking",
                "status": "ready",
                "source": "msm_pricing.analytics.spreads.build_spread_series",
                "effective_date": valuation_time,
                "detail": (
                    f"{int(analysis.summary.iloc[0]['ranked_cete_count'])} CETES ranked from "
                    "observed yield minus exact-maturity F-TIIE fair yield; unsupported "
                    "maturities remain visible and unranked."
                ),
            },
        ]
    )
    return dataframe_to_tabular_frame(
        frame,
        frame_id="fixed_income_analytics.cete_relative_value.source_status",
        operation_id="debtAnalysisCeteRelativeValueSourceStatus",
        source_context=source_context,
        field_specs=[
            field("capability", "string", label="Capability", nullable=False),
            field("status", "string", label="Status", nullable=False),
            field("source", "string", label="Source", nullable=False),
            field("effective_date", "datetime", label="Effective Date", nullable=False),
            field("detail", "string", label="Detail", nullable=False),
        ],
        visual_specs={"effective_date": datetime_visual()},
    )


__all__ = ["cete_relative_value"]
