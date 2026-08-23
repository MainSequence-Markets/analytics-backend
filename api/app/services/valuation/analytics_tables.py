"""Portfolio analytics table builders."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable, Sequence
from typing import Any

import numpy as np
import pandas as pd

IDENTIFIER_COLUMNS = (
    "unique_identifier",
    "asset_identifier",
    "asset_ticker",
    "asset_name",
    "identifier",
)
WEIGHT_COLUMNS = ("weight", "signal_weight", "position_weight")
MATURITY_DAY_COLUMNS = ("days_to_maturity", "maturity_days", "term_days")
DURATION_COLUMNS = (
    "duration",
    "duration_years",
    "modified_duration",
    "macaulay_duration",
    "duracion",
)
MATURITY_DATE_COLUMNS = ("maturity_date", "fecha_vencimiento")


def weights_by_token(
    weights: pd.DataFrame,
    tokens: Iterable[str],
    *,
    match_mode: str = "contains",
    case_insensitive: bool = True,
    include_others: bool = True,
) -> pd.DataFrame:
    """Assign assets to tokens and aggregate weights independently per portfolio."""

    frame = _prepared_weights(weights)
    if frame.empty:
        return pd.DataFrame(
            columns=[
                "portfolio_identifier",
                "portfolio_name",
                "token",
                "weight",
                "asset_count",
                "portfolio_count",
            ]
        )

    rows: list[dict[str, Any]] = []
    portfolio_columns = ["portfolio_identifier", "portfolio_name"]
    for portfolio_key, portfolio_frame in frame.groupby(
        portfolio_columns,
        dropna=False,
        sort=True,
    ):
        portfolio_identifier, portfolio_name = (str(value) for value in portfolio_key)
        assigned = pd.Series(False, index=portfolio_frame.index)
        for raw_token in tokens:
            token = str(raw_token).strip()
            if not token:
                continue
            mask = (
                match_mask(
                    portfolio_frame["asset_identifier"],
                    token,
                    match_mode=match_mode,
                    case_insensitive=case_insensitive,
                )
                & ~assigned
            )
            rows.append(
                _aggregate_token_row(
                    portfolio_frame.loc[mask],
                    token,
                    portfolio_identifier=portfolio_identifier,
                    portfolio_name=portfolio_name,
                )
            )
            assigned = assigned | mask

        if include_others:
            rows.append(
                _aggregate_token_row(
                    portfolio_frame.loc[~assigned],
                    "Others",
                    portfolio_identifier=portfolio_identifier,
                    portfolio_name=portfolio_name,
                )
            )

    return pd.DataFrame(rows)


def match_mask(
    series_uid: pd.Series,
    token: str,
    *,
    case_insensitive: bool = True,
    match_mode: str = "contains",
) -> pd.Series:
    """Return a boolean mask for asset identifiers matching a token."""

    values = series_uid.astype(str)
    token_cmp = str(token)
    if case_insensitive and match_mode != "regex":
        values = values.str.lower()
        token_cmp = token_cmp.lower()

    if match_mode == "contains":
        pattern = re.escape(token_cmp)
    elif match_mode == "delimited":
        pattern = r"(?:^|_)" + re.escape(token_cmp) + r"(?:_|$)"
    elif match_mode == "prefix":
        pattern = r"^" + re.escape(token_cmp)
    elif match_mode == "regex":
        return values.str.contains(token_cmp, regex=True, na=False, case=not case_insensitive)
    else:
        raise ValueError("match_mode must be one of: contains | delimited | prefix | regex")
    return values.str.contains(pattern, regex=True, na=False)


def maturity_bucket_table(
    weights: pd.DataFrame,
    valmer_quotes: pd.DataFrame | None = None,
    *,
    bucket_days: Sequence[int] = (365, 730, 1825, 3650, 7300),
    valuation_date: dt.date | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Aggregate latest weights by maturity bucket using maturity fields, then duration fallback."""

    frame = attach_maturity_fields(weights, valmer_quotes, valuation_date=valuation_date)
    if frame.empty:
        return _empty_portfolio_bucket_frame()
    valid = frame.loc[frame["bucket_days"].notna()].copy()
    if valid.empty:
        return _empty_portfolio_bucket_frame()

    buckets, labels = bucketize_days(valid["bucket_days"].astype(float), bucket_days)
    valid["bucket"] = buckets.astype(str)
    table = (
        valid.groupby(
            ["portfolio_identifier", "portfolio_name", "bucket"],
            observed=False,
        )
        .agg(
            weight=("weight", "sum"),
            asset_count=("asset_identifier", "nunique"),
        )
        .reset_index()
    )
    table["portfolio_count"] = 1
    table["bucket"] = pd.Categorical(table["bucket"], categories=labels, ordered=True)
    return table.sort_values(["portfolio_name", "bucket"]).reset_index(drop=True)


