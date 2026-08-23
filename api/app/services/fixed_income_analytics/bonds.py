"""Governed Valmer reads and frame composition for the Bonds shell."""

from __future__ import annotations

import datetime as dt
import math
import time
from collections.abc import Sequence
from threading import Lock
from typing import Any

import pandas as pd
from command_center.contracts import TabularFrameResponse
from msm.api.base import operation_result_rows
from msm.models.assets import AssetTable
from msm.repositories.base import compile_markets_statement, execute_markets_operation
from sqlalchemy import Select, and_, asc, desc, func, or_, select
from valmer_connectors.data_nodes.valmer_vector_storage import (
    ValmerVectorPricesStorage,
)
from valmer_connectors.meta_tables.valmer_asset_details import (
    ValmerAssetDetailsTable,
    ensure_valmer_asset_detail_runtime,
)

from api.app.contracts.fixed_income_analytics.bonds import (
    BondFiltersResponse,
    BondHistoryInstrument,
    BondHistoryRequest,
    BondHistoryResponse,
    BondSearchRequest,
)
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
    datetime_visual,
    field,
    number,
)
from src.marketsanalytics.fixed_income.bonds import (
    build_bond_history,
    normalize_bonds,
)

VALUATION_DATE_LIMIT = 400
FILTER_CACHE_SECONDS = 5 * 60
_CACHE_LOCK = Lock()
_VALUATION_TIME_CACHE: tuple[float, list[dt.datetime]] | None = None
_FILTER_OPTION_CACHE: dict[
    tuple[str, str | None, str | None],
    tuple[float, list[dict[str, Any]]],
] = {}


def bond_filters(
    *,
    valuation_date: dt.date | None,
    security_type: str | None,
    issuer: str | None,
) -> BondFiltersResponse:
    """Return values for the cascading Bonds controls."""

    context = ensure_valmer_asset_detail_runtime()
    selected_time = _resolve_valuation_time(context, valuation_date)
    dates = [value.date() for value in _valuation_times(context)]
    security_rows = _grouped_option_counts(
        context,
        column=ValmerAssetDetailsTable.security_type,
    )
    issuer_rows = (
        _grouped_option_counts(
            context,
            column=ValmerAssetDetailsTable.issuer,
            security_type=security_type,
        )
        if security_type
        else []
    )
    series_rows = (
        _grouped_option_counts(
            context,
            column=ValmerAssetDetailsTable.series,
            security_type=security_type,
            issuer=issuer,
        )
        if security_type and issuer
        else []
    )
    security_types = _option_values(security_rows)
    issuers = _option_values(issuer_rows)
    series = _option_values(series_rows)
    if security_type and issuer:
        active_rows = series_rows
    elif security_type:
        active_rows = issuer_rows
    else:
        active_rows = security_rows
    instrument_count = sum(int(row.get("row_count") or 0) for row in active_rows)
    return BondFiltersResponse(
        valuation_dates=dates,
        selected_valuation_date=selected_time.date(),
        security_types=security_types,
        issuers=issuers,
        series=series,
        instrument_count=instrument_count,
    )


