"""Governed Valmer and reference-rate composition for Mexico-US Spread."""

from __future__ import annotations

import datetime as dt

import pandas as pd
from valmer_connectors.data_nodes.canonical_index_values import (
    DailyIndexValuesStorage,
)
from valmer_connectors.meta_tables.valmer_asset_details import (
    ensure_valmer_asset_detail_runtime,
)

from api.app.contracts.fixed_income_analytics.mexico_us_spread import (
    MexicoUSSpreadRequest,
    MexicoUSSpreadResponse,
)
from api.app.services.fixed_income_analytics.m_bond_spreads import (
    m_bond_universe_history,
)
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
    datetime_visual,
    field,
    number,
)
from mainsequence.meta_tables import APIDataNode
from src.marketsanalytics.fixed_income.m_bond_spreads import select_m_bond_benchmarks
from src.marketsanalytics.fixed_income.mexico_us_spread import (
    BANXICO_POLICY_IDENTIFIER,
    FED_POLICY_IDENTIFIER,
    TREASURY_IDENTIFIERS,
    MexicoUSSpreadAnalysis,
    build_mexico_us_spread,
)

WINDOW_YEARS = {"1y": 1, "3y": 3, "5y": 5}
REFERENCE_RATE_IDENTIFIERS = (
    *TREASURY_IDENTIFIERS.values(),
    BANXICO_POLICY_IDENTIFIER,
    FED_POLICY_IDENTIFIER,
)


def mexico_us_spread(request: MexicoUSSpreadRequest) -> MexicoUSSpreadResponse:
    """Read bounded source histories and calculate Mexico-minus-U.S. spreads."""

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
    selected = select_m_bond_benchmarks(
        candidates,
        valuation_date=selected_time.date(),
        benchmark_overrides=request.benchmark_overrides,
    )
    identifiers = selected["asset_identifier"].tolist()
    m_bond_history = universe_history.loc[
        universe_history["asset_identifier"].isin(identifiers)
        & universe_history["time_index"].between(requested_start, selected_time),
        ["time_index", "asset_identifier", "yield_rate"],
    ].copy()
    reference_rates = _reference_rate_history(
        start_time=requested_start,
        end_time=requested_end,
    )
    analysis = build_mexico_us_spread(
        candidates,
        m_bond_history,
        reference_rates,
        valuation_date=selected_time.date(),
        benchmark_overrides=request.benchmark_overrides,
    )
    source_context = {
        "provider": "Valmer + FRED + Banco de Mexico",
        "valuation_date": selected_time.date().isoformat(),
        "window": request.window,
        "requested_start": pd.Timestamp(requested_start).date().isoformat(),
        "selected_m_bonds": identifiers,
        "treasury_identifiers": list(TREASURY_IDENTIFIERS.values()),
        "policy_identifiers": [BANXICO_POLICY_IDENTIFIER, FED_POLICY_IDENTIFIER],
        "formula": "(m_bond_yield_decimal - treasury_yield_decimal) * 10000",
        "policy_formula": "(banxico_rate_decimal - fed_rate_decimal) * 10000",
        "alignment": "calendar_date_inner_join",
        "forward_fill": False,
        "statistics_ddof": 0,
        "minimum_signal_observations": 30,
    }
    return MexicoUSSpreadResponse(
        valuation_date=selected_time.date(),
        window=request.window,
        benchmarks=_benchmarks_frame(analysis, source_context=source_context),
        yield_history=_yield_history_frame(analysis, source_context=source_context),
        spread_history=_spread_history_frame(analysis, source_context=source_context),
        policy_history=_policy_history_frame(analysis, source_context=source_context),
        statistics=_statistics_frame(analysis, source_context=source_context),
        source_status=_source_status_frame(
            analysis,
            reference_rates=reference_rates,
            requested_start=requested_start,
            selected_time=selected_time,
            source_context=source_context,
        ),
    )