def bucketize_days(days: pd.Series, bucket_days: Sequence[int]) -> tuple[pd.Series, list[str]]:
    """Convert time-to-maturity days into exposure bucket labels."""

    edges = [0] + sorted({int(day) for day in bucket_days})
    bins = [-np.inf] + edges[1:] + [np.inf]
    labels = [f"{edges[index]}–{edges[index + 1]}d" for index in range(len(edges) - 1)] + [
        f">{edges[-1]}d"
    ]
    cats = pd.cut(
        days.clip(lower=0),
        bins=bins,
        labels=labels,
        right=True,
        include_lowest=True,
    )
    return cats.astype("category"), labels


def maturity_warning_summary(
    weights: pd.DataFrame,
    valmer_quotes: pd.DataFrame | None = None,
    *,
    valuation_date: dt.date | pd.Timestamp | None = None,
) -> dict[str, int]:
    """Return counts that explain maturity bucket coverage."""

    frame = attach_maturity_fields(weights, valmer_quotes, valuation_date=valuation_date)
    if frame.empty:
        return {
            "weighted_rows": 0,
            "rows_with_maturity": 0,
            "rows_using_duration_fallback": 0,
            "rows_missing_maturity": 0,
        }
    rows_with_maturity = int(frame["bucket_days"].notna().sum())
    rows_using_duration = int((frame["bucket_source"] == "duration").sum())
    return {
        "weighted_rows": int(len(frame)),
        "rows_with_maturity": rows_with_maturity,
        "rows_using_duration_fallback": rows_using_duration,
        "rows_missing_maturity": int(len(frame) - rows_with_maturity),
    }


