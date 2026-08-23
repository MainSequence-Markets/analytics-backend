"""Governed Valmer composition for the M-Bond Curve Spreads shell."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence

import pandas as pd
from sqlalchemy import asc, select
from valmer_connectors.data_nodes.valmer_vector_storage import ValmerVectorPricesStorage
from valmer_connectors.meta_tables.valmer_asset_details import (
    ValmerAssetDetailsTable,
    ensure_valmer_asset_detail_runtime,
)

from api.app.contracts.fixed_income_analytics.m_bond_spreads import (
    MBondSpreadsRequest,
    MBondSpreadsResponse,
)
from api.app.services.fixed_income_analytics import bonds
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
    datetime_visual,
    field,
    number,
)
from src.marketsanalytics.fixed_income.m_bond_spreads import (
    MBondSpreadAnalysis,
    build_m_bond_spreads,
)

WINDOW_YEARS = {"1y": 1, "3y": 3, "5y": 5}


def m_bond_spreads(request: MBondSpreadsRequest) -> MBondSpreadsResponse:
    """Read one bounded type-M history and derive its effective benchmark snapshot."""

    context = ensure_valmer_asset_detail_runtime()
    requested_end = _requested_end(request.valuation_date)
    query_start = (
        pd.Timestamp(requested_end)
        - pd.DateOffset(years=WINDOW_YEARS[request.window])
        - pd.Timedelta(days=31)
    ).to_pydatetime()
    universe_history = pd.DataFrame(
        m_bond_universe_history(
            context,
            start_time=query_start,
            end_time=requested_end,
        )
    )
    if universe_history.empty:
        raise ValueError("No quoted type-M Valmer history is available for this window.")
    universe_history["time_index"] = pd.to_datetime(
        universe_history["time_index"], utc=True, errors="coerce"
    )
    universe_history = universe_history.dropna(subset=["time_index"])
    selected_time = universe_history["time_index"].max().to_pydatetime()
    requested_start = (
        pd.Timestamp(selected_time) - pd.DateOffset(years=WINDOW_YEARS[request.window])
    ).to_pydatetime()
    candidates = universe_history.loc[
        universe_history["time_index"] == pd.Timestamp(selected_time)
    ].copy()
    preliminary = build_m_bond_spreads(
        candidates,
        pd.DataFrame(),
        valuation_date=selected_time.date(),
        benchmark_overrides=request.benchmark_overrides,
    )
    identifiers = preliminary.benchmarks["asset_identifier"].tolist()
    history = universe_history.loc[
        universe_history["asset_identifier"].isin(identifiers)
        & universe_history["time_index"].between(requested_start, selected_time),
        ["time_index", "asset_identifier", "yield_rate"],
    ].copy()
    analysis = build_m_bond_spreads(
        candidates,
        history,
        valuation_date=selected_time.date(),
        benchmark_overrides=request.benchmark_overrides,
    )
    source_context = {
        "provider": "Valmer",
        "valuation_date": selected_time.date().isoformat(),
        "window": request.window,
        "requested_start": pd.Timestamp(requested_start).date().isoformat(),
        "selected_identifiers": identifiers,
        "alignment": "pairwise_inner_join",
        "forward_fill": False,
        "statistics_ddof": 0,
        "minimum_signal_observations": 30,
    }

    benchmarks = dataframe_to_tabular_frame(
        analysis.benchmarks,
        frame_id="fixed_income_analytics.m_bond_spreads.benchmarks",
        operation_id="debtAnalysisMBondSpreadsBenchmarks",
        source_context=source_context,
        field_specs=[
            field("target_tenor", "string", label="Target Tenor", nullable=False),
            field("target_years", "number", label="Target Years", nullable=False),
            field("asset_identifier", "string", label="Instrument", nullable=False),
            field("series", "string", label="Series"),
            field("name", "string", label="Name"),
            field("maturity_date", "date", label="Maturity", nullable=False),
            field("remaining_days", "integer", label="Remaining Days", nullable=False),
            field("remaining_years", "number", label="Actual Term (Y)", nullable=False),
            field("tenor_distance_days", "number", label="Target Distance (Days)", nullable=False),
            field("yield_rate", "number", label="Current Yield (%)", nullable=False),
            field("liquidity", "number", label="Liquidity"),
            field("valuation_date", "date", label="Valuation Date", nullable=False),
            field("selection_method", "string", label="Selection Method", nullable=False),
        ],
        visual_specs={
            "target_years": number(1),
            "remaining_years": number(3),
            "tenor_distance_days": number(0),
            "yield_rate": number(4),
            "liquidity": number(4),
        },
    )
    yield_history_frame = dataframe_to_tabular_frame(
        analysis.yield_history,
        frame_id="fixed_income_analytics.m_bond_spreads.yield_history",
        operation_id="debtAnalysisMBondSpreadsYieldHistory",
        source_context=source_context,
        field_specs=[
            field("time_index", "datetime", label="Date", nullable=False),
            field("target_tenor", "string", label="Benchmark Tenor", nullable=False),
            field("asset_identifier", "string", label="Instrument", nullable=False),
            field("yield_rate", "number", label="Yield (%)", nullable=False),
        ],
        visual_specs={"time_index": datetime_visual(), "yield_rate": number(4)},
    )
    spread_history_frame = dataframe_to_tabular_frame(
        analysis.spread_history,
        frame_id="fixed_income_analytics.m_bond_spreads.spread_history",
        operation_id="debtAnalysisMBondSpreadsSpreadHistory",
        source_context=source_context,
        field_specs=[
            field("time_index", "datetime", label="Date", nullable=False),
            field("spread", "string", label="Spread", nullable=False),
            field("short_tenor", "string", label="Short Tenor", nullable=False),
            field("long_tenor", "string", label="Long Tenor", nullable=False),
            field("short_yield", "number", label="Short Yield (%)", nullable=False),
            field("long_yield", "number", label="Long Yield (%)", nullable=False),
            field("spread_bp", "number", label="Spread (bp)", nullable=False),
        ],
        visual_specs={
            "time_index": datetime_visual(),
            "short_yield": number(4),
            "long_yield": number(4),
            "spread_bp": number(2),
        },
    )
    statistics = dataframe_to_tabular_frame(
        analysis.statistics,
        frame_id="fixed_income_analytics.m_bond_spreads.statistics",
        operation_id="debtAnalysisMBondSpreadsStatistics",
        source_context=source_context,
        field_specs=_statistics_fields(),
        visual_specs=_statistics_visuals(),
    )
    source_status = dataframe_to_tabular_frame(
        _source_status(
            analysis,
            requested_start=requested_start,
            valuation_date=selected_time,
        ),
        frame_id="fixed_income_analytics.m_bond_spreads.source_status",
        operation_id="debtAnalysisMBondSpreadsSourceStatus",
        source_context=source_context,
        field_specs=[
            field("capability", "string", label="Capability", nullable=False),
            field("status", "string", label="Status", nullable=False),
            field("source", "string", label="Source", nullable=False),
            field("detail", "string", label="Detail", nullable=False),
        ],
    )
    return MBondSpreadsResponse(
        valuation_date=selected_time.date(),
        window=request.window,
        benchmarks=benchmarks,
        yield_history=yield_history_frame,
        spread_history=spread_history_frame,
        statistics=statistics,
        source_status=source_status,
    )


def m_bond_universe_history(
    context: object,
    *,
    start_time: dt.datetime,
    end_time: dt.datetime,
    asset_identifiers: Sequence[str] | None = None,
) -> list[dict[str, object]]:
    details = ValmerAssetDetailsTable.__table__
    vector = ValmerVectorPricesStorage.__table__
    filters = [
        details.c.security_type == "M",
        vector.c.time_index >= start_time,
        vector.c.time_index <= end_time,
        vector.c.yield_rate.is_not(None),
    ]
    if asset_identifiers:
        filters.append(
            details.c.valmer_unique_identifier.in_(
                [identifier for identifier in asset_identifiers if identifier]
            )
        )
    statement = (
        select(
            details.c.asset_uid.label("asset_uid"),
            details.c.valmer_unique_identifier.label("asset_identifier"),
            details.c.series.label("series"),
            details.c.full_name.label("name"),
            details.c.maturity_date.label("maturity_date"),
            vector.c.yield_rate.label("yield_rate"),
            vector.c.liquidity.label("liquidity"),
            vector.c.time_index.label("time_index"),
        )
        .select_from(
            details.join(
                vector,
                details.c.valmer_unique_identifier == vector.c.asset_identifier,
            )
        )
        .where(*filters)
        .order_by(asc(vector.c.time_index), asc(details.c.valmer_unique_identifier))
    )
    return bonds.execute_rows(
        context,
        statement,
        models=[ValmerVectorPricesStorage, ValmerAssetDetailsTable],
    )


def _requested_end(value: dt.date | None) -> dt.datetime:
    if value is None:
        return dt.datetime.now(dt.UTC)
    return dt.datetime.combine(value, dt.time.max, tzinfo=dt.UTC)


def _source_status(
    analysis: MBondSpreadAnalysis,
    *,
    requested_start: dt.datetime,
    valuation_date: dt.datetime,
) -> pd.DataFrame:
    yield_history = analysis.yield_history
    statistics = analysis.statistics
    actual_start = yield_history["time_index"].min() if not yield_history.empty else None
    actual_end = yield_history["time_index"].max() if not yield_history.empty else None
    ready_signals = int((statistics["status"] == "ready").sum())
    return pd.DataFrame(
        [
            {
                "capability": "M-Bond benchmark selection",
                "status": "ready",
                "source": "ValmerAssetDetailsTable + current Valmer vector",
                "detail": "Selected distinct quoted type-M bonds nearest 2Y, 5Y, 10Y, and 30Y.",
            },
            {
                "capability": "Observed yield history",
                "status": "ready" if actual_start is not None else "unavailable",
                "source": "ValmerVectorPricesStorage",
                "detail": (
                    f"Requested {pd.Timestamp(requested_start).date().isoformat()} through "
                    f"{valuation_date.date().isoformat()}; available "
                    f"{pd.Timestamp(actual_start).date().isoformat() if actual_start is not None else 'none'} "
                    f"through {pd.Timestamp(actual_end).date().isoformat() if actual_end is not None else 'none'}. "
                    "No dates were padded or forward-filled."
                ),
            },
            {
                "capability": "Mean-reversion signals",
                "status": "ready" if ready_signals == 4 else "partial",
                "source": "Pairwise aligned Valmer yields",
                "detail": (
                    f"{ready_signals} of 4 spreads have at least 30 aligned observations; "
                    "population standard deviation (ddof=0), +/-1.5 z-score entry threshold."
                ),
            },
        ]
    )


def _statistics_fields() -> list[object]:
    return [
        field("spread", "string", label="Spread", nullable=False),
        field("formula", "string", label="Formula", nullable=False),
        field("short_tenor", "string", label="Short Tenor", nullable=False),
        field("long_tenor", "string", label="Long Tenor", nullable=False),
        field("status", "string", label="Status", nullable=False),
        field("observation_count", "integer", label="Observations", nullable=False),
        field("available_start", "datetime", label="Available Start"),
        field("available_end", "datetime", label="Available End"),
        field("current_date", "datetime", label="Current Date"),
        field("current_bp", "number", label="Current (bp)"),
        field("mean_bp", "number", label="Mean (bp)"),
        field("std_bp", "number", label="Sigma (bp)"),
        field("z_score", "number", label="Z Score"),
        field("lower_entry_bp", "number", label="Lower Entry (bp)"),
        field("upper_entry_bp", "number", label="Upper Entry (bp)"),
        field("target_bp", "number", label="Target (bp)"),
        field("stop_bp", "number", label="Stop (bp)"),
        field("minimum_bp", "number", label="Minimum (bp)"),
        field("minimum_date", "datetime", label="Minimum Date"),
        field("maximum_bp", "number", label="Maximum (bp)"),
        field("maximum_date", "datetime", label="Maximum Date"),
        field("state", "string", label="State", nullable=False),
        field("action", "string", label="Action", nullable=False),
        field("conviction", "integer", label="Conviction", nullable=False),
    ]


def _statistics_visuals() -> dict[str, object]:
    visuals: dict[str, object] = {
        key: number(2)
        for key in (
            "current_bp",
            "mean_bp",
            "std_bp",
            "lower_entry_bp",
            "upper_entry_bp",
            "target_bp",
            "stop_bp",
            "minimum_bp",
            "maximum_bp",
        )
    }
    visuals["z_score"] = number(3)
    for key in (
        "available_start",
        "available_end",
        "current_date",
        "minimum_date",
        "maximum_date",
    ):
        visuals[key] = datetime_visual()
    return visuals


__all__ = ["m_bond_spreads", "m_bond_universe_history"]
