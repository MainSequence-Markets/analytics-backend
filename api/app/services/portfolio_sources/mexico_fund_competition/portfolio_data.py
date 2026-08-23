"""Portfolio storage readers and frame normalizers for analytics services."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Mapping
from typing import Any

import pandas as pd


def normalize_tabular_frame_response(response: Mapping[str, Any] | None) -> pd.DataFrame:
    """Normalize a Command Center-style tabular frame response into a dataframe."""

    if response is None:
        return pd.DataFrame()
    rows = response.get("rows") or []
    columns = response.get("columns")
    frame = pd.DataFrame(rows)
    if columns:
        for column in columns:
            if column not in frame.columns:
                frame[column] = pd.NA
        frame = frame[list(columns)]
    for column in ("time_index", "close_time", "weights_date"):
        if column in frame.columns:
            frame[column] = pd.to_datetime(frame[column], utc=True, errors="coerce")
    return frame


def portfolio_display_name(portfolio: Any) -> str:
    """Return a display label for a portfolio row."""

    return str(getattr(portfolio, "unique_identifier", None) or getattr(portfolio, "uid", ""))


def portfolio_identifier(portfolio: Any) -> str:
    """Return the portfolio storage identifier."""

    return str(getattr(portfolio, "unique_identifier", None) or "")


def portfolio_values_long(
    portfolios: Iterable[Any],
    *,
    start_date: dt.datetime | None = None,
    end_date: dt.datetime | None = None,
    limit: int = 5000,
    order: str = "asc",
) -> pd.DataFrame:
    """Return portfolio value rows for selected portfolios."""

    from msm.api.portfolios import Portfolio
    from msm_portfolios.services.public_api import get_portfolio_values_frame_response

    context = Portfolio._active_context()
    frames: list[pd.DataFrame] = []
    for portfolio in portfolios:
        response = get_portfolio_values_frame_response(
            context,
            uid=str(getattr(portfolio, "uid")),
            start_date=start_date,
            end_date=end_date,
            order=order,
            limit=limit,
        )
        frame = normalize_tabular_frame_response(response)
        if frame.empty:
            continue
        frame["portfolio_uid"] = str(getattr(portfolio, "uid"))
        frame["portfolio_name"] = portfolio_display_name(portfolio)
        frames.append(frame)
    return _concat(frames)


def portfolio_values_wide(
    portfolios: Iterable[Any],
    *,
    value_column: str = "close",
    start_date: dt.datetime | None = None,
    end_date: dt.datetime | None = None,
    limit: int = 5000,
) -> pd.DataFrame:
    """Return portfolio values pivoted by portfolio name."""

    long = portfolio_values_long(
        portfolios,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
        order="asc",
    )
    if long.empty:
        return pd.DataFrame()
    return (
        long.pivot_table(
            index="time_index",
            columns="portfolio_name",
            values=value_column,
            aggfunc="last",
        )
        .sort_index()
        .rename_axis(columns=None)
    )


def latest_weights_long(
    portfolios: Iterable[Any],
    *,
    weights_date: dt.datetime | None = None,
    include_asset_detail: bool = True,
) -> pd.DataFrame:
    """Return latest executed portfolio weights for selected portfolios."""

    from msm.api.portfolios import Portfolio
    from msm_portfolios.services.public_api import get_portfolio_weights_snapshot_response

    context = Portfolio._active_context()
    frames: list[pd.DataFrame] = []
    for portfolio in portfolios:
        response = get_portfolio_weights_snapshot_response(
            context,
            uid=str(getattr(portfolio, "uid")),
            include_asset_detail=include_asset_detail,
            weights_date=weights_date,
        )
        if response is None:
            continue
        rows = response.get("weights") or []
        frame = pd.DataFrame(rows)
        if frame.empty:
            continue
        frame["portfolio_uid"] = str(response.get("portfolio_uid") or getattr(portfolio, "uid"))
        frame["portfolio_identifier"] = response.get("portfolio_identifier")
        frame["portfolio_name"] = portfolio_display_name(portfolio)
        frame["weights_date"] = pd.to_datetime(response.get("weights_date"), utc=True)
        frame["weight"] = pd.to_numeric(frame.get("weight"), errors="coerce")
        if "asset" in frame.columns:
            frame["asset_uid"] = frame["asset"].map(_asset_uid_from_reference)
            frame["asset_name"] = frame["asset"].map(_asset_name_from_reference)
            frame["asset_ticker"] = frame["asset"].map(_asset_ticker_from_reference)
        frames.append(frame)
    return _concat(frames)


def signal_weights_history_long(
    portfolios: Iterable[Any],
    *,
    start_date: dt.datetime | None = None,
    end_date: dt.datetime | None = None,
    limit: int = 20000,
    order: str = "asc",
) -> pd.DataFrame:
    """Return signal-weight history for selected portfolios."""

    from msm.api.portfolios import Portfolio
    from msm_portfolios.services.public_api import get_portfolio_signal_weights_frame_response

    context = Portfolio._active_context()
    frames: list[pd.DataFrame] = []
    for portfolio in portfolios:
        try:
            response = get_portfolio_signal_weights_frame_response(
                context,
                uid=str(getattr(portfolio, "uid")),
                start_date=start_date,
                end_date=end_date,
                order=order,
                limit=limit,
            )
        except ValueError:
            continue
        frame = normalize_tabular_frame_response(response)
        if frame.empty:
            continue
        frame["portfolio_uid"] = str(getattr(portfolio, "uid"))
        frame["portfolio_identifier"] = portfolio_identifier(portfolio)
        frame["portfolio_name"] = portfolio_display_name(portfolio)
        frame["signal_weight"] = pd.to_numeric(frame.get("signal_weight"), errors="coerce")
        frames.append(frame)
    return _concat(frames)


def _concat(frames: list[pd.DataFrame]) -> pd.DataFrame:
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def _asset_uid_from_reference(value: Any) -> str | None:
    if isinstance(value, Mapping):
        uid = value.get("uid")
        return None if uid in (None, "") else str(uid)
    return None


def _asset_name_from_reference(value: Any) -> str | None:
    if not isinstance(value, Mapping):
        return None
    snapshot = value.get("current_snapshot") or {}
    name = snapshot.get("name")
    return None if name in (None, "") else str(name)


def _asset_ticker_from_reference(value: Any) -> str | None:
    if not isinstance(value, Mapping):
        return None
    snapshot = value.get("current_snapshot") or {}
    ticker = snapshot.get("ticker")
    return None if ticker in (None, "") else str(ticker)