def _reference_rate_history(
    *,
    start_time: dt.datetime,
    end_time: dt.datetime,
) -> pd.DataFrame:
    meta_table = DailyIndexValuesStorage.get_meta_table()
    if meta_table is None:
        raise RuntimeError(
            "Reference-rate storage is not bound; attach the core markets runtime first."
        )
    frame = APIDataNode.build_from_meta_table(meta_table).get_df_between_dates(
        start_date=start_time,
        end_date=end_time,
        dimension_filters={"index_identifier": list(REFERENCE_RATE_IDENTIFIERS)},
        columns=["time_index", "index_identifier", "value", "unit"],
    )
    if frame.empty:
        return pd.DataFrame(columns=["time_index", "index_identifier", "rate"])
    index_columns = [
        name for name in frame.index.names if name is not None and name not in frame.columns
    ]
    if index_columns:
        frame = frame.reset_index(level=index_columns)
    normalized = frame.loc[:, ["time_index", "index_identifier", "value", "unit"]].copy()
    normalized["rate"] = normalized.apply(
        lambda row: _canonical_rate_decimal(row["value"], unit=row["unit"]),
        axis=1,
    )
    return normalized.loc[:, ["time_index", "index_identifier", "rate"]].reset_index(drop=True)


def _canonical_rate_decimal(value: object, *, unit: object) -> float:
    numeric = float(value)
    normalized_unit = str(unit).strip().lower()
    factors = {"decimal": 1.0, "percent": 0.01, "basis_points": 0.0001}
    try:
        return numeric * factors[normalized_unit]
    except KeyError as exc:
        raise ValueError(
            f"Reference-rate Index value has unsupported rate unit {normalized_unit!r}."
        ) from exc


def _requested_end(value: dt.date | None) -> dt.datetime:
    if value is None:
        return dt.datetime.now(dt.UTC)
    return dt.datetime.combine(value, dt.time.max, tzinfo=dt.UTC)


def _benchmarks_frame(
    analysis: MexicoUSSpreadAnalysis,
    *,
    source_context: dict[str, object],
):
    return dataframe_to_tabular_frame(
        analysis.benchmarks,
        frame_id="fixed_income_analytics.mexico_us_spread.benchmarks",
        operation_id="debtAnalysisMexicoUSSpreadBenchmarks",
        source_context=source_context,
        field_specs=[
            field("target_tenor", "string", label="Tenor", nullable=False),
            field("target_years", "number", label="Target Years", nullable=False),
            field("m_bond_identifier", "string", label="M-Bond", nullable=False),
            field("m_bond_series", "string", label="M-Bond Series"),
            field("m_bond_name", "string", label="M-Bond Name"),
            field("m_bond_maturity_date", "date", label="M-Bond Maturity", nullable=False),
            field("m_bond_remaining_years", "number", label="Actual Term (Y)", nullable=False),
            field(
                "m_bond_tenor_distance_days",
                "number",
                label="Target Distance (Days)",
                nullable=False,
            ),
            field("m_bond_selection_method", "string", label="Selection Method", nullable=False),
            field("m_bond_source_date", "datetime", label="Latest M-Bond Date"),
            field("m_bond_source_yield_percent", "number", label="Latest M-Bond Yield (%)"),
            field("treasury_identifier", "string", label="U.S. Treasury", nullable=False),
            field("treasury_source_date", "datetime", label="Latest Treasury Date"),
            field("treasury_source_yield_percent", "number", label="Latest Treasury Yield (%)"),
            field("common_date", "datetime", label="Spread Date"),
            field("m_bond_yield_percent", "number", label="M-Bond Yield (%)"),
            field("treasury_yield_percent", "number", label="Treasury Yield (%)"),
            field("spread_bp", "number", label="MX-US Spread (bp)"),
            field("status", "string", label="Status", nullable=False),
        ],
        visual_specs={
            "target_years": number(1),
            "m_bond_remaining_years": number(3),
            "m_bond_tenor_distance_days": number(0),
            "m_bond_source_yield_percent": number(4),
            "treasury_source_yield_percent": number(4),
            "m_bond_yield_percent": number(4),
            "treasury_yield_percent": number(4),
            "spread_bp": number(2),
            "m_bond_source_date": datetime_visual(),
            "treasury_source_date": datetime_visual(),
            "common_date": datetime_visual(),
        },
    )