def bond_search(request: BondSearchRequest) -> TabularFrameResponse:
    """Execute server-side bond search, sorting, and pagination."""

    context = ensure_valmer_asset_detail_runtime()
    selected_time = _resolve_valuation_time(context, request.valuation_date)
    vector = ValmerVectorPricesStorage.__table__
    details = ValmerAssetDetailsTable.__table__
    assets = AssetTable.__table__
    joined = _bond_join(selected_time)
    filters = _snapshot_filters(
        security_type=request.security_type,
        issuer=request.issuer,
        series=request.series,
    )
    query = request.query.strip()
    if query:
        pattern = f"%{_escape_like(query)}%"
        filters.append(
            or_(
                details.c.valmer_unique_identifier.ilike(pattern, escape="/"),
                details.c.security_type.ilike(pattern, escape="/"),
                details.c.issuer.ilike(pattern, escape="/"),
                details.c.series.ilike(pattern, escape="/"),
                details.c.full_name.ilike(pattern, escape="/"),
            )
        )

    offset = (request.page - 1) * request.page_size
    rating_sort = func.coalesce(
        func.nullif(vector.c.hr_rating, ""),
        func.nullif(vector.c.fitch_rating, ""),
        func.nullif(vector.c.sp_rating, ""),
        func.nullif(vector.c.moodys_rating, ""),
    )
    sort_columns = {
        "instrument": details.c.valmer_unique_identifier,
        "issuer": details.c.issuer,
        "series": details.c.series,
        "name": details.c.full_name,
        "rating": rating_sort,
        "spread": vector.c.spread,
        "yield_rate": vector.c.yield_rate,
        "clean_price": vector.c.clean_price,
        "dirty_price": vector.c.dirty_price,
        "duration": vector.c.duration,
        "maturity_date": details.c.maturity_date,
        "liquidity": vector.c.liquidity,
    }
    direction = asc if request.sort_direction == "asc" else desc
    order = direction(sort_columns[request.sort_by]).nullslast()
    statement = (
        select(
            assets.c.uid.label("asset_uid"),
            details.c.valmer_unique_identifier.label("asset_identifier"),
            details.c.security_type.label("security_type"),
            details.c.issuer.label("issuer"),
            details.c.series.label("series"),
            details.c.full_name.label("full_name"),
            vector.c.hr_rating.label("hr_rating"),
            vector.c.fitch_rating.label("fitch_rating"),
            vector.c.sp_rating.label("sp_rating"),
            vector.c.moodys_rating.label("moodys_rating"),
            vector.c.spread.label("spread"),
            vector.c.yield_rate.label("yield_rate"),
            vector.c.clean_price.label("clean_price"),
            vector.c.dirty_price.label("dirty_price"),
            vector.c.duration.label("duration"),
            details.c.maturity_date.label("maturity_date"),
            vector.c.liquidity.label("liquidity"),
            vector.c.time_index.label("valuation_date"),
            func.count().over().label("total_rows"),
        )
        .select_from(joined)
        .where(*filters)
        .order_by(order, asc(details.c.valmer_unique_identifier))
        .offset(offset)
        .limit(request.page_size)
    )
    rows = _execute_rows(
        context,
        statement,
        models=[ValmerVectorPricesStorage, ValmerAssetDetailsTable, AssetTable],
    )
    total_rows = int(rows[0].pop("total_rows") or 0) if rows else 0
    if not rows and request.page > 1:
        total_rows = _scalar_count(
            context,
            select(func.count().label("total_rows")).select_from(joined).where(*filters),
        )
    total_pages = max(1, math.ceil(total_rows / request.page_size))
    frame = normalize_bonds(pd.DataFrame(rows))
    return dataframe_to_tabular_frame(
        frame,
        frame_id="fixed_income_analytics.bonds.results",
        operation_id="debtAnalysisBondSearch",
        source_context={
            "provider": "Valmer",
            "valuation_date": selected_time.date().isoformat(),
            "security_type": request.security_type,
            "issuer": request.issuer,
            "series": request.series,
            "query": query,
            "page": request.page,
            "page_size": request.page_size,
            "total_rows": total_rows,
            "total_pages": total_pages,
            "returned_rows": len(frame),
            "sort_by": request.sort_by,
            "sort_direction": request.sort_direction,
        },
        field_specs=[
            field("asset_uid", "string", label="Asset UID", nullable=False),
            field("asset_identifier", "string", label="Instrument", nullable=False),
            field("security_type", "string", label="Security Type"),
            field("issuer", "string", label="Issuer"),
            field("series", "string", label="Series"),
            field("name", "string", label="Name"),
            field("rating", "string", label="Rating"),
            field("rating_agency", "string", label="Rating Agency"),
            field("spread", "number", label="Spread (%)"),
            field("yield_rate", "number", label="Yield (%)"),
            field("clean_price", "number", label="Clean Price"),
            field("dirty_price", "number", label="Dirty Price"),
            field("duration", "number", label="Duration"),
            field("maturity_date", "date", label="Maturity"),
            field("liquidity", "number", label="Liquidity"),
            field("valuation_date", "datetime", label="Valuation Date"),
            field("provider", "string", label="Provider", nullable=False),
        ],
        visual_specs={
            "spread": number(4),
            "yield_rate": number(4),
            "clean_price": number(6),
            "dirty_price": number(6),
            "duration": number(4),
            "liquidity": number(4),
            "valuation_date": datetime_visual(),
        },
    )


