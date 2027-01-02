"""Portfolio Analytics table services."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any

import numpy as np
import pandas as pd

from api.app.contracts.tabular_frame import TabularFrameResponse
from api.app.services.portfolio_sources.markets_portfolios import (
    snapshot,
)
from api.app.services.valuation import analytics_tables
from api.app.transport.tabular import (
    dataframe_to_tabular_frame,
    datetime_visual,
    field,
    hidden,
    number,
    percent,
)


def quality_counts_table(
    selection: snapshot.SelectionSnapshot,
    *,
    pricing_error_count: int = 0,
    valuation_date: dt.datetime | dt.date | pd.Timestamp | None = None,
    include_maturity_metrics: bool = True,
) -> pd.DataFrame:
    """Return fixed-order quality metrics for a selection snapshot."""

    assets_with_weights = (
        int(selection.weights["asset_identifier"].dropna().nunique())
        if "asset_identifier" in selection.weights
        else 0
    )
    rows = [
        ("selected_groups", len(selection.groups)),
        ("selected_portfolios", len(selection.portfolios)),
        ("latest_weight_rows", len(selection.weights)),
        ("portfolio_value_rows", len(selection.values_long)),
        ("assets_with_weights", assets_with_weights),
    ]
    if include_maturity_metrics:
        maturity = analytics_tables.maturity_warning_summary(
            selection.weights,
            selection.maturity_quotes,
            valuation_date=valuation_date,
        )
        rows.extend(
            [
                ("rows_with_maturity", maturity.get("rows_with_maturity", 0)),
                ("rows_missing_maturity", maturity.get("rows_missing_maturity", 0)),
            ]
        )
    rows.append(("pricing_error_rows", pricing_error_count + len(selection.errors)))
    return pd.DataFrame([{"metric": key, "value": int(value)} for key, value in rows])


def quality_counts_frame(
    *,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str] | None = None,
    value_start: dt.datetime | dt.date | pd.Timestamp | None = None,
    value_end: dt.datetime | dt.date | pd.Timestamp | None = None,
    value_row_limit: int = 5000,
) -> TabularFrameResponse:
    selection = snapshot.build_selection_snapshot(
        group_uids=group_uids,
        portfolio_uids=portfolio_uids,
        value_start=value_start,
        value_end=value_end,
        value_row_limit=value_row_limit,
    )
    return quality_counts_dataframe_frame(quality_counts_table(selection))


def quality_counts_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str = "qualityCountsFrame",
) -> TabularFrameResponse:
    columns = ["metric", "value"]
    frame = _with_columns(frame, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.quality_counts",
        operation_id=operation_id,
        field_specs=[
            field("metric", "string", label="Metric"),
            field("value", "integer", label="Value"),
        ],
        visual_specs={"value": number(0)},
    )


def weights_by_token_frame(
    *,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str] | None = None,
    tokens: Sequence[str],
    match_mode: str = "contains",
    case_insensitive: bool = True,
    include_others: bool = True,
) -> TabularFrameResponse:
    # Tokens match asset identifiers, so neither asset names nor portfolio values are read.
    selection = snapshot.build_selection_snapshot(
        group_uids=group_uids,
        portfolio_uids=portfolio_uids,
        include_asset_detail=False,
        include_portfolio_values=False,
        include_maturity_quotes=False,
    )
    frame = analytics_tables.weights_by_token(
        selection.weights,
        tokens,
        match_mode=match_mode,
        case_insensitive=case_insensitive,
        include_others=include_others,
    )
    return weights_by_token_dataframe_frame(frame)


def weights_by_token_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str = "weightsByTokenFrame",
) -> TabularFrameResponse:
    columns = [
        "portfolio_identifier",
        "portfolio_name",
        "token",
        "weight",
        "asset_count",
        "portfolio_count",
    ]
    frame = _with_columns(frame, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.weights_by_token",
        operation_id=operation_id,
        field_specs=[
            field("portfolio_identifier", "string", label="Portfolio Identifier"),
            field("portfolio_name", "string", label="Portfolio"),
            field("token", "string", label="Token"),
            field("weight", "number", label="Weight"),
            field("asset_count", "integer", label="Assets"),
            field("portfolio_count", "integer", label="Portfolios"),
        ],
        visual_specs={
            "weight": percent(),
            "asset_count": number(0),
            "portfolio_count": number(0),
        },
    )


def maturity_buckets_frame(
    *,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str] | None = None,
    value_end: dt.datetime | dt.date | pd.Timestamp | None = None,
    bucket_days: Sequence[int] = (365, 730, 1825, 3650, 7300),
    valuation_date: dt.datetime | dt.date | pd.Timestamp | None = None,
) -> TabularFrameResponse:
    selection = snapshot.build_selection_snapshot(
        group_uids=group_uids,
        portfolio_uids=portfolio_uids,
        value_end=value_end,
    )
    frame = analytics_tables.maturity_bucket_table(
        selection.weights,
        selection.maturity_quotes,
        bucket_days=bucket_days,
        valuation_date=valuation_date,
    )
    return maturity_buckets_dataframe_frame(frame)


def maturity_buckets_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str = "maturityBucketsFrame",
) -> TabularFrameResponse:
    columns = [
        "portfolio_identifier",
        "portfolio_name",
        "bucket",
        "weight",
        "asset_count",
        "portfolio_count",
    ]
    frame = _with_columns(frame, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.maturity_buckets",
        operation_id=operation_id,
        field_specs=[
            field("portfolio_identifier", "string", label="Portfolio Identifier"),
            field("portfolio_name", "string", label="Portfolio"),
            field("bucket", "string", label="Bucket"),
            field("weight", "number", label="Weight"),
            field("asset_count", "integer", label="Assets"),
            field("portfolio_count", "integer", label="Portfolios"),
        ],
        visual_specs={
            "weight": percent(),
            "asset_count": number(0),
            "portfolio_count": number(0),
        },
    )


def missing_maturity_rows_frame(
    *,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str] | None = None,
    value_end: dt.datetime | dt.date | pd.Timestamp | None = None,
    valuation_date: dt.datetime | dt.date | pd.Timestamp | None = None,
) -> TabularFrameResponse:
    selection = snapshot.build_selection_snapshot(
        group_uids=group_uids,
        portfolio_uids=portfolio_uids,
        value_end=value_end,
    )
    frame = analytics_tables.missing_maturity_rows(
        selection.weights,
        selection.maturity_quotes,
        valuation_date=valuation_date,
    )
    return missing_maturity_rows_dataframe_frame(frame)


def missing_maturity_rows_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str = "missingMaturityRowsFrame",
) -> TabularFrameResponse:
    columns = [
        "portfolio_name",
        "asset_identifier",
        "asset_uid",
        "asset_name",
        "asset_ticker",
        "weight",
        "pricing_details_status",
        "pricing_details_error",
        "valmer_unique_identifier",
        "valmer_maturity_date",
        "maturity_missing_reason",
    ]
    frame = _with_columns(frame, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.missing_maturity_rows",
        operation_id=operation_id,
        field_specs=[
            field("portfolio_name", "string", label="Portfolio"),
            field("asset_identifier", "string", label="Asset Identifier"),
            field("asset_uid", "string", label="Asset UID"),
            field("asset_name", "string", label="Asset Name"),
            field("asset_ticker", "string", label="Asset Ticker"),
            field("weight", "number", label="Weight"),
            field("pricing_details_status", "string", label="Pricing Details"),
            field("pricing_details_error", "string", label="Pricing Error"),
            field("valmer_unique_identifier", "string", label="Valmer Identifier"),
            field("valmer_maturity_date", "date", label="Valmer Maturity"),
            field("maturity_missing_reason", "string", label="Missing Reason"),
        ],
        visual_specs={"asset_uid": hidden(), "weight": percent()},
    )


def rolling_leaders_frame(
    *,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str] | None = None,
    value_start: dt.datetime | dt.date | pd.Timestamp | None = None,
    value_end: dt.datetime | dt.date | pd.Timestamp | None = None,
    value_row_limit: int = 5000,
    windows: Sequence[int] = (21, 63, 126),
    top_n: int = 3,
) -> TabularFrameResponse:
    selection = snapshot.build_selection_snapshot(
        group_uids=group_uids,
        portfolio_uids=portfolio_uids,
        value_start=value_start,
        value_end=value_end,
        value_row_limit=value_row_limit,
        include_portfolio_weights=False,
        include_maturity_quotes=False,
    )
    frame = analytics_tables.rolling_leaders(
        selection.values_wide,
        windows=windows,
        top_n=top_n,
    )
    return rolling_leaders_dataframe_frame(frame)


def rolling_leaders_dataframe_frame(
    frame: pd.DataFrame,
    *,
    operation_id: str = "rollingLeadersFrame",
) -> TabularFrameResponse:
    columns = ["window", "portfolio_name", "trailing_return"]
    frame = _with_columns(frame, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.rolling_leaders",
        operation_id=operation_id,
        field_specs=[
            field("window", "integer", label="Window"),
            field("portfolio_name", "string", label="Portfolio"),
            field("trailing_return", "number", label="Trailing Return"),
        ],
        visual_specs={"trailing_return": percent()},
    )


def correlation_frame(
    *,
    group_uids: Sequence[str],
    portfolio_uids: Sequence[str] | None = None,
    value_start: dt.datetime | dt.date | pd.Timestamp | None = None,
    value_end: dt.datetime | dt.date | pd.Timestamp | None = None,
    value_row_limit: int = 5000,
    mode: str = "returns",
    min_periods: int = 20,
    shape: str = "long",
) -> TabularFrameResponse:
    selection = snapshot.build_selection_snapshot(
        group_uids=group_uids,
        portfolio_uids=portfolio_uids,
        value_start=value_start,
        value_end=value_end,
        value_row_limit=value_row_limit,
        include_portfolio_weights=False,
        include_maturity_quotes=False,
    )
    frame = correlation_table(
        selection.values_wide,
        mode=mode,
        min_periods=min_periods,
        shape=shape,
    )
    return correlation_dataframe_frame(frame, shape=shape)


def correlation_table(
    values_wide: pd.DataFrame,
    *,
    mode: str = "returns",
    min_periods: int = 20,
    shape: str = "long",
) -> pd.DataFrame:
    """Return correlation output in long shape by default."""

    if values_wide.empty:
        return pd.DataFrame(
            columns=[
                "source_portfolio",
                "target_portfolio",
                "correlation",
                "mode",
                "min_periods",
            ]
        )
    corr = compute_correlation(values_wide, mode=mode, min_periods=int(min_periods))
    if shape == "matrix":
        return corr.reset_index(names="source_portfolio")
    rows: list[dict[str, Any]] = []
    for source_portfolio, values in corr.iterrows():
        for target_portfolio, value in values.items():
            rows.append(
                {
                    "source_portfolio": str(source_portfolio),
                    "target_portfolio": str(target_portfolio),
                    "correlation": None if pd.isna(value) else float(value),
                    "mode": mode,
                    "min_periods": int(min_periods),
                }
            )
    return pd.DataFrame(rows)


def compute_correlation(
    data: pd.DataFrame,
    mode: str = "returns",
    min_periods: int = 20,
) -> pd.DataFrame:
    """Asset correlation matrix for portfolio value series."""

    if mode == "corr":
        cols = data.columns
        corr = data.copy().loc[cols, cols]
    else:
        frame = data.copy()
        if not isinstance(frame.index, pd.DatetimeIndex):
            frame.index = pd.to_datetime(frame.index, utc=True, errors="coerce")
        if frame.index.tz is not None:
            frame.index = frame.index.tz_convert("UTC").tz_localize(None)
        frame = frame.sort_index().replace([np.inf, -np.inf], np.nan)
        if mode == "prices":
            frame = np.log(frame).diff()
        corr = frame.corr(min_periods=min_periods)
        values = corr.to_numpy(copy=True)
        np.fill_diagonal(values, 1.0)
        corr = pd.DataFrame(values, index=corr.index, columns=corr.columns)
    return corr.dropna(how="all", axis=0).dropna(how="all", axis=1)


def correlation_dataframe_frame(
    frame: pd.DataFrame,
    *,
    shape: str,
    operation_id: str = "correlationFrame",
) -> TabularFrameResponse:
    if shape == "matrix":
        return dataframe_to_tabular_frame(
            frame,
            frame_id="portfolio_analytics.correlation",
            operation_id=operation_id,
            visual_specs={"source_portfolio": hidden()},
        )
    columns = [
        "source_portfolio",
        "target_portfolio",
        "correlation",
        "mode",
        "min_periods",
    ]
    frame = _with_columns(frame, columns)
    return dataframe_to_tabular_frame(
        frame[columns],
        frame_id="portfolio_analytics.correlation",
        operation_id=operation_id,
        field_specs=[
            field("source_portfolio", "string", label="Source Portfolio"),
            field("target_portfolio", "string", label="Target Portfolio"),
            field("correlation", "number", label="Correlation"),
            field("mode", "string", label="Mode"),
            field("min_periods", "integer", label="Min Periods"),
        ],
        visual_specs={"correlation": number(4)},
    )


def snapshot_frames(
    selection: snapshot.SelectionSnapshot,
    *,
    sections: Sequence[str] | None = None,
    tokens: Sequence[str] = (),
    match_mode: str = "contains",
    case_insensitive: bool = True,
    include_others: bool = True,
    bucket_days: Sequence[int] = (365, 730, 1825, 3650, 7300),
    valuation_date: dt.datetime | dt.date | pd.Timestamp | None = None,
    windows: Sequence[int] = (21, 63, 126),
    top_n: int = 3,
    correlation_mode: str = "prices",
    correlation_min_periods: int = 20,
    correlation_shape: str = "long",
) -> dict[str, TabularFrameResponse]:
    """Build only the requested reusable frames, or the legacy complete payload."""

    requested = set(sections or _SNAPSHOT_SECTIONS)
    frames: dict[str, TabularFrameResponse] = {
        "selected_groups": dataframe_to_tabular_frame(
            selection.groups,
            frame_id="portfolio_analytics.selected_groups",
            operation_id="selectedGroupsFrame",
            visual_specs={"group_uid": hidden()},
        ),
        "selected_portfolios": dataframe_to_tabular_frame(
            selection.portfolios,
            frame_id="portfolio_analytics.selected_portfolios",
            operation_id="selectedPortfoliosFrame",
            visual_specs={"portfolio_uid": hidden(), "group_uid": hidden()},
        ),
    }
    if "diagnostics" in requested:
        frames["quality_counts"] = quality_counts_dataframe_frame(
            quality_counts_table(
                selection,
                valuation_date=valuation_date,
                include_maturity_metrics=bool(
                    requested & {"exposures", "maturity_exposures", "diagnostics"}
                ),
            )
        )
    if requested & {"holdings", "exposures"}:
        frames["latest_weights"] = snapshot.latest_weights_dataframe_frame(
            selection.weights,
            selected_portfolio_count=len(selection.portfolios),
        )
    if requested & {"performance", "relative"}:
        frames["portfolio_values"] = snapshot.portfolio_values_dataframe_frame(
            selection.values_long,
            selected_portfolio_count=len(selection.portfolios),
        )
    if requested & {"exposures", "token_exposures"}:
        token_table = analytics_tables.weights_by_token(
            selection.weights,
            tokens,
            match_mode=match_mode,
            case_insensitive=case_insensitive,
            include_others=include_others,
        )
        frames["weights_by_token"] = weights_by_token_dataframe_frame(token_table)
    if requested & {"exposures", "maturity_exposures"}:
        frames["instrument_yields"] = instrument_yields_dataframe_frame(
            selection.weights,
            selection.maturity_quotes,
        )
        maturity_table = analytics_tables.maturity_bucket_table(
            selection.weights,
            selection.maturity_quotes,
            bucket_days=bucket_days,
            valuation_date=valuation_date,
        )
        missing_maturity = analytics_tables.missing_maturity_rows(
            selection.weights,
            selection.maturity_quotes,
            valuation_date=valuation_date,
        )
        frames["maturity_buckets"] = maturity_buckets_dataframe_frame(maturity_table)
        frames["missing_maturity_rows"] = missing_maturity_rows_dataframe_frame(missing_maturity)
    if "relative" in requested:
        leaders = analytics_tables.rolling_leaders(
            selection.values_wide,
            windows=windows,
            top_n=top_n,
        )
        correlation = correlation_table(
            selection.values_wide,
            mode=correlation_mode,
            min_periods=correlation_min_periods,
            shape=correlation_shape,
        )
        frames["rolling_leaders"] = rolling_leaders_dataframe_frame(leaders)
        frames["correlation"] = correlation_dataframe_frame(correlation, shape=correlation_shape)
    if "diagnostics" in requested or selection.errors:
        frames["snapshot_errors"] = snapshot.errors_frame(selection.errors)
    return frames


def instrument_yields_dataframe_frame(
    weights: pd.DataFrame,
    maturity_quotes: pd.DataFrame,
) -> TabularFrameResponse:
    """Return one canonical latest-yield row for every selected asset."""

    if weights is None or weights.empty or "asset_identifier" not in weights.columns:
        assets = pd.DataFrame(columns=["asset_identifier"])
    else:
        assets = (
            weights[["asset_identifier"]]
            .dropna()
            .assign(asset_identifier=lambda frame: frame["asset_identifier"].astype(str))
            .drop_duplicates("asset_identifier")
        )
    quote_columns = ["asset_identifier", "yield_rate", "time_index"]
    quotes = pd.DataFrame(columns=quote_columns)
    if maturity_quotes is not None and not maturity_quotes.empty:
        available_columns = [
            column for column in quote_columns if column in maturity_quotes.columns
        ]
        if "asset_identifier" in available_columns:
            quotes = maturity_quotes[available_columns].copy()
            for column in quote_columns:
                if column not in quotes.columns:
                    quotes[column] = pd.NA
            quotes["asset_identifier"] = quotes["asset_identifier"].astype(str)
            quotes["time_index"] = pd.to_datetime(quotes["time_index"], utc=True, errors="coerce")
            quotes = quotes.sort_values("time_index").drop_duplicates(
                "asset_identifier", keep="last"
            )
    frame = assets.merge(quotes, on="asset_identifier", how="left")
    raw_yield = pd.to_numeric(frame.get("yield_rate"), errors="coerce")
    frame["instrument_yield"] = raw_yield.where(raw_yield.abs() <= 1, raw_yield / 100.0)
    frame["instrument_yield_unit"] = "decimal"
    frame["instrument_yield_source"] = "valmer_vector.yield_rate"
    frame["instrument_yield_as_of"] = frame.get("time_index")
    frame["instrument_yield_status"] = (
        frame["instrument_yield"].notna().map({True: "available", False: "missing"})
    )
    columns = [
        "asset_identifier",
        "instrument_yield",
        "instrument_yield_unit",
        "instrument_yield_source",
        "instrument_yield_as_of",
        "instrument_yield_status",
    ]
    return dataframe_to_tabular_frame(
        _with_columns(frame, columns)[columns],
        frame_id="portfolio_analytics.instrument_yields",
        operation_id="instrumentYieldsFrame",
        field_specs=[
            field("asset_identifier", "string", label="Asset Identifier"),
            field("instrument_yield", "number", label="Instrument Yield"),
            field("instrument_yield_unit", "string", label="Yield Unit"),
            field("instrument_yield_source", "string", label="Yield Source"),
            field("instrument_yield_as_of", "datetime", label="Yield As Of"),
            field("instrument_yield_status", "string", label="Yield Status"),
        ],
        visual_specs={
            "instrument_yield": percent(),
            "instrument_yield_as_of": datetime_visual(),
        },
    )


_SNAPSHOT_SECTIONS = {
    "overview",
    "holdings",
    "performance",
    "exposures",
    "token_exposures",
    "maturity_exposures",
    "relative",
    "diagnostics",
}


def _with_columns(frame: pd.DataFrame, columns: Sequence[str]) -> pd.DataFrame:
    out = pd.DataFrame() if frame is None else frame.copy()
    for column in columns:
        if column not in out.columns:
            out[column] = pd.NA
    return out