def _yield_history_frame(
    analysis: MexicoUSSpreadAnalysis,
    *,
    source_context: dict[str, object],
):
    return dataframe_to_tabular_frame(
        analysis.yield_history,
        frame_id="fixed_income_analytics.mexico_us_spread.yield_history",
        operation_id="debtAnalysisMexicoUSSpreadYieldHistory",
        source_context=source_context,
        field_specs=[
            field("time_index", "datetime", label="Date", nullable=False),
            field("target_tenor", "string", label="Tenor", nullable=False),
            field("m_bond_identifier", "string", label="M-Bond", nullable=False),
            field("treasury_identifier", "string", label="U.S. Treasury", nullable=False),
            field("m_bond_yield_percent", "number", label="M-Bond Yield (%)", nullable=False),
            field("treasury_yield_percent", "number", label="Treasury Yield (%)", nullable=False),
        ],
        visual_specs={
            "time_index": datetime_visual(),
            "m_bond_yield_percent": number(4),
            "treasury_yield_percent": number(4),
        },
    )


def _spread_history_frame(
    analysis: MexicoUSSpreadAnalysis,
    *,
    source_context: dict[str, object],
):
    return dataframe_to_tabular_frame(
        analysis.spread_history,
        frame_id="fixed_income_analytics.mexico_us_spread.spread_history",
        operation_id="debtAnalysisMexicoUSSpreadHistory",
        source_context=source_context,
        field_specs=[
            field("time_index", "datetime", label="Date", nullable=False),
            field("target_tenor", "string", label="Tenor", nullable=False),
            field("m_bond_identifier", "string", label="M-Bond", nullable=False),
            field("treasury_identifier", "string", label="U.S. Treasury", nullable=False),
            field("spread_bp", "number", label="MX-US Spread (bp)", nullable=False),
        ],
        visual_specs={"time_index": datetime_visual(), "spread_bp": number(2)},
    )


def _policy_history_frame(
    analysis: MexicoUSSpreadAnalysis,
    *,
    source_context: dict[str, object],
):
    return dataframe_to_tabular_frame(
        analysis.policy_history,
        frame_id="fixed_income_analytics.mexico_us_spread.policy_history",
        operation_id="debtAnalysisMexicoUSSpreadPolicyHistory",
        source_context=source_context,
        field_specs=[
            field("time_index", "datetime", label="Date", nullable=False),
            field("banxico_identifier", "string", label="Banxico Series", nullable=False),
            field("fed_identifier", "string", label="Fed Series", nullable=False),
            field("banxico_rate_percent", "number", label="Banxico Target (%)", nullable=False),
            field("fed_rate_percent", "number", label="Fed Upper Bound (%)", nullable=False),
            field(
                "policy_differential_bp", "number", label="Policy Differential (bp)", nullable=False
            ),
        ],
        visual_specs={
            "time_index": datetime_visual(),
            "banxico_rate_percent": number(4),
            "fed_rate_percent": number(4),
            "policy_differential_bp": number(2),
        },
    )


def _statistics_frame(
    analysis: MexicoUSSpreadAnalysis,
    *,
    source_context: dict[str, object],
):
    return dataframe_to_tabular_frame(
        analysis.statistics,
        frame_id="fixed_income_analytics.mexico_us_spread.statistics",
        operation_id="debtAnalysisMexicoUSSpreadStatistics",
        source_context=source_context,
        field_specs=[
            field("target_tenor", "string", label="Tenor", nullable=False),
            field("formula", "string", label="Formula", nullable=False),
            field("m_bond_identifier", "string", label="M-Bond", nullable=False),
            field("treasury_identifier", "string", label="U.S. Treasury", nullable=False),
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
        ],
        visual_specs=_statistics_visuals(),
    )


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