def bond_history(request: BondHistoryRequest) -> BondHistoryResponse:
    """Return observed Yield or Spread history and range statistics."""

    context = ensure_valmer_asset_detail_runtime()
    selected_time = _resolve_valuation_time(context, request.valuation_date)
    start_time = _history_start(selected_time, request.period)
    vector = ValmerVectorPricesStorage.__table__
    metric_column = vector.c.yield_rate if request.metric == "yield" else vector.c.spread
    filters = [
        vector.c.asset_identifier == request.asset_identifier,
        vector.c.time_index <= selected_time,
    ]
    if start_time is not None:
        filters.append(vector.c.time_index >= start_time)
    statement = (
        select(
            vector.c.time_index.label("time_index"),
            metric_column.label("yield_rate" if request.metric == "yield" else "spread"),
        )
        .where(*filters)
        .order_by(vector.c.time_index)
    )
    rows = _execute_rows(
        context,
        statement,
        models=[ValmerVectorPricesStorage],
    )
    analysis = build_bond_history(pd.DataFrame(rows), metric=request.metric)
    available_market_dates = sum(
        1
        for value in _valuation_times(context)
        if value <= selected_time and (start_time is None or value >= start_time)
    )
    missing_observations = max(available_market_dates - analysis.observation_count, 0)
    coverage_pct = (
        analysis.observation_count / available_market_dates * 100
        if available_market_dates
        else None
    )
    instrument = _history_instrument(
        context,
        asset_identifier=request.asset_identifier,
    )
    common_context = {
        "provider": "Valmer",
        "asset_identifier": request.asset_identifier,
        "valuation_date": selected_time.date().isoformat(),
        "metric": request.metric,
        "period": request.period,
        "unit": "percentage_points",
    }
    series = dataframe_to_tabular_frame(
        analysis.frame,
        frame_id="fixed_income_analytics.bonds.history.series",
        operation_id="debtAnalysisBondHistory",
        source_context={
            **common_context,
            "observation_count": analysis.observation_count,
        },
        field_specs=[
            field("time_index", "datetime", label="Date", nullable=False),
            field("metric", "string", label="Metric", nullable=False),
            field("value", "number", label="Value (%)", nullable=False),
        ],
        visual_specs={"time_index": datetime_visual(), "value": number(4)},
        time_series={
            "shape": "long",
            "timeField": "time_index",
            "valueField": "value",
            "seriesField": "metric",
            "sorted": True,
        },
    )
    statistics_frame = pd.DataFrame(
        [
            {
                "current": analysis.current,
                "mean": analysis.mean,
                "minimum": analysis.minimum,
                "maximum": analysis.maximum,
                "observation_count": analysis.observation_count,
                "available_market_dates": available_market_dates,
                "missing_observations": missing_observations,
                "coverage_pct": coverage_pct,
            }
        ]
    )
    statistics = dataframe_to_tabular_frame(
        statistics_frame,
        frame_id="fixed_income_analytics.bonds.history.statistics",
        operation_id="debtAnalysisBondHistoryStatistics",
        source_context=common_context,
        field_specs=[
            field("current", "number", label="Current"),
            field("mean", "number", label="Mean"),
            field("minimum", "number", label="Minimum"),
            field("maximum", "number", label="Maximum"),
            field("observation_count", "integer", label="Observations", nullable=False),
            field(
                "available_market_dates",
                "integer",
                label="Available Market Dates",
                nullable=False,
            ),
            field(
                "missing_observations",
                "integer",
                label="Missing Observations",
                nullable=False,
            ),
            field("coverage_pct", "number", label="Coverage (%)"),
        ],
        visual_specs={
            "current": number(4),
            "mean": number(4),
            "minimum": number(4),
            "maximum": number(4),
            "coverage_pct": number(2),
        },
    )
    source_status = dataframe_to_tabular_frame(
        pd.DataFrame(
            [
                {
                    "provider": "Valmer",
                    "status": "ready",
                    "valuation_date": selected_time,
                    "source_table": "ValmerVectorPricesStorage",
                    "metric_field": "yield_rate" if request.metric == "yield" else "spread",
                    "observation_count": analysis.observation_count,
                }
            ]
        ),
        frame_id="fixed_income_analytics.bonds.history.source_status",
        operation_id="debtAnalysisBondHistorySourceStatus",
        source_context=common_context,
    )
    return BondHistoryResponse(
        instrument=instrument,
        metric=request.metric,
        period=request.period,
        series=series,
        statistics=statistics,
        source_status=source_status,
    )


