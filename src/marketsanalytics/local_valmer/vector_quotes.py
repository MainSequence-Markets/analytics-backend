"""Candidate Valmer query API for latest normalized valuation quotes."""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Sequence
from typing import Any

import pandas as pd
from valmer_connectors.queries import vector_quotes

LOGGER = logging.getLogger(__name__)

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
VALUATION_QUOTE_FALLBACK_LOOKBACK_DAYS = 14


def read_latest_valuation_quotes(
    asset_identifiers: Sequence[str],
    as_of: dt.datetime | None,
    *,
    valuation_column: str = "dirty_price",
) -> pd.DataFrame:
    """Read latest Valmer rows, with a bounded history fallback on read failure."""

    identifiers = _clean_identifiers(asset_identifiers)
    columns = list(dict.fromkeys((valuation_column, *DEFAULT_VALUATION_QUOTE_COLUMNS)))
    quote_as_of = _utc_datetime(as_of)
    try:
        frame = vector_quotes.read_valmer_last_observation(
            identifiers,
            as_of=quote_as_of,
            columns=columns,
        )
    except Exception as primary_error:
        LOGGER.warning(
            "Latest Valmer snapshot read failed; using the bounded %s-day history fallback.",
            VALUATION_QUOTE_FALLBACK_LOOKBACK_DAYS,
            exc_info=True,
        )
        try:
            frame = _read_bounded_snapshot(
                identifiers,
                as_of=quote_as_of,
                columns=columns,
            )
        except Exception as fallback_error:
            raise RuntimeError(
                "Latest Valmer snapshot read failed and the bounded "
                f"{VALUATION_QUOTE_FALLBACK_LOOKBACK_DAYS}-day history fallback failed. "
                f"Primary error: {primary_error}. Fallback error: {fallback_error}."
            ) from fallback_error
    return normalize_quote_frame(frame, valuation_column=valuation_column)


def _read_bounded_snapshot(
    asset_identifiers: Sequence[str],
    *,
    as_of: dt.datetime,
    columns: Sequence[str],
) -> pd.DataFrame:
    """Reduce bounded Valmer history to the latest row per requested asset."""

    if not asset_identifiers:
        return pd.DataFrame()
    start = as_of - dt.timedelta(days=VALUATION_QUOTE_FALLBACK_LOOKBACK_DAYS)
    frame = vector_quotes.read_valmer_history(
        asset_identifiers,
        start_date=start,
        end_date=as_of,
        columns=columns,
    )
    out = vector_quotes.normalize_valmer_quote_frame(frame)
    required = {"time_index", "asset_identifier"}
    if out.empty or not required.issubset(out.columns):
        return pd.DataFrame()

    out["time_index"] = pd.to_datetime(out["time_index"], utc=True, errors="coerce")
    out["asset_identifier"] = out["asset_identifier"].astype(str)
    requested = set(asset_identifiers)
    out = out.loc[
        out["asset_identifier"].isin(requested)
        & out["time_index"].between(start, as_of, inclusive="both")
    ]
    if out.empty:
        return pd.DataFrame()

    out = out.sort_values("time_index", kind="stable").drop_duplicates(
        "asset_identifier",
        keep="last",
    )
    identifier_order = {identifier: index for index, identifier in enumerate(asset_identifiers)}
    out = out.assign(
        _identifier_order=out["asset_identifier"].map(identifier_order),
    ).sort_values("_identifier_order", kind="stable")
    selected = [
        column
        for column in ("time_index", "asset_identifier", *columns)
        if column in out.columns
    ]
    return out.loc[:, list(dict.fromkeys(selected))].reset_index(drop=True)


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
    "VALUATION_QUOTE_FALLBACK_LOOKBACK_DAYS",
    "normalize_quote_frame",
    "quote_map",
    "read_latest_valuation_quotes",
]