def _source_status_frame(
    analysis: MexicoUSSpreadAnalysis,
    *,
    reference_rates: pd.DataFrame,
    requested_start: dt.datetime,
    selected_time: dt.datetime,
    source_context: dict[str, object],
):
    rows = _source_status(
        analysis,
        reference_rates=reference_rates,
        requested_start=requested_start,
        selected_time=selected_time,
    )
    return dataframe_to_tabular_frame(
        rows,
        frame_id="fixed_income_analytics.mexico_us_spread.source_status",
        operation_id="debtAnalysisMexicoUSSpreadSourceStatus",
        source_context=source_context,
        field_specs=[
            field("capability", "string", label="Capability", nullable=False),
            field("status", "string", label="Status", nullable=False),
            field("source", "string", label="Source", nullable=False),
            field("latest_observation", "datetime", label="Latest Observation"),
            field("detail", "string", label="Detail", nullable=False),
        ],
        visual_specs={"latest_observation": datetime_visual()},
    )


def _source_status(
    analysis: MexicoUSSpreadAnalysis,
    *,
    reference_rates: pd.DataFrame,
    requested_start: dt.datetime,
    selected_time: dt.datetime,
) -> pd.DataFrame:
    latest_by_identifier: dict[str, pd.Timestamp] = {}
    if not reference_rates.empty:
        normalized = reference_rates.copy()
        normalized["time_index"] = pd.to_datetime(
            normalized["time_index"], utc=True, errors="coerce"
        )
        latest_by_identifier = normalized.groupby("index_identifier")["time_index"].max().to_dict()
    treasury_available = sum(
        identifier in latest_by_identifier for identifier in TREASURY_IDENTIFIERS.values()
    )
    ready_statistics = int((analysis.statistics["status"] == "ready").sum())
    policy_ready = not analysis.policy_history.empty
    policy_latest = analysis.policy_history["time_index"].max() if policy_ready else None
    return pd.DataFrame(
        [
            {
                "capability": "M-Bond benchmarks",
                "status": "ready",
                "source": "ValmerAssetDetailsTable + ValmerVectorPricesStorage",
                "latest_observation": selected_time,
                "detail": "Selected distinct quoted type-M bonds nearest 2Y, 5Y, 10Y, and 30Y.",
            },
            {
                "capability": "U.S. Treasury rates",
                "status": "ready" if treasury_available == 4 else "partial",
                "source": "IndexValuesTS.1d / FRED",
                "latest_observation": max(
                    (
                        latest_by_identifier[identifier]
                        for identifier in TREASURY_IDENTIFIERS.values()
                        if identifier in latest_by_identifier
                    ),
                    default=None,
                ),
                "detail": f"{treasury_available} of 4 required constant-maturity series are available.",
            },
            {
                "capability": "Aligned spread history",
                "status": "ready" if not analysis.spread_history.empty else "unavailable",
                "source": "Valmer + FRED calendar-date inner join",
                "latest_observation": analysis.spread_history["time_index"].max()
                if not analysis.spread_history.empty
                else None,
                "detail": (
                    f"Requested {pd.Timestamp(requested_start).date().isoformat()} through "
                    f"{selected_time.date().isoformat()}; no dates were padded or forward-filled."
                ),
            },
            {
                "capability": "Cross-market signals",
                "status": "ready" if ready_statistics == 4 else "partial",
                "source": "msm_pricing.analytics.spreads",
                "latest_observation": analysis.spread_history["time_index"].max()
                if not analysis.spread_history.empty
                else None,
                "detail": f"{ready_statistics} of 4 tenors have at least 30 aligned observations.",
            },
            {
                "capability": "Policy differential",
                "status": "ready" if policy_ready else "partial",
                "source": "Banco de Mexico + FRED",
                "latest_observation": policy_latest,
                "detail": (
                    "Banxico target minus Fed target upper bound on common observation dates."
                    if policy_ready
                    else "Waiting for both BANXICO_POLICY_TARGET and FED_FUNDS_TARGET_UPPER observations."
                ),
            },
        ]
    )


__all__ = ["mexico_us_spread"]