def _history_instrument(
    context: Any,
    *,
    asset_identifier: str,
) -> BondHistoryInstrument:
    details = ValmerAssetDetailsTable.__table__
    assets = AssetTable.__table__
    statement = (
        select(
            details.c.valmer_unique_identifier.label("asset_identifier"),
            details.c.security_type.label("security_type"),
            details.c.issuer.label("issuer"),
            details.c.series.label("series"),
            details.c.full_name.label("name"),
        )
        .select_from(details.join(assets, details.c.asset_uid == assets.c.uid))
        .where(
            or_(
                details.c.valmer_unique_identifier == asset_identifier,
                assets.c.unique_identifier == asset_identifier,
            )
        )
        .limit(1)
    )
    rows = _execute_rows(
        context,
        statement,
        models=[ValmerAssetDetailsTable, AssetTable],
    )
    if not rows:
        return BondHistoryInstrument(asset_identifier=asset_identifier)
    return BondHistoryInstrument.model_validate(rows[0])


def _valuation_times(context: Any) -> list[dt.datetime]:
    global _VALUATION_TIME_CACHE
    now = time.monotonic()
    with _CACHE_LOCK:
        if _VALUATION_TIME_CACHE and _VALUATION_TIME_CACHE[0] > now:
            return list(_VALUATION_TIME_CACHE[1])
    vector = ValmerVectorPricesStorage.__table__
    statement = (
        select(vector.c.time_index.label("time_index"))
        .distinct()
        .order_by(desc(vector.c.time_index))
        .limit(VALUATION_DATE_LIMIT)
    )
    rows = _execute_rows(context, statement, models=[ValmerVectorPricesStorage])
    values = [_to_utc_datetime(row["time_index"]) for row in rows]
    with _CACHE_LOCK:
        _VALUATION_TIME_CACHE = (now + FILTER_CACHE_SECONDS, values)
    return list(values)


def _resolve_valuation_time(context: Any, value: dt.date | None) -> dt.datetime:
    valuation_times = _valuation_times(context)
    if not valuation_times:
        raise RuntimeError("No Valmer vector valuation dates are available.")
    if value is None:
        return valuation_times[0]
    selected = next((item for item in valuation_times if item.date() == value), None)
    if selected is None:
        raise ValueError(f"No Valmer vector snapshot is available for {value.isoformat()}.")
    return selected


def _grouped_option_counts(
    context: Any,
    *,
    column: Any,
    security_type: str | None = None,
    issuer: str | None = None,
) -> list[dict[str, Any]]:
    now = time.monotonic()
    cache_key = (str(column.name), security_type, issuer)
    with _CACHE_LOCK:
        cached = _FILTER_OPTION_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return list(cached[1])
    statement = (
        select(
            column.label("value"),
            func.count().label("row_count"),
        )
        .select_from(_static_bond_join())
        .where(
            *_snapshot_filters(
                security_type=security_type,
                issuer=issuer,
            )
        )
        .group_by(column)
        .order_by(column)
    )
    rows = _execute_rows(
        context,
        statement,
        models=[ValmerAssetDetailsTable, AssetTable],
    )
    with _CACHE_LOCK:
        _FILTER_OPTION_CACHE[cache_key] = (now + FILTER_CACHE_SECONDS, rows)
        expired = [key for key, (expiry, _) in _FILTER_OPTION_CACHE.items() if expiry <= now]
        for key in expired:
            _FILTER_OPTION_CACHE.pop(key, None)
    return list(rows)