def missing_maturity_rows(
    weights: pd.DataFrame,
    valmer_quotes: pd.DataFrame | None = None,
    *,
    valuation_date: dt.date | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Return weighted rows still missing both maturity and duration fields."""

    frame = attach_maturity_fields(weights, valmer_quotes, valuation_date=valuation_date)
    if frame.empty:
        return pd.DataFrame()
    frame = frame.copy()
    frame["maturity_missing_reason"] = frame.apply(_maturity_missing_reason, axis=1)
    columns = [
        column
        for column in (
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
        )
        if column in frame.columns
    ]
    return frame.loc[frame["bucket_days"].isna(), columns].reset_index(drop=True)


def rolling_leaders(
    values_wide: pd.DataFrame,
    *,
    windows: Sequence[int] = (21, 63, 126),
    top_n: int = 3,
) -> pd.DataFrame:
    """Return top trailing return leaders for each window where enough data exists."""

    if values_wide.empty or len(values_wide.index) < 2:
        return pd.DataFrame(columns=["window", "portfolio_name", "trailing_return"])
    numeric = values_wide.apply(pd.to_numeric, errors="coerce").sort_index()
    rows: list[dict[str, Any]] = []
    for window in windows:
        window_size = max(int(window), 1)
        slice_frame = numeric.tail(window_size + 1).dropna(axis=1, how="all")
        if len(slice_frame.index) < 2:
            continue
        first = slice_frame.ffill().bfill().iloc[0]
        last = slice_frame.ffill().iloc[-1]
        returns = ((last / first) - 1).replace([pd.NA, pd.NaT], pd.NA).dropna()
        for portfolio_name, value in returns.sort_values(ascending=False).head(top_n).items():
            rows.append(
                {
                    "window": window_size,
                    "portfolio_name": str(portfolio_name),
                    "trailing_return": float(value),
                }
            )
    return pd.DataFrame(rows)


def attach_maturity_fields(
    weights: pd.DataFrame,
    valmer_quotes: pd.DataFrame | None = None,
    *,
    valuation_date: dt.date | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Attach Valmer maturity/duration fields to latest weights and derive bucket days."""

    frame = _prepared_weights(weights)
    if frame.empty:
        return frame
    quote_frame = _prepared_quotes(valmer_quotes)
    if not quote_frame.empty:
        frame = frame.merge(quote_frame, on="asset_identifier", how="left", suffixes=("", "_quote"))

    maturity_days = _first_numeric(frame, MATURITY_DAY_COLUMNS)
    maturity_date_days = _days_from_maturity_date(frame, valuation_date=valuation_date)
    duration_days = _duration_days(frame)

    bucket_days = maturity_days.copy()
    bucket_source = pd.Series(pd.NA, index=frame.index, dtype="object")
    has_maturity = bucket_days.notna()
    bucket_source.loc[has_maturity] = "maturity_days"

    from_maturity_date = bucket_days.isna() & maturity_date_days.notna()
    bucket_days.loc[from_maturity_date] = maturity_date_days.loc[from_maturity_date]
    bucket_source.loc[from_maturity_date] = "maturity_date"

    from_duration = bucket_days.isna() & duration_days.notna()
    bucket_days.loc[from_duration] = duration_days.loc[from_duration]
    bucket_source.loc[from_duration] = "duration"

    frame["bucket_days"] = bucket_days
    frame["bucket_source"] = bucket_source
    return frame


def _prepared_weights(weights: pd.DataFrame) -> pd.DataFrame:
    if weights.empty:
        return pd.DataFrame()
    frame = weights.copy()
    identifier_column = _first_existing_column(frame, IDENTIFIER_COLUMNS)
    weight_column = _first_existing_column(frame, WEIGHT_COLUMNS)
    if identifier_column is None or weight_column is None:
        return pd.DataFrame()
    frame["asset_identifier"] = frame[identifier_column].astype(str)
    frame["weight"] = pd.to_numeric(frame[weight_column], errors="coerce").fillna(0.0)
    if "portfolio_identifier" not in frame.columns:
        frame["portfolio_identifier"] = frame.get("portfolio_name", "selected")
    if "portfolio_name" not in frame.columns:
        frame["portfolio_name"] = frame["portfolio_identifier"]
    frame["portfolio_identifier"] = frame["portfolio_identifier"].fillna("selected").astype(str)
    frame["portfolio_name"] = (
        frame["portfolio_name"].fillna(frame["portfolio_identifier"]).astype(str)
    )
    return frame


def _prepared_quotes(valmer_quotes: pd.DataFrame | None) -> pd.DataFrame:
    if valmer_quotes is None or valmer_quotes.empty:
        return pd.DataFrame()
    frame = valmer_quotes.copy()
    identifier_column = _first_existing_column(frame, IDENTIFIER_COLUMNS)
    if identifier_column is None:
        return pd.DataFrame()
    frame["asset_identifier"] = frame[identifier_column].astype(str)
    keep_columns = ["asset_identifier"]
    keep_columns.extend(
        column
        for column in (*MATURITY_DAY_COLUMNS, *DURATION_COLUMNS, *MATURITY_DATE_COLUMNS)
        if column in frame.columns
    )
    return frame[keep_columns].drop_duplicates("asset_identifier", keep="last")


def _aggregate_token_row(
    frame: pd.DataFrame,
    token: str,
    *,
    portfolio_identifier: str,
    portfolio_name: str,
) -> dict[str, Any]:
    return {
        "portfolio_identifier": portfolio_identifier,
        "portfolio_name": portfolio_name,
        "token": token,
        "weight": float(frame["weight"].sum()) if "weight" in frame else 0.0,
        "asset_count": int(frame["asset_identifier"].nunique())
        if "asset_identifier" in frame
        else 0,
        "portfolio_count": 1,
    }


def _empty_portfolio_bucket_frame() -> pd.DataFrame:
    return pd.DataFrame(
        columns=[
            "portfolio_identifier",
            "portfolio_name",
            "bucket",
            "weight",
            "asset_count",
            "portfolio_count",
        ]
    )


def _first_existing_column(frame: pd.DataFrame, columns: Iterable[str]) -> str | None:
    for column in columns:
        if column in frame.columns:
            return column
    return None


def _first_numeric(frame: pd.DataFrame, columns: Iterable[str]) -> pd.Series:
    out = pd.Series(pd.NA, index=frame.index, dtype="Float64")
    for column in columns:
        if column not in frame.columns:
            continue
        values = pd.to_numeric(frame[column], errors="coerce")
        out = out.fillna(values)
    return out.astype("Float64")


def _days_from_maturity_date(
    frame: pd.DataFrame,
    *,
    valuation_date: dt.date | pd.Timestamp | None,
) -> pd.Series:
    out = pd.Series(pd.NA, index=frame.index, dtype="Float64")
    base = pd.Timestamp(valuation_date or dt.date.today())
    if base.tzinfo is not None:
        base = base.tz_convert("UTC").tz_localize(None)
    for column in MATURITY_DATE_COLUMNS:
        if column not in frame.columns:
            continue
        dates = pd.to_datetime(frame[column], errors="coerce", utc=True).dt.tz_localize(None)
        days = (dates - base).dt.days.astype("Float64")
        out = out.fillna(days)
    return out


def _duration_days(frame: pd.DataFrame) -> pd.Series:
    duration = _first_numeric(frame, DURATION_COLUMNS).abs()
    return duration.where(duration > 100, duration * 365.0)


def _maturity_missing_reason(row: pd.Series) -> str:
    pricing_error = row.get("pricing_details_error")
    if _present(pricing_error):
        return str(pricing_error)
    pricing_status = row.get("pricing_details_status")
    valmer_identifier = row.get("valmer_unique_identifier")
    if not _present(valmer_identifier):
        return "no exact ValmerAssetDetails row for asset_identifier"
    if _present(pricing_status) and str(pricing_status) != "available":
        return f"pricing details status is {pricing_status}"
    return "no maturity_date or duration available"


def _present(value: Any) -> bool:
    if value is None:
        return False
    try:
        return not bool(pd.isna(value))
    except (TypeError, ValueError):
        return True
