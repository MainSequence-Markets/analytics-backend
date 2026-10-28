"""Latest valuation quotes, read from the Valmer data API."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any

import pandas as pd

from src.marketsanalytics.platform import valmer_api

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
    """Read the latest vector row per asset at or before ``as_of``.

    The Valmer data API falls back to a bounded history read when its latest-observation
    read fails, so this makes one request per batch of identifiers.
    """

    identifiers = _clean_identifiers(asset_identifiers)
    if not identifiers:
        return normalize_quote_frame(pd.DataFrame(), valuation_column=valuation_column)
    columns = list(dict.fromkeys((valuation_column, *DEFAULT_VALUATION_QUOTE_COLUMNS)))
    frame = valmer_api.valmer_data_client().vector_latest(
        identifiers,
        as_of=_utc_datetime(as_of),
        columns=columns,
    )
    return normalize_quote_frame(frame, valuation_column=valuation_column)


def _clean_identifiers(asset_identifiers: Sequence[str]) -> list[str]:
    identifiers: list[str] = []
    for value in asset_identifiers:
        if value is None:
            continue
        identifier = str(value).strip()
        if identifier and identifier not in identifiers:
            identifiers.append(identifier)
    return identifiers


def _utc_datetime(value: dt.datetime | None) -> dt.datetime:
    target = pd.Timestamp.now(tz="UTC") if value is None else pd.Timestamp(value)
    if target.tzinfo is None:
        target = target.tz_localize("UTC")
    else:
        target = target.tz_convert("UTC")
    return target.to_pydatetime()


def normalize_quote_frame(frame: pd.DataFrame, *, valuation_column: str) -> pd.DataFrame:
    """Normalize vector rows to an asset-indexed valuation frame."""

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
    "DEFAULT_VALUATION_QUOTE_COLUMNS",
    "normalize_quote_frame",
    "quote_map",
    "read_latest_valuation_quotes",
]