def _option_values(rows: Sequence[dict[str, Any]]) -> list[str]:
    return [
        str(row["value"]).strip()
        for row in rows
        if row.get("value") is not None and str(row["value"]).strip()
    ]


def _snapshot_filters(
    *,
    security_type: str | None = None,
    issuer: str | None = None,
    series: str | None = None,
) -> list[Any]:
    filters: list[Any] = []
    for column, value in (
        (ValmerAssetDetailsTable.security_type, security_type),
        (ValmerAssetDetailsTable.issuer, issuer),
        (ValmerAssetDetailsTable.series, series),
    ):
        normalized = value.strip() if value else None
        if normalized:
            filters.append(column == normalized)
    return filters


def _bond_join(selected_time: dt.datetime) -> Any:
    vector = ValmerVectorPricesStorage.__table__
    details = ValmerAssetDetailsTable.__table__
    assets = AssetTable.__table__
    return details.join(assets, details.c.asset_uid == assets.c.uid).outerjoin(
        vector,
        and_(
            details.c.valmer_unique_identifier == vector.c.asset_identifier,
            vector.c.time_index == selected_time,
        ),
    )


def _static_bond_join() -> Any:
    details = ValmerAssetDetailsTable.__table__
    assets = AssetTable.__table__
    return details.join(assets, details.c.asset_uid == assets.c.uid)


def _scalar_count(
    context: Any,
    statement: Select[Any],
    *,
    models: Sequence[Any] | None = None,
) -> int:
    rows = _execute_rows(
        context,
        statement,
        models=models or [ValmerVectorPricesStorage, ValmerAssetDetailsTable, AssetTable],
    )
    return int(rows[0].get("total_rows") or 0) if rows else 0


def _execute_rows(
    context: Any,
    statement: Select[Any],
    *,
    models: Sequence[Any],
) -> list[dict[str, Any]]:
    operation = compile_markets_statement(
        statement,
        context=context,
        operation="select",
        models=list(models),
        access="read",
    )
    result = execute_markets_operation(operation, context=context)
    return [dict(row) for row in operation_result_rows(result)]


def _history_start(
    selected_time: dt.datetime,
    period: str,
) -> dt.datetime | None:
    months = {"1m": 1, "3m": 3, "6m": 6, "1y": 12}
    if period == "all":
        return None
    return (pd.Timestamp(selected_time) - pd.DateOffset(months=months[period])).to_pydatetime()


def _escape_like(value: str) -> str:
    return value.replace("/", "//").replace("%", "/%").replace("_", "/_")


def _to_utc_datetime(value: Any) -> dt.datetime:
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is None:
        timestamp = timestamp.tz_localize("UTC")
    else:
        timestamp = timestamp.tz_convert("UTC")
    return timestamp.to_pydatetime()


def valuation_times(context: Any) -> list[dt.datetime]:
    """Expose the cached Valmer valuation calendar to sibling Debt services."""

    return _valuation_times(context)


def resolve_valuation_time(context: Any, value: dt.date | None) -> dt.datetime:
    """Resolve an exact available Valmer snapshot."""

    return _resolve_valuation_time(context, value)


def bond_join(selected_time: dt.datetime) -> Any:
    """Return the governed static/current-vector join used by Debt shells."""

    return _bond_join(selected_time)


def execute_rows(
    context: Any,
    statement: Any,
    *,
    models: Sequence[Any],
) -> list[dict[str, Any]]:
    """Compile and execute a governed Fixed Income Analytics statement."""

    return _execute_rows(context, statement, models=models)


__all__ = [
    "bond_filters",
    "bond_history",
    "bond_join",
    "bond_search",
    "execute_rows",
    "resolve_valuation_time",
    "valuation_times",
]
