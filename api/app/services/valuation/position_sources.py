"""Canonical position-source frames for analytics valuation services."""

from __future__ import annotations

import datetime as dt
import math
from typing import Any

import pandas as pd

from api.app.services.valuation.analytics_tables import (
    IDENTIFIER_COLUMNS,
    WEIGHT_COLUMNS,
)

SOURCE_REQUIRED_COLUMNS = (
    "source_label",
    "asset_identifier",
    "target_notional",
    "valuation_date",
)


def portfolio_weight_position_source(
    weights: pd.DataFrame,
    *,
    portfolio_value: float | dict[str, float],
    valuation_date: dt.date | dt.datetime | pd.Timestamp,
    source_label: str | None = None,
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """Convert latest portfolio weights into normalized notional source rows."""

    if weights.empty:
        return pd.DataFrame(columns=SOURCE_REQUIRED_COLUMNS), []
    try:
        frame = _portfolio_weight_source_frame(
            weights,
            portfolio_value=portfolio_value,
            valuation_date=valuation_date,
            identifier_columns=IDENTIFIER_COLUMNS,
            weight_columns=WEIGHT_COLUMNS,
            source_label=source_label,
        )
    except ValueError:
        return (
            pd.DataFrame(columns=SOURCE_REQUIRED_COLUMNS),
            [
                {
                    "stage": "position_source",
                    "message": "weights frame must include an asset identifier and weight column",
                }
            ],
        )
    return validate_position_source_frame(frame)


def single_asset_position_source(
    *,
    asset_identifier: str,
    target_notional: float,
    valuation_date: dt.date | dt.datetime | pd.Timestamp,
    source_label: str = "single_asset",
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """Build one normalized source row for single fixed-income analysis."""

    frame = pd.DataFrame(
        [
            {
                "source_label": source_label,
                "asset_identifier": asset_identifier,
                "target_notional": target_notional,
                "valuation_date": valuation_date,
            }
        ]
    )
    return validate_position_source_frame(frame)


def _portfolio_weight_source_frame(
    weights: pd.DataFrame,
    *,
    portfolio_value: float | dict[str, float],
    valuation_date: dt.date | dt.datetime | pd.Timestamp,
    identifier_columns: tuple[str, ...],
    weight_columns: tuple[str, ...],
    source_label: str | None = None,
) -> pd.DataFrame:
    identifier_column = _first_existing_column(weights, identifier_columns)
    weight_column = _first_existing_column(weights, weight_columns)
    if identifier_column is None or weight_column is None:
        raise ValueError("weights frame must include an asset identifier and weight column")

    frame = weights.copy()
    frame["asset_identifier"] = frame[identifier_column].astype(str)
    frame["weight"] = pd.to_numeric(frame[weight_column], errors="coerce")
    if source_label:
        frame["source_label"] = source_label
    elif "portfolio_name" in frame.columns:
        frame["source_label"] = frame["portfolio_name"]
    elif "portfolio_identifier" in frame.columns:
        frame["source_label"] = frame["portfolio_identifier"]
    else:
        frame["source_label"] = "portfolio_weights"
    frame["portfolio_value"] = frame.apply(
        lambda row: _portfolio_value_for_row(row, portfolio_value),
        axis=1,
    )
    frame["target_notional"] = frame["weight"] * frame["portfolio_value"]
    frame["valuation_date"] = valuation_date
    columns = [
        column
        for column in (
            "source_label",
            "portfolio_name",
            "portfolio_uid",
            "portfolio_identifier",
            "asset_identifier",
            "asset_name",
            "asset_ticker",
            "weight",
            "portfolio_value",
            "target_notional",
            "valuation_date",
        )
        if column in frame.columns
    ]
    return frame[columns]


def _portfolio_value_for_row(
    row: pd.Series,
    portfolio_value: float | dict[str, float],
) -> float:
    if isinstance(portfolio_value, dict):
        for key in ("portfolio_name", "portfolio_identifier", "portfolio_uid"):
            value = row.get(key)
            if _is_missing(value):
                continue
            if value in portfolio_value:
                return float(portfolio_value[value])
            if str(value) in portfolio_value:
                return float(portfolio_value[str(value)])
        return math.nan
    return float(portfolio_value)


def _first_existing_column(frame: pd.DataFrame, columns: tuple[str, ...]) -> str | None:
    for column in columns:
        if column in frame.columns:
            return column
    return None


def _to_utc_timestamp(value: Any) -> pd.Timestamp | None:
    if _is_missing(value) or str(value).strip() == "":
        return None
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is None:
        return timestamp.tz_localize("UTC")
    return timestamp.tz_convert("UTC")


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _finite(value: Any) -> bool:
    if _is_missing(value):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def validate_position_source_frame(
    frame: pd.DataFrame,
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """Validate required source columns and normalize valuation dates to UTC."""

    errors: list[dict[str, Any]] = []
    if frame.empty:
        return pd.DataFrame(columns=[*SOURCE_REQUIRED_COLUMNS, "line_id"]), errors

    normalized = frame.copy()
    for column in SOURCE_REQUIRED_COLUMNS:
        if column not in normalized.columns:
            normalized[column] = pd.NA
            errors.append(
                {
                    "stage": "position_source",
                    "column": column,
                    "message": f"missing required column {column}",
                }
            )

    normalized["asset_identifier"] = normalized["asset_identifier"].astype("string").str.strip()
    normalized["source_label"] = normalized["source_label"].astype("string").fillna("position")
    normalized["target_notional"] = pd.to_numeric(
        normalized["target_notional"],
        errors="coerce",
    )
    normalized["valuation_date"] = normalized["valuation_date"].map(_to_utc_timestamp)
    if "line_id" not in normalized.columns:
        normalized["line_id"] = [f"line-{index}" for index in range(len(normalized))]

    for row in normalized.itertuples(index=False):
        row_dict = row._asdict()
        line_id = row_dict.get("line_id")
        asset_identifier = row_dict.get("asset_identifier")
        target_notional = row_dict.get("target_notional")
        valuation_date = row_dict.get("valuation_date")
        if _is_missing(asset_identifier) or not str(asset_identifier).strip():
            errors.append(
                _row_error("position_source", line_id, asset_identifier, "missing asset identifier")
            )
        if not _finite(target_notional):
            errors.append(
                _row_error(
                    "position_source", line_id, asset_identifier, "target_notional must be finite"
                )
            )
        if _is_missing(valuation_date):
            errors.append(
                _row_error("position_source", line_id, asset_identifier, "missing valuation date")
            )

    return normalized.reset_index(drop=True), errors


def _row_error(
    stage: str,
    line_id: Any,
    asset_identifier: Any,
    message: str,
) -> dict[str, Any]:
    return {
        "stage": stage,
        "line_id": None if _is_missing(line_id) else str(line_id),
        "asset_identifier": None if _is_missing(asset_identifier) else str(asset_identifier),
        "message": message,
    }
