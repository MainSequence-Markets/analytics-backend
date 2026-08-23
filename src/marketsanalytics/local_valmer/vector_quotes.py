"""Candidate Valmer query API for latest normalized valuation quotes."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any

import pandas as pd
from valmer_connectors.queries import vector_quotes

DEFAULT_VALUATION_QUOTE_COLUMNS = (
    "dirty_price",
    "clean_price",
    "yield_rate",
    "duration",
    "macaulay_duration",
    "monetary_duration",
    "convexity",
    "spread",
)


def read_latest_valuation_quotes(
    asset_identifiers: Sequence[str],
    as_of: dt.datetime | None,
    *,
    valuation_column: str = "dirty_price",
) -> pd.DataFrame:
    """Read and normalize the latest Valmer rows needed for valuation."""

    columns = list(dict.fromkeys((valuation_column, *DEFAULT_VALUATION_QUOTE_COLUMNS)))
    frame = vector_quotes.read_valmer_last_observation(
        asset_identifiers,
        as_of=as_of,
        columns=columns,
    )
    return normalize_quote_frame(frame, valuation_column=valuation_column)


def normalize_quote_frame(frame: pd.DataFrame, *, valuation_column: str) -> pd.DataFrame:
    """Normalize Valmer vector output to an asset-indexed valuation frame."""

    if frame is None or frame.empty:
        return pd.DataFrame(columns=["asset_identifier", valuation_column])
    out = frame.copy()
    if any(name in {"time_index", "asset_identifier"} for name in out.index.names):
        out = out.reset_index()
    if "asset_identifier" not in out.columns:
        return pd.DataFrame(columns=["asset_identifier", valuation_column])
    out["asset_identifier"] = out["asset_identifier"].astype(str)
    if valuation_column not in out.columns:
        out[valuation_column] = pd.NA
    out[valuation_column] = pd.to_numeric(out[valuation_column], errors="coerce")
    if "time_index" in out.columns:
        out["time_index"] = pd.to_datetime(out["time_index"], utc=True, errors="coerce")
    return out


def quote_map(quotes: pd.DataFrame) -> dict[str, dict[str, Any]]:
    """Return the last normalized quote row for each asset identifier."""

    if quotes.empty or "asset_identifier" not in quotes.columns:
        return {}
    sort_column = "time_index" if "time_index" in quotes.columns else "asset_identifier"
    rows: dict[str, dict[str, Any]] = {}
    for row in quotes.sort_values(sort_column).to_dict(orient="records"):
        identifier = str(row.get("asset_identifier"))
        if identifier:
            rows[identifier] = row
    return rows


__all__ = [
    "normalize_quote_frame",
    "quote_map",
    "read_latest_valuation_quotes",
]
