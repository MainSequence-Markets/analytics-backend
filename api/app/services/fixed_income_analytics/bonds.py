"""Valmer data API reads and frame composition for the Bonds shell."""

from __future__ import annotations

import datetime as dt
import math
import time
from threading import Lock
from typing import Any

import pandas as pd

from api.app.contracts.fixed_income_analytics.bonds import (
    BondFiltersResponse,
    BondHistoryInstrument,
    BondHistoryRequest,
    BondHistoryResponse,
    BondSearchRequest,
)
from api.app.contracts.tabular_frame import TabularFrameResponse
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
from src.marketsanalytics.platform import valmer_api

VALUATION_DATE_LIMIT = 400
FILTER_CACHE_SECONDS = 5 * 60
_CACHE_LOCK = Lock()
_VALUATION_TIME_CACHE: tuple[float, list[dt.datetime]] | None = None
_FILTER_OPTION_CACHE: dict[
    tuple[dt.date, str | None, str | None],
    tuple[float, dict[str, Any]],
] = {}


class ValmerSnapshotNotFound(ValueError):
    """Valmer has no prices on the requested date, or none at all yet."""


def bond_filters(
    *,
    valuation_date: dt.date | None,
    security_type: str | None,
    issuer: str | None,
) -> BondFiltersResponse:
    """Return values for the cascading Bonds controls."""

    selected_time = _resolve_valuation_time(valuation_date)
    dates = [value.date() for value in _valuation_times()]
    options = _filter_options(
        selected_time.date(),
        security_type=_normalized(security_type),
        issuer=_normalized(issuer),
    )
    return BondFiltersResponse(
        valuation_dates=dates,
        selected_valuation_date=selected_time.date(),
        security_types=list(options.get("security_types") or []),
        issuers=list(options.get("issuers") or []),
        series=list(options.get("series") or []),
        instrument_count=int(options.get("instrument_count") or 0),
    )


def bond_search(request: BondSearchRequest) -> TabularFrameResponse:
    """Run the Valmer data API's server-side bond search, sorting, and pagination."""

    selected_time = _resolve_valuation_time(request.valuation_date)
    query = request.query.strip()
    result = valmer_api.valmer_data_client().bond_search(
        {
            "valuation_date": selected_time.date(),
            "security_type": _normalized(request.security_type),
            "issuer": _normalized(request.issuer),
            "series": _normalized(request.series),
            "query": query,
            "page": request.page,
            "page_size": request.page_size,
            "sort_by": request.sort_by,
            "sort_direction": request.sort_direction,
        }
    )
    rows = valmer_api.frame_rows(result)
    total_rows = _total_rows(result, rows)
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

    selected_time = _resolve_valuation_time(request.valuation_date)
    start_time = _history_start(selected_time, request.period)
    metric_column = "yield_rate" if request.metric == "yield" else "spread"
    history = valmer_api.valmer_data_client().vector_history(
        [request.asset_identifier],
        start_date=start_time,
        end_date=selected_time,
        columns=[metric_column],
    )
    if not history.empty:
        history = history.loc[:, ["time_index", metric_column]]
    analysis = build_bond_history(history, metric=request.metric)
    available_market_dates = sum(
        1
        for value in _valuation_times()
        if value <= selected_time and (start_time is None or value >= start_time)
    )
    missing_observations = max(available_market_dates - analysis.observation_count, 0)
    coverage_pct = (
        analysis.observation_count / available_market_dates * 100
        if available_market_dates
        else None
    )
    instrument = _history_instrument(asset_identifier=request.asset_identifier)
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


def _history_instrument(*, asset_identifier: str) -> BondHistoryInstrument:
    payload = valmer_api.valmer_data_client().bond_instrument(asset_identifier)
    if not payload.get("found"):
        return BondHistoryInstrument(asset_identifier=asset_identifier)
    return BondHistoryInstrument.model_validate(
        {key: payload.get(key) for key in BondHistoryInstrument.model_fields}
    )


def _valuation_times() -> list[dt.datetime]:
    global _VALUATION_TIME_CACHE
    now = time.monotonic()
    with _CACHE_LOCK:
        if _VALUATION_TIME_CACHE and _VALUATION_TIME_CACHE[0] > now:
            return list(_VALUATION_TIME_CACHE[1])
    values = valmer_api.valmer_data_client().valuation_dates(limit=VALUATION_DATE_LIMIT)
    with _CACHE_LOCK:
        _VALUATION_TIME_CACHE = (now + FILTER_CACHE_SECONDS, values)
    return list(values)


def _resolve_valuation_time(value: dt.date | None) -> dt.datetime:
    valuation_times = _valuation_times()
    if not valuation_times:
        raise ValmerSnapshotNotFound("Valmer has published no prices yet.")
    if value is None:
        return valuation_times[0]
    selected = next((item for item in valuation_times if item.date() == value), None)
    if selected is None:
        raise ValmerSnapshotNotFound(
            f"No Valmer vector snapshot is available for {value.isoformat()}."
        )
    return selected


def _filter_options(
    valuation_date: dt.date,
    *,
    security_type: str | None,
    issuer: str | None,
) -> dict[str, Any]:
    now = time.monotonic()
    cache_key = (valuation_date, security_type, issuer)
    with _CACHE_LOCK:
        cached = _FILTER_OPTION_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return dict(cached[1])
    options = valmer_api.valmer_data_client().bond_filters(
        valuation_date=valuation_date,
        security_type=security_type,
        issuer=issuer,
    )
    with _CACHE_LOCK:
        _FILTER_OPTION_CACHE[cache_key] = (now + FILTER_CACHE_SECONDS, dict(options))
        expired = [key for key, (expiry, _) in _FILTER_OPTION_CACHE.items() if expiry <= now]
        for key in expired:
            _FILTER_OPTION_CACHE.pop(key, None)
    return dict(options)


def _total_rows(frame: dict[str, Any], rows: list[dict[str, Any]]) -> int:
    """Total matching rows: the frame's ``meta.total_rows``, else a ``total_rows`` row column."""

    row_totals = [row.pop("total_rows", None) for row in rows]
    total = valmer_api.frame_meta(frame).get("total_rows")
    if total is None and row_totals:
        total = row_totals[0]
    return int(total or 0)


def _normalized(value: str | None) -> str | None:
    normalized = value.strip() if value else None
    return normalized or None


def _history_start(
    selected_time: dt.datetime,
    period: str,
) -> dt.datetime | None:
    months = {"1m": 1, "3m": 3, "6m": 6, "1y": 12}
    if period == "all":
        return None
    return (pd.Timestamp(selected_time) - pd.DateOffset(months=months[period])).to_pydatetime()


def valuation_times() -> list[dt.datetime]:
    """Expose the cached Valmer valuation calendar to sibling Debt services."""

    return _valuation_times()


def resolve_valuation_time(value: dt.date | None) -> dt.datetime:
    """Resolve an exact available Valmer snapshot."""

    return _resolve_valuation_time(value)


def total_rows(frame: dict[str, Any], rows: list[dict[str, Any]]) -> int:
    """Total rows a paged Valmer data API frame matched; drops ``total_rows`` row columns."""

    return _total_rows(frame, rows)


def normalized_filter(value: str | None) -> str | None:
    """Strip a filter value; blank means no filter."""

    return _normalized(value)


__all__ = [
    "ValmerSnapshotNotFound",
    "bond_filters",
    "bond_history",
    "bond_search",
    "normalized_filter",
    "resolve_valuation_time",
    "total_rows",
    "valuation_times",
]
